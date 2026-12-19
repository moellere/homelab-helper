"""Browser sign-in for the pages: OIDC code flow with PKCE against a fake provider."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from homelab_helper.status_api import build_app
from homelab_helper.web_auth import (
    LOGIN_COOKIE,
    SESSION_COOKIE,
    BrowserLogin,
    Signer,
    WebAuthConfigError,
    WebOidcConfig,
)
from tests.test_status import _seed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ISSUER = "https://id.example.com/o/helper-pages/"
CFG = WebOidcConfig(
    issuer=ISSUER,
    client_id="helper-pages",
    groups=frozenset({"lab-operators"}),
    public_url="https://helper.example.com",
    session_secret="s" * 40,
)


@contextlib.asynccontextmanager
async def _client(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    """An https origin, so the browser-side rule for Secure cookies is exercised too."""
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://helper.example.com"
        ) as client,
    ):
        yield client


class FakeProvider:
    """Discovery and token endpoints; remembers what the helper sent."""

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {"groups": ["lab-operators"], "preferred_username": "sam"}
        self.token_form: dict[str, list[str]] = {}
        self.nonce = ""
        self.fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": ISSUER + "authorize/",
                    "token_endpoint": ISSUER + "token/",
                },
            )
        if self.fail:
            return httpx.Response(400, json={"error": "invalid_grant"})
        self.token_form = parse_qs(request.content.decode())
        body = {
            "iss": ISSUER,
            "aud": "helper-pages",
            "sub": "user-1",
            "exp": int(time.time()) + 300,
            "nonce": self.nonce,
            **self.claims,
        }
        return httpx.Response(200, json={"id_token": jwt.encode(body, KEY, algorithm="RS256")})

    def login(self) -> BrowserLogin:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return BrowserLogin(CFG, http=http, key_for=lambda _t: KEY.public_key())


@pytest.fixture
async def db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}"
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", url)
    await _seed(url)
    return url


async def _start(c: httpx.AsyncClient, provider: FakeProvider) -> dict[str, str]:
    """Follow /signin as a browser would; returns the authorize request's query."""
    r = await c.get("/signin")
    assert r.status_code == 303
    query = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    provider.nonce = query["nonce"]
    return query


async def test_pages_redirect_to_sign_in_and_status_keeps_its_token(db: str) -> None:
    provider = FakeProvider()
    async with _client(build_app(url=db, token="s3cret", ui=True, login=provider.login())) as c:
        for path in ("/", "/findings", "/approvals", "/hosts/node0"):
            r = await c.get(path)
            assert (r.status_code, r.headers["location"]) == (303, "/signin"), path
        # The status token is not a way into the pages any more.
        assert (await c.get("/", headers={"Authorization": "Bearer s3cret"})).status_code == 303
        assert (await c.get("/status")).status_code == 401
        assert (
            await c.get("/status", headers={"Authorization": "Bearer s3cret"})
        ).status_code == 200
        assert (await c.get("/healthz")).status_code == 200


