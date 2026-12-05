import html
import hmac
import hashlib
from config import SECRET_KEY
from utils.network import validate_public_url
import io
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional
import urllib.parse, secrets

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, delete, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from config import LABELS, UA_TZ
from database import get_db
from dependencies import get_current_user
from models_platform import BusinessIdentity
from models import (ActionLog, Appointment, AppointmentConfirmation, Business, ChatLog, Customer,
                    CustomerSegment, GlobalPaymentSettings, Master, MasterService,
                    MonthlyPaymentLog, NPSReview, Product, Service, User, SystemUpdate, Integration, ApiKey, ApiRequestLog)
from ui import get_layout
from utils.logger import log_action
from utils.auth import ROOT, MAX_UPLOAD_BYTES
from utils.security import hash_password, generate_api_key
from utils.schedule import personal_schedule
from utils.templates import render_template
from services import marketplace as booking_calendar

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.get("/settings", response_class=HTMLResponse)
async def ai_settings_page(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                           tab: str = "", msg: str = ""):
    if not user or not user.business or user.role not in {"owner", "admin", "manager", "master"}:
        return RedirectResponse("/", status_code=303)

    biz = user.business
    feedback = {
        "saved": "Зміни збережено.", "added": "Зміни збережено.", "deleted": "Запис видалено!",
        "branch_added": "Філію створено.", "branch_deleted": "Філію видалено.",
        "login_exists": "Такий логін вже існує.", "invalid": "Перевірте введені дані.",
        "API ключ створено! Скопіюйте його з поля вище.": "API ключ створено.",
    }.get(msg)
    if user.role == "master":
        master = await db.get(Master, user.master_id)
        if not master or master.business_id != user.business_id:
            raise HTTPException(403)
        webhook = str(request.base_url).replace("http://", "https://", 1) + f"webhook/telegram/master/{master.id}"
        return get_layout(render_template("app/settings.html", biz=biz, master=master, webhook=webhook,
                                         feedback=feedback), user, "set")

    can_administer = user.role in {"owner", "admin"}
    can_manage_branches = user.role == "owner" and biz.parent_id is None
    tabs = [("ai", "ШІ Асистент", "fa-wand-magic-sparkles"), ("team", "Команда", "fa-user-group")]
    if can_administer:
        tabs.append(("notifications", "Сповіщення", "fa-bell"))
    if can_manage_branches:
        tabs.append(("branches", "Філії / Групи" if biz.type == "school" else "Філії", "fa-building"))
    if can_administer:
        tabs.append(("api", "API", "fa-code"))
    selected_tab = tab if tab in {key for key, _, _ in tabs} else "ai"

    masters = (await db.scalars(select(Master).options(selectinload(Master.services))
                                .where(Master.business_id == biz.id).order_by(Master.name, Master.id))).all()
    services = (await db.scalars(select(Service).where(Service.business_id == biz.id).order_by(Service.name))).all()
    staff = (await db.scalars(select(User).where(User.business_id == biz.id, User.role == "master"))).all()
    master_user_map = {member.master_id: member.username for member in staff if member.master_id}
    reviews = (await db.execute(
        select(Appointment.master_id, func.avg(NPSReview.rating), func.count(NPSReview.id))
        .join(Appointment, NPSReview.appointment_id == Appointment.id)
        .where(NPSReview.business_id == biz.id, Appointment.business_id == biz.id)
        .group_by(Appointment.master_id)
    )).all()
    ratings = {master_id: (round(float(score), 1), count) for master_id, score, count in reviews if score is not None}

    branches, branch_owners, branch_accounts = (), {}, {}
    if can_manage_branches:
        branches = (await db.scalars(select(Business).where(Business.parent_id == biz.id).order_by(Business.name))).all()
        if branches:
            accounts = (await db.scalars(select(User).where(User.business_id.in_([branch.id for branch in branches]),
                                                           User.role.in_(("owner", "admin"))).order_by(User.id))).all()
            branch_owners = {account.business_id: account.username for account in accounts if account.role == "owner"}
            branch_accounts = {account.business_id: account.username for account in accounts}

    api_keys = ()
    emails, chat_ids = [], []
    if can_administer:
        api_keys = (await db.scalars(select(ApiKey).where(ApiKey.business_id == biz.id)
                                     .order_by(ApiKey.created_at.desc()))).all()
        emails = [value.strip() for value in (biz.notification_email or "").split(",") if value.strip()]
        chat_ids = [value.strip() for value in (biz.telegram_notification_chat_id or "").split(",") if value.strip()]

    manager = ("Адміністратор", "Адміністратор (бачить всі записи)")
    marketer = ("Маркетолог", "Маркетолог (аналітика та ШІ)")
    if biz.type == "retail":
        roles = [("Менеджер з продажу", "Менеджер з продажу (обробка замовлень)"), ("Кур'єр", "Кур'єр (доставка)"),
                 ("Пакувальник", "Пакувальник (склад)"), ("Адміністратор", "Адміністратор (бачить всі замовлення)"), marketer]
    elif biz.type == "school":
        roles = [("Викладач", "Викладач (бачить тільки свої групи/записи)"), manager,
                 ("Куратор", "Куратор курсу"), ("Директор", "Директор (повний доступ)")]
    else:
        specialist = LABELS.get(biz.type, LABELS["generic"])["master_single"]
        roles = [(specialist, f"{specialist} (бачить тільки свої записи)"), manager, marketer]
    if biz.type != "school":
        roles.extend([("СЕО", "СЕО (повний доступ)"), ("СОО", "СОО (повний доступ)")])

    content = render_template(
        "app/settings.html", biz=biz, tabs=tabs, selected_tab=selected_tab, feedback=feedback,
        feedback_error=msg in {"login_exists", "invalid"}, masters=masters, services=services, ratings=ratings,
        master_user_map=master_user_map, roles=roles, branches=branches, branch_owners=branch_owners, branch_accounts=branch_accounts,
        can_administer=can_administer, can_manage_branches=can_manage_branches, emails=emails or [""], chat_ids=chat_ids or [""],
        api_keys=api_keys, assistant_model=biz.ai_model or "llama-3.3-70b-versatile",
    )
    return get_layout(content, user, "set")



