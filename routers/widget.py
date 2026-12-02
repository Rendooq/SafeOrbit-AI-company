import html
import logging
from typing import Optional
from datetime import datetime, time as clock_time, timedelta

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import LABELS, UA_TZ
from database import get_db
from models import ActionLog, Appointment, Business, CampaignVisit, Customer, Master, Service, Integration
from services import marketing_funnel
from services.demo_workspace import (
    DEMO_BOOKING_DAY, DEMO_BOOKING_ID, DEMO_BOOKING_PATH, DEMO_BOOKING_START,
    DEMO_BUSINESS_ID, DEMO_SESSION_KEY, demo_workspaces,
)
from services.integrations import (push_to_beauty_pro, push_to_cleverbox,
                                    push_to_integrica, push_to_luckyfit,
                                    push_to_uspacy)
from services.notifications import send_new_appointment_notifications
from services.marketplace import conflicts, date_in_range, now, occupied
from utils.request_security import protect_forms

router = APIRouter(prefix="/widget", tags=["Widget"])
logger = logging.getLogger(__name__)
DEMO_GUEST_PHONE = "+12025550109"


@router.get("/demo", response_class=HTMLResponse)
async def demo_booking_widget(request: Request):
    try:
        async with demo_workspaces.database(request.session.get(DEMO_SESSION_KEY), touch=True) as db:
            booking = (await db.execute(
                select(Appointment, Master.name).outerjoin(Master, Master.id == Appointment.master_id)
                .where(Appointment.business_id == DEMO_BUSINESS_ID,
                       Appointment.id == request.session.get(DEMO_BOOKING_ID))
            )).one_or_none() if DEMO_BOOKING_ID in request.session else None
            return await render_booking_widget(
                DEMO_BUSINESS_ID, db, demo=True, booking=booking,
                booked_day=request.session.get(DEMO_BOOKING_DAY) if DEMO_BOOKING_ID not in request.session else None,
            )
    except HTTPException as exc:
        if exc.status_code != 410:
            raise
        return RedirectResponse(DEMO_BOOKING_START, status_code=303)


@router.get("/demo/slots")
async def demo_booking_slots(request: Request, day: str, service: str, master_id: int | None = None):
    async with demo_workspaces.database(request.session.get(DEMO_SESSION_KEY), touch=True) as db:
        return await public_booking_slots(DEMO_BUSINESS_ID, day, service, master_id, db)


@router.post("/demo/book")
async def create_demo_booking(
    request: Request, date: str = Form(...), time: str = Form(...), service: str = Form(...),
    master_id: str = Form(""), analytics_db: AsyncSession = Depends(get_db),
):
    async with demo_workspaces.database(request.session.get(DEMO_SESSION_KEY), touch=True) as db:
        try:
            specialist = int(master_id) if master_id else None
        except ValueError as exc:
            raise HTTPException(400, "Недоступний спеціаліст") from exc
        slots = await public_booking_slots(DEMO_BUSINESS_ID, date, service, specialist, db)
        if time not in slots["times"]:
            return RedirectResponse(f"{DEMO_BOOKING_PATH}?msg=taken", status_code=303)
        selected = await db.scalar(select(Service).where(
            Service.business_id == DEMO_BUSINESS_ID, Service.name == service,
        ).order_by(Service.id).limit(1))
        guest = await db.scalar(select(Customer).where(
            Customer.business_id == DEMO_BUSINESS_ID, Customer.phone_number == DEMO_GUEST_PHONE,
        ))
        if guest is None:
            guest = Customer(business_id=DEMO_BUSINESS_ID, name="Гість демо", phone_number=DEMO_GUEST_PHONE)
            db.add(guest)
            await db.flush()
        appointment_time = datetime.fromisoformat(f"{date}T{time}")
        appointment = Appointment(
            business_id=DEMO_BUSINESS_ID, customer_id=guest.id, master_id=specialist,
            appointment_time=appointment_time, service_type=selected.name, cost=selected.price, source="widget",
        )
        db.add(appointment)
        await db.commit()
        request.session[DEMO_BOOKING_ID] = appointment.id
        request.session[DEMO_BOOKING_DAY] = appointment_time.date().isoformat()
    await marketing_funnel.record_step(request, analytics_db, CampaignVisit.demo_booked_at)
    return RedirectResponse(DEMO_BOOKING_PATH, status_code=303)


@router.get("/{business_id}")
async def public_booking_widget(business_id: int, db: AsyncSession = Depends(get_db)):
    return await render_booking_widget(business_id, db)