async def test_full_sign_in_uses_pkce_and_opens_the_pages(db: str) -> None:
    provider = FakeProvider()
    async with _client(build_app(url=db, token="", ui=True, login=provider.login())) as c:
        query = await _start(c, provider)
        assert query["redirect_uri"] == "https://helper.example.com/oidc/callback"
        assert query["code_challenge_method"] == "S256"
        back = await c.get(f"/oidc/callback?code=abc&state={query['state']}")
        assert (back.status_code, back.headers["location"]) == (303, "/")
        verifier = provider.token_form["code_verifier"][0]
        digest = hashlib.sha256(verifier.encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == query["code_challenge"]
        assert provider.token_form["code"] == ["abc"]
        cookie = back.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "samesite=lax" in cookie.lower()
        assert (await c.get("/")).status_code == 200
        assert (await c.get("/findings")).status_code == 200
        out = await c.get("/signout")
        assert out.status_code == 200
        c.cookies.delete(SESSION_COOKIE)
        assert (await c.get("/")).status_code == 303


@pytest.mark.parametrize(
    "claims",
    [{"groups": ["family"]}, {"groups": None}, {"aud": "another-app"}, {"iss": "https://evil/"}],
)
async def test_wrong_account_or_token_gets_no_session(db: str, claims: dict[str, Any]) -> None:
    provider = FakeProvider()
    provider.claims = {**provider.claims, **claims}
    async with _client(build_app(url=db, token="", ui=True, login=provider.login())) as c:
        query = await _start(c, provider)
        back = await c.get(f"/oidc/callback?code=abc&state={query['state']}")
        assert back.status_code == 403
        assert SESSION_COOKIE not in back.headers.get("set-cookie", "")
        assert (await c.get("/")).status_code == 303


async def test_callback_needs_this_browsers_state_and_nonce(db: str) -> None:
    provider = FakeProvider()
    async with _client(build_app(url=db, token="", ui=True, login=provider.login())) as c:
        assert (await c.get("/oidc/callback?code=abc&state=x")).status_code == 400  # never started
        query = await _start(c, provider)
        assert (await c.get("/oidc/callback?code=abc&state=forged")).status_code == 400
        provider.nonce = "someone-elses"
        assert (await c.get(f"/oidc/callback?code=abc&state={query['state']}")).status_code == 403
        await _start(c, provider)
        provider.fail = True
        query = await _start(c, provider)
        assert (await c.get(f"/oidc/callback?code=abc&state={query['state']}")).status_code == 502
        assert (await c.get("/")).status_code == 303


async def test_forged_or_foreign_cookies_are_ignored(db: str) -> None:
    provider = FakeProvider()
    other = Signer(b"k" * 40).seal("session", {"sub": "x", "name": "x"}, 600)
    ours = Signer(b"s" * 40)
    async with _client(build_app(url=db, token="", ui=True, login=provider.login())) as c:
        for value in (
            other,  # signed with another key
            ours.seal("login", {"sub": "x", "name": "x"}, 600),  # right key, wrong purpose
            ours.seal("session", {"sub": "x", "name": "x"}, -5),  # expired
            "garbage",
        ):
            c.cookies.set(SESSION_COOKIE, value)
            assert (await c.get("/")).status_code == 303
        c.cookies.set(SESSION_COOKIE, ours.seal("session", {"sub": "x", "name": "x"}, 600))
        assert (await c.get("/")).status_code == 200


def test_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ISSUER", "CLIENT_ID", "PUBLIC_URL", "GROUPS", "SESSION_SECRET", "CLIENT_SECRET"):
        monkeypatch.delenv(f"HOMELAB_HELPER_WEB_OIDC_{name}", raising=False)
    assert WebOidcConfig.from_env() is None
    monkeypatch.setenv("HOMELAB_HELPER_WEB_OIDC_ISSUER", ISSUER)
    with pytest.raises(WebAuthConfigError, match="CLIENT_ID"):
        WebOidcConfig.from_env()
    monkeypatch.setenv("HOMELAB_HELPER_WEB_OIDC_CLIENT_ID", "helper-pages")
    monkeypatch.setenv("HOMELAB_HELPER_WEB_OIDC_PUBLIC_URL", "http://127.0.0.1:8710")
    monkeypatch.setenv("HOMELAB_HELPER_WEB_OIDC_GROUPS", "lab-operators")
    cfg = WebOidcConfig.from_env()
    assert cfg is not None
    assert cfg.redirect_uri == "http://127.0.0.1:8710/oidc/callback"
    assert cfg.secure is False
    monkeypatch.setenv("HOMELAB_HELPER_WEB_OIDC_SESSION_SECRET", "short")
    with pytest.raises(WebAuthConfigError, match="at least"):
        WebOidcConfig.from_env()


def test_login_cookie_name_is_distinct() -> None:
    assert LOGIN_COOKIE != SESSION_COOKIE
