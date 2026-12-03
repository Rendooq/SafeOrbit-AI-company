import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
from time import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
import httpx
import jwt
import pytest
from sqlalchemy import func, select

from main import app
from models import Business, User
from models_platform import BusinessIdentity
from routers import auth
from services import social_auth
from test_platform import post, test_app
from utils.auth import AttemptLimiter

BASE = "https://test"
GOOGLE = "/login/social/google"
APPLE = "/login/social/apple"


@pytest.fixture
def configured(monkeypatch):
    for name in (
        "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "APPLE_OAUTH_CLIENT_ID",
        "APPLE_OAUTH_TEAM_ID", "APPLE_OAUTH_KEY_ID", "APPLE_OAUTH_PRIVATE_KEY",
    ):
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setenv("SOCIAL_AUTH_ORIGIN", BASE)
    monkeypatch.setattr(auth, "social_limiter", AttemptLimiter(limit=16, window=300))


def browser():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


async def start(client, provider, **values):
    await client.get("/register")
    response = await post(client, provider + "/start", {"destination": "register", **values})
    assert response.status_code == 303
    return response, parse_qs(urlsplit(response.headers["location"]).query)


def test_google_signup_requires_business_name_and_uses_existing_activation(configured):
    async def scenario():
        async with test_app() as (_, _, sessions), browser() as client:
            response = await client.get("/register?industry=other")
            assert 'action="/login/social/google/start"' in response.text
            assert 'action="/login/social/apple/start"' in response.text
            assert "form-action 'self' https://accounts.google.com https://appleid.apple.com;" in response.headers["content-security-policy"]
            bad = await client.post(GOOGLE + "/start")
            assert bad.status_code == 403
            _, flow = await start(client, GOOGLE, industry="other")
            assert flow["redirect_uri"] == [BASE + GOOGLE + "/callback"]
            assert flow["code_challenge_method"] == ["S256"]
            with patch.object(social_auth, "exchange", AsyncMock(return_value=social_auth.Identity("subject", "owner@example.com"))) as exchange:
                unknown = await client.get(GOOGLE + "/callback", params={"state": "Z" * 43, "code": "fixture"})
                assert unknown.headers["location"] == "/login?error=social_retry"
                exchange.assert_not_awaited()

                callback = await client.get(GOOGLE + "/callback", params={"state": flow["state"][0], "code": "fixture"})
                assert callback.headers["location"] == "/register?industry=other"
                state = exchange.await_args.args[2]
                challenge = urlsafe_b64encode(sha256(state["verifier"].encode()).digest()).rstrip(b"=").decode()
                assert challenge == flow["code_challenge"][0]
                form = await client.get(callback.headers["location"])
                assert 'name="identity_mode" value="social"' in form.text
                assert 'name="phone"' not in form.text and 'name="password"' not in form.text

                values = {"type": "other", "identity_mode": "social", "registration_flow": "access",
                          "terms_accepted": "yes"}
                bad = await post(client, "/register", {**values, "name": "   "})
                assert bad.headers["location"] == "/register?error=social_fields"
                async with sessions() as db:
                    assert await db.scalar(select(func.count(Business.id))) == 0

                created = await post(client, "/register", {**values, "name": "Майстерня Оріон"})
                location = created.headers["location"]
                assert location.startswith("/pending-activation/")
                assert (await client.get(location)).status_code == 200
                async with sessions() as db:
                    business = await db.scalar(select(Business))
                    owner = await db.scalar(select(User))
                    assert business.name == "Майстерня Оріон" and not business.is_active
                    assert business.plan_type == "custom"
                    assert owner.role == "owner" and owner.username == "owner@example.com"
                    assert (await db.get(BusinessIdentity, ("google", "subject"))).user_id == owner.id

                _, repeated_flow = await start(client, GOOGLE)
                callback = await client.get(GOOGLE + "/callback", params={"state": repeated_flow["state"][0], "code": "fresh"})
                assert callback.headers["location"] == location
                async with sessions() as db:
                    business = await db.scalar(select(Business))
                    business.is_active = True
                    await db.commit()
                _, repeated_flow = await start(client, GOOGLE)
                callback = await client.get(GOOGLE + "/callback", params={"state": repeated_flow["state"][0], "code": "fresh-again"})
                assert callback.headers["location"] == "/workspace"
    asyncio.run(scenario())


