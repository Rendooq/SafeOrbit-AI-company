import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from starlette.requests import Request
from test_platform import post, test_app

from models import Business, CampaignSignupError, CampaignVisit, CreemPayment, Customer
from routers import auth
from routers.superadmin import campaign_report, creem_check
from services import creem, demo_workspace, marketing_funnel
from services.demo_workspace import DemoWorkspaces, demo_client_key


def test_demo_uses_render_appended_ip_and_falls_back_to_peer(monkeypatch):
    def request(forwarded):
        return Request({"type": "http", "client": ("192.0.2.1", 8443), "headers": [
            (b"x-forwarded-for", value) for value in forwarded
        ]})

    monkeypatch.setenv("RENDER", "true")
    assert demo_client_key(request([b"192.0.2.99, 198.51.100.1"])) == "198.51.100.1"
    assert demo_client_key(request([b"192.0.2.99", b"2001:db8::2"])) == "2001:db8::2"
    assert demo_client_key(request([b"invalid"])) == "192.0.2.1"
    assert demo_client_key(request([])) == "192.0.2.1"
    monkeypatch.delenv("RENDER", raising=False)
    assert demo_client_key(request([b"198.51.100.1"])) == "192.0.2.1"


def test_direct_tagged_demo_records_the_visit_and_demo_once():
    async def scenario():
        async with test_app() as (visitor, _, sessions):
            path = "/login-demo?view=booking&utm_source=youtube&utm_medium=playlist&utm_campaign=salon_walkthroughs"
            with patch.object(auth.demo_workspaces, "start", return_value="local-marketing-demo"):
                for _ in range(2):
                    response = await visitor.get(path, follow_redirects=False)
                    assert response.status_code == 303
                    assert response.headers["location"] == auth.DEMO_BOOKING_PATH
            async with sessions() as db:
                visit = (await db.scalars(select(CampaignVisit))).one()
                assert (visit.source, visit.campaign) == ("youtube", "salon_walkthroughs")
                assert visit.demo_opened_at is not None

    asyncio.run(scenario())


def test_meta_previews_do_not_take_demo_workspaces():
    async def scenario():
        async with test_app() as (visitor, _, _):
            with patch.object(auth.demo_workspaces, "start", new_callable=AsyncMock) as start:
                for agent in ("facebookexternalhit/1.1", "meta-externalfetcher/1.1"):
                    response = await visitor.get(
                        "/login-demo?view=booking", headers={"User-Agent": agent}, follow_redirects=False
                    )
                    assert response.status_code == 303
                    assert response.headers["location"] == auth.BOOKING_VIDEO_PAGE
                start.assert_not_awaited()

    asyncio.run(scenario())


