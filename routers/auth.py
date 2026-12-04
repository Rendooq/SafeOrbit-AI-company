import os
import json
import shutil
from base64 import b64encode
from functools import lru_cache
from io import BytesIO
from uuid import uuid4
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape
from datetime import datetime, timedelta
from typing import Annotated, Optional
import logging
import re
import secrets

import httpx
import qrcode
from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from config import SUPERADMIN_TG_BOT_TOKEN, SUPERADMIN_TG_CHAT_ID, UA_TZ
from database import get_db
from models import ActivationDocument, Business, CampaignVisit, CreemPayment, GlobalPaymentSettings, User
from models_platform import BusinessIdentity, CreemTermsAcceptance
from utils.security import hash_password, verify_password
from services.demo_workspace import DEMO_BOOKING_DAY, DEMO_BOOKING_ID, DEMO_BOOKING_PATH, DEMO_SESSION_KEY, demo_client_key, demo_workspaces
from services import creem, marketing_funnel, marketplace, phone_auth, social_auth, workspace_tools
from services.creem_billing import accepted_offer, record_paid_checkout
from services.workspace_catalog import INDUSTRIES, MODULES, PLAN_NAMES, allowed_modules, industry_plan
from utils.templates import login_html, render_template
from utils.auth import AttemptLimiter, normalize_username, login_limiter, registration_limiter, dummy_password_hash, read_document, save_document, remove_documents, ROOT

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Authentication"])
PUBLIC_SITE = "https://safeorbit.com.pl"
PUBLIC_SUPPORT_EMAIL = "Founde@safeorbit.com.pl"
LEGACY_PUBLIC_HOST = "safeorbit-crm.onrender.com"
SALON_PAGE = "/crm-dlia-saloniv"
BOOKING_VIDEO_PAGE = "/video-onlain-zapys"
BOOKING_VIDEO_DURATION = 21
BOOKING_VIDEO_METADATA = {
    "@context": "https://schema.org",
    "@type": "VideoObject",
    "name": "Як клієнт записується онлайн у SafeOrbit",
    "description": "За 21 секунду покажемо, як клієнт обирає час, а підтверджений візит з’являється в календарі майстра.",
    "thumbnailUrl": f"{PUBLIC_SITE}/static/v2/booking-demo-poster.jpg",
    "uploadDate": "2026-11-27T18:48:03+01:00",
    "duration": f"PT{BOOKING_VIDEO_DURATION}S",
    "contentUrl": f"{PUBLIC_SITE}/static/v2/booking-demo.mp4",
    "inLanguage": "uk",
}
PRICING_PAGE = "/taryfy"
BOOKING_TEMPLATE_PAGE = "/shablon-zhurnalu-zapysiv"
SCHEDULE_AUDIT_PAGE = "/rozbir-rozkladu"
SLOT_RECOVERY_PAGE = "/yak-zapovnyty-vilni-vikna-u-saloni"
COD_GUIDE_PAGE = "/zvirka-pisliaplaty"
RETAIL_PAGE = "/crm-dlia-internet-mahazynu"
PRODUCT_FEED_PAGE = "/perevirka-xml-fida"
PRODUCT_FEED_SAMPLE = "static/templates/pryklad-tovarnoho-fida.xml"
PRODUCT_FEED_REFERENCE = "static/templates/pryklad-tsin-i-zalyshkiv.csv"
PRINT_GUIDE_PAGE = "/perevirka-pdf-dlia-druku"
PRINT_SAMPLE = "static/templates/pryklad-maketa-a6.pdf"
BOOKING_QR_PAGE = "/qr-dlia-onlain-zapysu"
SALON_COST_PAGE = "/kalkuliator-sobivartosti-posluhy"
BUSINESS_TOOLS_PAGE = "/instrumenty-dlia-biznesu"
CAMPAIGN_SESSION_KEY = "marketing_campaign"
SOCIAL_ERRORS = {
    "social_retry": "Не вдалося підтвердити вхід. Спробуйте ще раз.",
    "social_cancelled": "Вхід через зовнішній акаунт скасовано.",
    "social_expired": "Час підтвердження сплив. Увійдіть через Google або Apple ще раз.",
    "social_fields": "Введіть назву бізнесу та оберіть напрямок роботи.",
    "social_exists": "Акаунт із цією адресою вже є. Увійдіть способом, яким ви його створили.",
}
social_limiter = AttemptLimiter(limit=16, window=300)


def campaign_attribution(request: Request | None) -> dict[str, str]:
    if request is None:
        return {}
    campaign = marketing_funnel.campaign_tags(request)
    session = request.scope.get("session", {})
    if campaign:
        session[CAMPAIGN_SESSION_KEY] = campaign
    return session.get(CAMPAIGN_SESSION_KEY, campaign)


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db, include_unattributed=True)
    await marketing_funnel.record_step(request, db, CampaignVisit.signup_opened_at)
    settings = await db.get(GlobalPaymentSettings, 1)
    plan1_active = settings.is_plan1_active if settings else True
    plan2_active = settings.is_plan2_active if settings else True
    preferred = request.query_params.get("plan")
    social_pending = social_auth.pending(request)
    selected_plan = "plan2" if plan2_active and (preferred == "plan2" or not plan1_active) else "plan1"
    industries = [
        (key, industry, [MODULES[module].label for module in industry.modules], creem.advertised(industry.plan),
         PLAN_NAMES[industry.plan],
         (f"/terms/subscription/{industry.plan}" if creem.offer_version(industry.plan)
          else creem.agreement_path(industry.plan)))
        for key, industry in INDUSTRIES.items()
    ]
    return HTMLResponse(render_template(
        "auth/register.html",
        plan1_active=plan1_active, plan2_active=plan2_active, selected_plan=selected_plan,
        industries=industries, selected_industry=request.query_params.get("industry", "barbershop"),
        standard_prices={plan: creem.advertised(plan) for plan in ("plan1", "plan2")},
        social_pending=social_pending,
        social_providers=social_auth.enabled_providers(request) if "session" in request.scope else [],
        social_error=SOCIAL_ERRORS.get(request.query_params.get("error")),
        sms_required=not social_pending and phone_auth.enabled(),
        sms_pending=phone_auth.pending(request, phone_auth.SIGNUP_BUSINESS) if "session" in request.scope else None,
        **campaign_attribution(request),
    ))


