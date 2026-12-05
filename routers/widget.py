import logging
from types import SimpleNamespace
from typing import Optional
from datetime import datetime, time as clock_time, timedelta
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import LABELS, UA_TZ
from database import get_db
from models import ActionLog, Appointment, Business, CampaignVisit, Customer, Master, Service, Integration
from models_platform import MarketplaceListing
from services import marketing_funnel
from services.demo_workspace import (
    DEMO_BOOKING_DAY, DEMO_BOOKING_ID, DEMO_BOOKING_PATH, DEMO_BOOKING_START,
    DEMO_BUSINESS_ID, DEMO_SESSION_KEY, demo_workspaces,
)
from services.integrations import (push_to_beauty_pro, push_to_cleverbox,
                                    push_to_integrica, push_to_luckyfit,
                                    push_to_uspacy)
from services.notifications import send_new_appointment_notifications
from services.marketplace import (booking_availability, booking_selection, conflicts, date_in_range,
                                  lock_calendar, now, occupied, services_and_team)
from utils.templates import render_template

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
                service_ids=request.query_params.get("service_ids", ""), day=request.query_params.get("day", ""),
                master_id=request.query_params.get("master_id", ""),
            )
    except HTTPException as exc:
        if exc.status_code != 410:
            raise
        return RedirectResponse(DEMO_BOOKING_START, status_code=303)


@router.get("/demo/slots")
async def demo_booking_slots(request: Request, day: str, service: str = "", master_id: int | None = None,
                             service_ids: str = ""):
    async with demo_workspaces.database(request.session.get(DEMO_SESSION_KEY), touch=True) as db:
        return await public_booking_slots(DEMO_BUSINESS_ID, day, service, master_id, db, service_ids)


@router.post("/demo/book")
async def create_demo_booking(
    request: Request, date: str = Form(...), time: str = Form(...), service: str = Form(""),
    master_id: str = Form(""), service_ids: str = Form(""), analytics_db: AsyncSession = Depends(get_db),
):
    async with demo_workspaces.database(request.session.get(DEMO_SESSION_KEY), touch=True, write=True) as db:
        try:
            specialist = int(master_id) if master_id else None
        except ValueError as exc:
            raise HTTPException(400, "Недоступний спеціаліст") from exc
        if service_ids:
            selected, slots, _ = await widget_availability(db, DEMO_BUSINESS_ID, date, service_ids, specialist)
            if time in slots:
                specialist = slots[time]
        else:
            slots = (await public_booking_slots(DEMO_BUSINESS_ID, date, service, specialist, db))["times"]
            services = (await db.scalars(select(Service).where(Service.business_id == DEMO_BUSINESS_ID).order_by(Service.id))).all()
            selected = booking_selection(services, service, names=True)
        if time not in slots or not selected:
            return booking_redirect(DEMO_BOOKING_PATH, "taken", service_ids, date, master_id)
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
            booked_service_ids=selected.ids, booked_duration=selected.duration,
        )
        db.add(appointment)
        await db.commit()
        request.session[DEMO_BOOKING_ID] = appointment.id
        request.session[DEMO_BOOKING_DAY] = appointment_time.date().isoformat()
    await marketing_funnel.record_step(request, analytics_db, CampaignVisit.demo_booked_at)
    return RedirectResponse(DEMO_BOOKING_PATH, status_code=303)


@router.get("/{business_id}")
async def public_booking_widget(business_id: int, service_ids: str = "", day: str = "", master_id: str = "",
                                db: AsyncSession = Depends(get_db)):
    return await render_booking_widget(business_id, db, service_ids=service_ids, day=day, master_id=master_id)


async def render_booking_widget(
    business_id: int, db: AsyncSession, *, demo: bool = False, booked_day: str | None = None,
    booking: tuple[Appointment, str | None] | None = None, service_ids: str = "", day: str = "", master_id: str = "",
):
    biz = await db.get(Business, business_id)
    if not biz or not biz.is_active: 
        return HTMLResponse("Бізнес не знайдено або заблоковано", status_code=404)
    
    services, masters, mapping = await services_and_team(db, business_id)
    if masters and biz.type != "retail":
        eligible = set().union(*mapping.values())
        services = [service for service in services if service.id in eligible]
    
    today = now().date()
    retail = biz.type == "retail"
    dates = [today + timedelta(days=offset) for offset in range(int(retail), 30 + int(retail))]
    selected_day = date_in_range(day)
    if selected_day not in dates:
        selected_day = today + timedelta(days=int(demo or retail))
    selected = booking_selection(services, service_ids) if service_ids and not retail else None
    chosen_master = next((person.id for person in masters if str(person.id) == master_id), 0)
    calendar_url = "/admin"
    if booking:
        booked_day = booking[0].appointment_time.date().isoformat()
    if booked_day:
        calendar_url += f"?day={booked_day}#day-agenda"

    content = render_template(
        "platform/widget-booking.html", business=biz, services=services, masters=masters, mapping=mapping,
        date_rows=dates, day=selected_day.isoformat(), selected=selected, chosen_master=chosen_master,
        heading="Демо онлайн-запису" if demo else biz.name, retail=retail, demo=demo,
        action=f"{DEMO_BOOKING_PATH}/book" if demo else f"/widget/book/{business_id}",
        slots_url=f"{DEMO_BOOKING_PATH}/slots" if demo else f"/widget/{business_id}/slots",
        calendar_url=calendar_url, booked_day=booked_day, booking=booking,
        booking_labels=LABELS.get(biz.type, LABELS["generic"]),
    )
    return HTMLResponse(content, headers={"X-Robots-Tag": "noindex"} if demo else None)


