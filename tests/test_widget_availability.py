import asyncio
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from test_platform import post, seed, test_app

from models import Appointment, Customer, Master, MasterService, Service
from models_platform import MarketplaceClient, MarketplaceListing
from services.marketplace import now
from utils.security import hash_password


def test_public_widget_only_offers_times_that_fit_the_team_calendar():
    async def scenario():
        async with test_app() as (_, guest, sessions):
            await seed(sessions)
            day = now().date() + timedelta(days=1)
            async with sessions() as db:
                db.add_all([Master(id=2, name="Назар & Оля", business_id=1),
                            Master(id=3, name="Інший салон", business_id=2),
                            Customer(id=10, business_id=1, name="Клієнт", phone_number="+12025550109")])
                await db.flush()
                db.add_all([
                    Appointment(business_id=1, master_id=1, customer_id=10, service_type="Стрижка",
                                appointment_time=datetime.combine(day, time(10)), status="confirmed"),
                    Appointment(business_id=1, master_id=1, customer_id=10, service_type="Стрижка",
                                appointment_time=datetime.combine(day, time(11)), status="cancelled"),
                ])
                await db.commit()

            widget = await guest.get("/widget/1")
            assert widget.status_code == 200
            assert "Назар &amp; Оля" in widget.text

            query = {"day": day.isoformat(), "service": "Стрижка"}
            response = await guest.get("/widget/1/slots", params={**query, "master_id": 1})
            assert response.status_code == 200
            assert "no-store" in response.headers["cache-control"]
            available = set(response.json()["times"])
            assert {"09:00", "11:00"} <= available
            assert {"09:30", "10:00", "10:30"}.isdisjoint(available)

            colleague = await guest.get("/widget/1/slots", params={**query, "master_id": 2})
            assert "10:00" in colleague.json()["times"]
            unassigned = await guest.get("/widget/1/slots", params=query)
            assert "10:00" not in unassigned.json()["times"]
            foreign = await guest.get("/widget/1/slots", params={**query, "master_id": 3})
            assert foreign.status_code == 400

    asyncio.run(scenario())


def test_bundle_shares_availability_and_reserves_one_full_visit():
    async def scenario():
        async with test_app() as (_, guest, sessions):
            await seed(sessions)
            day = now().date() + timedelta(days=1)
            closed = day + timedelta(days=1)
            async with sessions() as db:
                db.add_all([
                    MarketplaceListing(business_id=1, published=True, city="Київ", address="Хрещатик, 1",
                                       description="Послуги", open_days=str(day.weekday()), opens="09:00", closes="13:00"),
                    Service(id=2, business_id=1, name="Догляд", duration=75, price=350),
                    Service(id=3, business_id=2, name="Інша послуга", duration=45, price=200),
                    Master(id=2, business_id=1, name="Оля"),
                    MarketplaceClient(name="Клієнт", phone="+380671234567", password=hash_password("correct secret pass")),
                ])
                await db.flush()
                db.add(MasterService(master_id=2, service_id=1))
                await db.commit()

            query = {"day": day.isoformat(), "service_ids": "1,2", "master_id": 1}
            widget = await guest.get("/widget/1/slots", params=query)
            assert widget.status_code == 200
            data = widget.json()
            assert data["times"] == ["09:00", "09:30", "10:00", "10:30", "11:00"]
            assert day.isoformat() in data["dates"] and closed.isoformat() not in data["dates"]
            for ids in ("1,1", "1,3"):
                assert (await guest.get("/widget/1/slots", params={**query, "service_ids": ids})).status_code == 400
            assert not (await guest.get("/widget/1/slots", params={**query, "master_id": 2})).json()["dates"]
            assert (await guest.get("/widget/1")).status_code == 200
            with patch("routers.widget.send_new_appointment_notifications", AsyncMock()):
                booked = await post(guest, "/widget/book/1", {"date": query["day"], "time": "09:00",
                    "phone": "+380500111111", "name": "Клієнт", "service_ids": "1,2"})
            assert booked.headers["location"] == "/widget/1?msg=success"
            async with sessions() as db:
                appointment = await db.scalar(select(Appointment))
                assert (appointment.master_id, appointment.booked_service_ids, appointment.booked_duration,
                        appointment.service_type, appointment.cost) == (1, [1, 2], 120, "Стрижка + Догляд", 1000)

            path = "/maistry/zaklad/1"
            free = (await guest.get(path + "/availability", params={**query, "service_ids": "1"})).json()
            assert "10:45" not in free["times"] and "11:00" in free["times"]
            assert (await guest.get(path, params={"book": 1, **query})).text.count("data-service-row") == 3
            await guest.get("/maistry/login")
            assert (await post(guest, "/maistry/login", {"phone": "+380671234567", "password": "correct secret pass"})).status_code == 303
            with patch("routers.marketplace.send_new_appointment_notifications", AsyncMock()):
                booking = await post(guest, path + "/book", {**query, "hour": "11:00"})
                assert booking.headers["location"].endswith("done=booked")
                async with sessions() as db:
                    visit = await db.scalar(select(Appointment).where(Appointment.source == "marketplace"))
                    assert visit.cost == 1000 and visit.booked_duration == 120
                moved = await post(guest, path + "/book", {**query, "service_ids": "1", "hour": "09:00",
                    "day": (day + timedelta(days=7)).isoformat(), "visit_id": visit.id})
                assert moved.headers["location"].endswith("done=moved")
                async with sessions() as db:
                    after = await db.get(Appointment, visit.id)
                    assert after.booked_service_ids == [1, 2] and after.booked_duration == 120 and after.cost == 1000

    asyncio.run(scenario())
