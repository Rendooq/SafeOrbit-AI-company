"""Isolated, short-lived copies of the CRM for prospective customers."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from ipaddress import ip_address
from secrets import token_urlsafe
from time import monotonic

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config import UA_TZ
from models import Base, Business, User, Customer, Appointment, Master, Service, Product

DEMO_USER_ID = 1
DEMO_BUSINESS_ID = 1
DEMO_SESSION_KEY = "demo_workspace"
DEMO_BOOKING_PATH = "/widget/demo"
DEMO_BOOKING_START = "/login-demo?view=booking"
DEMO_BOOKING_DAY = "demo_booking_day"
DEMO_BOOKING_ID = "demo_booking_id"
DEMO_TTL = 3600
MAX_WORKSPACES = 32

READ_ROUTES = {
    "/admin", "/admin/klienci", "/admin/services", "/admin/finance", "/admin/logs", "/admin/calendar-data",
    "/admin/day-details", "/admin/api/calendar-events", "/admin/reports",
    "/admin/reports/export", "/admin/receipt/{id}", "/admin/api/unread-updates", "/api/check-notifications",
}
WRITE_ROUTES = {
    "/admin/add-product", "/admin/delete-product", "/admin/add-appointment", "/admin/update-appointment", "/admin/delete-appointment",
    "/admin/add-service", "/admin/update-service", "/admin/delete-service",
    "/admin/api/update-appointment-time", "/admin/update-customer", "/admin/toggle-client-block",
}


def demo_client_key(request):
    if os.getenv("RENDER") == "true":
        forwarded = request.headers.getlist("x-forwarded-for")
        if forwarded:
            # Render appends the visitor address to the forwarding chain.
            try:
                return str(ip_address(forwarded[-1].rsplit(",", 1)[-1].strip()))
            except ValueError:
                pass
    return request.client.host if request.client else "unknown"


class Workspace:
    def __init__(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.lock = asyncio.Lock()
        self.last_used = monotonic()
        self.users = 0
        self.has_write_request = False


async def seed(workspace):
    async with workspace.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with workspace.sessions.begin() as db:
        db.add(Business(id=DEMO_BUSINESS_ID, name="Studio North • Демо", type="barbershop", is_active=True))
        await db.flush()
        db.add(User(id=DEMO_USER_ID, username="Demo Owner", password="!", role="owner", business_id=DEMO_BUSINESS_ID))
        for index, name in enumerate(("Анна Мороз", "Олександр Кравчук"), 1):
            db.add(Master(id=index, business_id=DEMO_BUSINESS_ID, name=name, role="Стиліст", is_active=True))
        services = [("Стрижка", 650), ("Укладка", 450), ("Фарбування", 1400)]
        for name, price in services:
            db.add(Service(business_id=DEMO_BUSINESS_ID, name=name, price=price, duration=60))
        for index, name in enumerate(("Марія Коваль", "Ірина Савчук", "Андрій Шевченко", "Дмитро Мельник"), 1):
            db.add(Customer(id=index, business_id=DEMO_BUSINESS_ID, name=name, phone_number=f"+1202555010{index}"))
        db.add(Product(business_id=DEMO_BUSINESS_ID, name="Шампунь для щоденного догляду", sku="SH-001", stock=2, unit_cost=420))
        await db.flush()
        morning = datetime.now(UA_TZ).replace(hour=9, minute=0, second=0, microsecond=0, tzinfo=None)
        for index, offset in enumerate((-5, -3, -2, -1, 0, 0, 1, 3)):
            name, price = services[index % len(services)]
            db.add(Appointment(
                business_id=DEMO_BUSINESS_ID, customer_id=index % 4 + 1, master_id=index % 2 + 1,
                appointment_time=morning + timedelta(days=offset, hours=index % 4),
                service_type=name, cost=price, status="completed" if offset < 0 else "confirmed",
            ))


class DemoWorkspaces:
    def __init__(self):
        self.items = {}
        self.available = asyncio.Condition()

    async def start(self, existing_key):
        async with self.available:
            while True:
                now = monotonic()
                for key, workspace in list(self.items.items()):
                    if not workspace.users and now - workspace.last_used >= DEMO_TTL:
                        del self.items[key]
                        await workspace.engine.dispose()

                if existing_key in self.items:
                    self.items[existing_key].last_used = now
                    return existing_key
                if len(self.items) < MAX_WORKSPACES:
                    break

                idle = min(
                    (key for key, workspace in self.items.items() if not workspace.users),
                    key=lambda key: (self.items[key].has_write_request, self.items[key].last_used),
                    default=None,
                )
                if idle is not None:
                    workspace = self.items.pop(idle)
                    await workspace.engine.dispose()
                    break
                await self.available.wait()

            key = token_urlsafe(32)
            workspace = Workspace()
            try:
                await seed(workspace)
            except BaseException:
                await workspace.engine.dispose()
                raise
            self.items[key] = workspace
            return key

    async def close(self):
        async with self.available:
            workspaces = list(self.items.values())
            self.items.clear()
        for workspace in workspaces:
            await workspace.engine.dispose()

    @asynccontextmanager
    async def database(self, key, *, touch, write=False):
        async with self.available:
            workspace = self.items.get(key)
            if workspace is None or monotonic() - workspace.last_used >= DEMO_TTL:
                raise HTTPException(410, "Демо завершилося. Відкрийте його знову через /login-demo.")
            workspace.users += 1
            if write:
                workspace.has_write_request = True
            if touch:
                workspace.last_used = monotonic()
        try:
            async with workspace.lock, workspace.sessions() as db:
                yield db
        finally:
            async with self.available:
                workspace.users -= 1
                if touch:
                    workspace.last_used = monotonic()
                if not workspace.users:
                    self.available.notify_all()


demo_workspaces = DemoWorkspaces()