def test_demo_at_capacity_recycles_idle_before_edited_workspace(monkeypatch):
    monkeypatch.setattr(demo_workspace, "MAX_WORKSPACES", 3)

    async def scenario():
        pool = DemoWorkspaces()
        try:
            edited = await pool.start(None)
            async with pool.database(edited, touch=True, write=True) as db:
                customer = await db.get(Customer, 1)
                customer.name = "Kept demo edit"
                await db.commit()
            unused = await pool.start(None)
            recent = await pool.start(None)
            opened = await pool.start(None)

            assert set(pool.items) == {edited, recent, opened}
            with pytest.raises(HTTPException) as expired:
                async with pool.database(unused, touch=True):
                    pytest.fail("Recycled workspace should no longer exist")
            assert expired.value.status_code == 410
            async with pool.database(edited, touch=True) as db:
                assert (await db.get(Customer, 1)).name == "Kept demo edit"
            async with pool.database(opened, touch=True) as db:
                assert (await db.get(Customer, 1)).name != "Kept demo edit"
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_new_demo_waits_for_an_active_request_to_finish(monkeypatch):
    monkeypatch.setattr(demo_workspace, "MAX_WORKSPACES", 1)

    async def scenario():
        pool = DemoWorkspaces()
        try:
            active = await pool.start(None)
            async with pool.database(active, touch=True) as db:
                pending = asyncio.create_task(pool.start(None))
                await asyncio.sleep(0)
                assert not pending.done()
                assert await db.get(Customer, 1) is not None
            opened = await asyncio.wait_for(pending, timeout=5)
            assert list(pool.items) == [opened]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_funnel_groups_registered_visits_and_counts_only_confirmed_monthly_payments(caplog):
    async def scenario():
        async with test_app() as (visitor, stranger, sessions):
            campaign = auth.SLOT_RECOVERY_PAGE + "?utm_source=linkedin&utm_medium=organic_social&utm_campaign=slot_recovery"
            assert (await stranger.get(campaign, headers={"User-Agent": "LinkedInBot"})).status_code == 200
            landing = await visitor.get(campaign)
            assert landing.status_code == 200
            assert 'href="/rozbir-rozkladu"' in landing.text
            assert (await visitor.get(campaign)).status_code == 200
            with patch.object(auth.demo_workspaces, "start", return_value="local-marketing-demo"):
                assert (await visitor.get("/login-demo")).headers["location"] == "/admin"
                assert (await visitor.get("/login-demo")).headers["location"] == "/admin"
            signup = await visitor.get("/register?industry=other")
            assert 'name="utm_source" value="linkedin"' in signup.text
            assert (await post(visitor, "/register/progress", {"step": "options"})).status_code == 204
            for step in ("browser_terms", "browser_terms", "ignored_value"):
                assert (await post(visitor, "/register/progress", {"step": step})).status_code == 204
            failed = await post(visitor, "/register", {
                "name": "Funnel Studio", "type": "other", "phone": "+380679991234",
                "password": "valid local test password", "registration_flow": "access",
            })
            assert failed.headers["location"] == "/register?error=terms"
            response = await post(visitor, "/register", {
                "name": "Funnel Studio", "type": "other", "phone": "+380679991234",
                "password": "valid local test password", "registration_flow": "access",
                "terms_accepted": "yes", "plan_type": "plan1", "utm_source": "linkedin",
            })
            assert response.status_code == 303
            assert (await stranger.get("/superadmin/campaigns")).status_code == 303
            async with sessions() as db:
                visit = (await db.scalars(select(CampaignVisit))).one()
                assert visit.demo_opened_at is not None
                workspace = await db.get(Business, visit.business_id)
                assert workspace.name == "Funnel Studio"
                rows, totals = await marketing_funnel.report(db, 30)
                assert list(rows[0]) == ["linkedin", "slot_recovery", 1, 1, 0, 1, 1, 1, 1, 0, 0]
                assert totals == [1, 1, 0, 1, 1, 1, 1, 0, 0]
                assert set(await db.scalars(select(CampaignSignupError.reason))) == {"browser_terms", "terms"}

                db.add(CreemPayment(id="funnel-setup", business_id=workspace.id, product_id="prod_setup",
                                    cents=1800, recurring=False, checkout_id="ch_setup", paid=True))
                await db.commit()
                assert (await marketing_funnel.report(db, 30))[1][-3:] == [1, 1, 0]

                db.add(CreemPayment(id="funnel-monthly", business_id=workspace.id, product_id="prod_custom",
                                    cents=1980, recurring=True, checkout_id="ch_custom", paid=True))
                await db.commit()
                assert (await marketing_funnel.report(db, 30))[1][-3:] == [1, 1, 1]
                admin = SimpleNamespace(role="superadmin")
                rendered = await campaign_report(user=admin, db=db)
                assert "slot_recovery" in rendered.body.decode()
                assert "Згода з умовами у формі" in rendered.body.decode()
                assert rendered.headers["cache-control"] == "private, no-store"

            directory = "/?utm_source=osyo&utm_medium=referral&utm_campaign=safeorbit&utm_content=product_page"
            assert (await stranger.get(directory)).status_code == 200
            async with sessions() as db:
                rows, totals = await marketing_funnel.report(db, 30)
                assert [list(row) for row in rows] == [
                    ["linkedin", "slot_recovery", 1, 1, 0, 1, 1, 1, 1, 1, 1],
                    ["osyo", "safeorbit", 1, 0, 0, 0, 0, 0, 0, 0, 0],
                ]
                assert totals == [2, 1, 0, 1, 1, 1, 1, 1, 1]

    with caplog.at_level(logging.INFO, logger=marketing_funnel.__name__), patch.dict("os.environ", {
        "AUTH_SMS_TOKEN": "", "MARKETPLACE_SMS_TOKEN": "", "CREEM_ENABLED": "0",
    }):
        asyncio.run(scenario())
    assert caplog.messages.count("Campaign demo opened: source=linkedin campaign=slot_recovery") == 1