async def render_booking_widget(
    business_id: int, db: AsyncSession, *, demo: bool = False, booked_day: str | None = None,
    booking: tuple[Appointment, str | None] | None = None,
):
    biz = await db.get(Business, business_id)
    if not biz or not biz.is_active: 
        return HTMLResponse("Бізнес не знайдено або заблоковано", status_code=404)
    
    services = (await db.execute(select(Service).where(Service.business_id == business_id))).scalars().all()
    masters = (await db.execute(select(Master).where(and_(Master.business_id == business_id, Master.is_active == True)))).scalars().all()
    
    s_opts = "".join(f"<option value='{html.escape(s.name)}'>{html.escape(s.name)} ({s.price} грн)</option>" for s in services)
    m_opts = "".join(f"<option value='{m.id}'>{html.escape(m.name)}</option>" for m in masters)
    
    l = LABELS.get(biz.type, LABELS["generic"])
    
    w_l = {
        "barbershop": {"details": "Деталі візиту", "date": "Оберіть дату", "time": "Оберіть час", "btn": "Підтвердити запис"},
        "retail": {"details": "Що замовляємо?", "date": "Бажана дата отримання", "time": "Орієнтовний час", "btn": "Підтвердити замовлення"},
    }.get(biz.type, {"details": "Деталі візиту", "date": "Оберіть дату", "time": "Оберіть час", "btn": "Підтвердити запис"})
    
    icon_details = "fa-shopping-bag" if biz.type == 'retail' else "fa-cut"
    title = "Демо онлайн-запису" if demo else f"Онлайн-запис | {html.escape(biz.name)}"
    heading = "Демо онлайн-запису" if demo else html.escape(biz.name)
    intro = ("Оберіть час як клієнт і перевірте створений візит у календарі."
             if demo else "Оберіть послугу та зручний час")
    booking_action = f"{DEMO_BOOKING_PATH}/book" if demo else f"/widget/book/{business_id}"
    slots_url = f"{DEMO_BOOKING_PATH}/slots" if demo else f"/widget/{business_id}/slots"
    contacts = """
                <div class="glass-card">
                    <h5 class="section-title">Контакти для демо</h5>
                    <p class="mb-0">Запис створюється для гостя демо. Вводити ім’я чи телефон не потрібно.</p>
                </div>
    """ if demo else """
                <div class="glass-card animate-up" style="animation-delay: 0.7s;">
                    <h5 class="section-title"><i class="fas fa-user text-primary opacity-75"></i> Ваші контакти</h5>
                    <div class="mb-3"><input name="name" class="input-modern" required placeholder="Ім'я"></div>
                    <div><input name="phone" type="tel" class="input-modern" required placeholder="+380..."></div>
                </div>
    """
    calendar_link = ""
    confirmation = ""
    if demo:
        if booking:
            appointment, master_name = booking
            booked_day = appointment.appointment_time.date().isoformat()
        calendar_url = "/admin"
        if booked_day:
            calendar_url += f"?day={html.escape(booked_day, quote=True)}#day-agenda"
        calendar_link = f'<a class="btn btn-outline-light btn-sm mt-3" href="{calendar_url}">Календар демо</a>'
        if booked_day:
            calendar_row = ""
            summary_text = "Відкрийте календар, щоб побачити цей візит."
            if booking:
                summary_text = "Ось як візит виглядає в календарі салону."
                date_label = appointment.appointment_time.strftime("%d.%m.%Y")
                time_label = appointment.appointment_time.strftime("%H:%M")
                master_label = html.escape(master_name) if master_name else "Будь-який майстер"
                calendar_row = f"""
                    <div class="demo-calendar-row">
                        <time datetime="{booked_day}T{time_label}">{date_label}<strong>{time_label}</strong></time>
                        <div><strong>{html.escape(appointment.service_type)}</strong><span>{master_label}</span></div>
                    </div>
                """
            confirmation = f"""
                <section class="glass-card demo-confirmation" aria-labelledby="demo-booked-title">
                    <h2 class="section-title" id="demo-booked-title">Демозапис створено.</h2>
                    <p>{summary_text}</p>
                    {calendar_row}
                    <a class="btn btn-outline-light btn-sm" href="{calendar_url}">Побачити в календарі демо</a>
                    <a class="btn-super demo-signup" href="/register?industry=barbershop">Підключити запис для свого салону</a>
                    <p class="demo-signup-note mb-0">Реєстрація без оплати</p>
                </section>
            """

    delivery_html = f"""
                <div class="glass-card animate-up" style="animation-delay: 0.75s;">
                    <h5 class="section-title"><i class="fas fa-truck text-primary opacity-75"></i> Доставка</h5>
                    <div class="mb-3"><input name="delivery_address" class="input-modern" required placeholder="Місто, № відділення пошти або адреса..."></div>
                </div>
    """ if biz.type == 'retail' else ""

    html_content = f"""<!DOCTYPE html><html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>{title}</title>
    <link href="/static/vendor/bootstrap.min.css" rel="stylesheet">
    <link rel="stylesheet" href="/static/vendor/fontawesome/css/all.min.css">
    <link rel="stylesheet" href="/static/v2/core.css">
    <script defer src="/static/locales/catalog.js?v=complete-locales1"></script>
    <script defer src="/static/locales/widget.js?v=demo-funnel"></script>
    <script defer src="/static/i18n.js?v=complete-locales1"></script>
    <style>
        *, *::before, *::after {{ box-sizing: border-box; }}
        html, body {{ overflow-x: hidden; width: 100%; max-width: 100vw; margin: 0; padding: 0; }}
        :root {{ 
            --accent-primary: #af85ff;
            --accent-pink: #f472b6;
            --bg: #000000;
            --glass-bg: rgba(255, 255, 255, 0.012);
            --glass-border: rgba(255, 255, 255, 0.08);
            --blur: 60px;
            --p: var(--accent-primary);
            --p-hover: #c084fc;
            --text: #ffffff; 
            --text-muted: rgba(255, 255, 255, 0.7); 
        }}
        body {{ 
            background: #000; 
            font-family: 'Manrope', system-ui, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif; 
            color: var(--text); 
            -webkit-font-smoothing: antialiased; 
            padding-bottom: 2rem; 
            min-height: 100vh;
            letter-spacing: -0.02em;
            overflow-x: hidden;
            position: relative;
        }}
        body::before {{
            content: '';
            position: fixed;
            top: 0; left: 0; width: 100%; height: 100%;
            background: 
                radial-gradient(circle at 10% 20%, rgba(175, 133, 255, 0.15) 0%, transparent 40%),
                radial-gradient(circle at 90% 80%, rgba(244, 114, 182, 0.1) 0%, transparent 40%),
                radial-gradient(circle at 50% 50%, rgba(96, 165, 250, 0.08) 0%, transparent 60%),
                radial-gradient(circle at 80% 10%, rgba(175, 133, 255, 0.05) 0%, transparent 30%);
            filter: blur(100px);
            z-index: -1;
            animation: meshMove 30s infinite alternate ease-in-out;
        }}
        @keyframes slideUp {{ from {{ opacity: 0; transform: translateY(20px); }} to {{ opacity: 1; transform: translateY(0); }} }}
        .animate-up {{ animation: slideUp 0.6s cubic-bezier(0.16, 1, 0.3, 1) forwards; opacity: 0; }}
        @media (prefers-reduced-motion: reduce) {{ .animate-up {{ opacity: 1; }} }}
        
        .header-block {{ 
            background: var(--glass-bg); 
            backdrop-filter: blur(var(--blur)) saturate(200%);
            -webkit-backdrop-filter: blur(var(--blur)) saturate(200%);
            padding: 2.5rem 1rem 2.5rem; 
            text-align: center; 
            border-bottom-left-radius: 40px; 
            border-bottom-right-radius: 40px; 
            border-bottom: 0.5px solid var(--glass-border);
            box-shadow: 0 20px 60px rgba(0,0,0,0.35); 
            margin-bottom: 2rem; 
            position: relative; 
        }}
        .header-block h3 {{ color: #ffffff !important; font-weight: 800; text-shadow: 0 0 15px rgba(255,255,255,0.2); }}
        .header-block p {{ color: #ffffff !important; opacity: 0.9 !important; font-weight: 600; letter-spacing: 0.02em; }}
        
        .avatar-wrapper {{ 
            width: 84px; 
            height: 84px; 
            background: linear-gradient(135deg, var(--p), #ec4899); 
            color: white !important; 
            border-radius: 28px; 
            display: inline-flex; 
            align-items: center; 
            justify-content: center; 
            font-size: 36px; 
            font-weight: 800; 
            box-shadow: 0 15px 30px rgba(139, 92, 241, 0.4); 
            margin-bottom: 1rem; 
            transform: rotate(-5deg); 
            transition: transform 0.3s cubic-bezier(0.4, 0, 0.2, 1); 
        }}
        .avatar-wrapper:hover {{ transform: rotate(0deg) scale(1.05); }}
        
        .booking-container {{ max-width: 500px; margin: auto; padding: 0 1rem; }}
        .glass-card {{ 
            background: var(--glass-bg); 
            backdrop-filter: blur(var(--blur)) saturate(200%);
            -webkit-backdrop-filter: blur(var(--blur)) saturate(200%);
            border: 0.5px solid var(--glass-border);
            border-radius: 32px; 
            box-shadow: 0 25px 60px rgba(0, 0, 0, 0.4), inset 0 0.5px 1px rgba(255, 255, 255, 0.15);
            padding: 1.5rem; 
            margin-bottom: 1.5rem; 
        }}
        
        .input-modern {{ 
            background: rgba(255, 255, 255, 0.04) !important;
            border: 1px solid var(--glass-border); 
            border-radius: 12px; 
            padding: 12px 16px; 
            width: 100%; 
            transition: all 0.25s ease-in-out; 
            font-weight: 500; 
            color: #ffffff !important; 
            appearance: none; 
            font-size: 14px; 
            outline: none;
        }}
        .input-modern::placeholder {{ color: rgba(255, 255, 255, 0.45) !important; font-weight: 600; }}
        .input-modern:focus {{ 
            background: rgba(255, 255, 255, 0.08) !important;
            border-color: var(--accent-primary) !important; 
            box-shadow: 0 0 0 3px rgba(187, 134, 252, 0.2) !important; 
        }}
        
        .section-title {{ font-weight: 800; font-size: 1.1rem; margin-bottom: 1rem; display: flex; align-items: center; gap: 8px; color: #ffffff !important; letter-spacing: -0.01em; }}
        
        .date-scroll {{ display: flex; gap: 0.75rem; overflow-x: auto; padding-bottom: 0.5rem; scrollbar-width: none; -ms-overflow-style: none; margin: 0 -0.5rem; padding: 0 0.5rem; }}
        .date-scroll::-webkit-scrollbar {{ display: none; }}
        .date-card {{ 
            flex: 0 0 calc(25% - 0.5rem); 
            min-width: 75px; 
            background: rgba(255,255,255,0.08); 
            border: 1px solid transparent;
            border: 1px solid var(--glass-border); 
            border-radius: 24px; 
            padding: 1.2rem 0.5rem; 
            text-align: center; 
            cursor: pointer; 
            transition: all 0.25s cubic-bezier(0.4, 0, 0.2, 1); 
            user-select: none; 
            display: flex; 
            flex-direction: column; 
            gap: 6px; 
            color: #ffffff;
        }}
        .date-card .day-name {{ font-size: 0.8rem; font-weight: 700; text-transform: uppercase; color: rgba(255, 255, 255, 0.9); }}
        .date-card .day-num {{ font-size: 1.4rem; font-weight: 800; color: #ffffff; letter-spacing: -0.02em; }}
        .date-card.active {{ 
            background: linear-gradient(135deg, var(--p), #ec4899); 
            border-color: transparent; 
            transform: translateY(-4px); 
            box-shadow: 0 12px 24px rgba(139, 92, 241, 0.4); 
        }}
        .date-card.active .day-name, .date-card.active .day-num {{ color: white !important; opacity: 1 !important; }}
        
        .time-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(90px, 1fr)); gap: 0.75rem; }}
        .time-slot {{ 
            background: rgba(255,255,255,0.08); 
            border: 1px solid var(--glass-border); 
            border-radius: 16px; 
            padding: 1rem 0.5rem; 
            text-align: center; 
            cursor: pointer; 
            transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1); 
            font-weight: 700; 
            color: #ffffff; 
            user-select: none; 
            font-size: 1rem; 
        }}
        .time-hint {{
            color: rgba(255, 255, 255, 0.9) !important;
            font-weight: 600;
            font-size: 0.95rem;
            letter-spacing: 0.02em;
        }}
        .time-slot.active {{ 
            background: linear-gradient(135deg, var(--p), #ec4899); 
            color: white !important; 
            border-color: transparent; 
            transform: scale(1.05); 
            box-shadow: 0 10px 20px rgba(139, 92, 241, 0.35); 
        }}
        
        .btn-super {{ 
            background: linear-gradient(135deg, var(--accent-primary), var(--accent-pink)); 
            color: white !important; 
            border: none; 
            border-radius: 12px; 
            padding: 12px 24px; 
            font-size: 14px; 
            font-weight: 700; 
            width: 100%; 
            transition: all 0.25s ease-in-out; 
            box-shadow: 0 4px 15px rgba(187, 134, 252, 0.3); 
            margin-top: 1rem; 
        }}
        .btn-super:active {{ transform: translateY(1px); }}
        .btn-super:hover {{ transform: translateY(-2px); box-shadow: 0 8px 25px rgba(187, 134, 252, 0.5); }}
        .demo-calendar-row {{ display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 1rem;
            align-items: center; padding: .8rem 1rem; border-inline-start: 3px solid #bb86fc;
            background: rgba(187, 134, 252, .12); border-radius: .65rem; margin-bottom: .85rem; }}
        .demo-calendar-row strong, .demo-calendar-row span {{ display: block; overflow-wrap: anywhere; }}
        .demo-calendar-row time {{ font-variant-numeric: tabular-nums; }}
        .demo-signup {{ display: block; text-align: center; text-decoration: none; color: #180e24 !important; }}
        .demo-signup-note {{ text-align: center; margin-top: .5rem; }}
        
        .loader-overlay {{ position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: var(--bg); display: flex; justify-content: center; align-items: center; z-index: 9999; transition: opacity 0.5s ease; opacity: 1; pointer-events: none; }}
        .loader-overlay.hidden {{ opacity: 0; }}
        .spinner {{ width: 48px; height: 48px; border: 4px solid rgba(175, 133, 255, 0.18); border-left-color: var(--accent-primary); border-radius: 50%; animation: spin 1s linear infinite; }}
        @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
        
        .toast-msg {{
            position: fixed;
            bottom: max(1rem, env(safe-area-inset-bottom));
            left: 50%;
            width: max-content;
            max-width: min(32rem, calc(100% - 2rem));
            visibility: hidden;
            transform: translate(-50%, 120%);
            background: #166534;
            color: white;
            padding: 0.8rem 1.15rem;
            border-radius: 16px;
            text-align: center;
            font-weight: 600;
            box-shadow: 0 10px 30px rgba(34, 197, 94, 0.25);
            transition: transform 0.3s ease;
            z-index: 10000;
        }}
        .toast-msg.show {{ visibility: visible; transform: translate(-50%, 0); }}
        .toast-msg.error {{ background: #991b1b; box-shadow: 0 10px 30px rgba(239, 68, 68, 0.25); }}
        
        @media (max-width: 480px) {{ 
            .booking-container {{ padding: 0 10px; width: 100%; max-width: 100vw; overflow-x: hidden; }}
            .glass-card {{ border-radius: 24px; padding: 1.25rem 1rem; margin-bottom: 1rem; width: 100%; }}
            .header-block {{ padding: 2rem 1rem 1.5rem; border-bottom-left-radius: 24px; border-bottom-right-radius: 24px; margin-bottom: 1rem; width: 100%; }}
            .avatar-wrapper {{ width: 64px; height: 64px; font-size: 28px; border-radius: 20px; }}
            .btn-super {{ min-height: 48px; display: flex; align-items: center; justify-content: center; }}
            .input-modern {{ min-height: 44px; }}
        }}
    </style></head>
    <body>
        <div class="loader-overlay{' hidden' if confirmation else ''}" id="loader"><div class="spinner"></div></div>
        <div class="toast-msg" id="toastMsg" role="status" aria-live="polite"></div>
        
        <div class="header-block">
            <div class="avatar-wrapper animate-up" style="animation-delay: 0.1s;">{html.escape(biz.name[0].upper() if biz.name else 'S')}</div>
            <h3 class="fw-bold mb-1 animate-up" style="animation-delay: 0.2s; letter-spacing: -0.03em;">{heading}</h3>
            <p class="animate-up mb-0" style="animation-delay: 0.3s;">{intro}</p>
            {calendar_link}
        </div>
        
        <div class="booking-container">
            {confirmation}
            <form action="{booking_action}" method="post" id="bookingForm">
                <div class="glass-card animate-up" style="animation-delay: 0.4s;">
                    <h5 class="section-title"><i class="fas {icon_details} text-primary opacity-75"></i> {w_l['details']}</h5>
                    <div class="mb-3">
                        <select name="service" class="input-modern" aria-label="{html.escape(l['service_single'])}" required>
                            <option value="" disabled selected hidden>Оберіть {l['service_single'].lower()}...</option>
                            {s_opts}
                        </select>
                    </div>
                    <div>
                        <select name="master_id" class="input-modern" aria-label="{html.escape(l['master_single'])}">
                            <option value="">Будь-який {l['master_single'].lower()}</option>
                            {m_opts}
                        </select>
                    </div>
                </div>
                
                <div class="glass-card animate-up" style="animation-delay: 0.5s;">
                    <h5 class="section-title"><i class="fas fa-calendar-alt text-primary opacity-75"></i> {w_l['date']}</h5>
                    <div id="dateCards" class="date-scroll"></div>
                    <input type="hidden" name="date" id="selectedDate" required>
                </div>
                
                <div class="glass-card animate-up" style="animation-delay: 0.6s;">
                    <h5 class="section-title"><i class="fas fa-clock text-primary opacity-75"></i> {w_l['time']}</h5>
                    <div id="timeSlots" class="time-grid">
                        <div class="time-hint text-center w-100 py-3" style="grid-column: 1 / -1;">Спочатку оберіть дату</div>
                    </div>
                    <input type="hidden" name="time" id="selectedTime" required>
                </div>
                
                {contacts}
                
                {delivery_html}
                
                <div class="animate-up" style="animation-delay: 0.8s;">
                    <button type="submit" class="btn-super"><i class="fas fa-check-circle me-2"></i>{w_l['btn']}</button>
                </div> 
            </form>
        </div>
        
        <script>
            window.addEventListener('load', () => {{
                setTimeout(() => {{ document.getElementById('loader').classList.add('hidden'); }}, 200);
            }});

        const dateCardsContainer = document.getElementById('dateCards');
        const timeSlotsContainer = document.getElementById('timeSlots');
        const selectedDateInput = document.getElementById('selectedDate');
        const selectedTimeInput = document.getElementById('selectedTime');
        const serviceInput = document.querySelector('select[name="service"]');
        const masterInput = document.querySelector('select[name="master_id"]');
        const retailBooking = {'true' if biz.type == 'retail' else 'false'};
        const demoBooking = {'true' if demo else 'false'};
        let slotsRequest;
        const today = new Date();

        function generateDates() {{
            const startOffset = retailBooking ? 1 : 0;
            for (let i = startOffset; i < 30 + startOffset; i++) {{
                let d = new Date();
                d.setDate(today.getDate() + i);
                
                let dayNum = d.getDate();
                let monthNum = String(d.getMonth() + 1).padStart(2, '0'); 
                let yearNum = d.getFullYear();
                let dateString = `${{yearNum}}-${{monthNum}}-${{String(dayNum).padStart(2, '0')}}`;
                
                const card = document.createElement('button');
                card.type = 'button';
                card.className = 'date-card';
                card.dataset.bookingDay = String(i);
                card.dataset.bookingDate = dateString;
                card.setAttribute('data-i18n-ignore', '');
                card.setAttribute('aria-pressed', 'false');
                card.innerHTML = `<span class="day-name"></span><span class="day-num">${{dayNum}}</span>`;
                card.onclick = () => selectDate(card, dateString);
                dateCardsContainer.appendChild(card);
                if (demoBooking && i === 1) selectDate(card, dateString);
            }}
            updateDateLabels();
        }}

        function updateDateLabels() {{
            const locale = document.documentElement.lang;
            const relative = new Intl.RelativeTimeFormat(locale, {{ numeric: 'auto' }});
            const weekday = new Intl.DateTimeFormat(locale, {{ weekday: 'short' }});
            const fullDate = new Intl.DateTimeFormat(locale, {{ dateStyle: 'full' }});
            for (const card of dateCardsContainer.children) {{
                const offset = Number(card.dataset.bookingDay);
                const date = new Date(`${{card.dataset.bookingDate}}T12:00:00`);
                card.querySelector('.day-name').textContent = offset < 2 ? relative.format(offset, 'day') : weekday.format(date);
                card.setAttribute('aria-label', fullDate.format(date));
            }}
        }}

        function selectDate(element, dateStr) {{
            document.querySelectorAll('.date-card.active').forEach(el => {{
                el.classList.remove('active');
                el.setAttribute('aria-pressed', 'false');
            }});
            element.classList.add('active');
            element.setAttribute('aria-pressed', 'true');
            selectedDateInput.value = dateStr;
            generateTimes();
        }}

        function renderTimes(times, hint = '') {{
            timeSlotsContainer.replaceChildren();
            if (hint) {{
                const message = document.createElement('div');
                message.className = 'time-hint text-center w-100 py-3';
                message.style.gridColumn = '1 / -1';
                message.setAttribute('role', 'status');
                message.textContent = hint;
                timeSlotsContainer.appendChild(message);
                return;
            }}
            for (const timeStr of times) {{
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'time-slot';
                button.textContent = timeStr;
                button.setAttribute('aria-pressed', 'false');
                button.onclick = () => selectTime(button, timeStr);
                timeSlotsContainer.appendChild(button);
            }}
        }}

        function retailTimes(day) {{
            const current = new Date();
            const todayString = `${{current.getFullYear()}}-${{String(current.getMonth()+1).padStart(2, '0')}}-${{String(current.getDate()).padStart(2, '0')}}`;
            const times = [];
            for (let hour = 9; hour <= 19; hour++) {{
                for (const minute of [0, 30]) {{
                    if (day === todayString && hour * 60 + minute <= current.getHours() * 60 + current.getMinutes()) continue;
                    times.push(`${{String(hour).padStart(2, '0')}}:${{String(minute).padStart(2, '0')}}`);
                }}
            }}
            return times;
        }}

        async function generateTimes() {{
            slotsRequest?.abort();
            selectedTimeInput.value = '';
            const day = selectedDateInput.value;
            if (!day) {{
                renderTimes([], 'Спочатку оберіть дату');
                return;
            }}
            if (retailBooking) {{
                renderTimes(retailTimes(day));
                return;
            }}
            if (!serviceInput.value) {{
                renderTimes([], 'Спочатку оберіть послугу');
                return;
            }}
            const request = new AbortController();
            slotsRequest = request;
            const query = new URLSearchParams({{ day, service: serviceInput.value }});
            if (masterInput.value) query.set('master_id', masterInput.value);
            renderTimes([], 'Перевіряємо вільний час…');
            try {{
                const response = await fetch(`{slots_url}?${{query}}`, {{ signal: request.signal }});
                if (!response.ok) throw new Error('Availability request failed');
                const {{ times }} = await response.json();
                if (!request.signal.aborted) renderTimes(times, times.length ? '' : 'На цей день вільного часу немає. Оберіть іншу дату.');
            }} catch {{
                if (!request.signal.aborted) renderTimes([], 'Не вдалося перевірити час. Оберіть дату ще раз.');
            }}
        }}
        
        function selectTime(element, timeStr) {{
            document.querySelectorAll('.time-slot.active').forEach(el => {{
                el.classList.remove('active');
                el.setAttribute('aria-pressed', 'false');
            }});
            element.classList.add('active');
            element.setAttribute('aria-pressed', 'true');
            selectedTimeInput.value = timeStr;
        }}

            function showToast(msg, isError = false) {{
                const toast = document.getElementById('toastMsg'); 
                toast.innerText = msg;
                if(isError) toast.classList.add('error');
                toast.classList.add('show');
                setTimeout(() => toast.classList.remove('show', 'error'), 4000);
            }}

        generateDates();
        window.addEventListener('safeorbit:language-changed', updateDateLabels);
        serviceInput.addEventListener('change', generateTimes);
        masterInput.addEventListener('change', generateTimes);

        document.getElementById('bookingForm').addEventListener('submit', function(e) {{
            if(!selectedDateInput.value || !selectedTimeInput.value) {{ 
                e.preventDefault();
                    showToast('Будь ласка, оберіть дату та час візиту!', true);
            }}
        }});

        const urlParams = new URLSearchParams(window.location.search);
            if(!demoBooking && urlParams.get('msg') === 'success') showToast('✅ Ваш запис успішно створено! Чекаємо на вас.');
            if(urlParams.get('msg') === 'taken') showToast('⚠️ На жаль, цей час вже зайнятий. Оберіть інший.', true); 
        if(urlParams.get('msg') === 'past_time') showToast('⚠️ Цей час вже минув. Оберіть інший.', true); 
        if(urlParams.get('msg') === 'blocked') showToast('⛔ Вибачте, бронювання для вашого номера тимчасово недоступне.', true); 
        </script>
    </body></html>"""
    headers = {"X-Robots-Tag": "noindex"} if demo else None
    return HTMLResponse(content=protect_forms(html_content), headers=headers)