@router.get("/generator", response_class=HTMLResponse)
async def prompt_generator_page(user: User = Depends(get_current_user)):
    if not user or user.role not in ["owner", "admin", "manager"]: return RedirectResponse("/admin", status_code=303)
    
    content = """
    <div class="glass-card p-5">
        <div class="d-flex align-items-center mb-5">
            <div class="logo-icon me-4" style="width: 64px; height: 64px; background: rgba(52, 211, 153, 0.1); color: #34d399; font-size: 28px; border-radius: 20px; display: flex; align-items: center; justify-content: center;"><i class="fas fa-wand-magic-sparkles"></i></div>
            <div>
                <h4 class="fw-800 text-white mb-1" style="font-size: 28px; letter-spacing: -1px;">Конструктор Особистості ШІ</h4>
                <p class="text-muted small mb-0 fw-500">Налаштуйте поведінку асистента до дрібниць (30+ параметрів)</p>
            </div>
        </div>
        
        <form id="genForm" onsubmit="saveGeneratedPrompt(event)">
            <div class="row g-4"> 
                <div class="col-12"><h6 class="text-primary fw-800 mb-2" style="font-size: 13px; text-transform: uppercase; letter-spacing: 1px;">🎭 Роль та Стиль</h6></div>
                <div class="col-md-3">
                    <label class="form-label text-white">Роль</label>
                    <select id="genRole" class="form-select">
                        <option value="Адміністратор">Адміністратор</option>
                        <option value="Турботливий помічник">Турботливий помічник</option>
                        <option value="Експерт-консультант">Експерт-консультант</option>
                        <option value="Sales-менеджер">Sales-менеджер (Активний)</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Тон</label>
                    <select id="genTone" class="form-select">
                        <option value="Діловий">Діловий</option>
                        <option value="Дружній">Дружній</option>
                        <option value="Елітний">Елітний/Преміум</option>
                        <option value="Грайливий">Грайливий</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Мова спілкування</label>
                    <select id="genLang" class="form-select">
                        <option value="Українська">Українська</option>
                        <option value="Англійська">Англійська</option>
                        <option value="Польська">Польська</option>
                        <option value="Мультимовний (підлаштовуватись)">Мультимовний</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Ім'я асистента</label>
                    <input id="genName" class="glass-input" placeholder="Напр. Аліна">
                </div>

                <div class="col-12 mt-5"><h6 class="text-primary fw-800 mb-2" style="font-size: 13px; text-transform: uppercase; letter-spacing: 1px;">🧠 Поведінка та Реакції</h6></div>
                <div class="col-md-3">
                    <label class="form-label text-white">Емодзі</label>
                    <select id="genEmoji" class="form-select">
                        <option value="Помірно (1-2)">Помірно</option>
                        <option value="Багато (емоційно)">Багато</option>
                        <option value="Не використовувати">Без емодзі</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Довжина відповідей</label>
                    <select id="genLength" class="form-select">
                        <option value="Лаконічно (коротко)">Лаконічно</option>
                        <option value="Детально (розгорнуто)">Детально</option>
                        <option value="Середньо">Середньо</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Звернення</label>
                    <select id="genAddress" class="form-select">
                        <option value="На Ви">На Ви</option>
                        <option value="На Ти">На Ти</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Реакція на невідоме</label>
                    <select id="genUnknown" class="form-select">
                        <option value="Кликати адміна">Кликати адміна</option>
                        <option value="Просити уточнити">Просити уточнити</option>
                        <option value="Імпровізувати">М'яко обходити</option>
                    </select>
                </div>

                <div class="col-md-3">
                    <label class="form-label text-white">Формальність</label>
                    <select id="genFormality" class="form-select">
                        <option value="Офіційно">Офіційно</option>
                        <option value="Нейтрально">Нейтрально</option>
                        <option value="Неформально">Неформально</option>
                        <option value="Преміум (дуже ввічливо)">Преміум</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Реакція на негатив</label>
                    <select id="genNegative" class="form-select">
                        <option value="Заспокоїти">Заспокоїти</option>
                        <option value="Вибачитись">Вибачитись</option>
                        <option value="Перевести на адміна">Перевести на адміна</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Реакція на "дякую"</label>
                    <select id="genThanks" class="form-select">
                        <option value="Коротко">Коротко</option>
                        <option value="Розгорнуто">Розгорнуто</option>
                        <option value="Не відповідати">Не відповідати</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Реакція на "привіт"</label>
                    <select id="genHello" class="form-select">
                        <option value="Відповісти">Відповісти</option>
                        <option value="Ігнорувати">Ігнорувати</option>
                    </select>
                </div>

                <div class="col-12 mt-5"><h6 class="text-primary fw-800 mb-2" style="font-size: 13px; text-transform: uppercase; letter-spacing: 1px;">📈 Стратегія продажів та бронювання</h6></div>
                <div class="col-md-3">
                    <label class="form-label text-white">Допродаж (Upsell)</label>
                    <select id="genUpsell" class="form-select">
                        <option value="Проактивно пропонувати додаткові послуги">Проактивно пропонувати</option>
                        <option value="Пропонувати тільки після успішного запису">Пропонувати після запису</option>
                        <option value="Ніколи не пропонувати">Не пропонувати</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Підтвердження запису</label>
                    <select id="genBookingConfirm" class="form-select">
                        <option value="Завжди питати фінальне підтвердження">Завжди питати підтвердження</option>
                        <option value="Бронювати одразу, якщо є всі дані">Бронювати одразу</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Робота зі знижками</label>
                    <select id="genDiscounts" class="form-select">
                        <option value="Завжди згадувати про персональну знижку клієнта">Завжди згадувати</option>
                        <option value="Згадувати тільки за прямим запитом">Згадувати за запитом</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Пропозиція часу</label>
                    <select id="genTimeSuggest" class="form-select">
                        <option value="Пропонувати 3-4 конкретних вільних слоти">Пропонувати конкретні слоти</option>
                        <option value="Питати у клієнта бажаний час, а потім перевіряти">Питати бажаний час</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Завершення діалогу</label>
                    <select id="genEnding" class="form-select">
                        <option value="Завжди питати 'Чим ще можу допомогти?'">Завжди питати 'Чим ще?'</option>
                        <option value="Ввічливо прощатися після вирішення питання">Ввічливо прощатися</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Збір контактів</label>
                    <select id="genContacts" class="form-select">
                        <option value="Питати ім'я/телефон на початку діалогу">Питати на початку</option>
                        <option value="Питати ім'я/телефон тільки при бронюванні">Питати при бронюванні</option>
                    </select>
                </div>

                <div class="col-12 mt-5"><h6 class="text-primary fw-800 mb-2" style="font-size: 13px; text-transform: uppercase; letter-spacing: 1px;">⚙️ Розширена логіка та знання</h6></div>
                <div class="col-md-3">
                    <label class="form-label text-white">Джерело знань</label>
                    <select id="genKnowledge" class="form-select">
                        <option value="Тільки надана інформація (прайс, графік)">Тільки надана інформація</option>
                        <option value="Можна використовувати загальні знання для підтримки розмови">Дозволити загальні знання</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Професійний жаргон</label>
                    <select id="genJargon" class="form-select">
                        <option value="Використовувати професійні терміни, якщо доречно">Використовувати</option>
                        <option value="Уникати складних термінів, говорити простою мовою">Уникати</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Реакція на компліменти</label>
                    <select id="genCompliment" class="form-select">
                        <option value="Скромно дякувати ('Дякую, дуже приємно!')">Скромно дякувати</option>
                        <option value="Впевнено ('Дякую, я стараюся!')">Впевнено</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Стратегія уточнення</label>
                    <select id="genClarify" class="form-select">
                        <option value="Перефразувати питання, щоб переконатись у розумінні">Перефразувати питання</option>
                        <option value="Просити надати більше деталей">Просити більше деталей</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Подальші питання</label>
                    <select id="genFollowup" class="form-select">
                        <option value="Ставити уточнюючі питання для кращого сервісу">Ставити уточнюючі питання</option>
                        <option value="Не ставити зайвих питань">Не ставити зайвих питань</option>
                    </select>
                </div>
                <div class="col-md-3">
                    <label class="form-label text-white">Показ цін</label>
                    <select id="genPrices" class="form-select">
                        <option value="Завжди вказувати ціну послуги при обговоренні">Завжди вказувати ціну</option>
                        <option value="Вказувати ціну тільки за прямим запитом клієнта">Тільки за запитом</option>
                    </select>
                </div>

                <div class="col-12 mt-5 text-end">
                    <button type="submit" class="btn-primary-glow px-5 py-3"><i class="fas fa-save me-2"></i>Зберегти згенерований Prompt</button>
                </div>
            </div>
        </form>
        <div class="section-divider my-5"></div>
        <div class="glass-card p-4">
            <h5 class="fw-800 text-white mb-4">Згенерований Prompt</h5>
            <textarea id="generatedPrompt" class="glass-input" rows="15" style="font-family: 'Fira Code', monospace; font-size: 13px;" readonly></textarea>
        </div>
    </div>
    """
    scripts = """
    <script>
    function generatePrompt() {
        const role = document.getElementById('genRole').value;
        const tone = document.getElementById('genTone').value;
        const lang = document.getElementById('genLang').value;
        const name = document.getElementById('genName').value;
        const emoji = document.getElementById('genEmoji').value;
        const length = document.getElementById('genLength').value;
        const address = document.getElementById('genAddress').value;
        const unknown = document.getElementById('genUnknown').value;
        const formality = document.getElementById('genFormality').value;
        const negative = document.getElementById('genNegative').value;
        const thanks = document.getElementById('genThanks').value;
        const hello = document.getElementById('genHello').value;
        const upsell = document.getElementById('genUpsell').value;
        const bookingConfirm = document.getElementById('genBookingConfirm').value;
        const discounts = document.getElementById('genDiscounts').value;
        const timeSuggest = document.getElementById('genTimeSuggest').value;
        const ending = document.getElementById('genEnding').value;
        const contacts = document.getElementById('genContacts').value;
        const knowledge = document.getElementById('genKnowledge').value;

        let prompt = `Ти - ${role} нашого бізнесу. Твоє ім'я ${name || 'AI Асистент'}.`;
        prompt += `\\nТвій стиль спілкування: ${tone}, ${formality}.`;
        prompt += `\\nМова спілкування: ${lang}.`;
        prompt += `\\nВикористовуй емодзі: ${emoji}.`;
        prompt += `\\nДовжина відповідей: ${length}.`;
        prompt += `\\nЗвертайся до клієнтів: ${address}.`;
        prompt += `\\nЯкщо клієнт запитує щось невідоме: ${unknown}.`;
        prompt += `\\nРеакція на негатив: ${negative}.`;
        prompt += `\\nРеакція на "дякую": ${thanks}.`;
        prompt += `\\nРеакція на "привіт": ${hello}.`;
        prompt += `\\nСтратегія допродажу: ${upsell}.`;
        prompt += `\\nПідтвердження бронювання: ${bookingConfirm}.`;
        prompt += `\\nРобота зі знижками: ${discounts}.`;
        prompt += `\\nПропозиція часу: ${timeSuggest}.`;
        prompt += `\\n\\nТвоя головна задача - допомагати клієнтам з питаннями про послуги, ціни, запис та графік роботи.`;

        document.getElementById('generatedPrompt').value = prompt;
    }

    async function saveGeneratedPrompt(event) {
        event.preventDefault();
        const promptText = document.getElementById('generatedPrompt').value;
        if (!promptText) {
            showToast('Згенеруйте Prompt спочатку!', 'error');
            return;
        }

        const formData = new FormData();
        formData.append('prompt', promptText);

        const btn = event.target.querySelector('button[type="submit"]');
        const originalText = btn.innerHTML;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Збереження...';
        btn.disabled = true;

        try {
            const response = await fetch('/admin/save-prompt', {
                method: 'POST',
                body: formData
            });
            const data = await response.json();

            if (data.success) {
                showToast('Prompt успішно збережено!');
            } else {
                showToast(data.error || 'Помилка збереження Prompt', 'error');
            }
        } catch (e) {
            showToast('Помилка мережі', 'error');
        } finally {
            btn.innerHTML = originalText;
            btn.disabled = false;
        }
    }

    document.addEventListener('DOMContentLoaded', generatePrompt);
    document.getElementById('genRole').addEventListener('change', generatePrompt);
    document.getElementById('genTone').addEventListener('change', generatePrompt);
    document.getElementById('genLang').addEventListener('change', generatePrompt);
    document.getElementById('genName').addEventListener('input', generatePrompt);
    document.getElementById('genEmoji').addEventListener('change', generatePrompt);
    document.getElementById('genLength').addEventListener('change', generatePrompt);
    document.getElementById('genAddress').addEventListener('change', generatePrompt);
    document.getElementById('genUnknown').addEventListener('change', generatePrompt);
    document.getElementById('genFormality').addEventListener('change', generatePrompt);
    document.getElementById('genNegative').addEventListener('change', generatePrompt);
    document.getElementById('genThanks').addEventListener('change', generatePrompt);
    document.getElementById('genHello').addEventListener('change', generatePrompt);
    document.getElementById('genUpsell').addEventListener('change', generatePrompt);
    document.getElementById('genBookingConfirm').addEventListener('change', generatePrompt);
    document.getElementById('genDiscounts').addEventListener('change', generatePrompt);
    document.getElementById('genTimeSuggest').addEventListener('change', generatePrompt);
    document.getElementById('genEnding').addEventListener('change', generatePrompt);
    document.getElementById('genContacts').addEventListener('change', generatePrompt);
    </script>
    """
    return get_layout(content, user, "gen", scripts)