def test_internal_and_unattributed_signup_traffic_are_separate():
    async def scenario():
        async with test_app() as (internal, public, sessions):
            await internal.get("/register?utm_source=internal&utm_campaign=demo_funnel_check")
            await internal.get("/register?utm_source=youtube&utm_campaign=carried_link")
            await public.get("/register")
            assert (await internal.post("/register/progress", data={"step": "options"})).status_code == 403
            assert (await post(internal, "/register/progress", {"step": "browser_fields"})).status_code == 204
            async with sessions() as db:
                report, totals = await marketing_funnel.report(db, 30)
                assert [tuple(row[:3]) for row in report] == [("direct", "", 1)]
                assert totals[3] == 1
                assert await marketing_funnel.signup_errors(db, 30) == []
                report, totals = await marketing_funnel.report(db, 30, internal=True)
                assert [tuple(row[:3]) for row in report] == [("internal", "demo_funnel_check", 1)]
                assert totals[3] == 1
                assert len(await marketing_funnel.signup_errors(db, 30, internal=True)) == 1

    asyncio.run(scenario())


def test_retail_marketing_links_preserve_campaign_and_preselect_industry():
    async def scenario():
        async with test_app() as (visitor, _, sessions):
            for path in ("/", "/taryfy", auth.COD_GUIDE_PAGE):
                response = await visitor.get(path)
                assert response.status_code == 200
                assert f'href="{auth.RETAIL_PAGE}"' in response.text

            campaign = "?utm_source=referral&utm_medium=article&utm_campaign=retail_launch"
            landing = await visitor.get(auth.RETAIL_PAGE + campaign)
            assert landing.status_code == 200
            assert f'rel="canonical" href="{auth.PUBLIC_SITE}{auth.RETAIL_PAGE}"' in landing.text
            assert f'href="{auth.COD_GUIDE_PAGE}"' in landing.text
            assert 'href="/taryfy#plan-commerce"' in landing.text
            assert 'href="/register?industry=retail"' in landing.text
            signup = await visitor.get("/register?industry=retail")
            assert 'value="retail" data-plan="commerce" selected' in signup.text
            assert 'name="utm_campaign" value="retail_launch"' in signup.text
            async with sessions() as db:
                rows, _ = await marketing_funnel.report(db, 30)
                assert list(rows[0])[:3] == ["referral", "retail_launch", 1]

            sitemap = await visitor.get("/sitemap.xml")
            assert f"<loc>{auth.PUBLIC_SITE}{auth.RETAIL_PAGE}</loc>" in sitemap.text
            redirect = await visitor.get("/demo-zapys", follow_redirects=False)
            assert redirect.status_code == 307
            assert redirect.headers["location"].startswith(auth.BOOKING_VIDEO_PAGE + "?")

    asyncio.run(scenario())


def test_salon_directory_links_are_attributed_to_their_campaigns():
    async def scenario():
        async with test_app() as (visitor, second_visitor, sessions):
            curlship = await visitor.get(auth.SALON_PAGE + "?ref=curlship&lang=uk", follow_redirects=False)
            assert curlship.status_code == 302
            target = auth.SALON_PAGE + "?lang=uk&utm_source=referral&utm_medium=directory&utm_campaign=curlship_salon"
            assert curlship.headers["location"] == target
            assert (await visitor.get(target)).status_code == 200
            register = await visitor.get("/register")
            assert 'name="utm_campaign" value="curlship_salon"' in register.text
            mikrolista = auth.SALON_PAGE + "?lang=pl&utm_source=mikrolista&utm_medium=referral&utm_campaign=salon_pl"
            assert (await second_visitor.get(mikrolista)).status_code == 200
            async with sessions() as db:
                rows, _ = await marketing_funnel.report(db, 30)
                assert {tuple(row[:3]) for row in rows} == {
                    ("referral", "curlship_salon", 1), ("mikrolista", "salon_pl", 1),
                }

    asyncio.run(scenario())


def test_directory_referrer_is_used_when_the_public_link_has_no_campaign_tags():
    async def scenario():
        async with test_app() as (visitor, second_visitor, sessions):
            referer = {"Referer": "https://www.chipjourney.com/directory/?site=safeorbit"}
            await visitor.get("/", headers=referer)
            await visitor.get("/", headers=referer)
            registration = await visitor.get("/register?industry=retail")
            assert 'name="utm_campaign" value="chipjourney_product"' in registration.text
            assert 'name="utm_medium" value="directory"' in registration.text
            await second_visitor.get("/", headers={"Referer": "https://chipjourney.com.example/"})
            await second_visitor.get("/", headers={"Referer": "https://[malformed"})
            await second_visitor.get("/", headers={**referer, "User-Agent": "DirectoryPreviewBot"})
            await second_visitor.get("/?utm_source=referral&utm_campaign=explicit", headers=referer)
            async with sessions() as db:
                rows, _ = await marketing_funnel.report(db, 30)
                assert {tuple(row[:3]) for row in rows} == {
                    ("referral", "chipjourney_product", 1), ("referral", "explicit", 1),
                }

    asyncio.run(scenario())