@router.get("/register/phone")
async def registration_phone():
    if not phone_auth.enabled():
        return RedirectResponse("/register", status_code=303)
    return HTMLResponse(render_template("auth/sms.html", mode="register-phone"))


@router.post("/register/phone")
async def send_registration_code(request: Request, phone: str = Form(""), db: AsyncSession = Depends(get_db)):
    status, message = 200, "Код надіслано. Він дійсний 8 хвилин."
    try:
        await phone_auth.issue(request, db, phone_auth.SIGNUP_BUSINESS, phone[:40])
    except phone_auth.ChallengeError as error:
        status, message = error.status, str(error)
        await marketing_funnel.record_signup_error(request, db, "sms_delivery")
    if request.headers.get("accept") == "application/json":
        return JSONResponse({"message": message}, status_code=status)
    if status == 200:
        return RedirectResponse("/register", status_code=303)
    return HTMLResponse(render_template("auth/sms.html", mode="register-phone", error=message), status_code=status)


@router.post("/register/progress", status_code=204)
async def registration_progress(request: Request, step: str = Form(""), db: AsyncSession = Depends(get_db)):
    if step == "options":
        await marketing_funnel.record_step(request, db, CampaignVisit.signup_options_at)
    elif step in {"browser_fields", "browser_sms", "browser_terms"}:
        await marketing_funnel.record_signup_error(request, db, step)
    return Response(status_code=204)


