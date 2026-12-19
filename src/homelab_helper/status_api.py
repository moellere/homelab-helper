"""HTTP status endpoint — ``engine.status.snapshot`` over plain GET (Phase 9.7a).

``helper status serve`` runs two routes and nothing else: ``GET /status`` returns the snapshot, ``GET
/healthz`` says the process is up. There is no route that reads a secret,
changes a finding, or touches the trust gradient, and ``tests/test_status.py``
holds the app to GET-only. Meant to sit on a LAN behind a dashboard widget
(Homepage ``customapi``, a Home Assistant ``rest`` sensor); set
``HOMELAB_HELPER_STATUS_TOKEN`` to require ``Authorization: Bearer <token>``
(or ``X-API-Token``) on ``/status`` when the LAN is not the boundary.

``helper serve`` builds the same app with ``ui=True``, which adds the read-only
pages of ``web_ui`` (Phase 16.1). They sit behind the same token; a browser
gives it as the password of an HTTP Basic prompt (any user name).
"""

from __future__ import annotations

import base64
import binascii
import hmac
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request

from homelab_helper.config import database_url
from homelab_helper.db.session import make_engine, make_sessionmaker
from homelab_helper.engine.status import snapshot
from homelab_helper.secrets import secret_from_env

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homelab_helper.web_auth import BrowserLogin

TOKEN_VAR = "HOMELAB_HELPER_STATUS_TOKEN"


def _presented(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if auth.lower().startswith("basic "):
        try:
            return base64.b64decode(auth[6:].strip()).decode().partition(":")[2]
        except (binascii.Error, UnicodeDecodeError):
            return None
    return request.headers.get("x-api-token")


def build_app(
    *,
    token: str | None = None,
    url: str | None = None,
    ui: bool = False,
    login: BrowserLogin | None = None,
    approvals: bool = False,
    chat: bool = False,
) -> FastAPI:
    """The ASGI app. ``token`` and ``url`` default to the environment at call time.

    ``ui`` adds the read-only pages; without it the app is the two JSON routes.
    ``login`` (or ``HOMELAB_HELPER_WEB_OIDC_*`` in the environment) puts the
    pages behind a browser sign-in instead of the token; ``/status`` keeps it.
    ``approvals`` adds Approve and Deny to the pages, and needs that sign-in:
    an answer is recorded under a person's name, never a shared token's.
    ``chat`` adds the ask-the-lab page, also behind that sign-in: a question
    spends the operator's model budget and may send the inventory off the host.
    """
    required = token if token is not None else secret_from_env(TOKEN_VAR)
    db_url = url or database_url()
    engine = make_engine(db_url)
    sessionmaker = make_sessionmaker(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # One engine for the life of the server, not one per request.
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(
        title="homelab-helper status",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True}

    def guard(request: Request) -> None:
        if not required:
            return
        given = _presented(request) or ""
        if not hmac.compare_digest(given.encode(), required.encode()):
            # The Basic challenge is what lets a browser ask for the token.
            challenge = {"WWW-Authenticate": 'Basic realm="homelab-helper"'} if ui else None
            raise HTTPException(status_code=401, detail="token required", headers=challenge)

    @app.get("/status")
    async def status(request: Request) -> dict[str, Any]:
        guard(request)
        async with sessionmaker() as session:
            return await snapshot(session)

    if ui:
        from homelab_helper.web_auth import (  # noqa: PLC0415 - only when serving pages
            BrowserLogin,
            WebAuthConfigError,
            WebOidcConfig,
            mount_signin,
        )
        from homelab_helper.web_ui import mount_ui  # noqa: PLC0415

        cfg = None if login is not None else WebOidcConfig.from_env()
        signin = login or (BrowserLogin(cfg) if cfg is not None else None)
        wanted = [n for n, on in (("--approvals", approvals), ("--chat", chat)) if on]
        if wanted and signin is None:
            raise WebAuthConfigError(
                f"{' and '.join(wanted)} need browser sign-in: set HOMELAB_HELPER_WEB_OIDC_*"
            )
        if signin is None:
            mount_ui(app, sessionmaker, guard)
            return app
        nav = (("/chat", "Ask"),) if chat else ()
        mount_signin(app, signin)
        mount_ui(
            app,
            sessionmaker,
            signin.require,
            (lambda request: signin.form_token(signin.require(request))) if approvals else None,
            nav,
        )
        if approvals:
            from homelab_helper.web_approve import mount_approvals  # noqa: PLC0415

            mount_approvals(app, sessionmaker, signin)
        if chat:
            from homelab_helper.web_chat import mount_chat  # noqa: PLC0415 - loads the LLM router

            mount_chat(app, sessionmaker, signin, nav=nav)

    return app


def serve(
    host: str, port: int, *, ui: bool = False, approvals: bool = False, chat: bool = False
) -> None:
    """Run the endpoint under uvicorn (blocking)."""
    import uvicorn  # noqa: PLC0415 - the server stack only loads when serving

    uvicorn.run(
        build_app(ui=ui, approvals=approvals, chat=chat), host=host, port=port, log_level="info"
    )


__all__ = ["TOKEN_VAR", "build_app", "serve"]
