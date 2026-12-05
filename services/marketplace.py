"""Appointment availability against the existing team calendar."""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import exists, func, select, update

from config import UA_TZ
from models import Appointment, Business, Master, MasterService, Service
from models_platform import MarketplaceListing, MarketplacePhoto, MarketplaceReview, MarketplaceVisit


CATEGORIES = {
    "barber": "Барбершоп",
    "hair": "Перукарня",
    "nails": "Манікюр і педикюр",
    "beauty": "Косметологія",
    "brows": "Брови та вії",
    "massage": "Масаж",
    "spa": "SPA",
}


@dataclass(frozen=True)
class BookingSelection:
    services: tuple[Service, ...]
    duration: int
    price: float

    @property
    def ids(self):
        return [service.id for service in self.services]

    @property
    def name(self):
        return " + ".join(service.name for service in self.services)


def booking_selection(services, values, *, names=False):
    if names:
        selected = tuple(service for service in services if service.name == values)[:1]
    else:
        raw = str(values)
        if not re.fullmatch(r"[1-9][0-9]{0,18}(?:,[1-9][0-9]{0,18}){0,19}", raw):
            return None
        ids = [int(value) for value in raw.split(",")]
        by_id = {service.id: service for service in services}
        if len(set(ids)) != len(ids) or any(service_id not in by_id for service_id in ids):
            return None
        selected = tuple(by_id[service_id] for service_id in ids)
    duration = sum(service.duration for service in selected)
    if not 0 < duration <= 720:
        return None
    price = sum(Decimal(str(service.price)) for service in selected)
    return BookingSelection(selected, duration, float(price))


def bookable_service():
    assigned = exists().where(MasterService.master_id == Master.id).correlate(Master)
    offered = exists().where(MasterService.master_id == Master.id,
                             MasterService.service_id == Service.id).correlate(Master, Service)
    return exists().where(Master.business_id == Service.business_id, Master.is_active.is_(True),
                          ~assigned | offered).correlate(Service)


async def service_previews(db, business_ids, max_price=0):
    if not business_ids:
        return {}
    services = select(Service.business_id, Service.id, Service.name, Service.price, Service.duration, func.row_number().over(
        partition_by=Service.business_id, order_by=(Service.price, Service.name, Service.id)).label("rank")).where(
        Service.business_id.in_(business_ids), Service.duration.between(1, 720), Service.price >= 0, bookable_service())
    if max_price:
        services = services.where(Service.price <= max_price)
    ranked = services.subquery()
    rows = (await db.execute(select(ranked).where(ranked.c.rank <= 3).order_by(ranked.c.business_id, ranked.c.rank))).all()
    previews = {}
    for row in rows:
        previews.setdefault(row.business_id, []).append(row)
    return previews


def published_listings():
    ratings = (select(Appointment.business_id.label("bid"), func.avg(MarketplaceReview.rating).label("rating"),
                     func.count(MarketplaceReview.rating).label("review_count"))
        .join(MarketplaceReview, MarketplaceReview.appointment_id == Appointment.id)
        .where(Appointment.status == "completed").group_by(Appointment.business_id).subquery())
    minimum = (select(func.min(Service.price)).where(Service.business_id == Business.id, Service.price >= 0,
                                                       Service.duration.between(1, 720), bookable_service()).scalar_subquery())
    photo_id = select(func.min(MarketplacePhoto.id)).where(MarketplacePhoto.business_id == Business.id).scalar_subquery()
    return (select(Business.id, Business.name, MarketplaceListing.city, MarketplaceListing.address,
                       MarketplaceListing.description, minimum.label("price"), ratings.c.rating, ratings.c.review_count,
                       photo_id.label("photo_id"))
                 .join(MarketplaceListing, MarketplaceListing.business_id == Business.id)
                 .outerjoin(ratings, ratings.c.bid == Business.id)
                 .where(Business.is_active.is_(True), MarketplaceListing.published.is_(True)))


def now():
    return datetime.now(UA_TZ).replace(tzinfo=None)


def local_time(value):
    return value.astimezone(UA_TZ).replace(tzinfo=None) if value.tzinfo else value


def normalize_phone(value):
    clean = re.sub(r"[\s.()-]", "", value)
    if re.fullmatch(r"0[0-9]{9}", clean):
        clean = "+38" + clean
    if re.fullmatch(r"380[0-9]{9}", clean):
        clean = "+" + clean
    return clean if re.fullmatch(r"\+[1-9][0-9]{7,14}", clean) else ""


def date_in_range(day):
    try:
        selected = date.fromisoformat(day)
        today = now().date()
        return selected if today <= selected <= today + timedelta(days=60) else None
    except (TypeError, ValueError):
        return None


async def lock_calendar(db, business_id):
    # PostgreSQL locks the tenant row. SQLite takes a write lock for this transaction.
    await db.execute(update(Business).where(Business.id == business_id).values(id=Business.id)
                     .execution_options(synchronize_session=False))


