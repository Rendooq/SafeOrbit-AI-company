"""OpenID Connect authentication for SafeOrbit business owners."""

from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from hashlib import sha256
import os
import secrets
from time import time
from urllib.parse import urlencode, urlsplit

from email_validator import EmailNotValidError, validate_email
import httpx
from itsdangerous import BadData, URLSafeTimedSerializer
import jwt
from starlette.concurrency import run_in_threadpool

from config import IS_PRODUCTION, SECRET_KEY

PREFIX = "/login/social"
PENDING = "social_registration"
FLOW_TTL = 600
PENDING_TTL = 1200
GOOGLE_ISSUER = "https://accounts.google.com"
APPLE_ISSUER = "https://appleid.apple.com"

PROVIDER_NAMES = {"google": "Google", "apple": "Apple"}
PROVIDER_ORIGINS = {"google": GOOGLE_ISSUER, "apple": APPLE_ISSUER}
_SIGNER = URLSafeTimedSerializer(SECRET_KEY, salt="safeorbit-social-auth-v1")
_JWKS = {
    "google": jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs", timeout=6),
    "apple": jwt.PyJWKClient(f"{APPLE_ISSUER}/auth/keys", timeout=6),
}


class SocialAuthError(Exception):
    pass


@dataclass(frozen=True)
class Provider:
    name: str
    client_id: str
    secret: str = field(repr=False)
    authorize_url: str
    token_url: str
    issuers: tuple[str, ...]
    scope: str
    team_id: str = ""
    key_id: str = ""

    def client_secret(self):
        if self.name == "google":
            return self.secret
        issued_at = int(time())
        return jwt.encode(
            {"iss": self.team_id, "iat": issued_at, "exp": issued_at + 300,
             "aud": APPLE_ISSUER, "sub": self.client_id},
            self.secret, algorithm="ES256", headers={"kid": self.key_id},
        )


@dataclass(frozen=True)
class Identity:
    subject: str
    email: str | None


def origin():
    return os.getenv("SOCIAL_AUTH_ORIGIN", "https://safeorbit.com.pl").strip().rstrip("/")


def provider_for(request, name):
    base = origin()
    try:
        parsed = urlsplit(base)
    except ValueError:
        return None
    loopback = parsed.hostname in {"localhost", "127.0.0.1"}
    if (str(request.base_url).rstrip("/") != base or not parsed.netloc
            or parsed.path or parsed.query or parsed.fragment or parsed.username):
        return None
    if parsed.scheme != "https" and (parsed.scheme != "http" or IS_PRODUCTION or not loopback or name == "apple"):
        return None

    if name == "google":
        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        secret = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        if client_id and secret:
            return Provider(name, client_id, secret, f"{GOOGLE_ISSUER}/o/oauth2/v2/auth",
                            "https://oauth2.googleapis.com/token", (GOOGLE_ISSUER, "accounts.google.com"), "openid email")
    if name == "apple":
        client_id = os.getenv("APPLE_OAUTH_CLIENT_ID", "").strip()
        team_id = os.getenv("APPLE_OAUTH_TEAM_ID", "").strip()
        key_id = os.getenv("APPLE_OAUTH_KEY_ID", "").strip()
        secret = os.getenv("APPLE_OAUTH_PRIVATE_KEY", "").strip().replace("\\n", "\n")
        if client_id and team_id and key_id and secret:
            return Provider(name, client_id, secret, f"{APPLE_ISSUER}/auth/authorize",
                            f"{APPLE_ISSUER}/auth/token", (APPLE_ISSUER,), "email", team_id, key_id)
    return None


def enabled_providers(request):
    return [name for name in PROVIDER_NAMES if provider_for(request, name)]


def form_action_origins(request):
    return [PROVIDER_ORIGINS[name] for name in enabled_providers(request)]


def callback_uri(name):
    return f"{origin()}{PREFIX}/{name}/callback"


def cookie_options(request, name):
    secure = request.url.scheme == "https"
    prefix = "__Host-" if secure else ""
    return {
        "key": f"{prefix}so-social-{name}",
        "path": "/" if secure else PREFIX,
        "secure": secure,
        "httponly": True,
        "samesite": "none" if name == "apple" else "lax",
    }


def begin(provider, *, destination, industry, plan, campaign, visit):
    flow = {
        "provider": provider.name, "state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
        "destination": destination, "industry": industry, "plan": plan, "campaign": campaign, "visit": visit,
    }
    parameters = {
        "client_id": provider.client_id, "redirect_uri": callback_uri(provider.name),
        "response_type": "code", "scope": provider.scope, "state": flow["state"], "nonce": flow["nonce"],
    }
    if provider.name == "apple":
        parameters["response_mode"] = "form_post"
    else:
        verifier = flow["verifier"] = secrets.token_urlsafe(48)
        parameters["code_challenge"] = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        parameters["code_challenge_method"] = "S256"
    return f"{provider.authorize_url}?{urlencode(parameters)}", _SIGNER.dumps(flow)


def read_flow(request, provider, state):
    value = request.cookies.get(cookie_options(request, provider.name)["key"])
    if not value or not isinstance(state, str) or not state.isascii() or len(state) != 43:
        raise SocialAuthError
    try:
        flow = _SIGNER.loads(value, max_age=FLOW_TTL)
    except BadData as error:
        raise SocialAuthError from error
    if flow["provider"] != provider.name or not secrets.compare_digest(flow["state"], state):
        raise SocialAuthError
    return flow


def verify_identity(provider, token, nonce):
    key = _JWKS[provider.name].get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token, key.key, algorithms=["RS256"], audience=provider.client_id, issuer=provider.issuers,
        leeway=30, options={"require": ["iss", "aud", "exp", "iat", "sub", "nonce"], "strict_aud": True},
    )
    returned_nonce = claims["nonce"]
    subject = claims["sub"]
    if (not isinstance(returned_nonce, str) or not returned_nonce.isascii()
            or not secrets.compare_digest(returned_nonce, nonce) or not 1 <= len(subject) <= 255
            or claims.get("azp", provider.client_id) != provider.client_id):
        raise SocialAuthError

    email = claims.get("email")
    normalized_email = None
    verified = claims.get("email_verified")
    if isinstance(email, str) and len(email) <= 200 and (verified is True or verified == "true"):
        try:
            normalized_email = validate_email(email, check_deliverability=False).normalized.casefold()
        except EmailNotValidError:
            pass
    return Identity(subject, normalized_email)


async def exchange(provider, code, flow):
    if not isinstance(code, str) or not 1 <= len(code) <= 2048:
        raise SocialAuthError
    try:
        data = {
            "client_id": provider.client_id, "client_secret": provider.client_secret(),
            "code": code, "grant_type": "authorization_code", "redirect_uri": callback_uri(provider.name),
        }
        if provider.name == "google":
            data["code_verifier"] = flow["verifier"]
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(provider.token_url, data=data)
            response.raise_for_status()
            token = response.json().get("id_token")
        if not isinstance(token, str) or len(token) > 16000:
            raise SocialAuthError
        return await run_in_threadpool(verify_identity, provider, token, flow["nonce"])
    except (httpx.HTTPError, jwt.PyJWTError, ValueError, TypeError, AttributeError) as error:
        raise SocialAuthError from error


def pending(request):
    session = request.scope.get("session", {})
    record = session.get(PENDING)
    if record and record["expires"] > time():
        return record
    session.pop(PENDING, None)
    return None


def set_pending(request, provider, identity):
    request.session[PENDING] = {
        "provider": provider.name, "subject": identity.subject, "email": identity.email,
        "expires": int(time()) + PENDING_TTL,
    }
