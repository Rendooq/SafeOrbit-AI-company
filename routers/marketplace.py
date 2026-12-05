"""Public directory and authenticated customer booking."""
import io
import hmac
import re
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from database import get_db
from config import SECRET_KEY
from dependencies import can_access_workspace, get_current_user
from models import ActionLog, Appointment, Business, Customer, Master, Service
from models_platform import (MarketplaceClient, MarketplaceFavorite, MarketplaceListing, MarketplaceListingCategory,
                             MarketplaceMasterPhoto, MarketplacePhoto, MarketplaceReview, MarketplaceVisit, MarketplaceVoucher)
from routers.workspace import redirect, shell, uploaded, workspace_user
from services.workspace_tools import ToolError
from services import marketplace as calendar
from services.marketplace import CATEGORIES
from services.notifications import send_new_appointment_notifications
from services import phone_auth
from services import marketplace_vouchers as vouchers
from services.workspace_catalog import allowed_modules
from utils.auth import AttemptLimiter, dummy_password_hash
from utils.security import hash_password, verify_password


router = APIRouter()
PREFIX = "/maistry"
CLIENT = "marketplace_client_id"
CLIENT_PASSWORD_TAG = "marketplace_password_tag"
VERIFIED_CLIENT = "marketplace_phone_verified"
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")
LOGIN_LIMIT = AttemptLimiter(limit=12, window=300)
SIGNUP_LIMIT = AttemptLimiter(limit=8, window=600)
BOOK_LIMIT = AttemptLimiter(limit=12, window=120)
STATUSES = {"confirmed": "Підтверджено", "completed": "Відбувся", "cancelled": "Скасовано", "no_show": "Не відбувся"}


def ip(request):
    return request.client.host if request.client else "unknown"


async def current_client(request, db):
    uid = request.session.get(CLIENT)
    tag = request.session.get(CLIENT_PASSWORD_TAG)
    client = await db.get(MarketplaceClient, uid) if type(uid) is int and isinstance(tag, str) else None
    return client if client and hmac.compare_digest(tag, password_tag(client)) else None


def password_tag(client):
    return hmac.digest(SECRET_KEY.encode(), f"marketplace:{client.id}:{client.password}".encode(), "sha256").hex()


async def get_listing(db, business_id):
    found = (await db.execute(select(Business, MarketplaceListing).join(
        MarketplaceListing, MarketplaceListing.business_id == Business.id
    ).where(Business.id == business_id, Business.is_active.is_(True), MarketplaceListing.published.is_(True)))).first()
    if not found:
        raise HTTPException(404, "Профіль закладу недоступний.")
    return found


def can_manage_listing(user):
    return can_access_workspace(user) and "directory" in allowed_modules(user.business)


async def listing_user(user=Depends(workspace_user)):
    if not can_manage_listing(user):
        raise HTTPException(404)
    return user