@router.post("/register")
async def register_post(request: Request, background_tasks: BackgroundTasks, name: str = Form(...), phone: str = Form(""), password: str = Form(""), type: str = Form(...), retail_subcategory: str = Form(None), payment_country: str = Form("ua"), plan_type: str = Form("plan1"), terms_accepted: str = Form(""), applied_promo: Optional[str] = Form(None), utm_source: Optional[str] = Form(None), utm_medium: Optional[str] = Form(None), utm_campaign: Optional[str] = Form(None), receipt: Optional[UploadFile] = File(None), nda_file: Optional[UploadFile] = File(None), contract_file: Optional[UploadFile] = File(None), db: AsyncSession = Depends(get_db), registration_flow: Annotated[str, Form()] = "", sms_code: Annotated[str, Form()] = "", identity_mode: Annotated[str, Form()] = ""):
    async def registration_error(reason):
        await marketing_funnel.record_signup_error(request, db, reason)
        return RedirectResponse(f"/register?error={reason}", status_code=303)

    await marketing_funnel.record_step(request, db, CampaignVisit.signup_submitted_at)
    remote = request.client.host if request.client else "unknown"
    if not registration_limiter.allow(remote):
        return await registration_error("rate")
    name, phone = name.strip(), normalize_username(phone)
    social = social_auth.pending(request) if identity_mode == "social" else None
    if identity_mode == "social" and (not social or registration_flow != "access"):
        return await registration_error("social_expired")
    if social:
        existing_owner = await social_owner(db, social["provider"], social["subject"])
        if existing_owner:
            return finish_sign_in(request, existing_owner)
    sms_required = not social and phone_auth.enabled()
    phone = phone_auth.normalize_phone(phone) if sms_required else phone
    if not name or len(name) > 160 or type not in INDUSTRIES:
        return await registration_error("social_fields" if social else "fields")
    if not social and (not re.fullmatch(r"\+?[0-9]{7,15}", phone) or not 8 <= len(password) <= 1024):
        return await registration_error("fields")
    if terms_accepted != "yes":
        return await registration_error("terms")
    username = ((social["email"] or f'{social["provider"]}-{uuid4().hex}') if social else phone)
    if social:
        if await db.scalar(select(User.id).where(User.username == username)):
            return await registration_error("social_exists")
    elif not sms_required and await db.scalar(select(User.id).where(User.username == username)):
        return await registration_error("exists")
    settings = await db.scalar(select(GlobalPaymentSettings).where(GlobalPaymentSettings.id == 1))
    if plan_type not in creem.PLAN_PRICES:
        return await registration_error("plan")
    if registration_flow == "access":
        plan_type = industry_plan(type, plan_type)
    if ((registration_flow != "access" and plan_type not in {"plan1", "plan2"})
            or (settings and plan_type in {"plan1", "plan2"} and not getattr(settings, f"is_{plan_type}_active"))):
        return await registration_error("plan")
    total_discount = 0
    promo_duration = 0
    promo_applied = False
    if settings:
        total_discount += getattr(settings, 'plan1_discount', 0) if plan_type == 'plan1' else getattr(settings, 'plan2_discount', 0)
        if applied_promo and settings.promo_code:
            try:
                if settings.promo_code.strip().startswith('['):
                    promos = json.loads(settings.promo_code)
                else:
                    promos = [{
                        "code": settings.promo_code,
                        "discount": getattr(settings, 'promo_discount', 0),
                        "plan": getattr(settings, 'promo_target_plan', 'all'),
                        "expires": settings.promo_expires_at.strftime('%Y-%m-%d') if getattr(settings, 'promo_expires_at', None) else "",
                        "duration": getattr(settings, 'discount_duration_months', 0)
                    }]
            except:
                promos = []
            for p in promos:
                if str(p.get('code', '')).upper() == applied_promo.strip().upper():
                    is_valid = True
                    if p.get('expires') and datetime.now(UA_TZ).replace(tzinfo=None) > datetime.strptime(p['expires'], "%Y-%m-%d"):
                        is_valid = False
                    if p.get('plan', 'all') not in ['all', plan_type]:
                        is_valid = False
                    if is_valid:
                        total_discount += int(p.get('discount', 0))
                        promo_duration = int(p.get('duration', 0))
                        promo_applied = True
                    break
    
    total_discount = max(0, min(100, total_discount))
    discount_ends_at = None
    if total_discount > 0:
        if promo_applied:
            if promo_duration > 0:
                discount_ends_at = datetime.now(UA_TZ).replace(tzinfo=None) + timedelta(days=30 * promo_duration)
        elif settings and getattr(settings, 'discount_duration_months', 0) > 0:
            discount_ends_at = datetime.now(UA_TZ).replace(tzinfo=None) + timedelta(days=30 * settings.discount_duration_months)

    free_signup = registration_flow == "access"
    online = free_signup or payment_country == "creem"
    charges = creem.charges(plan_type) if online else ()
    if online and not free_signup and (not charges or total_discount or applied_promo):
        return await registration_error("plan")
    if not free_signup and (not nda_file or not contract_file):
        return await registration_error("file")
    if not online and (not receipt or not receipt.filename):
        return await registration_error("file")
    if sms_required:
        try:
            await phone_auth.consume(request, db, phone_auth.SIGNUP_BUSINESS, sms_code.strip(), expected_phone=phone)
        except phone_auth.ChallengeError:
            return await registration_error("sms")
        aliases = {phone, phone[1:]}
        if phone.startswith("+380"):
            aliases.add(phone[3:])
        if await db.scalar(select(User.id).where(User.username.in_(aliases)).limit(1)):
            return await registration_error("exists")
    billing_country = "creem" if online else ("us" if payment_country == "us" else "ua")
    uploads = [] if free_signup else [(nda_file, "documents"), (contract_file, "documents")]
    if not online:
        uploads.append((receipt, "receipts"))
    saved = []
    try:
        for upload, directory in uploads:
            saved.append(await save_document(upload, directory))
    except ValueError:
        await remove_documents(saved)
        return await registration_error("file")
    except Exception:
        await remove_documents(saved)
        await db.rollback()
        await marketing_funnel.record_signup_error(request, db, "system")
        raise
    links = [f"/{path.relative_to(ROOT).as_posix()}" for path in saved]
    nda_url, contract_url, receipt_url = (links + [None] * 3)[:3]
    try:
        password_hash = await run_in_threadpool(hash_password, secrets.token_urlsafe(32) if social else password)
    except Exception:
        await remove_documents(saved)
        await db.rollback()
        await marketing_funnel.record_signup_error(request, db, "system")
        raise
    nb = Business(name=name, type=type, retail_subcategory=retail_subcategory if type == 'retail' else None, billing_country=billing_country, plan_type=plan_type, contract_url=contract_url, nda_url=nda_url, is_active=False, payment_status="pending", receipt_url=receipt_url, subscription_discount=0 if free_signup else total_discount, discount_ends_at=None if free_signup else discount_ends_at, utm_source=utm_source, utm_medium=utm_medium, utm_campaign=utm_campaign)
    try:
        db.add(nb)
        await db.flush()
        nu = User(username=username, password=password_hash, role="owner", business_id=nb.id)
        db.add(nu)
        if social:
            await db.flush()
            db.add(BusinessIdentity(provider=social["provider"], subject=social["subject"], user_id=nu.id))
        db.add_all(CreemPayment(id=uuid4().hex, business_id=nb.id, product_id=charge.product_id,
                               cents=charge.cents, recurring=charge.recurring) for charge in charges)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        await remove_documents(saved)
        if social:
            existing_owner = await social_owner(db, social["provider"], social["subject"])
            if existing_owner:
                return finish_sign_in(request, existing_owner)
            return await registration_error("social_exists")
        return await registration_error("exists")
    except Exception:
        await db.rollback()
        await remove_documents(saved)
        await marketing_funnel.record_signup_error(request, db, "system")
        raise
    business_id = nb.id
    await marketing_funnel.link_registration(request, business_id, db)
    request.session.clear()
    request.session["pending_business_id"] = business_id
    
    superadmin = (await db.execute(select(User).where(User.role == 'superadmin'))).scalars().first()
    bot_token = superadmin.tg_bot_token if superadmin and getattr(superadmin, 'tg_bot_token', None) else SUPERADMIN_TG_BOT_TOKEN
    chat_id = superadmin.tg_chat_id if superadmin and getattr(superadmin, 'tg_chat_id', None) else SUPERADMIN_TG_CHAT_ID

    if bot_token and chat_id:
        country_label = {"us": "США", "creem": "Creem (EUR)"}.get(billing_country, "Україна")
        if online:
            plan_name = PLAN_NAMES.get(plan_type, plan_type)
            (_, setup), (_, monthly) = creem.PLAN_PRICES[plan_type]
            contact = (f'Вхід: {social_auth.PROVIDER_NAMES[social["provider"]]}' if social else f"Телефон: {phone}")
            msg = f"Нова заявка SafeOrbit\nБізнес: {name}\n{contact}\n{plan_name} · Creem\nПідписка: €{monthly / 100:.2f}/міс"
            if setup:
                msg += f"\nПідключення: €{setup / 100:.2f}"
        elif plan_type == "plan1":
            msg = f"🆕 Нова заявка на підключення!\nБізнес: {name}\nТелефон: {phone}\nКраїна оплати: {country_label}\nТариф: Базовий (8 250 грн/міс)"
        else:
            msg = f"🚀 🔥 УВАГА! НОВА VIP ЗАЯВКА!\nБізнес: {name}\nТелефон: {phone}\nКраїна оплати: {country_label}\nТариф: PRO (39 750 грн + 825 грн/міс) 💰\nОчікує перевірки!"
        background_tasks.add_task(notify_registration, bot_token, chat_id, msg)
            
    return RedirectResponse(f"/pending-activation/{business_id}", status_code=303)


async def notify_registration(bot_token, chat_id, message):
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            await client.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json={"chat_id": chat_id, "text": message})
    except httpx.HTTPError:
        logger.warning("Registration notification failed")


