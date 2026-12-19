"""Browser sign-in for the web pages — OpenID Connect, authorization code with PKCE.

With ``HOMELAB_HELPER_WEB_OIDC_*`` set, ``helper serve`` sends a browser with
no session to the identity provider and lets it back in only as a member of an
allowed group. The helper stores no password and runs no authorization server:
it redirects, exchanges the code, checks the ID token's signature, issuer,
audience, expiry, nonce and groups, and then keeps a signed cookie naming the
person. That name is what a later slice records on an approval.

Settings: ``ISSUER`` (the provider's issuer URL), ``CLIENT_ID``, ``GROUPS``
(comma-separated allowlist) and ``PUBLIC_URL`` (how a browser reaches these
pages; the provider must allow ``<PUBLIC_URL>/oidc/callback``).
``CLIENT_SECRET`` only when the provider issued one, ``GROUPS_CLAIM`` defaults
to ``groups``. ``SESSION_SECRET`` signs the cookies; left unset, a random key
is made at start and a restart signs everyone out.

``/status`` and ``/healthz`` are not behind this: a dashboard tile cannot sign
in, so ``/status`` keeps its token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from homelab_helper.oidc import TokenChecker
from homelab_helper.secrets import secret_from_env

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

PREFIX = "HOMELAB_HELPER_WEB_OIDC_"
SESSION_COOKIE = "helper_session"
LOGIN_COOKIE = "helper_login"
SESSION_S = 8 * 3600
MAX_FORM_BYTES = 16384
LOGIN_S = 600
CALLBACK_PATH = "/oidc/callback"
_MIN_SECRET = 32


class WebAuthConfigError(RuntimeError):
    """The sign-in settings are incomplete or unusable."""


@dataclass(frozen=True)
class WebOidcConfig:
    issuer: str
    client_id: str
    groups: frozenset[str]
    public_url: str
    client_secret: str | None = None
    groups_claim: str = "groups"
    session_secret: str | None = None

    @property
    def audience(self) -> str:
        return self.client_id

    @property
    def jwks_url(self) -> str | None:
        return None

    @property
    def redirect_uri(self) -> str:
        return self.public_url.rstrip("/") + CALLBACK_PATH

    @property
    def secure(self) -> bool:
        return urlsplit(self.public_url).scheme == "https"

    @classmethod
    def from_env(cls) -> WebOidcConfig | None:
        """``None`` when sign-in is not configured; an error when only partly."""

        def get(name: str) -> str:
            return (os.environ.get(PREFIX + name) or "").strip()

        issuer, client_id, public_url = get("ISSUER"), get("CLIENT_ID"), get("PUBLIC_URL")
        groups = frozenset(g.strip() for g in get("GROUPS").split(",") if g.strip())
        if not (issuer or client_id or public_url or groups):
            return None
        missing = [
            PREFIX + name
            for name, value in (
                ("ISSUER", issuer),
                ("CLIENT_ID", client_id),
                ("PUBLIC_URL", public_url),
                ("GROUPS", groups),
            )
            if not value
        ]
        if missing:
            raise WebAuthConfigError(f"sign-in is partly configured; also set {', '.join(missing)}")
        session_secret = secret_from_env(PREFIX + "SESSION_SECRET")
        if session_secret and len(session_secret) < _MIN_SECRET:
            raise WebAuthConfigError(
                f"{PREFIX}SESSION_SECRET must be at least {_MIN_SECRET} characters"
            )
        return cls(
            issuer=issuer,
            client_id=client_id,
            groups=groups,
            public_url=public_url,
            client_secret=secret_from_env(PREFIX + "CLIENT_SECRET"),
            groups_claim=get("GROUPS_CLAIM") or "groups",
            session_secret=session_secret,
        )


@dataclass(frozen=True)
class Session:
    subject: str
    name: str
    expires_at: int


def _origin(url: str) -> str:
    scheme, _, rest = url.partition("://")
    return f"{scheme}://{rest.split('/', 1)[0]}".lower()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Signer:
    """HMAC-signed, expiring cookie values. Tampered or expired reads as ``None``."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    def _mac(self, purpose: str, body: str) -> str:
        return _b64(hmac.new(self._key, f"{purpose}.{body}".encode(), hashlib.sha256).digest())

    def seal(self, purpose: str, data: dict[str, Any], ttl_s: int) -> str:
        body = _b64(json.dumps({**data, "exp": int(time.time()) + ttl_s}).encode())
        return f"{body}.{self._mac(purpose, body)}"

    def open(self, purpose: str, value: str | None) -> dict[str, Any] | None:
        body, _, mac = (value or "").partition(".")
        if not body or not hmac.compare_digest(mac, self._mac(purpose, body)):
            return None
        try:
            data = json.loads(_unb64(body))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict) or int(data.get("exp", 0)) < time.time():
            return None
        return data