@router.get("/{business_id}/slots")
async def public_booking_slots(business_id: int, day: str, service: str, master_id: int | None = None,
                               db: AsyncSession = Depends(get_db)):
    business = await db.get(Business, business_id)
    if not business or not business.is_active or business.type == "retail":
        raise HTTPException(404, "Недоступний бізнес")
    selected_day = date_in_range(day)
    if selected_day is None:
        raise HTTPException(400, "Некоректна дата")
    if master_id is not None:
        master = await db.get(Master, master_id)
        if not master or master.business_id != business_id or not master.is_active:
            raise HTTPException(400, "Недоступний спеціаліст")

    services = (await db.scalars(select(Service).where(Service.business_id == business_id).order_by(Service.id))).all()
    selected = next((item for item in services if item.name == service), None)
    if not selected:
        raise HTTPException(400, "Недоступна послуга")

    midnight = datetime.combine(selected_day, clock_time.min)
    duration = timedelta(minutes=max(1, min(selected.duration or 90, 720)))
    slots = [midnight + timedelta(minutes=minute) for minute in range(9 * 60, 20 * 60, 30)]
    scope = None if master_id is None else [master_id]
    busy = await occupied(db, business_id, selected_day, scope, services)
    last_day = (slots[-1] + duration).date()
    if last_day != selected_day:
        busy.extend(await occupied(db, business_id, last_day, scope, services))
    current = now()
    return {"times": [slot.strftime("%H:%M") for slot in slots if slot > current and not any(
        slot < end and slot + duration > begin for _, begin, end in busy
    )]}