@router.get(PREFIX)
async def directory(request: Request, city: str = "", q: str = "", max_price: str = "", day: str = "",
                    category: str = "", sort: str = "", saved: bool = False, page: int = 1,
                    user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    city, q, page = city.strip()[:100], q.strip()[:100], max(1, min(page, 1000))
    if max_price and not re.fullmatch(r"[0-9]{1,6}", max_price):
        raise HTTPException(422, "Вкажіть коректну максимальну ціну.")
    max_price = int(max_price or "0")
    category = category if category in CATEGORIES else ""
    client = await current_client(request, db)
    if saved and not client:
        return redirect(PREFIX + "/login")
    favorites = set((await db.scalars(select(MarketplaceFavorite.business_id)
        .where(MarketplaceFavorite.client_id == client.id))).all()) if client else set()
    qfold = q.casefold()
    selected_day = calendar.date_in_range(day) if day else None
    if day and not selected_day:
        raise HTTPException(422, "Виберіть дату в межах наступних 60 днів.")
    statement = calendar.published_listings()
    columns = statement.selected_columns
    # SQLite's LOWER handles only ASCII. Normalize the short searchable strings in Python.
    if max_price > 0:
        statement = statement.where(columns.price <= max_price)
    if category:
        assigned = exists().where(MarketplaceListingCategory.business_id == Business.id)
        matching = exists().where(MarketplaceListingCategory.business_id == Business.id,
                                   MarketplaceListingCategory.category == category)
        inferred = (Business.type == {"barber": "barbershop", "spa": "spa"}.get(category, "")
                    ) & ~assigned
        statement = statement.where(matching | inferred)
    if saved:
        statement = statement.where(Business.id.in_(favorites))
    if sort == "rating":
        statement = statement.order_by(func.coalesce(columns.rating, 0).desc(), func.coalesce(columns.review_count, 0).desc())
    elif sort == "price":
        statement = statement.order_by(columns.price.asc().nulls_last())
    iter_rows = await db.stream(statement.order_by(Business.name, Business.id))
    results, skipped = [], 0
    async for row in iter_rows:
        if city and city.casefold() not in row.city.casefold():
            continue
        services = team = mapping = None
        if qfold or selected_day:
            services, team, mapping = await calendar.services_and_team(db, row.id)
        if qfold and not any(qfold in value.casefold() for value in
                            [row.name, row.description, *[s.name for s in services], *[m.name for m in team]]):
            continue
        if selected_day:
            listing = await db.get(MarketplaceListing, row.id)
            suitable = [s for s in services if (not max_price or s.price <= max_price)]
            if qfold and any(qfold in s.name.casefold() for s in suitable):
                suitable = [s for s in suitable if qfold in s.name.casefold()]
            eligibles = [m for m in team if qfold in m.name.casefold()] if qfold else team
            eligibles = eligibles or team
            busy = await calendar.occupied(db, row.id, selected_day, [m.id for m in eligibles], services)
            if not any(s.id in mapping[m.id] and calendar.free_slots(listing, m, s, selected_day, busy)
                       for m in eligibles for s in suitable):
                continue
        if skipped < (page - 1) * 18:
            skipped += 1
            continue
        results.append(row)
        if len(results) >= 19:
            break
    await iter_rows.close()
    previews = await calendar.service_previews(db, [row.id for row in results[:18]], max_price)
    today = calendar.now().date()
    filters = {"city": city, "q": q, "max_price": max_price or "", "day": day, "sort": sort, "saved": "true" if saved else "false"}
    return shell("directory", results=results[:18], client=client, city=city, q=q, category=category, sort=sort, saved=saved,
                 favorites=favorites, categories=CATEGORIES, day=day, max_price=max_price, page=page, next_page=len(results) > 18,
                 service_previews=previews, today=today.isoformat(), max_day=(today + timedelta(days=60)).isoformat(),
                 search=urlencode({**filters, "category": category}), category_search=urlencode(filters),
                 filtered=bool(city or q or max_price or day or category or saved), can_publish_listing=can_manage_listing(user))


@router.post(PREFIX + "/zaklad/{business_id}/favorite")
async def change_favorite(business_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    client = await current_client(request, db)
    if not client:
        return redirect(PREFIX + "/login")
    await get_listing(db, business_id)
    form = await request.form()
    choice = form.get("favorite")
    if choice not in {"yes", "no"}:
        raise HTTPException(422)
    identifiers = (client.id, business_id)
    favorite = await db.get(MarketplaceFavorite, identifiers)
    if choice == "yes" and not favorite:
        db.add(MarketplaceFavorite(client_id=client.id, business_id=business_id))
    if choice == "no" and favorite:
        await db.delete(favorite)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
    filters = {field: str(form.get(field, ""))[:100] for field in ("q", "city", "day", "max_price", "category", "sort", "saved", "page")}
    if form.get("return_to") == "profile":
        return redirect(PREFIX + f"/zaklad/{business_id}")
    return redirect(PREFIX + "?" + urlencode({field: value for field, value in filters.items() if value}) + f"#shop-{business_id}")


async def shop_page(business_id, request, db, *, day="", service_id=0, service_ids="", master_id=0, visit_id=0,
                    profile_id=0, error="", status=200, booking=False, hour="", moving=None):
    business, listing = await get_listing(db, business_id)
    client = await current_client(request, db)
    services, full_team, mapping = await calendar.services_and_team(db, business_id)
    profile = next((person for person in full_team if person.id == profile_id), None)
    if profile_id and not profile:
        raise HTTPException(404, "Профіль майстра недоступний.")
    team = [profile] if profile else full_team
    if profile:
        master_id = profile.id

    bookable = set().union(*(mapping[person.id] for person in team))
    offerings = [item for item in services if item.id in bookable]
    selected = visit_selection(offerings, service_ids or service_id, moving)
    specialist = next((m for m in team if m.id == master_id), None)
    today = calendar.now().date()
    chosen_day = (calendar.date_in_range(day) if day else today) or today
    times, date_options, wallet = [], None, []
    if selected:
        eligible = eligible_team(team, mapping, selected, master_id)
        slots, date_options = await catalog_slots(db, listing, eligible, selected, chosen_day, services, moving=moving)
        times = sorted(slots)
        wallet = await booking_wallet(db, client, business_id, chosen_day, selected, visit_id)

    review_scope = [Appointment.business_id == business.id, Appointment.status == "completed"]
    if profile:
        review_scope.append(Appointment.master_id == profile.id)
    rating, review_count = (await db.execute(
        select(func.avg(MarketplaceReview.rating), func.count(MarketplaceReview.appointment_id))
        .join(Appointment, Appointment.id == MarketplaceReview.appointment_id).where(*review_scope))).one()
    reviews = (await db.execute(select(MarketplaceReview, MarketplaceClient.name, Master.name, Appointment.service_type)
        .join(Appointment, Appointment.id == MarketplaceReview.appointment_id)
        .join(MarketplaceVisit, MarketplaceVisit.appointment_id == Appointment.id)
        .join(MarketplaceClient, MarketplaceClient.id == MarketplaceVisit.client_id)
        .outerjoin(Master, (Master.id == Appointment.master_id) & (Master.business_id == Appointment.business_id))
        .where(*review_scope).order_by(MarketplaceReview.created_at.desc(), MarketplaceReview.appointment_id.desc()).limit(30))).all()
    photos = [] if profile else (await db.execute(select(MarketplacePhoto.id, MarketplacePhoto.caption)
        .where(MarketplacePhoto.business_id == business_id).order_by(MarketplacePhoto.id))).all()
    portraits = set((await db.scalars(select(MarketplaceMasterPhoto.master_id)
                    .where(MarketplaceMasterPhoto.master_id.in_([person.id for person in team])))).all())
    booking_team = [m for m in team if mapping[m.id]]
    booking_path = PREFIX + f"/zaklad/{business_id}"
    if visit_id:
        booking_path = PREFIX + f"/visits/{visit_id}/move"
    elif profile:
        booking_path += f"/master/{profile.id}"
    show_booking = booking or bool(visit_id) or selected is not None or bool(service_ids)
    valid_hour = hour if hour in times else ""
    filters = {"book": 1, "service_ids": ",".join(map(str, selected.ids)) if selected else "", "master_id": master_id}
    dates = [today + timedelta(days=offset) for offset in range(61)]
    query = urlencode({**filters, "day": chosen_day.isoformat(), "hour": valid_hour})
    favorite = bool(client and not show_booking and await db.get(MarketplaceFavorite, (client.id, business.id)))
    return shell("shop", status=status, error=error, client=client, business=business, listing=listing,
                 services=offerings, team=team, booking_team=booking_team, selected=selected, profile=profile, mapping=mapping,
                 portraits=portraits, rating=rating, review_count=review_count, reviews=reviews, photos=photos,
                 wallet=wallet, day=chosen_day.isoformat(), dates=dates, chosen_hour=valid_hour, favorite=favorite,
                 open_dates=date_options, fixed_selection=bool(moving),
                 weekdays=DAYS, show_booking=show_booking, specialist=specialist, today=today,
                 master_id=master_id, slots=times, visit_id=visit_id, booking_path=booking_path, back=booking_path + "?" + query)


@router.get(PREFIX + "/zaklad/{business_id}")
async def shop(business_id: int, request: Request, day: str = "", service_id: int = 0, master_id: int = 0,
               book: bool = False, hour: str = "", service_ids: str = "", db: AsyncSession = Depends(get_db)):
    return await shop_page(business_id, request, db, day=day, service_id=service_id, service_ids=service_ids,
                           master_id=master_id, booking=book, hour=hour)


@router.get(PREFIX + "/zaklad/{business_id}/master/{profile_id}")
async def master_profile(business_id: int, profile_id: int, request: Request, day: str = "", service_id: int = 0,
                         book: bool = False, hour: str = "", service_ids: str = "", db: AsyncSession = Depends(get_db)):
    if profile_id < 1:
        raise HTTPException(404)
    return await shop_page(business_id, request, db, day=day, service_id=service_id, service_ids=service_ids,
                           profile_id=profile_id, booking=book, hour=hour)


def visit_selection(services, values, moving=None):
    if not moving:
        return calendar.booking_selection(services, values)
    if moving.booked_service_ids:
        selection = calendar.booking_selection(services, ",".join(map(str, moving.booked_service_ids)))
    else:
        selection = calendar.booking_selection(services, moving.service_type, names=True)
    if selection:
        return calendar.BookingSelection(selection.services, moving.booked_duration or selection.duration, moving.cost)
    return None


def eligible_team(team, mapping, selection, master_id):
    ids = set(selection.ids)
    return [person for person in team if (not master_id or person.id == master_id) and ids <= mapping[person.id]]


async def catalog_slots(db, listing, team, selection, day, services, *, moving=None, whole_range=True):
    times, dates = await calendar.booking_availability(
        db, listing.business_id, listing, team, selection, day, services,
        days=61 if whole_range else 1, start_day=calendar.now().date() if whole_range else day,
        exclude=moving.id if moving else None,
    )
    if moving:
        expires = await db.scalar(select(MarketplaceVoucher.expires_on).where(MarketplaceVoucher.appointment_id == moving.id))
        if expires:
            dates = [value for value in dates if value <= expires.isoformat()]
            if day > expires:
                times = {}
    return times, dates


async def booking_wallet(db, client, business_id, day, selection, visit_id):
    if not client or visit_id or selection.price <= 0:
        return []
    available = (await db.scalars(vouchers.available_vouchers(client.id, business_id, day))).all()
    return [(item, vouchers.net_price(selection.price, item)) for item in available]


@router.get(PREFIX + "/zaklad/{business_id}/availability")
@router.get(PREFIX + "/zaklad/{business_id}/master/{profile_id}/availability")
async def shop_availability(business_id: int, request: Request, day: str, service_ids: str, master_id: int = 0,
                            profile_id: int = 0, db: AsyncSession = Depends(get_db)):
    return await availability_payload(db, request, business_id, day, service_ids, profile_id or master_id)


async def availability_payload(db, request, business_id, day, service_ids, master_id, moving=None):
    _, listing = await get_listing(db, business_id)
    services, team, mapping = await calendar.services_and_team(db, business_id)
    selected = visit_selection(services, service_ids, moving)
    chosen_day = calendar.date_in_range(day)
    if not selected or not chosen_day:
        raise HTTPException(422, "Недоступна комбінація послуг або дата.")
    eligible = eligible_team(team, mapping, selected, master_id)
    slots, dates = await catalog_slots(db, listing, eligible, selected, chosen_day, services, moving=moving)
    wallet = await booking_wallet(db, await current_client(request, db), business_id, chosen_day, selected, moving)
    return {"times": sorted(slots), "dates": dates, "wallet": [
        {"id": item.id, "title": item.title, "price": price} for item, price in wallet
    ]}


@router.get(PREFIX + "/zaklad/{business_id}/master/{profile_id}/photo")
async def master_photo(business_id: int, profile_id: int, db: AsyncSession = Depends(get_db)):
    data = await db.scalar(select(MarketplaceMasterPhoto.content).join(Master, Master.id == MarketplaceMasterPhoto.master_id)
        .join(Business, Business.id == Master.business_id).join(MarketplaceListing, MarketplaceListing.business_id == Business.id)
        .where(Master.id == profile_id, Master.business_id == business_id, Master.is_active.is_(True),
               Business.is_active.is_(True), MarketplaceListing.published.is_(True)))
    if not data:
        raise HTTPException(404)
    return Response(data, media_type="image/jpeg")


def local_next(value):
    if value.startswith(PREFIX + "/zaklad/") and re.fullmatch(r"/[a-z/0-9]+(?:\?[A-Za-z0-9_=%&+.-]*)?", value) and len(value) < 350:
        return value
    return PREFIX + "/account"


@router.get(PREFIX + "/login")
async def login(next: str = ""):
    return shell("client-auth", mode="login", next=local_next(next))


def finish_client_login(request, client, next_url, verified):
    request.session[CLIENT] = client.id
    request.session[CLIENT_PASSWORD_TAG] = password_tag(client)
    request.session[VERIFIED_CLIENT] = verified
    phone_auth.clear(request, phone_auth.SIGNUP_CUSTOMER, phone_auth.SIGNIN_CUSTOMER)
    return redirect(local_next(next_url))


@router.post(PREFIX + "/login")
async def login_post(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    phone = calendar.normalize_phone(str(form.get("phone", ""))[:40])
    next_url = local_next(str(form.get("next", "")))
    password = str(form.get("password", ""))
    if not LOGIN_LIMIT.allow("ip:" + ip(request)) or not LOGIN_LIMIT.allow("phone:" + phone):
        return shell("client-auth", status=429, mode="login", next=next_url, error="Забагато спроб. Спробуйте пізніше.")
    client = await db.scalar(select(MarketplaceClient).where(MarketplaceClient.phone == phone))
    encoded = client.password if client else await run_in_threadpool(dummy_password_hash)
    valid = len(password) <= 1024 and await run_in_threadpool(verify_password, password, encoded)
    if not client or not valid:
        return shell("client-auth", status=401, mode="login", next=next_url, error="Телефон або пароль не збігаються.")
    if not phone_auth.enabled():
        return finish_client_login(request, client, next_url, verified=False)
    identity = client.id
    await db.rollback()
    try:
        await phone_auth.issue(request, db, phone_auth.SIGNIN_CUSTOMER, phone, identity=identity, destination=next_url)
    except phone_auth.ChallengeError as error:
        return shell("client-auth", status=error.status, mode="login", next=next_url, error=str(error))
    request.session.pop(CLIENT, None)
    request.session.pop(CLIENT_PASSWORD_TAG, None)
    request.session.pop(VERIFIED_CLIENT, None)
    return redirect(PREFIX + "/login/verify")


@router.get(PREFIX + "/login/verify")
async def verify_login(request: Request):
    challenge = phone_auth.pending(request, phone_auth.SIGNIN_CUSTOMER)
    if not challenge:
        return redirect(PREFIX + "/login")
    return shell("client-auth", mode="login-verify", next=challenge["destination"])


@router.post(PREFIX + "/login/verify")
async def verify_login_post(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    try:
        challenge = await phone_auth.consume(request, db, phone_auth.SIGNIN_CUSTOMER, str(form.get("code", "")).strip())
    except phone_auth.ChallengeError as error:
        pending = phone_auth.pending(request, phone_auth.SIGNIN_CUSTOMER)
        return shell("client-auth", status=error.status, mode="login-verify",
                     next=pending["destination"] if pending else PREFIX + "/account", error=str(error))
    client = await db.get(MarketplaceClient, challenge["identity"])
    if not client or client.phone != challenge["phone"]:
        return redirect(PREFIX + "/login")
    return finish_client_login(request, client, challenge["destination"], verified=True)


@router.get(PREFIX + "/register")
async def register(next: str = ""):
    return shell("client-auth", mode="register", next=local_next(next), sms=phone_auth.enabled())


@router.post(PREFIX + "/register")
async def send_code(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    phone = str(form.get("phone", ""))[:40]
    next_url = local_next(str(form.get("next", "")))
    if not phone_auth.enabled():
        if not SIGNUP_LIMIT.allow(ip(request)):
            return shell("client-auth", status=429, mode="register", next=next_url, error="Забагато спроб. Спробуйте пізніше.")
        name = str(form.get("name", "")).strip()
        password = str(form.get("password", ""))
        normalized = calendar.normalize_phone(phone)
        if not normalized or not 1 <= len(name) <= 120 or not 8 <= len(password) <= 1024:
            return shell("client-auth", status=422, mode="register", next=next_url, phone=phone, name=name,
                         error="Перевірте номер телефону, ім’я й пароль (від 8 символів).")
        return await create_client(request, db, normalized, name, password, next_url, verified=False)
    try:
        await phone_auth.issue(request, db, phone_auth.SIGNUP_CUSTOMER, phone, destination=next_url)
    except phone_auth.ChallengeError as error:
        return shell("client-auth", status=error.status, mode="register", next=next_url,
                     sms=phone_auth.enabled(), error=str(error))
    return redirect(PREFIX + "/verify")


@router.get(PREFIX + "/verify")
async def verify(request: Request):
    challenge = phone_auth.pending(request, phone_auth.SIGNUP_CUSTOMER)
    if not challenge:
        return redirect(PREFIX + "/register")
    return shell("client-auth", mode="verify", next=challenge["destination"])


@router.post(PREFIX + "/verify")
async def verify_post(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    challenge = phone_auth.pending(request, phone_auth.SIGNUP_CUSTOMER)
    if not challenge:
        return redirect(PREFIX + "/register")
    next_url = challenge["destination"]
    code, name, password = (str(form.get(field, "")).strip() if field != "password" else str(form.get(field, ""))
                            for field in ("code", "name", "password"))
    if not 1 <= len(name) <= 120 or not 8 <= len(password) <= 1024:
        return shell("client-auth", status=422, mode="verify", next=next_url, error="Перевірте ім’я та пароль.")
    try:
        await phone_auth.consume(request, db, phone_auth.SIGNUP_CUSTOMER, code)
    except phone_auth.ChallengeError as error:
        return shell("client-auth", status=error.status, mode="verify", next=next_url, error=str(error))
    return await create_client(request, db, challenge["phone"], name, password, next_url, verified=True)


async def create_client(request, db, phone, name, password, next_url, *, verified):
    client = await db.scalar(select(MarketplaceClient).where(MarketplaceClient.phone == phone))
    if client:
        return shell("client-auth", mode="login", next=next_url, error="Цей номер уже має акаунт. Увійдіть із паролем.")
    hashed = await run_in_threadpool(hash_password, password)
    client = MarketplaceClient(phone=phone, name=name, password=hashed)
    db.add(client)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return shell("client-auth", mode="login", next=next_url, error="Цей номер уже має акаунт. Увійдіть із паролем.")
    return finish_client_login(request, client, next_url, verified)


@router.post(PREFIX + "/logout")
async def logout(request: Request):
    request.session.pop(CLIENT, None)
    request.session.pop(CLIENT_PASSWORD_TAG, None)
    request.session.pop(VERIFIED_CLIENT, None)
    phone_auth.clear(request, phone_auth.SIGNIN_CUSTOMER, phone_auth.SIGNUP_CUSTOMER)
    return redirect(PREFIX)


async def owned_visit(db, client, appointment_id):
    if not client:
        raise HTTPException(401, "Увійдіть до свого кабінету.")
    result = (await db.execute(select(Appointment, MarketplaceVisit).join(
        MarketplaceVisit, MarketplaceVisit.appointment_id == Appointment.id
    ).where(Appointment.id == appointment_id, MarketplaceVisit.client_id == client.id))).first()
    if not result:
        raise HTTPException(404)
    return result


@router.post(PREFIX + "/zaklad/{business_id}/book")
async def book(business_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    client = await current_client(request, db)
    if not client:
        return redirect(PREFIX + "/login")
    if not BOOK_LIMIT.allow(str(client.id)):
        raise HTTPException(429)
    form = await request.form()
    day, hour = str(form.get("day", "")), str(form.get("hour", ""))
    chosen_day = calendar.date_in_range(day)
    service_ids = str(form.get("service_ids") or form.get("service_id") or "")
    try:
        master_id, visit_id = (int(form.get(field) or "0") for field in ("master_id", "visit_id"))
        voucher_id = int(form.get("voucher_id") or "0")
        start = datetime.combine(chosen_day, time.fromisoformat(hour)) if chosen_day and re.fullmatch(r"\d\d:\d\d", hour) else None
    except (TypeError, ValueError):
        raise HTTPException(422, "Перевірте дату, час, майстра й послугу.")
    await calendar.lock_calendar(db, business_id)
    business, listing = await get_listing(db, business_id)
    services, team, mapping = await calendar.services_and_team(db, business_id)
    appointment, _ = (await owned_visit(db, client, visit_id)) if visit_id else (None, None)
    if appointment and (appointment.business_id != business_id or appointment.status != "confirmed" or appointment.appointment_time <= calendar.now()):
        raise HTTPException(409, "Цей візит уже не можна перенести.")
    service = visit_selection(services, service_ids, appointment)
    if not service or not start:
        raise HTTPException(422, "Ця комбінація послуг, часу й майстра недоступна.")
    eligible = eligible_team(team, mapping, service, master_id)
    if not eligible:
        raise HTTPException(422, "Ця комбінація послуг, часу й майстра недоступна.")
    slots, _ = await catalog_slots(db, listing, eligible, service, chosen_day, services, moving=appointment, whole_range=False)
    if hour not in slots:
        return await shop_page(business_id, request, db, day=day, service_ids=service_ids, master_id=master_id, visit_id=visit_id,
                               moving=appointment, error="Цей час уже зайнято. Оберіть інший слот.", status=409)
    master_id = slots[hour]
    voucher = None
    if not appointment and voucher_id:
        voucher = await db.scalar(vouchers.available_vouchers(client.id, business_id, chosen_day)
                                  .where(MarketplaceVoucher.id == voucher_id))
        if not voucher or service.price <= 0:
            return await shop_page(business_id, request, db, day=day, service_ids=service_ids, master_id=master_id,
                                   error="Цей ваучер зараз недоступний. Оновіть вибір.", status=409)
    customer = await appointment_customer(db, business_id, client, request.session.get(VERIFIED_CLIENT) is True)
    price = vouchers.net_price(service.price, voucher) if voucher else service.price
    if not appointment:
        appointment = Appointment(business_id=business_id, customer_id=customer.id, source="marketplace",
                                  master_id=master_id, appointment_time=start, service_type=service.name, cost=price,
                                  booked_service_ids=service.ids, booked_duration=service.duration)
        db.add(appointment)
        await db.flush()
        db.add(MarketplaceVisit(appointment_id=appointment.id, client_id=client.id, duration=service.duration))
        if voucher:
            voucher.appointment_id = appointment.id
    else:
        appointment.appointment_time, appointment.master_id = start, master_id
        appointment.reminder_sent = False
    db.add(ActionLog(business_id=business_id, action="Перенесення візиту" if visit_id else "Онлайн-запис",
                     details=f"Каталог SafeOrbit · #{appointment.id}"))
    await db.commit()
    contact = None if customer.phone_number else f"{client.phone} (номер не підтверджено)"
    await send_new_appointment_notifications(business, appointment, db, contact_phone=contact)
    return redirect(PREFIX + "/account?done=" + ("moved" if visit_id else "booked"))


async def appointment_customer(db, business_id, client, verified):
    # An unverified number is contact information only. Identity comes from the account's bookings.
    customer = await db.scalar(select(Customer).join(Appointment, Appointment.customer_id == Customer.id)
        .join(MarketplaceVisit, MarketplaceVisit.appointment_id == Appointment.id)
        .where(Customer.business_id == business_id, Appointment.business_id == business_id, MarketplaceVisit.client_id == client.id)
        .order_by(Appointment.id).limit(1))
    if customer and customer.is_blocked:
        raise HTTPException(403, "Цей заклад не приймає запис із вашого акаунта.")
    if not customer and verified:
        phone_forms = {client.phone, client.phone[1:]}
        if client.phone.startswith("+380"):
            phone_forms.add(client.phone[3:])
        matches = (await db.scalars(select(Customer).where(Customer.business_id == business_id,
                      Customer.phone_number.in_(phone_forms)).order_by(Customer.id))).all()
        if any(item.is_blocked for item in matches):
            raise HTTPException(403, "Цей заклад не приймає запис із вашого акаунта.")
        customer = next(iter(matches), None)
    if not customer:
        contact = None if verified else f"Телефон для зв’язку з каталогу (номер не підтверджено): {client.phone}"
        customer = Customer(business_id=business_id, phone_number=client.phone if verified else "",
                            name=client.name, notes=contact)
        db.add(customer)
        await db.flush()
    return customer


@router.get(PREFIX + "/visits/{appointment_id}/move")
async def move(appointment_id: int, request: Request, day: str = "", master_id: int | None = None,
               db: AsyncSession = Depends(get_db)):
    visit, _ = await owned_visit(db, await current_client(request, db), appointment_id)
    if visit.status != "confirmed" or visit.appointment_time <= calendar.now():
        raise HTTPException(409)
    return await shop_page(visit.business_id, request, db, day=day, master_id=(visit.master_id or 0) if master_id is None else master_id,
                           visit_id=visit.id, moving=visit)


@router.get(PREFIX + "/visits/{appointment_id}/move/availability")
async def move_availability(appointment_id: int, request: Request, day: str, master_id: int = 0,
                            db: AsyncSession = Depends(get_db)):
    visit, _ = await owned_visit(db, await current_client(request, db), appointment_id)
    if visit.status != "confirmed" or visit.appointment_time <= calendar.now():
        raise HTTPException(409)
    return await availability_payload(db, request, visit.business_id, day, "", master_id, moving=visit)


@router.post(PREFIX + "/visits/{appointment_id}/cancel")
async def cancel(appointment_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    client = await current_client(request, db)
    appointment, _ = await owned_visit(db, client, appointment_id)
    await calendar.lock_calendar(db, appointment.business_id)
    changed = await db.execute(update(Appointment).where(Appointment.id == appointment.id, Appointment.status == "confirmed",
                       Appointment.appointment_time > calendar.now()).values(status="cancelled"))
    if not changed.rowcount:
        raise HTTPException(409, "Цей візит уже не можна скасувати.")
    db.add(ActionLog(business_id=appointment.business_id, action="Скасування візиту", details=f"Каталог SafeOrbit · #{appointment.id}"))
    await db.commit()
    return redirect(PREFIX + "/account?done=cancelled")


@router.post(PREFIX + "/visits/{appointment_id}/review")
async def review(appointment_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    appointment, _ = await owned_visit(db, await current_client(request, db), appointment_id)
    if appointment.status != "completed" or appointment.appointment_time > calendar.now():
        raise HTTPException(409, "Відгук доступний після візиту.")
    form = await request.form()
    rating, comment = str(form.get("rating", "")), str(form.get("comment", "")).strip()
    if rating not in {"1", "2", "3", "4", "5"} or len(comment) > 1200:
        raise HTTPException(422, "Перевірте оцінку та довжину відгуку.")
    db.add(MarketplaceReview(appointment_id=appointment.id, rating=int(rating), comment=comment))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Ви вже залишили відгук про цей візит.")
    return redirect(PREFIX + "/account?done=review")


@router.get("/workspace/listing")
async def listing_settings(user=Depends(listing_user), db: AsyncSession = Depends(get_db)):
    listing = await db.get(MarketplaceListing, user.business_id)
    services, team, _ = await calendar.services_and_team(db, user.business_id)
    photos = (await db.execute(select(MarketplacePhoto.id, MarketplacePhoto.caption)
                               .where(MarketplacePhoto.business_id == user.business_id).order_by(MarketplacePhoto.id))).all()
    categories = (await db.scalars(select(MarketplaceListingCategory.category).where(
        MarketplaceListingCategory.business_id == user.business_id))).all()
    portraits = set((await db.scalars(select(MarketplaceMasterPhoto.master_id)
                    .where(MarketplaceMasterPhoto.master_id.in_([person.id for person in team])))).all())
    return shell("listing", portraits=portraits, workspace_nav=True, business=user.business, listing=listing, days=DAYS, services=services, team=team,
                 photos=photos, categories=CATEGORIES, chosen_categories=categories)


@router.post("/workspace/listing")
async def save_listing(request: Request, user=Depends(listing_user), db: AsyncSession = Depends(get_db)):
    form = await request.form()
    published = form.get("published") == "yes"
    city, address, description = (str(form.get(key, "")).strip() for key in ("city", "address", "description"))
    opens, closes = (str(form.get(key, "")) for key in ("opens", "closes"))
    days = sorted(set(form.getlist("days")))
    categories = set(form.getlist("category"))
    if len(categories) > 4 or not categories.issubset(CATEGORIES):
        raise HTTPException(422, "Можна вибрати до чотирьох категорій.")
    try:
        valid_hours = bool(re.fullmatch(r"\d{2}:\d{2}", opens) and re.fullmatch(r"\d{2}:\d{2}", closes)
                           and time.fromisoformat(opens) < time.fromisoformat(closes))
    except ValueError:
        valid_hours = False
    if not (1 <= len(city) <= 100 and 1 <= len(address) <= 220 and len(description) <= 1500 and days
            and all(day in set("0123456") for day in days) and valid_hours):
        raise HTTPException(422, "Перевірте адресу, дні та години прийому.")
    await calendar.lock_calendar(db, user.business_id)
    services, team, _ = await calendar.services_and_team(db, user.business_id)
    if published and (not services or not team):
        raise HTTPException(422, "Додайте майстра і послугу в налаштуваннях.")
    listing = await db.get(MarketplaceListing, user.business_id)
    if not listing:
        listing = MarketplaceListing(business_id=user.business_id)
        db.add(listing)
    listing.city, listing.address, listing.description = city, address, description
    listing.open_days, listing.opens, listing.closes = "".join(days), opens, closes
    listing.published = published
    await db.flush()
    current_categories = (await db.scalars(select(MarketplaceListingCategory).where(
        MarketplaceListingCategory.business_id == user.business_id))).all()
    for item in current_categories:
        if item.category not in categories:
            await db.delete(item)
    db.add_all(MarketplaceListingCategory(business_id=user.business_id, category=key)
               for key in categories - {item.category for item in current_categories})
    await db.commit()
    return redirect("/workspace/listing")


def clean_photo(raw, size=(1200, 900)):
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw)) as photo:
            if photo.width * photo.height > 20000000:
                raise ValueError("Image too large")
            image = ImageOps.exif_transpose(photo).convert("RGB")
            image.thumbnail(size)
            out = io.BytesIO()
            image.save(out, "JPEG", quality=86, optimize=True)
            return out.getvalue()
    except Image.DecompressionBombError as exc:
        raise ValueError("Image too large") from exc


@router.post("/workspace/listing/photos")
async def add_photo(request: Request, user=Depends(listing_user), db: AsyncSession = Depends(get_db)):
    form = await request.form()
    caption = str(form.get("caption", "")).strip()
    if len(caption) > 120:
        raise HTTPException(422, "Підпис має бути коротшим за 120 символів.")
    try:
        _, _, raw = await uploaded(form, kinds={"jpg", "png"})
        content = await run_in_threadpool(clean_photo, raw)
    except (ToolError, ValueError, OSError):
        raise HTTPException(422, "Додайте придатне до перегляду фото JPG або PNG до 4 МБ.")
    await calendar.lock_calendar(db, user.business_id)
    if not await db.get(MarketplaceListing, user.business_id):
        raise HTTPException(409, "Спочатку збережіть профіль.")
    count = await db.scalar(select(func.count(MarketplacePhoto.id)).where(MarketplacePhoto.business_id == user.business_id))
    if count >= 6:
        raise HTTPException(422, "Можна додати до 6 фотографій.")
    db.add(MarketplacePhoto(business_id=user.business_id, caption=caption, content=content))
    await db.commit()
    return redirect("/workspace/listing#photos")


@router.get(PREFIX + "/photo/{photo_id}")
async def gallery_photo(photo_id: int, db: AsyncSession = Depends(get_db)):
    data = await db.scalar(select(MarketplacePhoto.content).join(Business, Business.id == MarketplacePhoto.business_id)
        .join(MarketplaceListing, MarketplaceListing.business_id == Business.id)
        .where(MarketplacePhoto.id == photo_id, Business.is_active.is_(True), MarketplaceListing.published.is_(True)))
    if not data:
        raise HTTPException(404)
    return Response(data, media_type="image/jpeg")


@router.post("/workspace/listing/photos/{photo_id}/delete")
async def remove_photo(photo_id: int, user=Depends(listing_user), db: AsyncSession = Depends(get_db)):
    await db.execute(delete(MarketplacePhoto).where(MarketplacePhoto.id == photo_id, MarketplacePhoto.business_id == user.business_id))
    await db.commit()
    return redirect("/workspace/listing#photos")



@router.post("/workspace/listing/master/{master_id}/photo")
async def update_master_photo(master_id: int, request: Request, user=Depends(listing_user), db: AsyncSession = Depends(get_db)):
    master = await db.scalar(select(Master).where(Master.id == master_id, Master.business_id == user.business_id,
                                                 Master.is_active.is_(True)))
    if not master:
        raise HTTPException(404)
    if not await db.get(MarketplaceListing, user.business_id):
        raise HTTPException(409, "Спочатку збережіть профіль.")
    form = await request.form()
    content = None
    if form.get("remove") != "yes":
        try:
            _, _, raw = await uploaded(form, kinds={"jpg", "png"})
            content = await run_in_threadpool(clean_photo, raw, (800, 800))
        except (ToolError, ValueError, OSError):
            raise HTTPException(422, "Додайте придатне до перегляду фото JPG або PNG до 4 МБ.")
    await calendar.lock_calendar(db, user.business_id)
    existing = await db.get(MarketplaceMasterPhoto, master.id)
    if content is None:
        if existing:
            await db.delete(existing)
    elif existing:
        existing.content = content
    else:
        db.add(MarketplaceMasterPhoto(master_id=master.id, content=content))
    await db.commit()
    return redirect("/workspace/listing#master-photos")
