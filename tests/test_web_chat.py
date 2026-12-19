"""Ask about the lab from a page (16.3): text in, text out, nothing else."""

from __future__ import annotations

from typing import Any

import pytest

from homelab_helper.db.enums import FindingSeverity, FindingStatus
from homelab_helper.db.session import make_engine, make_sessionmaker, session_scope
from homelab_helper.llm import CapabilityTier, PrivacyPolicy, RouterRefusal, RouterResult, TaskClass
from homelab_helper.status_api import build_app
from homelab_helper.web_auth import WebAuthConfigError
from homelab_helper.web_chat import MAX_QUESTION_CHARS, MAX_TURNS, Conversations, Turn
from tests.test_status import _finding, _seed
from tests.test_web_auth import FakeProvider, _client, _start

SITE = {"Origin": "https://helper.example.com"}
REAL = "0123456789abcdef"
UNKNOWN = "fedcba9876543210"


class FakeRouter:
    """Stands in for the LLM router; remembers what it was sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, str]]]] = []
        self.reply = f"Look at {REAL} and {UNKNOWN}. <script>alert(1)</script>"
        self.refuse = False
        self.closed = 0

    async def complete(self, task: Any, system: str, messages: list[dict[str, str]]) -> Any:
        assert task is TaskClass.CHAT
        self.calls.append((system, [dict(m) for m in messages]))
        if self.refuse:
            raise RouterRefusal(
                task, CapabilityTier.MID, PrivacyPolicy.STRICT_LOCAL, ["ollama: unreachable"]
            )
        return RouterResult(
            text=self.reply, backend="ollama", model="m1", tier=CapabilityTier.MID, local=True
        )

    async def aclose(self) -> None:
        self.closed += 1


@pytest.fixture
async def db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path / 'chat.db'}"
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", url)
    await _seed(url)
    engine = make_engine(url)
    async with session_scope(make_sessionmaker(engine)) as s:
        s.add(_finding(REAL, FindingSeverity.HIGH, FindingStatus.OPEN))
    await engine.dispose()
    return url


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch) -> FakeRouter:
    fake = FakeRouter()
    monkeypatch.setattr("homelab_helper.web_chat.router_from_env", lambda: fake)
    return fake


async def _signed_in(c: Any, provider: FakeProvider) -> str:
    query = await _start(c, provider)
    assert (await c.get(f"/oidc/callback?code=abc&state={query['state']}")).status_code == 303
    page = (await c.get("/chat")).text
    return page.split('name="token" value="', 1)[1].split('"', 1)[0]


def _app(db: str, provider: FakeProvider) -> Any:
    return build_app(url=db, token="", ui=True, login=provider.login(), chat=True)


async def test_a_question_is_answered_from_the_inventory_and_citations_link(
    db: str, router: FakeRouter
) -> None:
    provider = FakeProvider()
    async with _client(_app(db, provider)) as c:
        token = await _signed_in(c, provider)
        r = await c.post("/chat", data={"token": token, "question": "what is wrong?"}, headers=SITE)
        assert (r.status_code, r.headers["location"]) == (303, "/chat")
        page = (await c.get("/chat")).text
        assert "what is wrong?" in page
        assert f'<a href="/findings/{REAL}">' in page  # a real finding: checkable
        assert f"/findings/{UNKNOWN}" not in page  # a made-up one is left as text
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page
        assert "ollama: m1 (local)" in page
        system, messages = router.calls[0]
        assert "=== LAB INVENTORY ===" in system
        assert "node0" in system
        assert messages == [{"role": "user", "content": "what is wrong?"}]
        await c.post("/chat", data={"token": token, "question": "and then?"}, headers=SITE)
        assert [m["role"] for m in router.calls[1][1]] == ["user", "assistant", "user"]
        assert router.closed == 2
        await c.post("/chat", data={"token": token, "reset": "1"}, headers=SITE)
        assert "what is wrong?" not in (await c.get("/chat")).text


async def test_a_refusal_is_shown_and_not_fed_back(db: str, router: FakeRouter) -> None:
    provider = FakeProvider()
    router.refuse = True
    async with _client(_app(db, provider)) as c:
        token = await _signed_in(c, provider)
        await c.post("/chat", data={"token": token, "question": "anyone there?"}, headers=SITE)
        page = (await c.get("/chat")).text
        assert "no model answered" in page
        assert "unreachable" in page
        router.refuse = False
        await c.post("/chat", data={"token": token, "question": "again"}, headers=SITE)
        assert router.calls[-1][1] == [{"role": "user", "content": "again"}]


async def test_asking_needs_a_session_this_origin_and_the_form_token(
    db: str, router: FakeRouter
) -> None:
    provider = FakeProvider()
    async with _client(_app(db, provider)) as c:
        assert (await c.get("/chat")).status_code == 303
        assert (await c.post("/chat", data={"question": "x"}, headers=SITE)).status_code == 401
        token = await _signed_in(c, provider)
        good = {"token": token, "question": "x"}
        assert (await c.post("/chat", data=good)).status_code == 403
        other = {"Origin": "https://evil.example"}
        assert (await c.post("/chat", data=good, headers=other)).status_code == 403
        assert (await c.post("/chat", data={"question": "x"}, headers=SITE)).status_code == 403
        empty = await c.post("/chat", data={"token": token, "question": "  "}, headers=SITE)
        assert empty.status_code == 400
        long = {"token": token, "question": "x" * (MAX_QUESTION_CHARS + 1)}
        assert (await c.post("/chat", data=long, headers=SITE)).status_code == 413
    assert router.calls == []


async def test_the_ask_link_shows_only_when_chat_is_on(db: str, router: FakeRouter) -> None:
    provider = FakeProvider()
    async with _client(_app(db, provider)) as c:
        await _signed_in(c, provider)
        assert '<a href="/chat">Ask</a>' in (await c.get("/")).text
        assert 'href="/chat" aria-current=page' in (await c.get("/chat")).text
    plain = FakeProvider()
    async with _client(build_app(url=db, token="", ui=True, login=plain.login())) as c:
        query = await _start(c, plain)
        await c.get(f"/oidc/callback?code=abc&state={query['state']}")
        assert "/chat" not in (await c.get("/")).text
        assert (await c.get("/chat")).status_code == 404


def test_chat_needs_sign_in_and_adds_one_post_route(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
    with pytest.raises(WebAuthConfigError, match="--chat"):
        build_app(token="t", ui=True, chat=True)
    app = build_app(token="", ui=True, login=FakeProvider().login(), chat=True)
    writes = [
        (r.path, sorted(r.methods))
        for r in app.routes
        if getattr(r, "methods", None) and set(r.methods) - {"GET", "HEAD"}
    ]
    assert writes == [("/chat", ["POST"])]


def test_conversations_are_bounded() -> None:
    talks = Conversations()
    for i in range(MAX_TURNS + 5):
        talks.add("a", Turn(f"q{i}", "a", "m"))
    assert len(talks.turns("a")) == MAX_TURNS
    assert talks.turns("a")[-1].question == f"q{MAX_TURNS + 4}"
    assert talks.turns("b") == []