@router.get("/{business_id}/slots")
async def public_booking_slots(business_id: int, day: str, service: str = "", master_id: int | None = None,
                               db: AsyncSession = Depends(get_db), service_ids: str = ""):
    business = await db.get(Business, business_id)
    if not business or not business.is_active or business.type == "retail":
        raise HTTPException(404, "Недоступний бізнес")
    if service_ids:
        _, slots, dates = await widget_availability(db, business_id, day, service_ids, master_id, whole_range=True)
        return {"times": sorted(slots), "dates": dates}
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


async def widget_availability(db, business_id, day, service_ids, master_id, *, whole_range=False):
    today = now().date()
    selected_day = date_in_range(day)
    if not selected_day or selected_day >= today + timedelta(days=30):
        raise HTTPException(400, "Некоректна дата")
    services, team, mapping = await services_and_team(db, business_id)
    selection = booking_selection(services, service_ids)
    if not selection:
        raise HTTPException(400, "Недоступна комбінація послуг")
    listing = await db.get(MarketplaceListing, business_id)
    if not listing:
        listing = SimpleNamespace(open_days="0123456", opens="09:00", closes="20:00")
    if master_id and all(person.id != master_id for person in team):
        raise HTTPException(400, "Недоступний спеціаліст")
    if not team:
        team = [SimpleNamespace(id=None, working_hours=None)]
        mapping = {None: set(selection.ids)}
    specialists = [person for person in team if (not master_id or person.id == master_id)
                   and set(selection.ids) <= mapping[person.id]]
    times, dates = await booking_availability(db, business_id, listing, specialists, selection, selected_day, services,
                                              interval=30, days=30 if whole_range else 1,
                                              start_day=today if whole_range else selected_day)
    return selection, times, dates


def booking_redirect(path, message, service_ids="", day="", master_id=""):
    query = {"msg": message}
    if service_ids:
        query.update(service_ids=service_ids, day=day, master_id=master_id or "")
    return RedirectResponse(path + "?" + urlencode(query), status_code=303)


@router.post("/book/{business_id}")
async def process_public_booking(
    business_id: int,
    phone: str = Form(...),
    name: str = Form(...),
    date: str = Form(...),
    time: str = Form(...),
    service: str = Form(""),
    service_ids: str = Form(""),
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
        return booking_redirect(f"/widget/{business_id}", "past_time", service_ids, date, master_id)

    if service_ids and biz.type != "retail":
        await lock_calendar(db, business_id)
        selection, slots, _ = await widget_availability(db, business_id, date, service_ids, mid)
        if time not in slots:
            return booking_redirect(f"/widget/{business_id}", "taken", service_ids, date, master_id)
        mid = slots[time]
    else:
        services = (await db.scalars(select(Service).where(Service.business_id == business_id).order_by(Service.id))).all()
        selection = booking_selection(services, service, names=True)
        if not selection:
            return HTMLResponse("Недоступна послуга", status_code=400)
        if await conflicts(db, business_id, dt, mid, service, duration=selection.duration):
            return RedirectResponse(f"/widget/{business_id}?msg=taken", status_code=303)
    service, cost = selection.name, selection.price
    
    cust = (await db.execute(select(Customer).where(and_(Customer.phone_number == phone, Customer.business_id == business_id)))).scalar_one_or_none()
    if not cust:
        cust = Customer(business_id=business_id, phone_number=phone, name=name)
        db.add(cust); await db.flush()
    elif getattr(cust, 'is_blocked', False):
        return booking_redirect(f"/widget/{business_id}", "blocked", service_ids, date, master_id)
    
    app = Appointment(business_id=business_id, customer_id=cust.id, appointment_time=dt, service_type=service, cost=cost,
                      delivery_address=delivery_address, source="widget", master_id=mid,
                      booked_service_ids=selection.ids, booked_duration=selection.duration)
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