def test_apple_form_post_uses_oauth_cookie_without_app_session(configured):
    async def scenario():
        async with test_app(), browser() as origin, browser() as callback_browser:
            response, flow = await start(origin, APPLE)
            assert flow["response_mode"] == ["form_post"]
            cookie = response.headers["set-cookie"]
            assert "__Host-so-social-apple=" in cookie and "SameSite=none" in cookie and "HttpOnly" in cookie
            fields = {"state": flow["state"][0], "code": "fixture"}
            headers = {"origin": "https://appleid.apple.com"}
            with patch.object(social_auth, "exchange", AsyncMock(return_value=social_auth.Identity("apple-id", "relay@example.com"))) as exchange:
                denied = await callback_browser.post(APPLE + "/callback", data=fields, headers=headers)
                assert denied.headers["location"] == "/login?error=social_retry"
                exchange.assert_not_awaited()
                callback_browser.cookies.set("__Host-so-social-apple", origin.cookies["__Host-so-social-apple"])
                result = await callback_browser.post(APPLE + "/callback", data=fields, headers=headers)
                assert result.status_code == 303 and result.headers["location"] == "/register"
                assert result.headers["referrer-policy"] == "no-referrer"
                assert 'name="identity_mode" value="social"' in (await callback_browser.get("/register")).text
                cancel = await post(callback_browser, "/register/social/cancel", {})
                assert cancel.status_code == 303
                assert 'name="identity_mode"' not in (await callback_browser.get("/register")).text
    asyncio.run(scenario())


def test_social_signup_cannot_claim_an_existing_account_by_email(configured):
    async def scenario():
        async with test_app() as (_, _, sessions), browser() as client:
            async with sessions() as db:
                db.add(User(username="owner@example.com", role="superadmin", password="!"))
                await db.commit()
            _, flow = await start(client, GOOGLE)
            with patch.object(social_auth, "exchange", AsyncMock(return_value=social_auth.Identity("unlinked", "owner@example.com"))):
                callback = await client.get(GOOGLE + "/callback", params={"state": flow["state"][0], "code": "fixture"})
                assert callback.headers["location"] == "/register"
                await client.get("/register")
                denied = await post(client, "/register", {"name": "New", "type": "other", "registration_flow": "access",
                                    "identity_mode": "social", "terms_accepted": "yes"})
                assert denied.headers["location"] == "/register?error=social_exists"
                assert (await client.get("/superadmin")).status_code == 303
                async with sessions() as db:
                    assert await db.scalar(select(func.count(BusinessIdentity.user_id))) == 0
    asyncio.run(scenario())


def test_id_token_is_bound_to_provider_client_signature_and_nonce(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(social_auth._JWKS["google"], "get_signing_key_from_jwt",
                        lambda _: SimpleNamespace(key=key.public_key()))
    provider = social_auth.Provider("google", "client", "-", "-", "-", ("https://accounts.google.com",), "openid email")
    now = int(time())
    claims = {"iss": "https://accounts.google.com", "aud": "client", "sub": "subject",
              "exp": now + 60, "iat": now, "nonce": "nonce", "email": "owner@example.com", "email_verified": True}

    def token(**updates):
        return jwt.encode({**claims, **updates}, key, algorithm="RS256")

    assert social_auth.verify_identity(provider, token(), "nonce").email == "owner@example.com"
    assert social_auth.verify_identity(provider, token(email_verified=False), "nonce").email is None
    with pytest.raises(social_auth.SocialAuthError):
        social_auth.verify_identity(provider, token(nonce="wrong"), "nonce")
    for updates in ({"aud": "wrong"}, {"iss": "https://appleid.apple.com"}, {"exp": now - 60}):
        with pytest.raises(jwt.PyJWTError):
            social_auth.verify_identity(provider, token(**updates), "nonce")
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(jwt.InvalidSignatureError):
        social_auth.verify_identity(provider, jwt.encode(claims, wrong_key, algorithm="RS256"), "nonce")


def test_apple_client_secret_uses_services_id_team_and_key(configured, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    monkeypatch.setenv("APPLE_OAUTH_PRIVATE_KEY", pem.replace("\n", "\\n"))
    monkeypatch.setenv("APPLE_OAUTH_CLIENT_ID", "pl.com.safeorbit.signin")
    monkeypatch.setenv("APPLE_OAUTH_TEAM_ID", "fixture-team")
    monkeypatch.setenv("APPLE_OAUTH_KEY_ID", "fixture-key")
    provider = social_auth.provider_for(SimpleNamespace(base_url=BASE), "apple")
    token = provider.client_secret()
    claims = jwt.decode(token, key.public_key(), algorithms=["ES256"], issuer="fixture-team",
                        audience=social_auth.APPLE_ISSUER)
    assert claims["sub"] == "pl.com.safeorbit.signin" and claims["exp"] - claims["iat"] == 300
    assert jwt.get_unverified_header(token)["kid"] == "fixture-key"