def test_apprater_and_x_referrals_end_up_in_distinct_campaigns():
    async def scenario():
        async with test_app() as (directory_visitor, x_visitor, sessions):
            await directory_visitor.get("/", headers={"Referer": "https://apprater.net/apps/safeorbit-crm"})
            await x_visitor.get("/", headers={"Referer": "https://t.co/example"})
            registration = await x_visitor.get("/register?industry=barbershop")
            assert 'name="utm_source" value="x"' in registration.text
            assert 'name="utm_medium" value="social"' in registration.text
            async with sessions() as db:
                rows, _ = await marketing_funnel.report(db, 30)
                assert {tuple(row[:3]) for row in rows} == {
                    ("referral", "apprater_product", 1), ("x", "x_referral", 1),
                }

    asyncio.run(scenario())


def test_organic_search_attributes_the_visit_without_saving_queries():
    async def scenario():
        async with test_app() as (visitor, other_visitor, sessions):
            page = await visitor.get(auth.SALON_COST_PAGE, headers={
                "Referer": "https://www.google.com.ua/search?q=sample-private-term",
            })
            assert page.status_code == 200
            registration = await visitor.get("/register?industry=barbershop")
            assert 'name="utm_source" value="google"' in registration.text
            assert 'name="utm_medium" value="organic"' in registration.text
            assert "sample-private-term" not in registration.text
            pricing = await visitor.get("/taryfy")
            assert 'name="utm_source" value="pricing"' not in pricing.text
            await other_visitor.get(auth.SALON_COST_PAGE, headers={
                "Referer": "https://unrelated.example/?destination=www.google.com.ua",
            })
            async with sessions() as db:
                row = (await db.scalars(select(CampaignVisit))).one()
                assert (row.source, row.campaign) == ("google", "organic_search")

    asyncio.run(scenario())


def test_print_guide_reports_the_missing_bleed_in_the_downloaded_sample():
    async def scenario():
        async with test_app() as (visitor, _, _):
            landing = await visitor.get(auth.PRINT_GUIDE_PAGE)
            assert landing.status_code == 200
            assert f'href="/{auth.PRINT_SAMPLE}" download' in landing.text
            assert "Перевірені параметри в нормі" in landing.text
            assert "Недостатній виліт BleedBox" in landing.text
            report = auth.print_example_report()
            assert [row[2] for row in report["rows"]] == ["3.0", "0.0"]
            assert f'href="{auth.PRINT_GUIDE_PAGE}"' in (await visitor.get("/")).text
            assert f'href="{auth.PRINT_GUIDE_PAGE}"' in (await visitor.get("/taryfy")).text
            assert f"<loc>{auth.PUBLIC_SITE}{auth.PRINT_GUIDE_PAGE}</loc>" in (await visitor.get("/sitemap.xml")).text
            assert 'href="/register?industry=print"' in landing.text
            signup = await visitor.get("/register?industry=print")
            assert 'value="print" data-plan="production" selected' in signup.text

    asyncio.run(scenario())


def test_product_feed_download_uses_reference_and_preserves_unresolved_issue():
    from xml.etree import ElementTree

    async def scenario():
        async with test_app() as (visitor, _, _):
            guide = await visitor.get(auth.PRODUCT_FEED_PAGE)
            assert guide.status_code == 200
            assert "Ціна або наявність не збігається з контрольною таблицею" in guide.text
            assert f'href="/{auth.PRODUCT_FEED_SAMPLE}"' in guide.text
            assert f'href="/{auth.PRODUCT_FEED_REFERENCE}"' in guide.text
            download = await visitor.get(auth.PRODUCT_FEED_PAGE + "/vypravlenyi.xml")
            assert download.status_code == 200
            assert download.headers["content-disposition"].startswith("attachment;")
            assert download.headers["x-robots-tag"] == "noindex"
            ns = {"g": "http://base.google.com/ns/1.0"}
            notebook, pencils = ElementTree.fromstring(download.content).findall("./channel/item")
            assert notebook.findtext("g:price", namespaces=ns) == "219.00 UAH"
            assert notebook.findtext("g:availability", namespaces=ns) == "out_of_stock"
            assert pencils.find("g:image_link", namespaces=ns) is None
            assert [row[0] for row in auth.product_feed_example()[1]] == ["DEMO-02"]
            assert f'href="{auth.PRODUCT_FEED_PAGE}"' in (await visitor.get(auth.RETAIL_PAGE)).text
            assert f"<loc>{auth.PUBLIC_SITE}{auth.PRODUCT_FEED_PAGE}</loc>" in (await visitor.get("/sitemap.xml")).text

    asyncio.run(scenario())