@router.get("/pending-activation/{id}", response_class=HTMLResponse)
async def pending_activation_page(id: int, request: Request, db: AsyncSession = Depends(get_db), payment_error: str = ""):
    # Status links must not expose other tenants via sequential business IDs.
    if request.session.get("pending_business_id") != id:
        return RedirectResponse("/login", status_code=303)
    biz = await db.get(Business, id)
    if not biz:
        return RedirectResponse("/login", status_code=303)
    status = biz.payment_status or "pending"
    limited = biz.billing_country == "creem" and status == "pending"
    acceptance = await accepted_offer(db, biz) if limited else None
    offer_version = creem.offer_version(biz.plan_type) if limited else ""
    online_offer = bool(offer_version or acceptance)
    payments = []
    available = ()
    if limited:
        payments = (await db.scalars(select(CreemPayment).where(
            CreemPayment.business_id == id,
        ).order_by(CreemPayment.recurring))).all()
        available = creem.charges(biz.plan_type)
    prices = payments or available or (creem.advertised(biz.plan_type) if limited else ())
    setup_required = (any(not row.recurring for row in prices) if prices else biz.plan_type == "plan2")
    outstanding = next((row for row in payments if not row.paid), None)
    if not payments and available:
        outstanding = available[0]
    if status == "approved":
        title, description, label = "Ваш простір готовий.", "Підключення підтверджено. Увійдіть, щоб почати роботу.", "Активовано"
    elif status == "expired":
        title, description, label = "Дію підписки призупинено.", "Поновіть оплату за посиланням Creem з вашого листа про підписку.", "Потрібне поновлення"
    elif status == "rejected":
        title, description, label = "Потрібно уточнити деталі.", "Адміністратор залишив повідомлення щодо вашої заявки.", "Потребує уточнення"
    elif limited and (outstanding or not payments):
        title, label = "Ваш акаунт створено.", "Обмежений доступ"
        description = ("Оплатіть підключення та підписку, щоб відкрити робочий простір SafeOrbit."
                       if setup_required else "Оформіть щомісячну підписку, щоб відкрити робочий простір SafeOrbit.")
    elif limited and online_offer:
        title, description, label = "Перевіряємо підписку.", "Creem підтверджує термін оплаченого доступу.", "На перевірці"
    else:
        title, description, label = "Дякуємо. Заявка вже у нас.", "Адміністратор перевірить підключення та активує ваш бізнес-простір.", "На перевірці"
    return HTMLResponse(render_template(
        "auth/pending.html", title=title, description=description, status_label=label,
        kicker="ПІДКЛЮЧЕННЯ SAFEORBIT",
        business_name=biz.name, message=biz.admin_message if status == "rejected" else None,
        checkout_business_id=id, outstanding=outstanding, checkout_error=payment_error == "1",
        limited=limited, payment_available=bool(available) or (bool(payments) and creem.enabled()), prices=prices,
        setup_required=setup_required, setup_paid=not setup_required or any(row.paid and not row.recurring for row in payments),
        monthly_paid=any(row.paid and row.recurring for row in payments),
        plan_name=PLAN_NAMES.get(biz.plan_type, "Business"),
        plan_modules=[MODULES[module].label for module in allowed_modules(biz)[:8]],
        contract_path=("/static/contract_plan1.pdf" if biz.plan_type == "plan1" and setup_required else creem.agreement_path(biz.plan_type)),
        documents_ready=bool(biz.nda_url and biz.contract_url), document_error=payment_error == "documents",
        online_offer=online_offer, offer_version=offer_version, offer_accepted=bool(acceptance),
        offer_error=payment_error == "terms", offer_path=f"/terms/subscription/{biz.plan_type}",
        support_email=PUBLIC_SUPPORT_EMAIL,
    ))


@router.get("/privacy", response_class=HTMLResponse)
async def privacy_policy():
    return HTMLResponse(render_template("auth/privacy.html", support_email=PUBLIC_SUPPORT_EMAIL))


@router.get("/terms", response_class=HTMLResponse)
async def service_terms():
    offers = [(plan, name) for plan, name in PLAN_NAMES.items() if creem.offer_version(plan)]
    return HTMLResponse(render_template("auth/service-terms.html", offers=offers, support_email=PUBLIC_SUPPORT_EMAIL))


@router.get("/terms/subscription/{plan}", response_class=HTMLResponse)
async def online_subscription_terms(plan: str):
    version = creem.offer_version(plan)
    if not version:
        raise HTTPException(404)
    return HTMLResponse(render_template("auth/creem-offer.html", plan_name=PLAN_NAMES[plan], version=version,
                                        monthly=creem.advertised(plan)[0].cents, support_email=PUBLIC_SUPPORT_EMAIL))