@router.post("/book/{business_id}")
async def process_public_booking(
    business_id: int,
    phone: str = Form(...),
    name: str = Form(...),
    date: str = Form(...),
    time: str = Form(...),
    service: str = Form(...),
    master_id: str = Form(None),
    delivery_address: str = Form(None),
    db: AsyncSession = Depends(get_db)
):
    biz = await db.get(Business, business_id)
    if not biz or not biz.is_active:
        return HTMLResponse("Недоступний бізнес", status_code=404)
    try:
        dt = datetime.strptime(f"{date} {time}", "%Y-%m-%d %H:%M")
        mid = int(master_id) if master_id else None
    except ValueError:
        return HTMLResponse("Некоректні дані", status_code=400)
    if not phone.strip() or len(phone) > 32 or not name.strip() or len(name) > 160:
        return HTMLResponse("Некоректні дані", status_code=400)
    if mid is not None:
        master_rec = await db.get(Master, mid)
        if not master_rec or master_rec.business_id != business_id or not master_rec.is_active:
            return HTMLResponse("Недоступний спеціаліст", status_code=400)
    if dt < datetime.now(UA_TZ).replace(tzinfo=None):
        return RedirectResponse(f"/widget/{business_id}?msg=past_time", status_code=303)

    srv = await db.scalar(select(Service).where(Service.name == service, Service.business_id == business_id).order_by(Service.id).limit(1))
    if not srv:
        return HTMLResponse("Недоступна послуга", status_code=400)
    duration = srv.duration if srv and srv.duration else 90
    cost = srv.price if srv else 0.0
    
    if await conflicts(db, business_id, dt, mid, service, duration=duration):
        return RedirectResponse(f"/widget/{business_id}?msg=taken", status_code=303)
    
    cust = (await db.execute(select(Customer).where(and_(Customer.phone_number == phone, Customer.business_id == business_id)))).scalar_one_or_none()
    if not cust:
        cust = Customer(business_id=business_id, phone_number=phone, name=name)
        db.add(cust); await db.flush()
    elif getattr(cust, 'is_blocked', False):
        return RedirectResponse(f"/widget/{business_id}?msg=blocked", status_code=303)
    
    app = Appointment(business_id=business_id, customer_id=cust.id, appointment_time=dt, service_type=service, cost=cost, delivery_address=delivery_address, source="widget", master_id=int(master_id) if master_id else None)
    db.add(app)
    await db.commit()
    
    biz = await db.get(Business, business_id)
    await send_new_appointment_notifications(biz, app, db)
    
    active_integrations = (await db.execute(select(Integration).where(and_(Integration.business_id == business_id, Integration.is_active == True)))).scalars().all()
    
    for integ in active_integrations:
        if integ.provider == "beauty_pro" and integ.token and integ.ext_id:
            result = await push_to_beauty_pro({
                "phone": phone, "name": name, "service": service, 
                "datetime": dt.isoformat(), "cost": cost
            }, integ.token, integ.ext_id, "https://api.beautyprosoftware.com/v1")
            if result:
                await log_action(db, business_id, None, "Синхронізація CRM", f"Віджет ({integ.name}): {result.get('msg', '')}")
                
        elif integ.provider == "cleverbox" and integ.token:
            result = await push_to_cleverbox({
                "phone": phone, "name": name, "service": service, 
                "datetime": dt.isoformat(), "cost": cost
            }, integ.token, integ.ext_id, "")
            if result:
                await log_action(db, business_id, None, "Синхронізація CRM", f"Віджет ({integ.name}): {result.get('msg', '')}")
                
        elif integ.provider == "integrica" and integ.token:
            result = await push_to_integrica({
                "phone": phone, "name": name, "service": service, 
                "datetime": dt.isoformat(), "cost": cost
            }, integ.token, integ.ext_id, "")
            if result:
                await log_action(db, business_id, None, "Синхронізація CRM", f"Віджет ({integ.name}): {result.get('msg', '')}")
                
        elif integ.provider == "luckyfit" and integ.token:
            result = await push_to_luckyfit({
                "phone": phone, "name": name, "service": service, 
                "datetime": dt.isoformat(), "cost": cost
            }, integ.token)
            if result:
                await log_action(db, business_id, None, "Синхронізація CRM", f"Віджет ({integ.name}): {result.get('msg', '')}")

        elif integ.provider == "uspacy" and integ.token and integ.ext_id:
            result = await push_to_uspacy({
                "phone": phone, "name": name, "service": service, 
                "datetime": dt.isoformat(), "cost": cost
            }, integ.token, integ.ext_id)
            if result:
                await log_action(db, business_id, None, "Синхронізація CRM", f"Віджет ({integ.name}): {result.get('msg', '')}")

    await db.commit()
    
    return RedirectResponse(f"/widget/{business_id}?msg=success", status_code=303)
    """Get services for widget"""
    services = (await db.execute(
        select(Service).where(Service.business_id == business_id)
    )).scalars().all()
    return {"services": [{"id": s.id, "name": s.name, "price": s.price} for s in services]}


