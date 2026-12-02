"""Campaign visits linked to the existing registration and verified billing records."""
from datetime import datetime, timedelta, timezone
import logging
import re
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import case, exists, func, insert, literal, select, update
from sqlalchemy.exc import SQLAlchemyError

from models import Business, CampaignSignupError, CampaignVisit, CreemPayment
from utils.auth import AttemptLimiter


LANDINGS = {
    "/", "/taryfy", "/crm-dlia-saloniv", "/shablon-zhurnalu-zapysiv", "/video-onlain-zapys", "/login-demo",
    "/rozbir-rozkladu", "/yak-zapovnyty-vilni-vikna-u-saloni", "/register", "/zvirka-pisliaplaty",
    "/crm-dlia-internet-mahazynu", "/perevirka-xml-fida", "/perevirka-pdf-dlia-druku", "/qr-dlia-onlain-zapysu",
    "/kalkuliator-sobivartosti-posluhy", "/instrumenty-dlia-biznesu",
}
SOURCES = {
    "linkedin", "facebook", "instagram", "spilno", "osyo", "product-radar", "product_radar",
    "g2", "capterra", "getapp", "software-advice", "telegram", "email", "referral",
    "partner", "youtube", "reddit", "mikrolista", "lorikroo", "google", "bing", "duckduckgo", "brave", "x",
}
CAMPAIGN_KEYS = ("utm_source", "utm_medium", "utm_campaign")
DIRECTORY_CAMPAIGNS = {
    "apprater.net": "apprater_product",
    "chipjourney.com": "chipjourney_product",
    "listedstartups.com": "listedstartups_product",
    "lorikroo.com": "salon_unit_economics",
    "toolsforsellers.com": "toolsforsellers_commerce",
    "zearches.com": "zearches_product",
}
SEARCH_SOURCES = {
    "google.com": "google",
    "google.com.ua": "google",
    "google.pl": "google",
    "bing.com": "bing",
    "duckduckgo.com": "duckduckgo",
    "search.brave.com": "brave",
}
VISIT_SESSION_KEY = "campaign_visit"
INTERNAL_SOURCE = "internal"
UNATTRIBUTED_SOURCE = "direct"
SIGNUP_ERRORS = {
    "browser_fields": "Поля бізнесу або акаунта",
    "browser_sms": "Поле коду SMS",
    "browser_terms": "Згода з умовами у формі",
    "fields": "Перевірка даних на сервері",
    "terms": "Згода з умовами на сервері",
    "exists": "Акаунт уже існує",
    "plan": "Недоступний тариф",
    "file": "Документи",
    "sms": "Перевірка коду SMS",
    "sms_delivery": "Надсилання коду SMS",
    "rate": "Ліміт спроб",
    "system": "Помилка сервера",
}
_TAG = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_TOKEN = re.compile(r"[a-f0-9]{32}")
_PREVIEW = re.compile(r"bot\b|crawler|spider|facebookexternalhit|slack-imgproxy|headless|preview", re.I)
_VISITS = AttemptLimiter(limit=40, window=60)
logger = logging.getLogger(__name__)


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def campaign_tags(request) -> dict[str, str]:
    tags = {}
    for key in CAMPAIGN_KEYS:
        value = request.query_params.get(key, "").strip()[:100]
        if value:
            tags[key] = value
    if tags or request.scope.get("path") not in LANDINGS:
        return tags

    # Directory and search referrals use only the host, never the path or search query.
    try:
        referrer = urlsplit(request.headers.get("referer", ""))
        if referrer.scheme != "https" or referrer.username is not None:
            return tags
        host = (referrer.hostname or "").removeprefix("www.")
    except ValueError:
        return tags
    if campaign := DIRECTORY_CAMPAIGNS.get(host):
        return {"utm_source": "referral", "utm_medium": "directory", "utm_campaign": campaign}
    if host in {"t.co", "x.com", "twitter.com"}:
        return {"utm_source": "x", "utm_medium": "social", "utm_campaign": "x_referral"}
    if source := SEARCH_SOURCES.get(host):
        return {"utm_source": source, "utm_medium": "organic", "utm_campaign": "organic_search"}
    return tags


async def capture_visit(request, db, *, include_unattributed=False):
    if request is None or "session" not in request.scope:
        return
    if request.method != "GET" or request.url.path not in LANDINGS:
        return
    agent = request.headers.get("user-agent", "")
    if not agent or _PREVIEW.search(agent) or request.headers.get("purpose") == "prefetch":
        return
    tags = campaign_tags(request)
    source = tags.get("utm_source", "").lower()
    moment = utc_now()
    previous = request.session.get(VISIT_SESSION_KEY)
    if source not in SOURCES and source != INTERNAL_SOURCE:
        if not include_unattributed or recent_visit_id(request):
            return
        source = UNATTRIBUTED_SOURCE
    if source != INTERNAL_SOURCE and recent_visit_id(request) and previous["identity"][0] == INTERNAL_SOURCE:
        return
    campaign = tags.get("utm_campaign", "").lower() if source != UNATTRIBUTED_SOURCE else ""
    campaign = campaign if _TAG.fullmatch(campaign) else ""
    identity = [source, campaign, moment.date().isoformat()]
    if isinstance(previous, dict) and previous.get("identity") == identity:
        return
    if not _VISITS.allow(request.client.host if request.client else "unknown"):
        return
    visit_id = uuid4().hex
    try:
        db.add(CampaignVisit(id=visit_id, source=source, campaign=campaign, visited_at=moment))
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Could not record campaign visit")
        return
    request.session[VISIT_SESSION_KEY] = {"id": visit_id, "identity": identity}
    logger.info("Campaign visit recorded: source=%s campaign=%s user_navigation=%s", source,
                campaign or "unspecified", request.headers.get("sec-fetch-user") == "?1")


