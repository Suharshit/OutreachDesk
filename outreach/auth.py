"""Google sign-in that only lets ALLOWED_EMAILS in (default: OFFICIAL_INBOX).

Flow: /login -> /auth/google -> Google -> /auth/callback -> session cookie.
The ID token comes straight from Google's token endpoint over TLS, so its
claims can be read without a separate signature check (Google's documented
server-side flow); audience, issuer and email_verified are still checked.
"""
from __future__ import annotations

import base64
import hmac
import json
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response

from .config import settings

PUBLIC_PREFIXES = ("/login", "/auth/", "/logout", "/o/", "/c/", "/api/tick", "/mcp/", "/static/", "/healthz",
                   "/favicon.ico", "/.well-known/")
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"


def base_url(request: Request) -> str:
    return settings.app_base_url or str(request.base_url).rstrip("/")


def redirect_uri(request: Request) -> str:
    return f"{base_url(request)}/auth/callback"


def current_user(request: Request) -> str | None:
    try:
        return request.session.get("user")
    except AssertionError:  # no SessionMiddleware
        return None


class LoginRequired(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if not settings.login_required or path.startswith(PUBLIC_PREFIXES):
            return await call_next(request)
        user = current_user(request)
        if user and user.lower() in settings.allowed_emails:
            return await call_next(request)
        if request.method == "GET" and "application/json" not in request.headers.get("accept", ""):
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"error": "sign in required"}, status_code=401)


def google_redirect(request: Request) -> RedirectResponse:
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    q = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri(request),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "prompt": "select_account",
        "access_type": "online",
    }
    if settings.allowed_emails and len(settings.allowed_emails) == 1:
        q["login_hint"] = settings.allowed_emails[0]
    return RedirectResponse(f"{GOOGLE_AUTH}?{urlencode(q)}", status_code=303)


def _claims(id_token: str) -> dict:
    payload = id_token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


async def google_callback(request: Request) -> tuple[bool, str]:
    """Returns (ok, message). On success the session holds the user's email."""
    expected = request.session.pop("oauth_state", None)
    state = request.query_params.get("state", "")
    if not expected or not hmac.compare_digest(expected, state):
        return False, "Sign-in expired or was tampered with. Please try again."
    if request.query_params.get("error"):
        return False, f"Google said: {request.query_params['error']}"
    code = request.query_params.get("code")
    if not code:
        return False, "No authorisation code from Google."
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(GOOGLE_TOKEN, data={
            "code": code, "client_id": settings.google_client_id, "client_secret": settings.google_client_secret,
            "redirect_uri": redirect_uri(request), "grant_type": "authorization_code"})
    if r.status_code != 200:
        return False, f"Google token exchange failed ({r.status_code})."
    claims = _claims(r.json().get("id_token", ""))
    email = (claims.get("email") or "").lower()
    if claims.get("aud") != settings.google_client_id or claims.get("iss") not in (
            "accounts.google.com", "https://accounts.google.com"):
        return False, "Unexpected token from Google."
    if not claims.get("email_verified"):
        return False, "That Google account's email is not verified."
    if email not in settings.allowed_emails:
        return False, f"{email} is not allowed to use Outreach Desk."
    request.session.clear()
    request.session["user"] = email
    return True, email