@router.post("/api/chat")
async def widget_chat_api(data: dict, db: AsyncSession = Depends(get_db)):
    """Handle widget chat messages"""
    try:
        business_id = data.get('business_id')
        message = data.get('message', '')

        biz = await db.get(Business, business_id)
        if not biz or not biz.is_active:
            return {"response": "Бізнес не знайдено"}
        if not isinstance(message, str) or len(message) > 4000:
            return {"response": "Некоректне повідомлення"}

        # Simple intent detection
        msg_lower = message.lower()
        if any(w in msg_lower for w in ['запис', 'записатись', 'бронювання', 'booking']):
            return {"response": "З радістю допоможу вам зареєструвати візит! Оберіть сервіс та зручний час.", "action": "booking"}

        if any(w in msg_lower for w in ['ціна', 'вартість', 'скільки', 'price', 'cost']):
            services = (await db.execute(
                select(Service).where(Service.business_id == business_id).limit(5)
            )).scalars().all()
            svcs = ", ".join([f"{s.name} - {s.price} грн" for s in services])
            return {"response": f"Наші сервіси: {svcs}. Бажаєте зареєструвати візит на один із них?"}

        if any(w in msg_lower for w in ['графік', 'час', 'коли', 'hours', 'time']):
            if biz.working_hours:
                return {"response": f"Графік роботи: {biz.working_hours}"}
            return {"response": "Графік роботи не вказано. Перегляньте доступні дати у формі запису.", "action": "booking"}

        return {"response": "Можу показати ціни, графік або форму онлайн-запису."}

    except Exception as e:
        logger.error(f"Widget chat error: {e}")
        return {"response": "Вибачте, виникла помилка. Спробуйте пізніше."}