async def services_and_team(db, business_id):
    services = (await db.scalars(select(Service).where(Service.business_id == business_id, Service.duration > 0,
        Service.duration <= 720, Service.price >= 0).order_by(Service.name, Service.id))).all()
    team = (await db.scalars(select(Master).where(Master.business_id == business_id, Master.is_active.is_(True))
                            .order_by(Master.name, Master.id))).all()
    mapping = set((await db.execute(select(MasterService.master_id, MasterService.service_id)
                  .where(MasterService.master_id.in_([person.id for person in team])))).all())
    assigned = {mid for mid, _ in mapping}
    return services, team, {person.id: {service.id for service in services
                                       if person.id not in assigned or (person.id, service.id) in mapping} for person in team}


def working_period(listing, master, day):
    if str(day.weekday()) not in listing.open_days:
        return None
    start, end = time.fromisoformat(listing.opens), time.fromisoformat(listing.closes)
    if master.working_hours:
        match = re.fullmatch(r"(?:(Пн|Вт|Ср|Чт|Пт|Сб|Нд)(?:\s*[-–]\s*(Пн|Вт|Ср|Чт|Пт|Сб|Нд))?\s*:\s*)?(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})",
                             master.working_hours.strip(), re.IGNORECASE)
        if not match:
            return None
        days = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
        if match[1]:
            first = days.index(match[1].casefold())
            last = days.index((match[2] or match[1]).casefold())
            if (day.weekday() - first) % 7 > (last - first) % 7:
                return None
        try:
            start = max(start, time.fromisoformat(match[3]))
            end = min(end, time.fromisoformat(match[4]))
        except ValueError:
            return None
    return datetime.combine(day, start), datetime.combine(day, end)


async def occupied(db, business_id, day, master_ids, services, exclude=None, *, through=None, booked_only=False):
    midnight = datetime.combine(day, time.min)
    query = select(Appointment, MarketplaceVisit.duration).outerjoin(
        MarketplaceVisit, MarketplaceVisit.appointment_id == Appointment.id
    ).where(
        Appointment.business_id == business_id, Appointment.status.not_in(("cancelled", "no_show")),
        Appointment.appointment_time >= midnight - timedelta(hours=12),
        Appointment.appointment_time < datetime.combine((through or day) + timedelta(days=1), time.min),
    )
    if master_ids is not None:
        query = query.where(Appointment.master_id.in_(master_ids) | Appointment.master_id.is_(None))
    if exclude is not None:
        query = query.where(Appointment.id != exclude)
    if booked_only:
        query = query.where(Appointment.booked_duration.is_not(None))
    estimated = {service.name: service.duration for service in services}
    return [(appt.master_id, appt.appointment_time,
             appt.appointment_time + timedelta(minutes=appt.booked_duration or duration or estimated.get(appt.service_type, 90)))
            for appt, duration in (await db.execute(query)).all()]


async def conflicts(db, business_id, start, master_id, service_name, *, exclude=None, duration=None, published_only=False):
    await lock_calendar(db, business_id)
    booked_only = published_only and not await db.scalar(select(MarketplaceListing.published).where(MarketplaceListing.business_id == business_id))
    start = local_time(start)
    services = (await db.scalars(select(Service).where(Service.business_id == business_id))).all()
    if duration is None:
        duration = next((s.duration for s in services if s.name == service_name), 90)
    end = start + timedelta(minutes=max(1, min(duration or 90, 720)))
    scope = None if master_id is None else [master_id]
    pending = await occupied(db, business_id, start.date(), scope, services, exclude, through=end.date(), booked_only=booked_only)
    return any(start < occupied_end and end > occupied_start for _, occupied_start, occupied_end in pending)


def free_slots(listing, master, service, day, busy, *, interval=15, first_only=False):
    period = working_period(listing, master, day)
    if not period:
        return []
    start, last = period
    step, duration = timedelta(minutes=interval), timedelta(minutes=service.duration)
    relevant = [(begin, end) for mid, begin, end in busy
                if (master.id is None or mid in {None, master.id}) and start < end and last > begin]
    available = []
    current = now()
    while start + duration <= last:
        if start > current and not any(start < end and start + duration > begin for begin, end in relevant):
            available.append(start)
            if first_only:
                break
        start += step
    return available


async def booking_availability(db, business_id, listing, specialists, selection, selected_day, services, *,
                               days=1, interval=15, exclude=None, start_day=None):
    if not specialists:
        return {}, []
    first = start_day or selected_day
    master_ids = [person.id for person in specialists]
    busy = await occupied(db, business_id, first, None if None in master_ids else master_ids, services,
                          exclude, through=first + timedelta(days=days - 1))
    times, dates = {}, []
    for offset in range(days):
        day = first + timedelta(days=offset)
        for person in specialists:
            slots = free_slots(listing, person, selection, day, busy, interval=interval, first_only=day != selected_day)
            if slots and (not dates or dates[-1] != day.isoformat()):
                dates.append(day.isoformat())
            if day == selected_day:
                for slot in slots:
                    times.setdefault(slot.strftime("%H:%M"), person.id)
            elif slots:
                break
    return times, dates
