"""Phase 16.1 — the read-only web pages served by ``helper serve``."""

from __future__ import annotations

import base64
import socket
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from homelab_helper.db.enums import FindingKind, FindingSeverity, FindingStatus, MaintenanceStatus
from homelab_helper.db.models import MaintenanceRun, ReconciliationFinding
from homelab_helper.db.session import make_engine, make_sessionmaker, session_scope
from homelab_helper.secrets import forget_secrets, secret_from_env
from homelab_helper.status_api import build_app
from tests.test_status import _client, _seed

if TYPE_CHECKING:
    from pathlib import Path

PAGES = ("/", "/findings", "/approvals", "/receipts", "/runs", "/hosts", "/diagram")


@pytest.fixture
async def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path / 'ui.db'}"
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", url)
    await _seed(url, failed_receipt=True)
    engine = make_engine(url)
    async with session_scope(make_sessionmaker(engine)) as s:
        s.add(
            ReconciliationFinding(
                kind=FindingKind.STRAY_CONFIG,
                severity=FindingSeverity.CRITICAL,
                fingerprint="f-script",
                title="<script>alert(1)</script> on node0",
                description="token hunter2-very-secret leaked",
                status=FindingStatus.OPEN,
                affected=[{"type": "host", "id": "node0"}],
                evidence_refs=[{"kind": "note", "ref": "<b>bold</b>"}],
            )
        )
        s.add(
            MaintenanceRun(
                node="node0",
                plane="proxmox",
                status=MaintenanceStatus.PLANNED,
                steps=[{"kind": "drain", "name": "Drain node0", "state": "planned"}],
                created_by="playbook",
            )
        )
    await engine.dispose()
    return url


async def test_every_page_renders_from_rows(db: str) -> None:
    async with _client(build_app(url=db, token="", ui=True)) as c:
        for path in PAGES:
            r = await c.get(path)
            assert r.status_code == 200, path
            assert r.headers["content-type"].startswith("text/html")
            assert "<nav" in r.text
        assert "Restart thing" in (await c.get("/approvals")).text
        assert "A note" not in (await c.get("/approvals")).text  # not an action
        assert "node0" in (await c.get("/hosts")).text
        assert "Drain node0: planned" in (await c.get("/runs")).text
        assert (await c.get("/ui.css")).headers["content-type"].startswith("text/css")


async def test_findings_filter_and_detail(db: str) -> None:
    async with _client(build_app(url=db, token="", ui=True)) as c:
        open_only = (await c.get("/findings")).text
        assert "f-high" in open_only
        assert "f-low" not in open_only  # resolved
        assert "f-low" in (await c.get("/findings?show=all")).text
        detail = await c.get("/findings/f-script")
        assert detail.status_code == 200
        assert (await c.get("/findings/nope")).status_code == 404
        host = (await c.get("/hosts/node0")).text
        assert "/findings/f-script" in host
        assert (await c.get("/hosts/ghost")).status_code == 404


async def test_values_are_escaped_and_redacted(db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOMELAB_HELPER_TEST_SECRET", "hunter2-very-secret")
    secret_from_env("HOMELAB_HELPER_TEST_SECRET")  # reading it registers it for redact()
    try:
        async with _client(build_app(url=db, token="", ui=True)) as c:
            for path in ("/", "/findings", "/findings/f-script", "/hosts/node0"):
                text = (await c.get(path)).text
                assert "<script>alert(1)</script>" not in text, path
                assert "hunter2-very-secret" not in text, path
            detail = (await c.get("/findings/f-script")).text
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in detail
            assert "&lt;b&gt;bold&lt;/b&gt;" in detail
    finally:
        forget_secrets()


async def test_pages_sit_behind_the_token(db: str) -> None:
    basic = "Basic " + base64.b64encode(b"anyone:s3cret").decode()
    wrong = "Basic " + base64.b64encode(b"anyone:nope").decode()
    async with _client(build_app(url=db, token="s3cret", ui=True)) as c:
        for path in PAGES:
            refused = await c.get(path)
            assert refused.status_code == 401, path
            assert refused.headers["www-authenticate"].startswith("Basic")
        assert (await c.get("/", headers={"Authorization": wrong})).status_code == 401
        assert (await c.get("/", headers={"Authorization": "Basic !!!"})).status_code == 401
        assert (await c.get("/", headers={"Authorization": basic})).status_code == 200
        assert (await c.get("/", headers={"Authorization": "Bearer s3cret"})).status_code == 200
        assert (await c.get("/status", headers={"Authorization": basic})).status_code == 200
        assert (await c.get("/healthz")).status_code == 200


def test_ui_app_has_only_get_routes() -> None:
    app = build_app(url="sqlite+aiosqlite:///:memory:", token="", ui=True)
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if methods:
            assert set(methods) - {"HEAD"} == {"GET"}, route.path
    # No page is about the trust gradient, and nothing takes an override.
    paths = {getattr(r, "path", "") for r in app.routes}
    assert not [p for p in paths if any(w in p for w in ("trust", "grant", "window", "override"))]


def test_plain_status_app_is_unchanged_without_ui() -> None:
    app = build_app(url="sqlite+aiosqlite:///:memory:", token="")
    assert {r.path for r in app.routes if getattr(r, "methods", None)} == {"/healthz", "/status"}


def test_ui_never_imports_the_executor_or_an_llm() -> None:
    code = (
        "import sys; import homelab_helper.web_ui; "
        "bad = [m for m in sys.modules if m.startswith('homelab_helper.llm') "
        "or m in ('homelab_helper.engine.executor', 'homelab_helper.engine.approval')]; "
        "assert not bad, f'write, approval or LLM modules behind the pages: {bad}'"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.sqlite_only  # a Postgres database is itself a socket
async def test_pages_open_no_connection(db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("a page tried to reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    async with _client(build_app(url=db, token="", ui=True)) as c:
        for path in (*PAGES, "/findings/f-script", "/hosts/node0"):
            assert (await c.get(path)).status_code == 200, path