async def record_demo_open(visit, db):
    if not isinstance(visit, dict) or visit.get("demo_recorded"):
        return
    visit_id = visit.get("id", "")
    if not isinstance(visit_id, str) or not _TOKEN.fullmatch(visit_id):
        return
    now = utc_now()
    try:
        result = await db.execute(update(CampaignVisit).where(
            CampaignVisit.id == visit_id, CampaignVisit.demo_opened_at.is_(None),
        ).values(demo_opened_at=now).returning(CampaignVisit.source, CampaignVisit.campaign))
        updated = result.one_or_none()
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Could not record campaign demo open")
        return
    visit["demo_recorded"] = True
    if updated:
        logger.info("Campaign demo opened: source=%s campaign=%s", updated.source, updated.campaign or "unspecified")


def recent_visit_id(request):
    visit = request.scope.get("session", {}).get(VISIT_SESSION_KEY)
    if not isinstance(visit, dict):
        return None
    visit_id = visit.get("id", "")
    if not isinstance(visit_id, str) or not _TOKEN.fullmatch(visit_id):
        return None
    try:
        day = datetime.fromisoformat(visit["identity"][2])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return visit_id if day.date() >= utc_now().date() - timedelta(days=30) else None


async def record_step(request, db, field):
    visit_id = recent_visit_id(request)
    if visit_id is None:
        return
    try:
        await db.execute(update(CampaignVisit).where(
            CampaignVisit.id == visit_id, field.is_(None),
        ).values({field: utc_now()}))
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Could not record campaign step")


async def record_signup_error(request, db, reason):
    visit_id = recent_visit_id(request)
    if visit_id is None or reason not in SIGNUP_ERRORS:
        return
    already_reported = exists(select(1).where(
        CampaignSignupError.visit_id == visit_id, CampaignSignupError.reason == reason,
    ))
    try:
        await db.execute(insert(CampaignSignupError).from_select(
            ["visit_id", "reason"], select(CampaignVisit.id, literal(reason)).where(
                CampaignVisit.id == visit_id, ~already_reported,
            ),
        ))
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Could not record campaign signup error")


async def link_registration(request, business_id: int, db):
    reference = request.scope.get("session", {}).get(VISIT_SESSION_KEY)
    visit_id = reference.get("id", "") if isinstance(reference, dict) else ""
    if not isinstance(visit_id, str) or not _TOKEN.fullmatch(visit_id):
        return
    try:
        await db.execute(update(CampaignVisit).where(
            CampaignVisit.id == visit_id, CampaignVisit.business_id.is_(None),
            CampaignVisit.visited_at >= utc_now() - timedelta(days=30),
        ).values(business_id=business_id))
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Could not link registration to campaign visit")


def report_scope(days, internal):
    source = CampaignVisit.source == INTERNAL_SOURCE if internal else CampaignVisit.source != INTERNAL_SOURCE
    return CampaignVisit.visited_at >= utc_now() - timedelta(days=days), source


async def report(db, days: int, *, internal=False):
    checkout = exists(select(1).where(CreemPayment.business_id == Business.id, CreemPayment.checkout_id.is_not(None)))
    paid = exists(select(1).where(CreemPayment.business_id == Business.id, CreemPayment.recurring.is_(True),
                                  CreemPayment.paid.is_(True)))
    counts = await db.execute(
        select(
            CampaignVisit.source, CampaignVisit.campaign,
            func.count(CampaignVisit.id), func.count(CampaignVisit.demo_opened_at),
            func.count(CampaignVisit.demo_booked_at), func.count(CampaignVisit.signup_opened_at),
            func.count(CampaignVisit.signup_options_at), func.count(CampaignVisit.signup_submitted_at),
            func.count(Business.id),
            func.sum(case((checkout, 1), else_=0)), func.sum(case((paid, 1), else_=0)),
        )
        .outerjoin(Business, Business.id == CampaignVisit.business_id)
        .where(*report_scope(days, internal))
        .group_by(CampaignVisit.source, CampaignVisit.campaign)
        .order_by(func.count(CampaignVisit.id).desc(), CampaignVisit.source, CampaignVisit.campaign)
    )
    rows = counts.all()
    return rows, [sum(row[column] or 0 for row in rows) for column in range(2, 11)]


async def signup_errors(db, days, *, internal=False):
    count = func.count()
    result = await db.execute(
        select(CampaignVisit.source, CampaignVisit.campaign, CampaignSignupError.reason, count)
        .join(CampaignVisit, CampaignVisit.id == CampaignSignupError.visit_id)
        .where(*report_scope(days, internal))
        .group_by(CampaignVisit.source, CampaignVisit.campaign, CampaignSignupError.reason)
        .order_by(count.desc(), CampaignVisit.source, CampaignVisit.campaign, CampaignSignupError.reason)
    )
    return [(source, campaign, SIGNUP_ERRORS.get(reason, reason), hits)
            for source, campaign, reason, hits in result]