class BrowserLogin:
    """The sign-in routes and the session check, over one provider."""

    def __init__(
        self,
        cfg: WebOidcConfig,
        *,
        http: httpx.AsyncClient | None = None,
        key_for: Callable[[str], Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._http = http
        self._signer = Signer((cfg.session_secret or secrets.token_urlsafe(48)).encode())
        self._verifier = TokenChecker(cfg, key_for=key_for)
        self._endpoints: dict[str, str] | None = None

    async def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        if self._http is not None:
            return await self._http.request(method, url, **kw)
        async with httpx.AsyncClient(timeout=15.0) as client:
            return await client.request(method, url, **kw)

    async def _provider(self) -> dict[str, str]:
        if self._endpoints is None:
            url = self.cfg.issuer.rstrip("/") + "/.well-known/openid-configuration"
            doc = (await self._request("GET", url)).raise_for_status().json()
            self._endpoints = {
                "authorize": str(doc["authorization_endpoint"]),
                "token": str(doc["token_endpoint"]),
            }
        return self._endpoints

    def session(self, request: Request) -> Session | None:
        data = self._signer.open("session", request.cookies.get(SESSION_COOKIE))
        if data is None:
            return None
        return Session(str(data["sub"]), str(data["name"]), int(data["exp"]))

    def require(self, request: Request) -> Session:
        """The page guard: a session, or a redirect to sign in."""
        found = self.session(request)
        if found is None:
            raise HTTPException(status_code=303, headers={"Location": "/signin"})
        return found

    def form_token(self, who: Session) -> str:
        """A token for the forms on a page shown to ``who``; a post must carry it back."""
        return self._signer.seal("form", {"sub": who.subject}, SESSION_S)

    def form_token_ok(self, who: Session, value: str | None) -> bool:
        data = self._signer.open("form", value)
        return data is not None and hmac.compare_digest(str(data.get("sub")), who.subject)

    async def posted_form(self, request: Request) -> tuple[Session, dict[str, str]]:
        """The fields of a form post, once it is shown to come from a signed-in page of ours.

        Refused unless there is a session, the post comes from this site's own
        origin, and it carries the form token that session's page was given.
        """
        who = self.session(request)
        if who is None:
            raise HTTPException(status_code=401, detail="sign in first")
        if _origin(request.headers.get("origin", "")) != _origin(self.cfg.public_url):
            raise HTTPException(status_code=403, detail="posted from another site")
        raw = await request.body()
        if len(raw) > MAX_FORM_BYTES:
            raise HTTPException(status_code=413, detail="form too large")
        form = {k: v[-1] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
        if not self.form_token_ok(who, form.get("token")):
            raise HTTPException(status_code=403, detail="form expired; reload the page")
        return who, form

    def _cookie(self, response: Response, name: str, value: str, max_age: int) -> None:
        response.set_cookie(
            name,
            value,
            max_age=max_age,
            httponly=True,
            secure=self.cfg.secure,
            samesite="lax",
            path="/",
        )

    async def signin(self) -> Response:
        state, nonce, verifier = (secrets.token_urlsafe(24) for _ in range(3))
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.cfg.client_id,
                "redirect_uri": self.cfg.redirect_uri,
                "scope": "openid profile",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        response = RedirectResponse(f"{(await self._provider())['authorize']}?{query}", 303)
        sealed = self._signer.seal("login", {"s": state, "n": nonce, "v": verifier}, LOGIN_S)
        self._cookie(response, LOGIN_COOKIE, sealed, LOGIN_S)
        return response

    async def callback(self, request: Request) -> Response:
        pending = self._signer.open("login", request.cookies.get(LOGIN_COOKIE))
        code = request.query_params.get("code")
        if pending is None or not code:
            return _refused("That sign-in link has expired. Start again.", 400)
        if not hmac.compare_digest(request.query_params.get("state", ""), str(pending["s"])):
            return _refused("That sign-in did not start in this browser. Start again.", 400)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.cfg.redirect_uri,
            "client_id": self.cfg.client_id,
            "code_verifier": str(pending["v"]),
        }
        if self.cfg.client_secret:
            form["client_secret"] = self.cfg.client_secret
        try:
            answer = await self._request("POST", (await self._provider())["token"], data=form)
            id_token = answer.raise_for_status().json().get("id_token")
        except (httpx.HTTPError, ValueError, KeyError):
            return _refused("The identity provider did not complete the sign-in. Try again.", 502)
        claims = await self._verifier.claims(str(id_token or ""))
        if claims is None or not hmac.compare_digest(
            str(claims.get("nonce", "")), str(pending["n"])
        ):
            return _refused(
                "You are signed in at the identity provider, but this account may not open "
                "these pages. Ask for the right group, then sign in again.",
                403,
            )
        name = claims.get("preferred_username") or claims.get("name") or claims.get("sub")
        response = RedirectResponse("/", 303)
        sealed = self._signer.seal(
            "session", {"sub": str(claims["sub"]), "name": str(name)}, SESSION_S
        )
        self._cookie(response, SESSION_COOKIE, sealed, SESSION_S)
        response.delete_cookie(LOGIN_COOKIE, path="/")
        return response

    def signout(self) -> Response:
        response = _refused("You are signed out of these pages.", 200, title="Signed out")
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response


def _refused(message: str, status: int, *, title: str = "Sign-in") -> HTMLResponse:
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{title} - homelab-helper</title><link rel="stylesheet" href="/ui.css"></head>'
        f"<body><main><h1>{title}</h1><p>{message}</p>"
        '<p><a href="/signin">Sign in</a></p></main></body></html>'
    )
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def mount_signin(app: FastAPI, login: BrowserLogin) -> None:
    @app.get("/signin", include_in_schema=False)
    async def signin() -> Response:
        return await login.signin()

    @app.get(CALLBACK_PATH, include_in_schema=False)
    async def callback(request: Request) -> Response:
        return await login.callback(request)

    @app.get("/signout", include_in_schema=False)
    async def signout() -> Response:
        return login.signout()


__all__ = [
    "CALLBACK_PATH",
    "SESSION_COOKIE",
    "BrowserLogin",
    "Session",
    "Signer",
    "WebAuthConfigError",
    "WebOidcConfig",
    "mount_signin",
]