@router.post("/api/book")
async def widget_book_api(data: dict, db: AsyncSession = Depends(get_db)):
    """Handle widget booking"""
    try:
        business_id = data.get('business_id')
        service_id = int(data.get('service_id', 0))
        date_str = data.get('date')
        phone = data.get('phone', '').strip()

        if not phone or not date_str:
            return {"success": False, "error": "Будь ласка, вкажіть телефон та дату."}
        biz = await db.get(Business, business_id)
        service = await db.get(Service, service_id)
        if not biz or not biz.is_active or not service or service.business_id != business_id:
            return {"success": False, "error": "Послугу не знайдено"}
        if len(phone) > 32:
            return {"success": False, "error": "Некоректний номер телефону"}

        # Get or create customer
        customer = await db.scalar(
            select(Customer).where(and_(Customer.business_id == business_id, Customer.phone_number == phone))
        )
        if not customer:
            customer = Customer(business_id=business_id, phone_number=phone, name="Клієнт з віджета")
            db.add(customer)
            await db.flush()
            await db.refresh(customer)
        elif getattr(customer, 'is_blocked', False):
            return {"success": False, "error": "Вибачте, бронювання для вашого номера тимчасово недоступне."}

        # Get service and master
        service = await db.get(Service, service_id)
        if not service:
            return {"success": False, "error": "Послугу не знайдено"}

        # Find available master
        master = await db.scalar(
            select(Master).where(Master.business_id == business_id, Master.is_active == True).limit(1)
        )

        # Parse date and create appointment
        slot = data.get("time") or "14:00"
        appt_time = datetime.strptime(f"{date_str} {slot}", "%Y-%m-%d %H:%M")
        
        if appt_time < datetime.now(UA_TZ).replace(tzinfo=None):
            return {"success": False, "error": "Цей час вже минув."}
        if await conflicts(db, business_id, appt_time, master.id if master else None, service.name, duration=service.duration or 30):
            return {"success": False, "error": "Цей час уже зайнятий"}

        appt = Appointment(
            business_id=business_id,
            customer_id=customer.id,
            master_id=master.id if master else None,
            appointment_time=appt_time,
            service_type=service.name,
            cost=service.price,
            source="widget",
            status="confirmed"
        )
        db.add(appt)
        await db.commit()

        # Send notification to business owner if configured
        biz = await db.get(Business, business_id)
        if biz.telegram_notifications_enabled and biz.telegram_notification_chat_id and biz.telegram_token:
            async with httpx.AsyncClient() as client:
                await client.post(
                    f"https://api.telegram.org/bot{biz.telegram_token}/sendMessage",
                    json={
                        "chat_id": biz.telegram_notification_chat_id,
                        "text": f"🔔 Новий запис з сайту!\n📞 Тел: {phone}\n🛠 Послуга: {service.name}\n📅 Час: {appt_time.strftime('%d.%m %H:%M')}"
                    }
                )

        return {
            "success": True,
            "time": appt_time.strftime("%d.%m.%Y %H:%M"),
            "master": master.name if master else "Адміністратор"
        }

    except Exception as e:
        logger.error(f"Widget booking error: {e}")
        return {"success": False, "error": "Помилка при створенні запису."}