def test_public_booking_qr_generates_a_download_and_rejects_invalid_links():
    import base64
    import re

    async def scenario():
        async with test_app() as (visitor, _, _):
            landing = await visitor.get(auth.BOOKING_QR_PAGE)
            assert landing.status_code == 200
            assert f'action="{auth.BOOKING_QR_PAGE}"' in landing.text
            assert 'id="booking-qr-result"' not in landing.text
            assert 'href="/login-demo?view=booking"' in landing.text
            assert 'href="/crm-dlia-saloniv#pidkliuchyty-salon"' in landing.text
            assert f'href="{auth.BOOKING_QR_PAGE}"' in (await visitor.get(auth.SALON_PAGE)).text
            assert f"<loc>{auth.PUBLIC_SITE}{auth.BOOKING_QR_PAGE}</loc>" in (await visitor.get("/sitemap.xml")).text

            without_token = await visitor.post(auth.BOOKING_QR_PAGE, data={"booking_url": "https://example.com/reserve"})
            assert without_token.status_code == 403
            denied = await post(visitor, auth.BOOKING_QR_PAGE, {"booking_url": "https://user:pass@example.com/"})
            assert denied.status_code == 422
            assert "user:pass" not in denied.text
            assert "data:image/png" not in denied.text

            url = "https://example.com/reserve?service=cut&room=3"
            result = await post(visitor, auth.BOOKING_QR_PAGE, {"booking_url": url})
            assert result.status_code == 200
            assert 'download="qr-onlain-zapys.png"' in result.text
            assert 'content="noindex"' in result.text
            assert result.headers["cache-control"] == "private, no-store"
            payload = re.search(r'src="data:image/png;base64,([^"]+)"', result.text).group(1)
            assert base64.b64decode(payload).startswith(bytes.fromhex("89504e470d0a1a0a"))

            example = await post(visitor, auth.BOOKING_QR_PAGE, {"example": "booking"})
            assert example.status_code == 200
            assert "Ця картка відкриває демонстраційний запис SafeOrbit." in example.text
            assert auth.booking_qr_image(f"{auth.PUBLIC_SITE}/login-demo?view=booking") in example.text

    asyncio.run(scenario())


def test_creem_check_is_private_and_reports_prices_without_exposing_product_ids():
    async def scenario():
        async with test_app() as (visitor, _, sessions):
            assert (await visitor.get("/superadmin/creem-check")).status_code == 303
            product = {"id": "prod_privateTest", "currency": "EUR", "price": 1980,
                       "status": "active", "billing_type": "recurring", "billing_period": "every-month"}
            async with sessions() as db:
                admin = SimpleNamespace(role="superadmin", id=48173)
                with patch.object(creem, "get_product", AsyncMock(return_value=product)) as provider:
                    response = await creem_check(user=admin, db=db)
                    provider.assert_awaited_once_with("prod_privateTest")
                    assert "Підтверджено в Creem" in response.body.decode()
                    assert "prod_privateTest" not in response.body.decode()
                    product["price"] = 1990
                    response = await creem_check(user=admin, db=db)
                    assert "Параметри продукту відрізняються" in response.body.decode()

    with patch.dict("os.environ", {
        "CREEM_ENABLED": "1", "CREEM_API_KEY": "local_diagnostic",
        "CREEM_WEBHOOK_SECRET": "local_diagnostic",
        "CREEM_ONLINE_TERMS_VERSION": "2026-11-26",
        "CREEM_BUSINESS_MONTHLY_V2_PRODUCT_ID": "", "CREEM_PRO_MONTHLY_PRODUCT_ID": "",
        "CREEM_COMMERCE_MONTHLY_PRODUCT_ID": "", "CREEM_WORKSHOP_MONTHLY_PRODUCT_ID": "",
        "CREEM_CUSTOM_MONTHLY_PRODUCT_ID": "prod_privateTest",
    }):
        asyncio.run(scenario())