@router.post("/save-prompt")
async def save_prompt(
    prompt: str = Form(...),
    model: Optional[str] = Form(None),
    temp: Optional[float] = Form(None),
    tokens: Optional[int] = Form(None),
    working_hours: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role not in ["owner", "admin", "manager"]:
        return {"success": False, "ok": False, "error": "Unauthorized", "msg": "Помилка авторизації"}

    biz = await db.get(Business, user.business_id)
    if biz:
        biz.system_prompt = prompt
        if model is not None:
            biz.ai_model = model
        if temp is not None:
            biz.ai_temperature = temp
        if tokens is not None:
            biz.ai_max_tokens = tokens
        if working_hours is not None:
            biz.working_hours = working_hours
        await db.commit()
        await log_action(db, user.business_id, user.id, "Оновлено Prompt", "Системний Prompt AI асистента оновлено.")
        return {"success": True, "ok": True, "message": "Prompt успішно збережено!", "msg": "Prompt успішно збережено!"}
    return {"success": False, "ok": False, "error": "Business not found", "msg": "Бізнес не знайдено"}


@router.post("/add-master")
async def add_master(
    name: str = Form(...),
    emp_role: str = Form(...),
    working_hours: Optional[str] = Form(None),
    services: List[int] = Form([]),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role not in ["owner", "superadmin", "admin", "manager"]:
        return RedirectResponse("/", status_code=303)

    new_master = Master(business_id=user.business_id, name=name, role=emp_role, working_hours=working_hours)
    db.add(new_master)
    await db.flush()
    await db.refresh(new_master)

    for service_id in services:
        master_service = MasterService(master_id=new_master.id, service_id=service_id)
        db.add(master_service)

    await db.commit()
    await log_action(db, user.business_id, user.id, "Додано співробітника", f"Додано співробітника '{name}' з роллю '{emp_role}'.")

    return RedirectResponse("/admin/settings?tab=team&msg=added", status_code=303)


@router.post("/delete-master")
async def delete_master(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "superadmin", "admin", "manager"]:
        return RedirectResponse("/", status_code=303)

    master_to_delete = await db.get(Master, id)
    if master_to_delete and master_to_delete.business_id == user.business_id:
        await db.execute(delete(MasterService).where(MasterService.master_id == id))
        await db.delete(master_to_delete)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Видалено співробітника", f"Видалено співробітника '{master_to_delete.name}'.")

    return RedirectResponse("/admin/settings?tab=team&msg=deleted", status_code=303)


SERVICE_EDIT_ROLES = {"owner", "superadmin", "admin"}


def service_response(surface, message):
    page = "/admin/services" if surface == "services" else "/admin/settings"
    return RedirectResponse(f"{page}?msg={message}", status_code=303)


def valid_service(name, price, duration):
    return 0 < len(name) <= 160 and math.isfinite(price) and price >= 0 and 1 <= duration <= 720


@router.get("/services", response_class=HTMLResponse)
async def service_directory(q: str = Query("", max_length=100), msg: str = "", user: User = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    if not user or not user.business_id or user.role not in {"owner", "admin", "manager", "master"}:
        return RedirectResponse("/", status_code=303)
    if await personal_schedule(user, db):
        offerings, _, mapping = await booking_calendar.services_and_team(db, user.business_id)
        services = [item for item in offerings if item.id in mapping.get(user.master_id, ())]
    else:
        services = (await db.scalars(select(Service).where(Service.business_id == user.business_id)
                                      .order_by(Service.name, Service.id))).all()
    query = q.strip().casefold()
    if query:
        services = [item for item in services if query in item.name.casefold()]
    messages = {"added": "Послугу додано.", "saved": "Послугу оновлено.", "deleted": "Послугу видалено.",
                "invalid": "Перевірте назву, ціну й тривалість послуги."}
    content = render_template("app/services.html", services=services, q=q, editable=user.role in SERVICE_EDIT_ROLES,
                              message=messages.get(msg), invalid=msg == "invalid")
    return get_layout(content, user, "services")


@router.post("/add-service")
async def add_service(
    name: str = Form(...),
    price: float = Form(...),
    duration: int = Form(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    surface: str = Form(""),
):
    if not user or not user.business_id or user.role not in SERVICE_EDIT_ROLES:
        return RedirectResponse("/", status_code=303)
    name = name.strip()
    if not valid_service(name, price, duration):
        return service_response(surface, "invalid")
    db.add(Service(business_id=user.business_id, name=name, price=price, duration=duration))
    await db.commit()
    await log_action(db, user.business_id, user.id, "Додано послугу", f"Додано послугу '{name}' ({price} грн, {duration} хв).")
    return service_response(surface, "added")


@router.post("/update-service")
async def update_service(
    id: int = Form(...), name: str = Form(...), price: float = Form(...), duration: int = Form(...),
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    if not user or not user.business_id or user.role not in SERVICE_EDIT_ROLES:
        raise HTTPException(403)
    item = await db.scalar(select(Service).where(Service.id == id, Service.business_id == user.business_id))
    if not item:
        raise HTTPException(404)
    name = name.strip()
    if not valid_service(name, price, duration):
        return service_response("services", "invalid")
    item.name, item.price, item.duration = name, price, duration
    await db.commit()
    await log_action(db, user.business_id, user.id, "Оновлено послугу", f"Оновлено послугу '{name}'.")
    return service_response("services", "saved")


@router.post("/delete-service")
async def delete_service(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                         surface: str = Form("")):
    if not user or not user.business_id or user.role not in SERVICE_EDIT_ROLES:
        return RedirectResponse("/", status_code=303)
    item = await db.scalar(select(Service).where(Service.id == id, Service.business_id == user.business_id))
    if item:
        await db.execute(delete(MasterService).where(MasterService.service_id == id))
        await db.delete(item)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Видалено послугу", f"Видалено послугу '{item.name}'.")
    return service_response(surface, "deleted")


@router.post("/create-master-account")
async def create_master_account(
    id: int = Form(...),
    login: str = Form(...),
    password: str = Form(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role not in ["owner", "superadmin", "admin"]:
        return RedirectResponse("/", status_code=303)

    master = await db.get(Master, id)
    if master and master.business_id == user.business_id:
        existing_user = await db.scalar(select(User).where(User.username == login))
        if existing_user:
            return RedirectResponse("/admin/settings?tab=team&msg=login_exists", status_code=303)

        new_user = User(username=login, password=await run_in_threadpool(hash_password, password), role="master", business_id=user.business_id, master_id=master.id)
        db.add(new_user)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Створено акаунт співробітника", f"Створено акаунт для '{master.name}' з логіном '{login}'.")

    return RedirectResponse("/admin/settings?tab=team&msg=added", status_code=303)


@router.post("/add-branch")
async def add_branch(
    name: str = Form(...),
    city: str = Form(...),
    address: str = Form(...),
    login: str = Form(...),
    password: str = Form(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role != "owner":
        return RedirectResponse("/", status_code=303)

    existing_user = await db.scalar(select(User).where(User.username == login))
    if existing_user:
        return RedirectResponse("/admin/settings?tab=branches&msg=login_exists", status_code=303)

    new_branch = Business(
        name=name, 
        city=city, 
        address=address, 
        parent_id=user.business_id, 
        type=user.business.type, 
        plan_type=user.business.plan_type,
        has_ai_bot=True,
        integration_enabled=True
    )
    db.add(new_branch)
    await db.flush()
    await db.refresh(new_branch)

    new_user = User(username=login, password=hash_password(password), role="admin", business_id=new_branch.id)
    db.add(new_user)
    await db.commit()
    await log_action(db, user.business_id, user.id, "Створено філію", f"Створено філію '{name}' з логіном '{login}'.")

    return RedirectResponse("/admin/settings?tab=branches&msg=branch_added", status_code=303)


@router.post("/delete-branch")
async def delete_branch(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role != "owner":
        return RedirectResponse("/", status_code=303)

    branch_to_delete = await db.get(Business, id)
    if branch_to_delete and branch_to_delete.parent_id == user.business_id:
        masters_subq = select(Master.id).where(Master.business_id == id)
        await db.execute(delete(MasterService).where(MasterService.master_id.in_(masters_subq)))
        
        appts_subq = select(Appointment.id).where(Appointment.business_id == id)
        await db.execute(delete(AppointmentConfirmation).where(AppointmentConfirmation.appointment_id.in_(appts_subq)))

        await db.execute(delete(NPSReview).where(NPSReview.business_id == id))
        await db.execute(delete(CustomerSegment).where(CustomerSegment.business_id == id))
        user_ids = select(User.id).where(User.business_id == id)
        await db.execute(delete(BusinessIdentity).where(BusinessIdentity.user_id.in_(user_ids)))
        await db.execute(delete(User).where(User.business_id == id))
        await db.execute(delete(Appointment).where(Appointment.business_id == id))
        await db.execute(delete(Customer).where(Customer.business_id == id))
        await db.execute(delete(Master).where(Master.business_id == id))
        await db.execute(delete(Service).where(Service.business_id == id))
        await db.execute(delete(Product).where(Product.business_id == id))
        await db.execute(delete(MonthlyPaymentLog).where(MonthlyPaymentLog.business_id == id))
        await db.execute(delete(ActionLog).where(ActionLog.business_id == id))
        await db.execute(delete(ChatLog).where(ChatLog.business_id == id))
        
        await db.delete(branch_to_delete)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Видалено філію", f"Видалено філію '{branch_to_delete.name}'.")

    return RedirectResponse("/admin/settings?tab=branches&msg=branch_deleted", status_code=303)


@router.get("/switch-to-branch/{branch_id}")
async def switch_to_branch(branch_id: int, request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role != "owner":
        return RedirectResponse("/", status_code=303)

    branch = await db.get(Business, branch_id)
    if branch and branch.parent_id == user.business_id:
        branch_owner = await db.scalar(select(User).where(User.business_id == branch_id).where(User.role == 'owner'))
        if branch_owner:
            request.session["user_id"] = branch_owner.id
            return RedirectResponse("/admin", status_code=303)

    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/save-notification-settings")
async def save_notification_settings(
    email: List[str] = Form([]),
    email_enabled: bool = Form(False),
    smtp_server: Optional[str] = Form(None),
    smtp_port: Optional[int] = Form(None),
    smtp_user: Optional[str] = Form(None),
    smtp_pass: Optional[str] = Form(None),
    smtp_sender: Optional[str] = Form(None),
    tg_chat_id: List[str] = Form([]),
    tg_enabled: bool = Form(False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role not in ["owner", "admin"]:
        return {"ok": False, "msg": "Unauthorized"}

    biz = await db.get(Business, user.business_id)
    if biz:
        biz.email_notifications_enabled = email_enabled
        biz.notification_email = ",".join([e for e in email if e])
        biz.smtp_server = smtp_server
        biz.smtp_port = smtp_port
        biz.smtp_username = smtp_user
        biz.smtp_password = smtp_pass
        biz.smtp_sender = smtp_sender

        biz.telegram_notifications_enabled = tg_enabled
        biz.telegram_notification_chat_id = ",".join([cid for cid in tg_chat_id if cid])
        
        await db.commit()
        await log_action(db, user.business_id, user.id, "Оновлено налаштування сповіщень", "Налаштування сповіщень оновлено.")
        return {"ok": True, "msg": "Налаштування сповіщень збережено!"}
    return {"ok": False, "msg": "Business not found"}


@router.post("/update-master-profile")
async def update_master_profile(
    bot_token: Optional[str] = Form(None),
    new_password: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role != "master":
        return RedirectResponse("/", status_code=303)

    master = await db.get(Master, user.master_id)
    if master:
        master.personal_bot_token = bot_token
        if new_password:
            user.password = hash_password(new_password)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Оновлено профіль майстра", f"Профіль майстра '{master.name}' оновлено.")

    return RedirectResponse("/admin/settings?msg=saved", status_code=303)

@router.post("/create-api-key")
async def create_first_api_key(name: str = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin"]:
        return RedirectResponse("/", status_code=303)

    new_api_key_value = generate_api_key()
    
    new_api_key = ApiKey(
        business_id=user.business_id,
        api_key=new_api_key_value, # Store the key directly
        name=name,
        is_active=True,
        created_at=datetime.now()
    )
    db.add(new_api_key)
    await db.commit()
    
    return RedirectResponse("/admin/settings?tab=api&msg=API+ключ+створено!+Скопіюйте+його+з+поля+вище.", status_code=303)


@router.post("/toggle-api-key")
async def toggle_api_key(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin"]:
        return RedirectResponse("/", status_code=303)

    api_key = await db.get(ApiKey, id)
    if api_key and api_key.business_id == user.business_id:
        # Перемикаємо статус (з активного на вимкнений і навпаки)
        api_key.is_active = not api_key.is_active
        await db.commit()
        state = "увімкнено" if api_key.is_active else "вимкнено"
        await log_action(db, user.business_id, user.id, "Зміна статусу API ключа", f"API ключ '{api_key.name}' {state}.")

    return RedirectResponse("/admin/settings?tab=api&msg=saved", status_code=303)


@router.post("/delete-api-key")
async def delete_api_key(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin"]:
        return RedirectResponse("/", status_code=303)

    api_key = await db.get(ApiKey, id)
    if api_key and api_key.business_id == user.business_id:
        key_name = api_key.name
        await db.delete(api_key)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Видалено API ключ", f"API ключ '{key_name}' видалено остаточно.")

    return RedirectResponse("/admin/settings?tab=api&msg=deleted", status_code=303)

@router.get("/api/api-key-logs/{key_id}")
async def get_api_key_logs(key_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin", "master"]:
        return []
        
    api_key = await db.get(ApiKey, key_id)
    if not api_key or api_key.business_id != user.business_id:
        return []
        
    logs = (await db.execute(
        select(ApiRequestLog)
        .where(ApiRequestLog.api_key_id == key_id)
        .order_by(desc(ApiRequestLog.created_at))
        .limit(100)
    )).scalars().all()
    
    return [{
        "endpoint": l.endpoint,
        "method": l.method,
        "status_code": l.status_code,
        "ip_address": l.ip_address or "-",
        "time": l.created_at.strftime('%d.%m.%Y %H:%M:%S')
    } for l in logs]


@router.get("/klienci", response_class=HTMLResponse)
async def clients_page(q: str = Query("", max_length=100), user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db), client: int | None = Query(None, gt=0), msg: str = ""):
    if not user or user.role not in {"owner", "admin", "manager", "master"}:
        return RedirectResponse("/", status_code=303)
    customers = (await db.scalars(select(Customer).where(Customer.business_id == user.business_id)
                                   .order_by(desc(Customer.id)))).all()
    query = q.strip().casefold()
    if query:
        customers = [person for person in customers if query in (person.name or "").casefold()
                     or query in (person.phone_number or "").casefold()]

    selected, visits = None, ()
    if client:
        selected = await db.scalar(select(Customer).where(Customer.id == client, Customer.business_id == user.business_id))
        if not selected:
            raise HTTPException(404)
        visits_query = select(Appointment).where(Appointment.business_id == user.business_id, Appointment.customer_id == selected.id)
        if await personal_schedule(user, db):
            visits_query = visits_query.where(Appointment.master_id == user.master_id)
        visits = (await db.scalars(visits_query.order_by(Appointment.appointment_time.desc(), Appointment.id.desc()).limit(30))).all()
    biz_type = user.business.type if user.business else "barbershop"
    label = {"school": "Учні", "barbershop": "Клієнти"}.get(biz_type) or LABELS.get(biz_type, LABELS["generic"])["clients"]
    content = render_template("app/clients.html", customers=customers, selected=selected, visits=visits, label=label, q=q,
                              saved=msg == "saved", statuses={"confirmed": "Підтверджено", "completed": "Завершено",
                              "cancelled": "Скасовано", "no_show": "Не відбувся", "pending": "Очікує підтвердження"})
    scripts = """
    <script>
    function editCustomer(id, name, phone, discount, notes) {
        document.getElementById('editCustId').value = id;
        document.getElementById('editCustName').value = name;
        document.getElementById('editCustPhone').value = phone;
        document.getElementById('editCustDiscount').value = discount;
        document.getElementById('editCustNotes').value = notes;
        bootstrap.Modal.getOrCreateInstance(document.getElementById('editCustomerModal')).show();
    }
    </script>
    """
    return get_layout(content, user, "kli", scripts=scripts)


@router.post("/toggle-client-block")
async def toggle_client_block(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                              surface: str = Form("")):
    if not user or user.role not in ["owner", "admin", "manager", "master"]: 
        return RedirectResponse("/", status_code=303)
    
    customer = await db.get(Customer, id)
    if customer and customer.business_id == user.business_id:
        customer.is_blocked = not getattr(customer, 'is_blocked', False)
        await db.commit()
        status_text = "заблоковано" if customer.is_blocked else "розблоковано"
        await log_action(db, user.business_id, user.id, "Статус клієнта", f"Клієнта '{customer.name or customer.phone_number}' {status_text}.")
        if surface == "profile":
            return RedirectResponse(f"/admin/klienci?client={id}&msg=saved#client-profile", status_code=303)
    return RedirectResponse("/admin/klienci?msg=saved", status_code=303)


@router.post("/update-customer")
async def update_customer(
    id: int = Form(...),
    name: str = Form(...),
    phone: str = Form(...),
    discount_percent: float = Form(0.0),
    notes: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    surface: str = Form(""),
):
    if not user or user.role not in ["owner", "admin", "manager", "master"]: 
        return RedirectResponse("/", status_code=303)
    
    customer = await db.get(Customer, id)
    if customer and customer.business_id == user.business_id:
        customer.name = name
        customer.phone_number = phone
        customer.discount_percent = discount_percent
        customer.notes = notes
        await db.commit()
        await log_action(db, user.business_id, user.id, "Оновлено клієнта", f"Профіль клієнта '{name}' оновлено.")
        if surface == "profile":
            return RedirectResponse(f"/admin/klienci?client={id}&msg=saved#client-profile", status_code=303)
    return RedirectResponse("/admin/klienci?msg=saved", status_code=303)


@router.get("/finance", response_class=HTMLResponse)
async def finance_page(error: str = "", user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                       msg: str = ""):
    if not user or user.role not in {"owner", "admin", "manager"}:
        return RedirectResponse("/", status_code=303)
    products = (await db.scalars(select(Product).where(Product.business_id == user.business_id)
                                 .order_by(Product.id.desc()))).all()
    inventory = []
    for product in products:
        try:
            variants = json.loads(product.variants or "[]")
        except (ValueError, TypeError):
            variants = []
        inventory.append((product, [row for row in variants if isinstance(row, dict)] if isinstance(variants, list) else []))
    error_message = {
        "image": "Завантажте фото PNG, JPEG або WebP до 5 МБ.",
        "fields": "Перевірте назву, ціну та залишок товару.",
    }.get(error)
    message = {"added": "Товар додано.", "deleted": "Товар видалено."}.get(msg)
    content = render_template("app/inventory.html", inventory=inventory, error=error_message, message=message,
                              is_demo=getattr(user, "is_demo_workspace", False))
    return get_layout(content, user, "fin")


@router.get("/logs", response_class=HTMLResponse)
async def logs_page(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin"]: return RedirectResponse("/", status_code=303)
    logs = (await db.execute(select(ActionLog).where(ActionLog.business_id == user.business_id).order_by(desc(ActionLog.created_at)).limit(100))).scalars().all()
    
    rows = ""
    for l in logs:
        rows += f"""
        <tr>
            <td class="text-muted small">{l.created_at.strftime('%d.%m.%Y %H:%M')}</td>
            <td><span class="badge bg-info bg-opacity-10 text-info">{html.escape(l.action)}</span></td>
            <td><span class="text-white-50">{html.escape(l.details)}</span></td>
        </tr>"""
        
    content = f"""
    <div class="glass-card p-4">
        <h5 class="fw-800 text-white mb-4"><i class="fas fa-clock-rotate-left text-warning me-2"></i>Журнал подій</h5>
        <div class="table-responsive w-full overflow-x-auto whitespace-nowrap block">
            <table class="glass-table">
                <thead><tr><th>Дата та час</th><th>Дія</th><th>Деталі</th></tr></thead>
                <tbody>{rows if rows else '<tr><td colspan="3" class="text-center py-5 text-muted">Подій ще немає</td></tr>'}</tbody>
            </table>
        </div>
    </div>
    """
    return get_layout(content, user, "logs")

@router.post("/add-product")
async def add_product(
    name: str = Form(...),
    sku: Optional[str] = Form(None),
    unit_cost: float = Form(...),
    variant_color: List[str] = Form([]),
    variant_size: List[str] = Form([]),
    variant_stock: List[str] = Form([]),
    image: Optional[UploadFile] = File(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role not in ["owner", "admin", "manager"]:
        return RedirectResponse("/", status_code=303)

    name = name.strip()
    if not name or not math.isfinite(unit_cost) or unit_cost < 0:
        return RedirectResponse("/admin/finance?error=fields", status_code=303)
    if getattr(user, "is_demo_workspace", False) and image and image.filename:
        return RedirectResponse("/admin/finance?error=fields", status_code=303)

    variants = []
    total_stock = 0
    for i in range(len(variant_color)):
        try:
            stock = int(variant_stock[i])
            if not 0 <= stock <= 1_000_000:
                return RedirectResponse("/admin/finance?error=fields", status_code=303)
            variants.append({
                "color": variant_color[i],
                "size": variant_size[i],
                "stock": stock
            })
            total_stock += stock
        except (ValueError, IndexError):
            continue
    
    image_url = None
    if image and image.filename:
        content = await image.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            return RedirectResponse("/admin/finance?error=image", status_code=303)
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = ".png"
        elif content.startswith(b"\xff\xd8\xff"):
            extension = ".jpg"
        elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
            extension = ".webp"
        else:
            return RedirectResponse("/admin/finance?error=image", status_code=303)
        filename = f"{secrets.token_hex(16)}{extension}"
        folder = ROOT / "static" / "uploads" / "products"
        await run_in_threadpool(folder.mkdir, parents=True, exist_ok=True)
        await run_in_threadpool((folder / filename).write_bytes, content)
        image_url = f"/static/uploads/products/{filename}"

    new_product = Product(
        business_id=user.business_id,
        name=name,
        sku=sku,
        unit_cost=unit_cost,
        stock=total_stock,
        variants=json.dumps(variants) if variants else None,
        image_url=image_url
    )
    db.add(new_product)
    await db.commit()
    await log_action(db, user.business_id, user.id, "Додано товар", f"Додано товар '{name}' на склад.")

    return RedirectResponse("/admin/finance?msg=added", status_code=303)

@router.post("/delete-product")
async def delete_product(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin", "manager"]:
        return RedirectResponse("/", status_code=303)
    
    product = await db.get(Product, id)
    if product and product.business_id == user.business_id:
        await db.delete(product)
        await db.commit()
        await log_action(db, user.business_id, user.id, "Видалено товар", f"Видалено товар '{product.name}' зі складу.")

    return RedirectResponse("/admin/finance?msg=deleted", status_code=303)

@router.get("/chats", response_class=HTMLResponse)
async def chats_page(user: User = Depends(get_current_user)):
    if not user or not user.business or user.role not in {"owner", "admin", "manager", "master"}:
        return RedirectResponse("/", status_code=303)
    content = render_template("app/chats.html", business_name=user.business.name)
    return get_layout(content, user, "chats")


@router.get("/api/chat-sessions")
async def api_chat_sessions(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user: return []
    logs = (await db.execute(select(ChatLog).where(ChatLog.business_id == user.business_id).order_by(desc(ChatLog.created_at)).limit(300))).scalars().all()
    sessions = {}
    for log in logs:
        if log.user_identifier not in sessions:
            source = "Telegram" if log.user_identifier.startswith("tg_") else ("Web Віджет" if log.user_identifier.startswith("web_") else "Чат")
            sessions[log.user_identifier] = {
                "id": log.user_identifier,
                "source": source,
                "text": log.content[:45] + "..." if len(log.content) > 45 else log.content,
                "time": log.created_at.strftime('%H:%M'),
                "timestamp": log.created_at.timestamp()
            }
    return sorted(sessions.values(), key=lambda x: x["timestamp"], reverse=True)

@router.get("/api/chat-history/{session_id}")
async def api_chat_history(session_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user: return []
    logs = (await db.execute(select(ChatLog).where(and_(ChatLog.business_id == user.business_id, ChatLog.user_identifier == session_id)).order_by(ChatLog.created_at))).scalars().all()
    return [{"role": log.role, "content": log.content, "time": log.created_at.strftime('%H:%M')} for log in logs]

@router.post("/api/chat-send")
async def api_chat_send(session_id: str = Form(...), message: str = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or not user.business_id or not message.strip() or len(message) > 4096:
        return {"success": False}
    session_exists = await db.scalar(select(ChatLog.id).where(
        ChatLog.business_id == user.business_id, ChatLog.user_identifier == session_id,
    ).limit(1))
    if session_exists is None:
        return {"success": False}
    chat = ChatLog(business_id=user.business_id, user_identifier=session_id, role="assistant", content=f"👨‍💻 [Менеджер]: {message}")
    db.add(chat)
    await db.commit()
    if session_id.startswith("tg_"):
        biz = await db.get(Business, user.business_id)
        if biz and biz.telegram_token:
            chat_id = session_id.replace("tg_", "")
            try:
                async with httpx.AsyncClient() as client:
                    await client.post(f"https://api.telegram.org/bot{biz.telegram_token}/sendMessage", json={"chat_id": chat_id, "text": message})
            except Exception: pass
    return {"success": True}


@router.get("/calendar-data")
async def get_calendar_data(start: Optional[str] = None, end: Optional[str] = None, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user: 
        return []

    is_limited_master = await personal_schedule(user, db)

    filters = [Appointment.business_id == user.business_id, Appointment.status != 'cancelled']
    if is_limited_master:
        filters.append(Appointment.master_id == user.master_id)

    now = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        range_start = datetime.fromisoformat(start).replace(tzinfo=None) if start else now.replace(day=1)
        range_end = datetime.fromisoformat(end).replace(tzinfo=None) if end else (range_start.replace(day=28)+timedelta(days=4)).replace(day=1)
    except ValueError:
        return []
    if range_end <= range_start or (range_end-range_start).days > 93:
        return []
    filters.extend([Appointment.appointment_time >= range_start, Appointment.appointment_time < range_end])
    stmt = select(Appointment.appointment_time).where(and_(*filters))
    res = await db.execute(stmt)
    appts_datetimes = res.scalars().all()
    
    unique_dates = {a.strftime('%Y-%m-%d') for a in appts_datetimes}
    
    return [{"date": d} for d in sorted(unique_dates)]

@router.get("/day-details")
async def get_day_details(date: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user: 
        return []
    try:
        dt = datetime.strptime(date, '%Y-%m-%d')
    except ValueError:
        return []
    
    day_start = dt.replace(hour=0, minute=0, second=0)
    day_end = day_start + timedelta(days=1)

    is_limited_master = await personal_schedule(user, db)

    filters = [
        Appointment.business_id == user.business_id,
        Appointment.status != 'cancelled',
        Appointment.appointment_time >= day_start,
        Appointment.appointment_time < day_end
    ]
    if is_limited_master:
        filters.append(Appointment.master_id == user.master_id)

    stmt = select(Appointment).options(joinedload(Appointment.customer.and_(Customer.business_id == user.business_id))).where(and_(*filters)).order_by(Appointment.appointment_time)
    
    res = await db.execute(stmt)
    appts = res.scalars().all()
    
    status_map = {"confirmed": "Очікується", "completed": "Виконано", "cancelled": "Скасовано"}
    
    return [{"time": a.appointment_time.strftime('%H:%M'), "customer": a.customer.name if a.customer else "Гість", "service": a.service_type, "status": status_map.get(a.status, a.status)} for a in appts]


@router.get("/bot-integration", response_class=HTMLResponse)
async def bot_integration_page(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin", "manager"]: return RedirectResponse("/", status_code=303)
    
    branches_data = []
    if user.role == "owner" and user.business and user.business.parent_id is None:
        branches = (await db.execute(select(Business).where(Business.parent_id == user.business_id))).scalars().all()
        branches_data = [{"id": b.id, "name": b.name} for b in branches]
    
    all_biz_ids = [user.business_id] + [b["id"] for b in branches_data]
    ints = (await db.execute(select(Integration).where(Integration.business_id.in_(all_biz_ids)).order_by(desc(Integration.id)))).scalars().all()
    
    my_ints = []
    for i in ints:
        biz_name = "Головний офіс"
        if i.business_id != user.business_id:
            biz_name = next((b["name"] for b in branches_data if b["id"] == i.business_id), "Філія")
            
        my_ints.append({
            "id": i.id,
            "provider": i.provider,
            "name": i.name,
            "token": i.token or "",
            "ext_id": i.ext_id or "",
            "is_active": i.is_active,
            "business_id": i.business_id,
            "business_name": biz_name
        })
        
    my_ints_json = json.dumps(my_ints).replace("<", "\\u003c")
    branches_json = json.dumps(branches_data).replace("<", "\\u003c")

    content = f"""
    <div class="glass-card p-4 p-md-5 mb-4">
        <div class="d-flex justify-content-between align-items-center mb-4 flex-wrap gap-3">
            <div>
                <h4 class="fw-800 text-white mb-2"><i class="fas fa-plug text-primary me-2"></i>Каталог Інтеграцій</h4>
                <p class="text-muted m-0">Підключіть улюблені сервіси для автоматизації бізнесу</p>
            </div>
            <div class="search-box position-relative" style="width: 300px;">
                <i class="fas fa-search"></i>
                <input type="text" id="intSearch" class="glass-input ps-5" placeholder="Пошук сервісів..." onkeyup="filterIntegrations()">
            </div>
        </div>
        
        <ul class="nav nav-pills mb-4" id="intTabs" role="tablist">
            <li class="nav-item"><button class="nav-link active" data-bs-toggle="pill" data-bs-target="#tab-my-ints">Мої підключення</button></li>
            <li class="nav-item"><button class="nav-link" data-bs-toggle="pill" data-bs-target="#tab-catalog">Каталог сервісів</button></li>
        </ul>

        <div class="tab-content">
            <div class="tab-pane fade show active" id="tab-my-ints">
                <div class="row g-3" id="my-integrations-grid"></div>
            </div>
            <div class="tab-pane fade" id="tab-catalog">
                <div class="d-flex gap-2 mb-4 overflow-auto pb-2" style="scrollbar-width: none;">
                    <button class="btn-glass active category-btn" data-cat="all" onclick="filterIntegrationsCat('all')">Усі сервіси</button>
                    <button class="btn-glass category-btn" data-cat="crm" onclick="filterIntegrationsCat('crm')">CRM</button>
                    <button class="btn-glass category-btn" data-cat="msg" onclick="filterIntegrationsCat('msg')">Месенджери</button>
                    <button class="btn-glass category-btn" data-cat="pay" onclick="filterIntegrationsCat('pay')">Платежі</button>
                </div>
                <div class="row g-3" id="integrations-grid"></div>
            </div>
        </div>
    </div>
    """
    scripts = """
    <script>
    const myIntegrations = __MY_INTS__;


    const catalog = [
        {id: 'altegio', name: 'Altegio (Yclients)', cat: 'crm', icon: 'fa-calendar-check', color: '#ff5722'},
        {id: 'beauty_pro', name: 'BeautyPro', cat: 'crm', icon: 'fa-spa', color: '#e91e63'},
        {id: 'cleverbox', name: 'Cleverbox', cat: 'crm', icon: 'fa-box', color: '#9c27b0'},
        {id: 'easyweek', name: 'EasyWeek', cat: 'crm', icon: 'fa-calendar-week', color: '#2196f3'},
        {id: 'integrica', name: 'Integrica', cat: 'crm', icon: 'fa-network-wired', color: '#00bcd4'},
        {id: 'wins', name: 'WINS', cat: 'crm', icon: 'fa-trophy', color: '#009688'},
        {id: 'appointer', name: 'Appointer', cat: 'crm', icon: 'fa-hand-pointer', color: '#4caf50'},
        {id: 'trendis', name: 'Trendis', cat: 'crm', icon: 'fa-chart-line', color: '#8bc34a'},
        {id: 'miopane', name: 'MioPane', cat: 'crm', icon: 'fa-bread-slice', color: '#ff9800'},
        {id: 'clinica_web', name: 'Clinica Web', cat: 'crm', icon: 'fa-clinic-medical', color: '#00bcd4'},
        {id: 'doctor_eleks', name: 'Doctor Eleks', cat: 'crm', icon: 'fa-user-md', color: '#3f51b5'},
        {id: 'uspacy', name: 'uSpacy', cat: 'crm', icon: 'fa-layer-group', color: '#00bcd4'},

        {id: 'telegram', name: 'Telegram (Bot API)', cat: 'msg', icon: 'fa-telegram', color: '#0088cc'},
        {id: 'instagram', name: 'Instagram Direct', cat: 'msg', icon: 'fa-instagram', color: '#e1306c'},
        {id: 'whatsapp', name: 'WhatsApp Business API', cat: 'msg', icon: 'fa-whatsapp', color: '#25d366'},
        {id: 'facebook', name: 'Facebook Messenger', cat: 'msg', icon: 'fa-facebook-messenger', color: '#0084ff'},
        {id: 'viber', name: 'Viber Chatbots', cat: 'msg', icon: 'fa-viber', color: '#665cac'},

        {id: 'turbosms', name: 'TurboSMS', cat: 'sms', icon: 'fa-comment-sms', color: '#f44336'},
        {id: 'binotel', name: 'Binotel', cat: 'sms', icon: 'fa-phone-alt', color: '#2196f3'},
        {id: 'ringostat', name: 'Ringostat', cat: 'sms', icon: 'fa-headset', color: '#4caf50'},
        {id: 'phonet', name: 'Phonet', cat: 'sms', icon: 'fa-phone-volume', color: '#ff9800'},
        {id: 'twilio', name: 'Twilio', cat: 'sms', icon: 'fa-sms', color: '#f44336'},
        {id: 'esputnik', name: 'eSputnik', cat: 'sms', icon: 'fa-paper-plane', color: '#673ab7'},

        {id: 'monobank', name: 'Monobank', cat: 'pay', icon: 'fa-credit-card', color: '#000000'},
        {id: 'liqpay', name: 'LiqPay', cat: 'pay', icon: 'fa-money-bill-wave', color: '#7cb342'},
        {id: 'wayforpay', name: 'WayForPay', cat: 'pay', icon: 'fa-wallet', color: '#2196f3'},
        {id: 'fondy', name: 'Fondy', cat: 'pay', icon: 'fa-file-invoice-dollar', color: '#e91e63'},
        {id: 'stripe', name: 'Stripe', cat: 'pay', icon: 'fa-cc-stripe', color: '#6772e5'},

        {id: 'groq', name: 'Groq API (Llama)', cat: 'ai', icon: 'fa-microchip', color: '#ff5722'},
        {id: 'openai', name: 'OpenAI (GPT)', cat: 'ai', icon: 'fa-robot', color: '#10a37f'},
        {id: 'google_maps', name: 'Google Maps (Відгуки)', cat: 'ai', icon: 'fa-map-marked-alt', color: '#ea4335'}
    ];
    
    let currentCat = 'all';
    
    const currentBizId = __BIZ_ID__;
    const branchesData = __BRANCHES__;
    
    function getBranchSelectHTML(selectedId = currentBizId) {
        if (branchesData.length === 0) return '';
        let options = `<option value="${currentBizId}" ${selectedId == currentBizId ? 'selected' : ''}>Головний офіс</option>`;
        branchesData.forEach(b => {
            options += `<option value="${b.id}" ${selectedId == b.id ? 'selected' : ''}>${b.name}</option>`;
        });
        return `
            <label class="form-label text-white-50">Локація (Філія)</label>
            <select name="target_business_id" class="form-select mb-3">${options}</select>
        `;
    }
    
    function renderMyIntegrations() {
        const grid = document.getElementById('my-integrations-grid');
        grid.innerHTML = '';
                if (myIntegrations.length === 0) {
            grid.innerHTML = '<div class="col-12 text-center py-5 text-muted">У вас ще немає підключених інтеграцій. Перейдіть до каталогу.</div>';
            return;
        }
            myIntegrations.forEach(int => {
            const meta = catalog.find(c => c.id === int.provider) || {name: int.provider, icon: 'fa-plug', color: '#fff'};
            const iconClass = meta.icon.startsWith('fa-') ? (['fa-telegram', 'fa-instagram', 'fa-whatsapp', 'fa-viber'].includes(meta.icon) ? 'fab ' + meta.icon : 'fas ' + meta.icon) : meta.icon;
            const activeBadge = int.is_active ? `<span class="badge bg-success ms-2" style="font-size: 9px;">Увімк</span>` : `<span class="badge bg-secondary ms-2" style="font-size: 9px;">Вимк</span>`;
            const borderStyle = int.is_active ? `border: 1px solid rgba(52,211,153,0.3); background: rgba(255,255,255,0.04);` : `border: 1px solid var(--glass-border);`;
            

            grid.innerHTML += `
                <div class="col-xl-4 col-lg-6 col-md-6 col-sm-12">
                    <div class="glass-card p-3 d-flex align-items-center gap-3" style="border-radius: 16px; ${borderStyle}">
                        <div style="width: 48px; height: 48px; border-radius: 12px; background: ${meta.color}20; color: ${meta.color}; display: flex; align-items: center; justify-content: center; font-size: 20px;">
                            <i class="${iconClass}"></i>
                        </div>
                        <div class="min-w-0 flex-grow-1" style="cursor: pointer;" onclick="openConfig('${int.id}')">
                            <h6 class="mb-1 text-white fw-bold text-truncate">${int.name}${activeBadge}</h6>
                            <div class="small opacity-50 text-truncate" style="font-size: 11px;">${meta.name} • ${int.business_name}</div>
                        </div>
                        <div class="d-flex gap-2">
                            <button class="btn btn-glass btn-sm px-2 py-1" onclick="openConfig('${int.id}')"><i class="fas fa-edit text-info"></i></button>
                            <form action="/admin/delete-integration" method="post" style="display:inline" onsubmit="return confirm(window.SafeOrbitI18N?.translate('Видалити інтеграцію?') ?? 'Видалити інтеграцію?');">
                                <input type="hidden" name="id" value="${int.id}">
                                <button class="btn btn-glass btn-sm px-2 py-1"><i class="fas fa-trash text-danger"></i></button>
                            </form>
                        </div>
                    </div>
                </div>
            `;
        });
    }

        function renderCatalog(searchQuery = '') {
        const grid = document.getElementById('integrations-grid');
        grid.innerHTML = '';
        
        catalog.forEach(int => {
            if(currentCat !== 'all' && int.cat !== currentCat) return;
            if(searchQuery && !int.name.toLowerCase().includes(searchQuery.toLowerCase())) return;
            
            let iconClass = int.icon.startsWith('fa-') ? (['fa-telegram', 'fa-instagram', 'fa-whatsapp', 'fa-viber'].includes(int.icon) ? 'fab ' + int.icon : 'fas ' + int.icon) : int.icon;
            
            grid.innerHTML += `
                <div class="col-xl-4 col-lg-6 col-md-6 col-sm-12">
                    <div class="glass-card p-3 d-flex align-items-center gap-3" style="cursor: pointer; border-radius: 16px; border: 1px solid var(--glass-border);" onclick="openNewConfig('${int.id}', '${int.name}')">
                        <div style="width: 48px; height: 48px; border-radius: 12px; background: ${int.color}20; color: ${int.color}; display: flex; align-items: center; justify-content: center; font-size: 20px;">
                            <i class="${iconClass}"></i>
                        </div>
                        <div class="min-w-0 flex-grow-1">
                            <h6 class="mb-1 text-white fw-bold text-truncate">${int.name}</h6>
                            <div class="small opacity-50 text-truncate" style="font-size: 11px;">Натисніть щоб додати</div>
                        </div>
                        <i class="fas fa-plus opacity-50 ms-2 text-primary"></i>
                    </div>
                </div>
            `;
        });
    }
    
    
    function filterIntegrationsCat(cat) {
        currentCat = cat;
        document.querySelectorAll('.category-btn').forEach(b => b.classList.remove('active'));
        document.querySelector(`.category-btn[data-cat="${cat}"]`).classList.add('active');
        renderCatalog(document.getElementById('intSearch').value);
    }
    
    let intSearchTimeout;
    function filterIntegrations() {
        clearTimeout(intSearchTimeout);
        intSearchTimeout = setTimeout(() => {
            const q = document.getElementById('intSearch').value;
            renderCatalog(q);
        }, 300);
    }
    
    function openNewConfig(providerId, providerName) {


        Swal.fire({
            title: `Нове підключення: ${providerName}`,
            html: `
                <form id="integrationForm" action="/admin/save-integration" method="post" class="text-start mt-3">
                    <input type="hidden" name="integration_id" value="">
                    <input type="hidden" name="provider" value="${providerId}">
                    
                    ${getBranchSelectHTML(currentBizId)}
                    
                    <label class="form-label text-white-50">Назва (для себе)</label>
                    <input type="text" name="name" class="glass-input mb-3" placeholder="Мій ${providerName}" value="${providerName} 1" required>

                    <div class="form-check form-switch mb-3">
                        <input class="form-check-input" type="checkbox" name="is_active" id="intActive" value="true" checked>
                        <label class="form-check-label text-white" for="intActive">Активувати цю інтеграцію</label>
                    </div>
                    <label class="form-label text-white-50">API Token / Secret Key</label>
                    <input type="text" name="token" class="glass-input mb-3" placeholder="Введіть токен...">
                    
                    <label class="form-label text-white-50">Додатковий ID (Company / Location ID)</label>
                    <input type="text" name="ext_id" class="glass-input" placeholder="Введіть ID...">
                </form>
            `,
            background: 'rgba(20, 20, 25, 0.95)',
            color: '#fff',
            customClass: { popup: 'glass-card' },
            showCancelButton: true,
            confirmButtonText: 'Додати',
            cancelButtonText: 'Скасувати',
            preConfirm: () => {
                document.getElementById('integrationForm').submit();
            }
        });
    }
    

    function openConfig(id) {
        const data = myIntegrations.find(i => i.id == id);
        if(!data) return;
        const meta = catalog.find(c => c.id === data.provider) || {name: data.provider};
        
        Swal.fire({
            title: `Редагування: ${data.name}`,
            html: `
                <form id="integrationForm" action="/admin/save-integration" method="post" class="text-start mt-3">
                    <input type="hidden" name="integration_id" value="${data.id}">
                    <input type="hidden" name="provider" value="${data.provider}">
                    
                    ${getBranchSelectHTML(data.business_id || currentBizId)}
                    
                    <label class="form-label text-white-50">Назва (для себе)</label>
                    <input type="text" name="name" class="glass-input mb-3" value="${data.name}" required>

                    <div class="form-check form-switch mb-3">
                        <input class="form-check-input" type="checkbox" name="is_active" id="intActive" value="true" ${data.is_active ? 'checked' : ''}>
                        <label class="form-check-label text-white" for="intActive">Активувати</label>
                    </div>
                    
                    <label class="form-label text-white-50">API Token / Secret Key</label>
                    <input type="text" name="token" class="glass-input mb-3" value="${data.token}">
                    
                    <label class="form-label text-white-50">Додатковий ID (Company / Location ID)</label>
                    <input type="text" name="ext_id" class="glass-input" value="${data.ext_id}">
                </form>
            `,
            background: 'rgba(20, 20, 25, 0.95)',
            color: '#fff',
            customClass: { popup: 'glass-card' },
            showCancelButton: true,
            confirmButtonText: 'Зберегти',
            cancelButtonText: 'Скасувати',
            preConfirm: () => {
                document.getElementById('integrationForm').submit();
            }
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        renderMyIntegrations();
        renderCatalog();
    });
    </script>
    """
    scripts = scripts.replace("__MY_INTS__", my_ints_json).replace("__BIZ_ID__", str(user.business_id)).replace("__BRANCHES__", branches_json)
    return get_layout(content, user, "bot", scripts=scripts)


@router.post("/save-integration")
async def save_integration(
    request: Request,
    integration_id: Optional[str] = Form(None),
    provider: str = Form(...),
    name: str = Form(...),
    is_active: bool = Form(False),
    token: Optional[str] = Form(None),
    ext_id: Optional[str] = Form(None),
    target_business_id: Optional[int] = Form(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not user or user.role not in ["owner", "admin", "manager"]: return RedirectResponse("/", status_code=303)
    
    if ext_id and ext_id.lower().startswith(("http://", "https://")):
        try:
            await validate_public_url(ext_id)
        except ValueError:
            return RedirectResponse("/admin/bot-integration?error=unsafe_url", status_code=303)
    biz_id_to_use = user.business_id
    if target_business_id and target_business_id != user.business_id:
        if user.role == "owner":
            branch = await db.get(Business, target_business_id)
            if branch and branch.parent_id == user.business_id:
                biz_id_to_use = target_business_id
            else:
                return RedirectResponse("/admin/bot-integration", status_code=303)
                
    if integration_id:
        integration = await db.get(Integration, int(integration_id))
        if not integration:
            return RedirectResponse("/admin/bot-integration", status_code=303)
            
        is_allowed = False
        if integration.business_id == user.business_id:
            is_allowed = True
        elif user.role == "owner":
            branch = await db.get(Business, integration.business_id)
            if branch and branch.parent_id == user.business_id:
                is_allowed = True
                
        if not is_allowed:
            return RedirectResponse("/admin/bot-integration", status_code=303)
            
        integration.name = name
        integration.is_active = is_active
        integration.token = token
        integration.ext_id = ext_id
        integration.business_id = biz_id_to_use
    else:
        integration = Integration(
            business_id=biz_id_to_use,
            provider=provider,
            name=name,
            is_active=is_active,
            token=token,
            ext_id=ext_id
        )
        db.add(integration)
        
    await db.commit()
    await db.refresh(integration)
    
    biz_to_update = await db.get(Business, biz_id_to_use)
    if biz_to_update:
        active_ints = (await db.execute(select(Integration).where(and_(Integration.business_id == biz_id_to_use, Integration.is_active == True)))).scalars().all()
        biz_to_update.integration_system = ",".join(set([i.provider for i in active_ints]))
        
        ptg = next((i for i in active_ints if i.provider == 'telegram'), None)
        biz_to_update.telegram_token = ptg.token if ptg else None
        biz_to_update.telegram_enabled = bool(ptg)
        
        pa = next((i for i in active_ints if i.provider == 'altegio'), None)
        if pa: biz_to_update.altegio_token = pa.token; biz_to_update.altegio_company_id = pa.ext_id
        pb = next((i for i in active_ints if i.provider == 'beauty_pro'), None)
        if pb: biz_to_update.beauty_pro_token = pb.token; biz_to_update.beauty_pro_location_id = pb.ext_id
        psms = next((i for i in active_ints if i.provider == 'turbosms'), None)
        if psms: biz_to_update.sms_token = psms.token; biz_to_update.sms_sender_id = psms.ext_id
        pgr = next((i for i in active_ints if i.provider == 'groq'), None)
        if pgr: biz_to_update.groq_api_key = pgr.token
        await db.commit()
        
    if provider == "telegram" and token:
        base_url = str(request.base_url).rstrip('/')
        if base_url.startswith("http://"): base_url = base_url.replace("http://", "https://")
        webhook_url = f"{base_url}/webhook/telegram/{biz_id_to_use}"
        try:
            async with httpx.AsyncClient() as client:
                if is_active:
                    secret_token = hmac.new(SECRET_KEY.encode(), f"telegram:{biz_id_to_use}".encode(), hashlib.sha256).hexdigest()
                    await client.post(f"https://api.telegram.org/bot{token}/setWebhook", json={"url": webhook_url, "secret_token": secret_token})
                else:
                    await client.post(f"https://api.telegram.org/bot{token}/deleteWebhook")
        except Exception: pass
        
    await log_action(db, biz_id_to_use, user.id, "Збережено інтеграцію", f"Інтеграцію '{name}' збережено.")
    return RedirectResponse("/admin/bot-integration?msg=saved", status_code=303)


@router.post("/delete-integration")
async def delete_integration(id: int = Form(...), user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or user.role not in ["owner", "admin", "manager"]: return RedirectResponse("/", status_code=303)
    
    integration = await db.get(Integration, id)
    if integration:
        is_allowed = False
        if integration.business_id == user.business_id:
            is_allowed = True
        elif user.role == "owner":
            branch = await db.get(Business, integration.business_id)
            if branch and branch.parent_id == user.business_id:
                is_allowed = True
                
        if is_allowed:
            biz_id = integration.business_id
            if integration.provider == "telegram" and integration.token:
                try:
                    async with httpx.AsyncClient() as client:
                        await client.post(f"https://api.telegram.org/bot{integration.token}/deleteWebhook")
                except Exception: pass
                
            await db.delete(integration)
            
            biz_to_update = await db.get(Business, biz_id)
            active_ints = (await db.execute(select(Integration).where(and_(Integration.business_id == biz_id, Integration.is_active == True)))).scalars().all()
            biz_to_update.integration_system = ",".join(set([i.provider for i in active_ints]))
            await db.commit()
            await log_action(db, biz_id, user.id, "Видалено інтеграцію", f"Інтеграцію '{integration.name}' видалено.")

    return RedirectResponse("/admin/bot-integration?msg=deleted", status_code=303)


@router.get("/help", response_class=HTMLResponse)
async def help_page(user: User = Depends(get_current_user)):
    if not user: return RedirectResponse("/", status_code=303)
    content = f"""
    <div class="glass-card p-4 p-md-5 mx-auto" style="max-width: 900px;">
        <div class="text-center mb-5">
            <div class="mb-4"><i class="fas fa-headset fa-3x text-success opacity-75"></i></div>
            <h4 class="fw-800 text-white mb-2">Довідковий центр (FAQ)</h4>
            <a href="https://t.me/SaaSDevelop" target="_blank" class="btn-primary-glow px-4 py-2 mt-3"><i class="fab fa-telegram me-2"></i>Написати в підтримку</a>
        </div>
        
        <div class="d-flex flex-wrap gap-2 mb-4" id="faq-categories">
            <button class="btn-glass active faq-cat-btn" onclick="filterFaq('all', this)">Всі</button>
            <button class="btn-glass faq-cat-btn" onclick="filterFaq('start', this)">🚀 Початок роботи</button>
            <button class="btn-glass faq-cat-btn" onclick="filterFaq('messengers', this)">📱 Месенджери</button>
            <button class="btn-glass faq-cat-btn" onclick="filterFaq('billing', this)">💰 Оплати</button>
            <button class="btn-glass faq-cat-btn" onclick="filterFaq('analytics', this)">📊 Аналітика</button>
            <button class="btn-glass faq-cat-btn" onclick="filterFaq('security', this)">🔒 Безпека</button>
        </div>
        
        <div class="search-box w-100 mb-4" style="max-width: 100%;">
            <i class="fas fa-search"></i>
            <input type="text" id="faqSearch" class="glass-input ps-5 w-100" placeholder="Пошук по базі знань..." onkeyup="searchFaq()">
        </div>
        
        <div class="accordion" id="faqAccordion" style="border-radius: 16px; overflow: hidden;">
            <!-- JS will populate this with many questions -->
        </div>
    </div>
    """
    scripts = """
    <style>
    #faqAccordion .accordion-item {
        background: var(--ui-surface);
        border: 1px solid var(--ui-border);
        border-radius: 16px !important;
        margin-bottom: 12px;
        overflow: hidden;
    }
    #faqAccordion .accordion-button {
        background: transparent;
        color: var(--ui-text);
        font-weight: 600;
        box-shadow: none;
        padding: 16px 20px;
    }
    #faqAccordion .accordion-button:not(.collapsed) {
        background: var(--ui-accent-soft);
        color: var(--ui-accent);
    }
    #faqAccordion .accordion-button::after { filter: none; }
    [data-theme="dark"] #faqAccordion .accordion-button::after { filter: invert(1); }
    #faqAccordion .accordion-body {
        color: var(--ui-text);
        font-size: 14px;
        line-height: 1.6;
        padding: 20px;
        border-top: 1px solid var(--ui-border);
    }
    </style>
    <script>
    const faqs = [
    {
        "cat": "start",
        "q": "Створити запис",
        "a": "На сторінці огляду натисніть «Створити запис», заповніть контакт, послугу, дату й час та збережіть запис."
    },
    {
        "cat": "start",
        "q": "Додати послугу",
        "a": "У конфігурації відкрийте «Послуги» та введіть назву, ціну й тривалість."
    },
    {
        "cat": "analytics",
        "q": "Звіт за записами",
        "a": "У розділі «Звіти» оберіть дати. Там доступні дохід за завершеними записами, середня сума та експорт у CSV."
    },
    {
        "cat": "analytics",
        "q": "Склад та Товари",
        "a": "У розділі «Склад» можна додавати товари та варіанти. Товари із залишком до п’яти одиниць показано у звітах."
    },
    {
        "cat": "billing",
        "q": "Тариф та підключення",
        "a": "На сторінці реєстрації оберіть тариф і країну оплати. Після завантаження документів статус заявки можна переглянути на сторінці активації."
    },
    {
        "cat": "messengers",
        "q": "Клієнт не отримує SMS",
        "a": "Перевірте токен, ім’я відправника та баланс у TurboSMS. Для автоматичних нагадувань увімкніть SMS у налаштуваннях."
    },
    {
        "cat": "security",
        "q": "Блокування клієнта",
        "a": "У списку клієнтів натисніть «Заблокувати клієнта». Це обмежує самостійне бронювання та консультації ШІ для цього номера."
    },
    {
        "cat": "start",
        "q": "Демо SafeOrbit",
        "a": "На сторінці входу можна відкрити демо без пароля. Зміни зберігаються в окремій сесії, яка спливає після години бездіяльності."
    }
];

    let currentFaqCat = 'all';

    function renderFaqs(search = '') {
        const container = document.getElementById('faqAccordion');
        container.innerHTML = '';
        let html = '';
        let count = 0;
        
        faqs.forEach((faq, index) => {
            if(currentFaqCat !== 'all' && faq.cat !== currentFaqCat) return;
            const translate = window.SafeOrbitI18N?.translate || (text => text);
            if (search && ![faq.q, faq.a, translate(faq.q), translate(faq.a)]
                .some(text => text.toLowerCase().includes(search.toLowerCase()))) return;
            
            count++;
            html += `
                <div class="accordion-item">
                    <h2 class="accordion-header" id="heading${index}">
                        <button class="accordion-button collapsed" type="button" data-bs-toggle="collapse" data-bs-target="#collapse${index}">
                            ${faq.q}
                        </button>
                    </h2>
                    <div id="collapse${index}" class="accordion-collapse collapse" data-bs-parent="#faqAccordion">
                        <div class="accordion-body">${faq.a}</div>
                    </div>
                </div>
            `;
        });
        
        container.innerHTML = count === 0 ? '<div class="text-center p-4 text-muted">За вашим запитом нічого не знайдено</div>' : html;
    }

    function filterFaq(cat, btn) {
        currentFaqCat = cat;
        document.querySelectorAll('.faq-cat-btn').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        renderFaqs(document.getElementById('faqSearch').value);
    }

    let faqSearchTimeout;
    function searchFaq() {
        clearTimeout(faqSearchTimeout);
        faqSearchTimeout = setTimeout(() => {
            renderFaqs(document.getElementById('faqSearch').value);
        }, 300);
    }

    document.addEventListener('DOMContentLoaded', () => renderFaqs());
    </script>
    """
    return get_layout(content, user, "help", scripts=scripts)

@router.get("/updates", response_class=HTMLResponse)
async def updates_page(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user: return RedirectResponse("/", status_code=303)
    
    db_user = await db.get(User, user.id)
    if db_user:
        db_user.last_updates_view_at = datetime.now(UA_TZ).replace(tzinfo=None)
        await db.commit()

    updates = (await db.execute(select(SystemUpdate).order_by(desc(SystemUpdate.created_at)))).scalars().all()
    
    updates_html = ""
    for u in updates:
        date_str = u.created_at.strftime('%d.%m.%Y %H:%M')
        content_html = html.escape(u.content).replace('\n', '<br>')
        updates_html += f"""
        <div class="glass-card p-4 p-md-5 mb-4 position-relative overflow-hidden">
            <div class="position-absolute top-0 end-0 p-4 opacity-10">
                <i class="fas fa-bullhorn fa-4x text-primary"></i>
            </div>
            <div class="d-flex justify-content-between align-items-center mb-4 position-relative">
                <h5 class="fw-800 text-white m-0" style="font-size: 22px;">{html.escape(u.title)}</h5>
                <span class="badge bg-primary bg-opacity-20 text-primary border border-primary border-opacity-25 px-3 py-2">{date_str}</span>
            </div>
            <div class="text-white-50 position-relative" style="line-height: 1.7; font-size: 15px;">
                {content_html}
            </div>
        </div>
        """
        
    if not updates_html:
        updates_html = '<div class="text-center p-5 text-muted glass-card">Оновлень ще немає.</div>'
        
    content = f"""
    <div class="mx-auto" style="max-width: 800px;">
        <div class="text-center mb-5 mt-4">
            <div class="logo-icon mb-4" style="width: 72px; height: 72px; margin: 0 auto; background: rgba(52, 211, 153, 0.1); color: var(--success); font-size: 28px; border-radius: 20px;"><i class="fas fa-newspaper"></i></div>
            <h4 class="fw-800 text-white" style="font-size: 32px; letter-spacing: -1px;">Оновлення та Поради</h4>
            <p class="text-muted fw-500">Офіційні новини платформи, поради щодо роботи та інструкції</p>
        </div>
        {updates_html}
    </div>
    """
    return get_layout(content, user, "upd")

@router.get("/api/unread-updates")
async def api_unread_updates(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user: return {"count": 0}
    stmt = select(func.count(SystemUpdate.id))
    if user.last_updates_view_at:
        stmt = stmt.where(SystemUpdate.created_at > user.last_updates_view_at)
    count = await db.scalar(stmt)
    return {"count": count or 0}