@router.post("/pending-activation/{id}/documents")
async def submit_access_documents(id: int, request: Request, nda: UploadFile = File(...),
                                  contract: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    if request.session.get("pending_business_id") != id:
        return RedirectResponse("/login", status_code=303)
    pending = f"/pending-activation/{id}"
    biz = await db.get(Business, id, with_for_update=True)
    if not biz or biz.billing_country != "creem" or biz.payment_status != "pending" or (biz.nda_url and biz.contract_url):
        return RedirectResponse(pending, status_code=303)
    try:
        documents = []
        for upload in (nda, contract):
            content, extension = await read_document(upload)
            url = f"/static/uploads/documents/{uuid4().hex}{extension}"
            documents.append(ActivationDocument(url=url, business_id=id, content=content))
    except ValueError:
        return RedirectResponse(f"{pending}?payment_error=documents", status_code=303)
    biz.nda_url, biz.contract_url = (document.url for document in documents)
    db.add_all(documents)
    await db.commit()
    return RedirectResponse(pending, status_code=303)


@router.post("/pending-activation/{id}/pay")
async def creem_pay(id: int, request: Request, db: AsyncSession = Depends(get_db),
                    verify_only: Annotated[bool, Form()] = False, accept_offer: Annotated[str, Form()] = ""):
    def respond(location: str):
        if request.headers.get("accept") == "application/json":
            return JSONResponse({"location": location})
        return RedirectResponse(location, status_code=303)

    if request.session.get("pending_business_id") != id:
        return respond("/login")
    pending = f"/pending-activation/{id}"
    biz = await db.get(Business, id, with_for_update=True)
    if not biz or biz.billing_country != "creem" or biz.payment_status != "pending":
        return respond(pending)
    payments = (await db.scalars(select(CreemPayment).where(
        CreemPayment.business_id == id,
    ).order_by(CreemPayment.recurring))).all()
    charges = creem.charges(biz.plan_type)
    if not charges and not (payments and creem.enabled()):
        return respond(f"{pending}?payment_error=1")
    version = creem.offer_version(biz.plan_type)
    if not verify_only and version and not await accepted_offer(db, biz):
        if accept_offer != version:
            return respond(f"{pending}?payment_error=terms")
        db.add(CreemTermsAcceptance(business_id=id, plan_type=biz.plan_type, version=version))
    if not payments and not verify_only:
        payments = [CreemPayment(id=uuid4().hex, business_id=id, product_id=charge.product_id,
                                 cents=charge.cents, recurring=charge.recurring) for charge in charges]
        db.add_all(payments)
    try:
        for payment in payments:
            if payment.paid:
                continue
            if payment.checkout_id:
                checkout = await creem.api("GET", "checkouts", params={"checkout_id": payment.checkout_id})
                if creem.is_paid(checkout, payment.checkout_id, payment.product_id, payment.cents):
                    await record_paid_checkout(db, biz, payment, checkout)
                    if verify_only:
                        break
                    continue
                if verify_only:
                    break
                if checkout.get("status") != "expired":
                    await db.commit()
                    if checkout.get("status") != "pending":
                        return respond(f"{pending}?payment_error=1")
                    return respond(creem.checkout_url(payment.checkout_url))
            if verify_only:
                break
            product = await creem.get_product(payment.product_id)
            if not creem.product_matches(product, payment.product_id, payment.cents, payment.recurring):
                raise creem.CreemError("Product configuration differs from the advertised price")
            checkout = await creem.api("POST", "checkouts", json={
                "product_id": payment.product_id,
                "request_id": payment.id,
                "success_url": f"{PUBLIC_SITE}{pending}?checkout_return=1",
            })
            new_id = checkout.get("id")
            if not isinstance(new_id, str) or not new_id.startswith("ch_"):
                raise creem.CreemError("Creem did not return a checkout session ID")
            payment.checkout_id = new_id
            payment.checkout_url = creem.checkout_url(checkout.get("checkout_url"))
            await db.commit()
            return respond(payment.checkout_url)
    except creem.CreemError as exc:
        await db.rollback()
        logger.warning("Failed to confirm or open Creem checkout for business %s: %s", id, exc)
        return respond(f"{pending}?payment_error=1")
    await db.commit()
    return respond(pending)

@router.get("/", response_class=HTMLResponse)
async def public_home(request: Request = None, db: AsyncSession = Depends(get_db)):
    if request is not None and request.url.hostname == LEGACY_PUBLIC_HOST:
        query = request.url.query
        params = request.query_params
        if params.get("utm_source") == "ig" and params.get("utm_content") == "link_in_bio":
            items = [(key, "instagram" if key == "utm_source" else value)
                     for key, value in params.multi_items()]
            if not params.get("utm_campaign"):
                items.append(("utm_campaign", "instagram_bio"))
            query = urlencode(items)
        destination = f"{PUBLIC_SITE}/"
        return RedirectResponse(f"{destination}?{query}" if query else destination, status_code=302)

    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    listings = []
    if request is not None:
        preview = marketplace.published_listings().order_by(Business.name, Business.id).limit(4)
        listings = (await db.execute(preview)).all()
    first_day = marketplace.now().date()
    return HTMLResponse(render_template(
        "marketing/home.html", public_site=PUBLIC_SITE, plans=creem.PLAN_PRICES,
        marketplace_categories=marketplace.CATEGORIES, marketplace_listings=listings,
        marketplace_start=first_day.isoformat(), marketplace_end=(first_day + timedelta(days=60)).isoformat(),
        industries=[(key, INDUSTRIES[key], [MODULES[m].label for m in INDUSTRIES[key].modules[:3]])
                    for key in ("retail", "construction", "restaurant", "tenders", "furniture", "print", "cars", "family", "other")],
        site_verification=os.getenv("GOOGLE_SITE_VERIFICATION", "").strip(),
    ))


@router.get(SALON_PAGE, response_class=HTMLResponse)
async def salon_landing(request: Request = None, db: AsyncSession = Depends(get_db)):
    if request is not None:
        query = request.query_params
        if query.get("ref") == "curlship" and not query.get("utm_source"):
            params = [(key, value) for key, value in query.multi_items()
                      if key != "ref" and key not in marketing_funnel.CAMPAIGN_KEYS]
            params.extend([("utm_source", "referral"), ("utm_medium", "directory"), ("utm_campaign", "curlship_salon")])
            return RedirectResponse(f"{SALON_PAGE}?{urlencode(params)}", status_code=302)
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    billing = await db.get(GlobalPaymentSettings, 1)
    return HTMLResponse(render_template(
        "marketing/salons.html", canonical=PUBLIC_SITE + SALON_PAGE, public_site=PUBLIC_SITE,
        business_monthly=creem.PLAN_PRICES["plan1"][1][1],
        business_available=(billing is None or billing.is_plan1_active) and bool(creem.charges("plan1")),
        business_terms=creem.agreement_path("plan1"), support_email=PUBLIC_SUPPORT_EMAIL,
    ))


@router.get("/demo-zapys", include_in_schema=False)
async def booking_demo_video_link():
    return RedirectResponse(f"{BOOKING_VIDEO_PAGE}?utm_source=referral&utm_medium=video&utm_campaign=booking_widget_film",
                            status_code=307)


@router.get(BOOKING_VIDEO_PAGE, response_class=HTMLResponse)
async def booking_video_page(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return HTMLResponse(render_template(
        "platform/booking-video.html", canonical=PUBLIC_SITE + BOOKING_VIDEO_PAGE, video=BOOKING_VIDEO_METADATA,
    ))


@router.get(PRICING_PAGE, response_class=HTMLResponse)
async def public_pricing(db: AsyncSession = Depends(get_db), request: Request = None):
    await marketing_funnel.capture_visit(request, db)
    settings = await db.get(GlobalPaymentSettings, 1)
    active_plans = {plan for plan in ("plan1", "plan2")
                    if settings is None or getattr(settings, f"is_{plan}_active")}
    industry_options = {
        plan: [(key, industry.label) for key, industry in INDUSTRIES.items() if industry.plan == plan]
        for plan in creem.ONLINE_TERMS_PLANS
    }
    active_plans.update(plan for plan in industry_options if creem.charges(plan))
    online_plans = {plan for plan in industry_options if creem.offer_version(plan)}
    agreements = {
        plan: f"/terms/subscription/{plan}" if plan in online_plans else creem.agreement_path(plan)
        for plan in PLAN_NAMES
    }
    return HTMLResponse(render_template(
        "marketing/pricing.html", canonical=PUBLIC_SITE + PRICING_PAGE, support_email=PUBLIC_SUPPORT_EMAIL,
        plans=creem.PLAN_PRICES, plan_names=PLAN_NAMES, active_plans=active_plans,
        industry_options=industry_options, online_plans=online_plans, agreements=agreements,
        has_campaign=bool(campaign_attribution(request)),
    ))


@router.get(BOOKING_TEMPLATE_PAGE, response_class=HTMLResponse)
async def public_booking_template(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return HTMLResponse(render_template(
        "marketing/booking-template.html", canonical=PUBLIC_SITE + BOOKING_TEMPLATE_PAGE, public_site=PUBLIC_SITE,
    ))


@router.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    return f"User-agent: *\nAllow: /\nSitemap: {PUBLIC_SITE}/sitemap.xml\n"


@router.get("/indexnow-{key_name}.txt", response_class=PlainTextResponse, include_in_schema=False)
async def indexnow_ownership(key_name: str):
    key = os.getenv("INDEXNOW_KEY", "").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", key) or key_name != key:
        raise HTTPException(404)
    return key


@router.get(SCHEDULE_AUDIT_PAGE, response_class=HTMLResponse)
async def public_schedule_audit(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return HTMLResponse(render_template(
        "marketing/schedule-audit.html", canonical=PUBLIC_SITE + SCHEDULE_AUDIT_PAGE,
    ))


@router.get(SLOT_RECOVERY_PAGE, response_class=HTMLResponse)
async def public_slot_recovery(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return HTMLResponse(render_template(
        "platform/slot-recovery.html", canonical=PUBLIC_SITE + SLOT_RECOVERY_PAGE, public_site=PUBLIC_SITE,
    ))


def cod_example_report():
    samples = ROOT / "static" / "templates"
    return workspace_tools.reconcile(
        (samples / "pisliaplata-vidpravlennia.csv").read_text(encoding="utf-8"),
        (samples / "pisliaplata-vyplaty.csv").read_text(encoding="utf-8"),
    )


@router.get(COD_GUIDE_PAGE, response_class=HTMLResponse)
async def public_cod_guide(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    report = await run_in_threadpool(cod_example_report)
    return HTMLResponse(render_template(
        "platform/cod-guide.html", canonical=PUBLIC_SITE + COD_GUIDE_PAGE, public_site=PUBLIC_SITE,
        report=report,
    ))


@router.get(RETAIL_PAGE, response_class=HTMLResponse)
async def retail_landing(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return HTMLResponse(render_template(
        "platform/retail.html", canonical=PUBLIC_SITE + RETAIL_PAGE,
        image=f"{PUBLIC_SITE}/static/templates/zvirka-pisliaplaty-preview.jpg",
    ))


@lru_cache(maxsize=1)
def product_feed_example():
    source = (ROOT / PRODUCT_FEED_SAMPLE).read_bytes()
    reference = (ROOT / PRODUCT_FEED_REFERENCE).read_text(encoding="utf-8")
    before = workspace_tools.feeds(source, reference, repair=True)
    after = workspace_tools.feeds(before["repaired_xml"], reference)
    return before["rows"], after["rows"], before["repaired_xml"]


@router.get(PRODUCT_FEED_PAGE, response_class=HTMLResponse)
async def product_feed_guide(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    before, after, _ = await run_in_threadpool(product_feed_example)
    return HTMLResponse(render_template(
        "platform/product-feed-guide.html", canonical=PUBLIC_SITE + PRODUCT_FEED_PAGE,
        sample_url="/" + PRODUCT_FEED_SAMPLE, reference_url="/" + PRODUCT_FEED_REFERENCE,
        before=before, after=after,
    ))


@router.get(PRODUCT_FEED_PAGE + "/vypravlenyi.xml", include_in_schema=False)
async def corrected_product_feed_example():
    _, _, repaired_xml = await run_in_threadpool(product_feed_example)
    return Response(repaired_xml, media_type="application/xml", headers={
        "Content-Disposition": 'attachment; filename="safeorbit-pryklad-vypravlenyi.xml"',
        "X-Robots-Tag": "noindex",
    })


@lru_cache(maxsize=1)
def print_example_report():
    return workspace_tools.preflight((ROOT / PRINT_SAMPLE).read_bytes(), "105", "148", "3", "300")


@router.get(PRINT_GUIDE_PAGE, response_class=HTMLResponse)
async def print_guide(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    result = await run_in_threadpool(print_example_report)
    return HTMLResponse(render_template(
        "platform/print-guide.html", canonical=PUBLIC_SITE + PRINT_GUIDE_PAGE,
        sample_url="/" + PRINT_SAMPLE, result=result,
    ))


booking_qr_limiter = AttemptLimiter(limit=15)


def booking_qr_html(status=200, **context):
    return HTMLResponse(render_template(
        "platform/booking-qr.html", canonical=PUBLIC_SITE + BOOKING_QR_PAGE, public_site=PUBLIC_SITE, **context,
    ), status_code=status)


def valid_booking_url(value: str) -> bool:
    try:
        if len(value.encode()) > 512 or not value.isprintable() or any(c.isspace() for c in value) or chr(92) in value:
            return False
        parts = urlsplit(value)
        port = parts.port
        return (parts.scheme == "https" and bool(parts.hostname)
                and parts.username is None and parts.password is None and port != 0)
    except ValueError:
        return False


def booking_qr_image(url: str) -> str:
    output = BytesIO()
    qrcode.make(url, box_size=10, border=4).save(output, format="PNG")
    return "data:image/png;base64," + b64encode(output.getvalue()).decode("ascii")


@router.get(BOOKING_QR_PAGE, response_class=HTMLResponse)
async def booking_qr_page(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return booking_qr_html()


@router.post(BOOKING_QR_PAGE, response_class=HTMLResponse)
async def generate_booking_qr(request: Request, booking_url: str = Form(""), example: str = Form("")):
    remote = request.client.host if request.client else "unknown"
    if not booking_qr_limiter.allow(remote):
        return booking_qr_html(429, error="Забагато спроб. Спробуйте за хвилину.")
    is_example = example == "booking"
    url = f"{PUBLIC_SITE}/login-demo?view=booking" if is_example else booking_url.strip()
    if not valid_booking_url(url):
        return booking_qr_html(422, error="Вкажіть повну адресу для запису, яка починається з https:// і має до 512 байтів.")
    image = await run_in_threadpool(booking_qr_image, url)
    return booking_qr_html(booking_url=url, image=image, example=is_example)


@router.get("/sitemap.xml")
async def sitemap_xml():
    video = BOOKING_VIDEO_METADATA
    return Response(
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        f'xmlns:video="http://www.google.com/schemas/sitemap-video/1.1">'
        f'<url><loc>{PUBLIC_SITE}/</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{SALON_PAGE}</loc><lastmod>2026-11-30</lastmod></url>'
        f'<url><loc>{PUBLIC_SITE}{BOOKING_VIDEO_PAGE}</loc><lastmod>2026-11-29</lastmod><video:video>'
        f'<video:thumbnail_loc>{xml_escape(video["thumbnailUrl"])}</video:thumbnail_loc>'
        f'<video:title>{xml_escape(video["name"])}</video:title>'
        f'<video:description>{xml_escape(video["description"])}</video:description>'
        f'<video:content_loc>{xml_escape(video["contentUrl"])}</video:content_loc>'
        f'<video:duration>{BOOKING_VIDEO_DURATION}</video:duration>'
        f'<video:publication_date>{video["uploadDate"]}</video:publication_date>'
        f'</video:video></url>'
        f'<url><loc>{PUBLIC_SITE}{PRICING_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}/maistry</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{BOOKING_TEMPLATE_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{SCHEDULE_AUDIT_PAGE}</loc><lastmod>2026-11-29</lastmod></url>'
        f'<url><loc>{PUBLIC_SITE}{SLOT_RECOVERY_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{COD_GUIDE_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{RETAIL_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{PRODUCT_FEED_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{PRINT_GUIDE_PAGE}</loc></url>'
        f'<url><loc>{PUBLIC_SITE}{BOOKING_QR_PAGE}</loc><lastmod>2026-11-30</lastmod></url>'
        f'<url><loc>{PUBLIC_SITE}{SALON_COST_PAGE}</loc><lastmod>2026-11-29</lastmod></url>'
        f'<url><loc>{PUBLIC_SITE}{BUSINESS_TOOLS_PAGE}</loc></url></urlset>',
        media_type="application/xml",
    )


@router.get(SALON_COST_PAGE, response_class=HTMLResponse)
async def salon_cost_page(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    return HTMLResponse(render_template(
        "platform/salon-cost.html", canonical=PUBLIC_SITE + SALON_COST_PAGE, public_site=PUBLIC_SITE,
    ))


@router.get(BUSINESS_TOOLS_PAGE, response_class=HTMLResponse)
async def business_tools_page(request: Request, db: AsyncSession = Depends(get_db)):
    await marketing_funnel.capture_visit(request, db)
    campaign_attribution(request)
    groups = (
        ("Салони й барбершопи", SALON_PAGE, (
            (SALON_COST_PAGE, "Собівартість послуги", "Порахуйте витрати на візит і кількість записів для окупності."),
            (SCHEDULE_AUDIT_PAGE, "Вільні вікна в розкладі", "Знайдіть час для додаткового запису або клієнта зі списку очікування."),
            (BOOKING_QR_PAGE, "QR-код для онлайн-запису", "Створіть QR-код з посилання на запис і завантажте PNG."),
            (BOOKING_TEMPLATE_PAGE, "Журнал записів в Excel", "Завантажте таблицю для візитів, статусів і виручки."),
        )),
        ("Інтернет-магазини", RETAIL_PAGE, (
            (COD_GUIDE_PAGE, "Звірка післяплати", "Подивіться на прикладі CSV, як зіставити відправлення та виплати."),
            (PRODUCT_FEED_PAGE, "Перевірка товарного XML-фіда", "Побачте, як виявити різницю в ціні та залишку в товарному фіді."),
        )),
        ("Друкарні й дизайнери", PRINT_GUIDE_PAGE, (
            (PRINT_GUIDE_PAGE + "#print-bleed", "Розмір макета з вильотами", "Розрахуйте ширину й висоту макета PDF з потрібними вильотами."),
        )),
    )
    return HTMLResponse(render_template(
        "platform/business-tools.html", canonical=PUBLIC_SITE + BUSINESS_TOOLS_PAGE, groups=groups,
    ))


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return HTMLResponse(login_html(
        social_providers=social_auth.enabled_providers(request),
        social_error=SOCIAL_ERRORS.get(request.query_params.get("error")),
    ))


async def social_owner(db, provider, subject):
    return await db.scalar(
        select(User).join(BusinessIdentity, BusinessIdentity.user_id == User.id)
        .options(joinedload(User.business))
        .where(BusinessIdentity.provider == provider, BusinessIdentity.subject == subject,
               User.role == "owner", User.business_id.is_not(None))
    )


@router.post(f"{social_auth.PREFIX}/{{provider}}/start")
async def start_social(
    request: Request, provider: str, destination: str = Form("login"),
    industry: str = Form(""), plan: str = Form(""),
):
    settings = social_auth.provider_for(request, provider)
    if not settings:
        raise HTTPException(404)
    base = "/register" if destination == "register" else "/login"
    if not social_limiter.allow(request.client.host if request.client else "unknown"):
        return RedirectResponse(base + "?error=rate", status_code=303)
    location, flow = social_auth.begin(
        settings, destination=base, industry=industry if industry in INDUSTRIES else "",
        plan=plan if plan in {"plan1", "plan2"} else "", campaign=campaign_attribution(request),
        visit=request.session.get(marketing_funnel.VISIT_SESSION_KEY),
    )
    response = RedirectResponse(location, status_code=303)
    response.set_cookie(**social_auth.cookie_options(request, provider), value=flow, max_age=social_auth.FLOW_TTL)
    return response


async def complete_social(request, provider, values, db):
    settings = social_auth.provider_for(request, provider)
    if not settings:
        raise HTTPException(404)
    try:
        flow = social_auth.read_flow(request, settings, values.get("state"))
    except social_auth.SocialAuthError:
        return RedirectResponse("/login?error=social_retry", status_code=303)

    if values.get("error"):
        response = RedirectResponse(flow["destination"] + "?error=social_cancelled", status_code=303)
    else:
        try:
            identity = await social_auth.exchange(settings, values.get("code"), flow)
        except social_auth.SocialAuthError:
            response = RedirectResponse(flow["destination"] + "?error=social_retry", status_code=303)
        else:
            owner = await social_owner(db, provider, identity.subject)
            if owner:
                response = finish_sign_in(request, owner)
            else:
                request.session.clear()
                if flow["campaign"]:
                    request.session[CAMPAIGN_SESSION_KEY] = flow["campaign"]
                if flow["visit"]:
                    request.session[marketing_funnel.VISIT_SESSION_KEY] = flow["visit"]
                social_auth.set_pending(request, settings, identity)
                options = {key: flow[key] for key in ("industry", "plan") if flow[key]}
                response = RedirectResponse("/register" + ("?" + urlencode(options) if options else ""), status_code=303)
    response.delete_cookie(**social_auth.cookie_options(request, provider))
    return response


@router.get(f"{social_auth.PREFIX}/google/callback")
async def google_callback(request: Request, db: AsyncSession = Depends(get_db)):
    return await complete_social(request, "google", request.query_params, db)


@router.post(f"{social_auth.PREFIX}/apple/callback")
async def apple_callback(request: Request, db: AsyncSession = Depends(get_db)):
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415)
    return await complete_social(request, "apple", await request.form(), db)


@router.post("/register/social/cancel")
async def cancel_social(request: Request):
    request.session.pop(social_auth.PENDING, None)
    return RedirectResponse("/register", status_code=303)


demo_limiter = AttemptLimiter(limit=6)
DEMO_PREVIEW_AGENTS = ("facebookexternalhit", "facebot", "meta-externalagent", "meta-externalfetcher")


@router.get("/login-demo")
async def login_demo(request: Request, db: AsyncSession = Depends(get_db), view: str = ""):
    agent = request.headers.get("user-agent", "").lower()
    if any(preview in agent for preview in DEMO_PREVIEW_AGENTS):
        return RedirectResponse(BOOKING_VIDEO_PAGE, status_code=303)

    existing = request.session.get(DEMO_SESSION_KEY)
    if not existing and not demo_limiter.allow(demo_client_key(request)):
        raise HTTPException(429, "Забагато спроб відкрити демо. Спробуйте за хвилину.")
    key = await demo_workspaces.start(existing)
    await marketing_funnel.capture_visit(request, db, include_unattributed=True)
    campaign = campaign_attribution(request)
    visit = request.session.get(marketing_funnel.VISIT_SESSION_KEY)
    booking = {field: request.session[field] for field in (DEMO_BOOKING_DAY, DEMO_BOOKING_ID)
               if key == existing and field in request.session}
    request.session.clear()
    request.session[DEMO_SESSION_KEY] = key
    if campaign:
        request.session[CAMPAIGN_SESSION_KEY] = campaign
    request.session.update(booking)
    if visit:
        await marketing_funnel.record_demo_open(visit, db)
        request.session[marketing_funnel.VISIT_SESSION_KEY] = visit
    return RedirectResponse(DEMO_BOOKING_PATH if view == "booking" else "/admin", status_code=303)


@router.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...), db: AsyncSession = Depends(get_db)):
    remote = request.client.host if request.client else "unknown"
    if not login_limiter.allow(remote):
        return RedirectResponse("/login?error=rate", status_code=303)
    username = normalize_username(username)
    if len(username) > 200 or len(password) > 1024:
        return RedirectResponse("/login?error=invalid", status_code=303)
    result = await db.execute(select(User).options(joinedload(User.business)).where(User.username == username))
    user = result.scalar_one_or_none()
    phone = phone_auth.normalize_phone(username)
    if not user and phone and username != phone:
        user = await db.scalar(select(User).options(joinedload(User.business)).where(User.username == phone))
    encoded = user.password if user else await run_in_threadpool(dummy_password_hash)
    valid = await run_in_threadpool(verify_password, password, encoded)
    if not user or not valid:
        return RedirectResponse("/login?error=invalid", status_code=303)
    if phone and phone_auth.enabled():
        identifier = user.id
        await db.rollback()
        try:
            await phone_auth.issue(request, db, phone_auth.SIGNIN_BUSINESS, phone, identity=identifier)
        except phone_auth.ChallengeError as error:
            return HTMLResponse(render_template("auth/sms.html", mode="login-error", error=str(error)), status_code=error.status)
        request.session.pop("user_id", None)
        request.session.pop("pending_business_id", None)
        return RedirectResponse("/login/verify", status_code=303)
    return finish_sign_in(request, user)


@router.get("/login/verify")
async def verification_page(request: Request):
    if not phone_auth.pending(request, phone_auth.SIGNIN_BUSINESS):
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse(render_template("auth/sms.html", mode="login"))


@router.post("/login/verify")
async def verify_sign_in(request: Request, code: str = Form(""), db: AsyncSession = Depends(get_db)):
    try:
        challenge = await phone_auth.consume(request, db, phone_auth.SIGNIN_BUSINESS, code.strip())
    except phone_auth.ChallengeError as error:
        return HTMLResponse(render_template("auth/sms.html", mode="login", error=str(error)), status_code=error.status)
    user = await db.scalar(select(User).options(joinedload(User.business)).where(User.id == challenge["identity"]))
    if not user or phone_auth.normalize_phone(user.username) != challenge["phone"]:
        return RedirectResponse("/login?error=invalid", status_code=303)
    return finish_sign_in(request, user)


def finish_sign_in(request, user):
    if user.role == "owner" and user.business and not user.business.is_active:
        request.session.clear()
        request.session["pending_business_id"] = user.business_id
        return RedirectResponse(f"/pending-activation/{user.business_id}", status_code=303)
    if user.business_id and (not user.business or not user.business.is_active):
        return RedirectResponse("/login?error=inactive", status_code=303)
    request.session.clear()
    request.session["user_id"] = user.id
    if user.role == "superadmin":
        return RedirectResponse("/superadmin", status_code=303)
    if user.role == "owner" and user.business and (
        user.business.plan_type in {"commerce", "production", "custom"}
        or user.business.type in {"cars", "family", "construction", "tenders", "furniture", "print"}
    ):
        return RedirectResponse("/workspace", status_code=303)
    return RedirectResponse("/admin", status_code=303)


@router.get("/logout")
async def logout(request: Request):
    request.session.clear(); return RedirectResponse("/", status_code=303)
