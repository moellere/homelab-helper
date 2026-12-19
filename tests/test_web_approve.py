"""Approve / Deny from the page (16.2): the web records, the listener acts."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from homelab_helper.db.base import Base
from homelab_helper.db.enums import AutonomyLevel, ProposalOutcome
from homelab_helper.db.models import ExecutionReceipt, ProposalLog, WebAnswer
from homelab_helper.db.session import make_engine, make_sessionmaker, session_scope
from homelab_helper.engine.listener import WEB_ANSWER_TTL, settle_web_answers
from homelab_helper.status_api import build_app
from homelab_helper.web_auth import WebAuthConfigError
from tests.test_phase7_proactive import _approvals, _k8s_fake, _one_pending_restart, _proxmox_fake
from tests.test_web_auth import FakeProvider, _client, _start

SITE = "https://helper.example.com"


@pytest.fixture
async def db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path / 'approve.db'}"
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", url)
    engine = make_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_scope(make_sessionmaker(engine)) as s:
        await _one_pending_restart(s, AutonomyLevel.CONFIRM)
    await engine.dispose()
    return url


async def _rows(url: str, model: Any) -> list[Any]:
    engine = make_engine(url)
    try:
        async with session_scope(make_sessionmaker(engine)) as s:
            return list((await s.execute(select(model))).scalars())
    finally:
        await engine.dispose()


async def _signed_in(c: Any, provider: FakeProvider) -> None:
    query = await _start(c, provider)
    assert (await c.get(f"/oidc/callback?code=abc&state={query['state']}")).status_code == 303


def _token(page: str) -> str:
    return page.split('name="token" value="', 1)[1].split('"', 1)[0]


def _app(db: str, provider: FakeProvider) -> Any:
    return build_app(url=db, token="", ui=True, login=provider.login(), approvals=True)


async def test_a_click_records_one_answer_and_runs_nothing(db: str) -> None:
    provider = FakeProvider()
    [proposal] = await _rows(db, ProposalLog)
    async with _client(_app(db, provider)) as c:
        await _signed_in(c, provider)
        page = (await c.get("/approvals")).text
        assert f"/approvals/{proposal.id}/answer" in page
        r = await c.post(
            f"/approvals/{proposal.id}/answer",
            data={"token": _token(page), "answer": "approve"},
            headers={"Origin": SITE},
        )
        assert (r.status_code, r.headers["location"]) == (303, "/approvals")
        after = (await c.get("/approvals")).text
        assert "Approved" in after
        assert "Waiting for the listener" in after
        # The first answer stands until the listener has dealt with it.
        again = await c.post(
            f"/approvals/{proposal.id}/answer",
            data={"token": _token(page), "answer": "deny"},
            headers={"Origin": SITE},
        )
        assert again.status_code == 409
    [answer] = await _rows(db, WebAnswer)
    assert (answer.approved, answer.responder, answer.subject) == (True, "sam", "user-1")
    assert answer.settled_at is None
    [still] = await _rows(db, ProposalLog)
    assert still.outcome is ProposalOutcome.PENDING
    assert await _rows(db, ExecutionReceipt) == []


async def test_a_post_needs_a_session_this_origin_and_this_sessions_token(db: str) -> None:
    provider = FakeProvider()
    [proposal] = await _rows(db, ProposalLog)
    path = f"/approvals/{proposal.id}/answer"
    async with _client(_app(db, provider)) as c:
        nobody = await c.post(path, data={"answer": "approve"}, headers={"Origin": SITE})
        assert nobody.status_code == 401
        await _signed_in(c, provider)
        token = _token((await c.get("/approvals")).text)
        good = {"token": token, "answer": "approve"}
        assert (await c.post(path, data=good)).status_code == 403  # no Origin
        elsewhere = await c.post(path, data=good, headers={"Origin": "https://evil.example"})
        assert elsewhere.status_code == 403
        for bad in ({"answer": "approve"}, {"token": token + "x", "answer": "approve"}):
            assert (await c.post(path, data=bad, headers={"Origin": SITE})).status_code == 403
        odd = await c.post(path, data={"token": token, "answer": "run"}, headers={"Origin": SITE})
        assert odd.status_code == 400
        # Another person's token does not work in this session.
        other = provider.login()
        from homelab_helper.web_auth import Session  # noqa: PLC0415

        foreign = other.form_token(Session("user-2", "alex", 0))
        r = await c.post(
            path, data={"token": foreign, "answer": "approve"}, headers={"Origin": SITE}
        )
        assert r.status_code == 403
        missing = "/approvals/00000000-0000-0000-0000-000000000000/answer"
        assert (await c.post(missing, data=good, headers={"Origin": SITE})).status_code == 404
    assert await _rows(db, WebAnswer) == []


def test_approvals_need_sign_in_and_add_exactly_one_post_route(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
    with pytest.raises(WebAuthConfigError):
        build_app(token="t", ui=True, approvals=True)
    app = build_app(token="", ui=True, login=FakeProvider().login(), approvals=True)
    writes = [
        (r.path, sorted(r.methods))
        for r in app.routes
        if getattr(r, "methods", None) and set(r.methods) - {"GET", "HEAD"}
    ]
    assert writes == [("/approvals/{proposal_id}/answer", ["POST"])]
    plain = build_app(token="", ui=True, login=FakeProvider().login())
    assert all(
        set(r.methods) <= {"GET", "HEAD"} for r in plain.routes if getattr(r, "methods", None)
    )


def test_the_web_process_never_imports_the_executor_or_the_tools() -> None:
    code = (
        "import sys\n"
        "import homelab_helper.web_approve, homelab_helper.web_ui, homelab_helper.web_auth\n"
        "import homelab_helper.status_api\n"
        "bad = [m for m in sys.modules if m.startswith('homelab_helper.mcp_server')"
        " or m in ('homelab_helper.engine.executor', 'homelab_helper.engine.listener',"
        " 'homelab_helper.engine.approval')]\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


@pytest.fixture
async def sessionmaker():
    eng = make_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield make_sessionmaker(eng)
    await eng.dispose()


async def _answer(
    s: Any, *, approved: bool, name: str = "sam", age: timedelta | None = None
) -> None:
    proposal = (await s.execute(select(ProposalLog))).scalar_one()
    s.add(
        WebAnswer(
            proposal_id=proposal.id,
            approved=approved,
            responder=name,
            subject="user-1",
            answered_at=datetime.now(UTC) - (age or timedelta(0)),
        )
    )
    await s.flush()


def _adapters(calls: list[list[str]]) -> Any:
    async def adapters_for(manifest: Any) -> Any:
        return _proxmox_fake([]), _k8s_fake(calls), None, None, None, None

    return adapters_for


async def test_the_listener_runs_an_approved_answer_and_names_the_person(sessionmaker) -> None:
    calls: list[list[str]] = []
    async with session_scope(sessionmaker) as s:
        await _one_pending_restart(s, AutonomyLevel.CONFIRM)
        await _answer(s, approved=True)
        r = await settle_web_answers(s, adapters_for=_adapters(calls))
        assert len(r.executed) == 1
        [approval] = await _approvals(s)
        assert approval.detail["approved"] is True
        assert approval.detail["channel"] == "web"
        assert approval.detail["responder"] == "sam"
        receipt = (await s.execute(select(ExecutionReceipt))).scalar_one()
        assert receipt.approval["responder"] == "sam"
        answer = (await s.execute(select(WebAnswer))).scalar_one()
        assert answer.settled_at is not None
        assert "succeeded" in (answer.outcome or "")
        again = await settle_web_answers(s, adapters_for=_adapters(calls))
        assert again.executed == []
    assert sum(c[:2] == ["rollout", "restart"] for c in calls) == 1


async def test_a_denial_is_recorded_and_runs_nothing(sessionmaker) -> None:
    calls: list[list[str]] = []
    async with session_scope(sessionmaker) as s:
        await _one_pending_restart(s, AutonomyLevel.CONFIRM)
        await _answer(s, approved=False)
        r = await settle_web_answers(s, adapters_for=_adapters(calls))
        assert r.executed == []
        assert len(r.declined) == 1
        [denial] = await _approvals(s)
        assert denial.detail["approved"] is False
        assert (await s.execute(select(ExecutionReceipt))).scalars().all() == []
    assert calls == []


async def test_an_approval_cannot_lift_a_cell_at_propose(sessionmaker) -> None:
    calls: list[list[str]] = []
    async with session_scope(sessionmaker) as s:
        await _one_pending_restart(s, AutonomyLevel.PROPOSE)
        await _answer(s, approved=True)
        r = await settle_web_answers(s, adapters_for=_adapters(calls))
        assert r.executed == []
        assert len(r.refused) == 1
        proposal = (await s.execute(select(ProposalLog))).scalar_one()
        assert proposal.outcome is ProposalOutcome.PENDING
        assert (await s.execute(select(ExecutionReceipt))).scalars().all() == []
    assert calls == []


@pytest.mark.parametrize("why", ["not-listed", "stale"])
async def test_an_unlisted_person_or_a_stale_approval_runs_nothing(
    sessionmaker, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    calls: list[list[str]] = []
    if why == "not-listed":
        monkeypatch.setenv("HOMELAB_HELPER_WEB_APPROVERS", "alex, robin")
    age = WEB_ANSWER_TTL + timedelta(minutes=1) if why == "stale" else None
    async with session_scope(sessionmaker) as s:
        await _one_pending_restart(s, AutonomyLevel.CONFIRM)
        await _answer(s, approved=True, age=age)
        r = await settle_web_answers(s, adapters_for=_adapters(calls))
        assert r.executed == []
        [event] = await _approvals(s)
        assert event.detail["approved"] is False
        proposal = (await s.execute(select(ProposalLog))).scalar_one()
        assert proposal.outcome is ProposalOutcome.PENDING
    assert calls == []


async def test_an_answer_for_a_proposal_decided_elsewhere_is_not_used(sessionmaker) -> None:
    calls: list[list[str]] = []
    async with session_scope(sessionmaker) as s:
        await _one_pending_restart(s, AutonomyLevel.CONFIRM)
        await _answer(s, approved=True)
        proposal = (await s.execute(select(ProposalLog))).scalar_one()
        proposal.outcome = ProposalOutcome.USER_REJECTED
        r = await settle_web_answers(s, adapters_for=_adapters(calls))
        assert r.executed == []
        assert await _approvals(s) == []
        assert (await s.execute(select(WebAnswer))).scalar_one().settled_at is not None
    assert calls == []


async def test_the_listen_pass_settles_web_answers_without_a_phone_channel(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from homelab_helper.cli.daemon import run_listen_pass  # noqa: PLC0415

    url = f"sqlite+aiosqlite:///{tmp_path / 'pass.db'}"
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", url)
    monkeypatch.delenv("HOMELAB_HELPER_APPROVAL_NOTIFY_SERVICE", raising=False)
    engine = make_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_scope(make_sessionmaker(engine)) as s:
        await _one_pending_restart(s, AutonomyLevel.CONFIRM)
    await engine.dispose()
    assert "error" in await run_listen_pass()  # nothing to settle: the old answer
    engine = make_engine(url)
    async with session_scope(make_sessionmaker(engine)) as s:
        await _answer(s, approved=False)
    await engine.dispose()
    out = await run_listen_pass()
    assert len(out["web_answers"]) == 1
    assert len(out["declined"]) == 1
    assert out["executed"] == []
    [answer] = await _rows(url, WebAnswer)
    assert answer.settled_at is not None
