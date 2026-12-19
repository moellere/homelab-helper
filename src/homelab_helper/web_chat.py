"""Ask about the lab from a page (Phase 16.3).

``helper serve --chat`` adds ``/chat``: the same grounded chat as ``helper
chat``, behind the browser sign-in. A question goes to the configured LLM
router with the reconciled inventory as its system prompt, under the same
privacy policy as the CLI; the answer is text on a page and nothing else.
Fingerprints the model cites become links to the finding when such a finding
exists, so a claim can be checked against the row it came from.

The model has no tools here. It cannot draft a proposal, answer an approval
or reach an adapter; its output is escaped and redacted like every other
value on the pages. Nothing is written to the database: a conversation lives
in this process's memory, per signed-in person, and is gone on restart.
"""

from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from homelab_helper.db.models import ReconciliationFinding
from homelab_helper.engine.skill_inferer import get_profile, render_profile_for_prompt
from homelab_helper.llm import LLMRouter, RouterRefusal, TaskClass, router_from_env
from homelab_helper.llm.context import CHAT_SYSTEM_TEMPLATE, build_lab_context
from homelab_helper.secrets import redact
from homelab_helper.web_ui import page, with_nav

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from homelab_helper.web_auth import BrowserLogin, Session

MAX_QUESTION_CHARS = 2000
MAX_TURNS = 12
"""Exchanges kept (and sent back to the model) per person."""
MAX_PEOPLE = 64
_FINGERPRINT = re.compile(r"\b[0-9a-f]{16}\b")
NOTE = "A language model wrote these answers from the inventory. Check what matters on the pages."


@dataclass(frozen=True)
class Turn:
    question: str
    answer: str
    source: str
    """Which model answered, or why none did."""
    refused: bool = False


class Conversations:
    """Each signed-in person's recent exchanges, in memory only."""

    def __init__(self) -> None:
        self._turns: dict[str, list[Turn]] = {}
        self._busy: dict[str, asyncio.Lock] = {}

    def turns(self, subject: str) -> list[Turn]:
        return list(self._turns.get(subject, ()))

    def add(self, subject: str, turn: Turn) -> None:
        kept = [*self._turns.pop(subject, []), turn][-MAX_TURNS:]
        self._turns[subject] = kept
        while len(self._turns) > MAX_PEOPLE:
            self._turns.pop(next(iter(self._turns)))

    def clear(self, subject: str) -> None:
        self._turns.pop(subject, None)

    def lock(self, subject: str) -> asyncio.Lock:
        return self._busy.setdefault(subject, asyncio.Lock())


def _history(turns: list[Turn]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for t in turns:
        if t.refused:
            continue
        out += [{"role": "user", "content": t.question}, {"role": "assistant", "content": t.answer}]
    return out


async def _system_prompt(session: AsyncSession) -> str:
    system = CHAT_SYSTEM_TEMPLATE.format(context=await build_lab_context(session))
    profile = render_profile_for_prompt(await get_profile(session))
    return f"{system}\n\n{profile}" if profile else system


async def _ask(session: AsyncSession, router: LLMRouter, turns: list[Turn], question: str) -> Turn:
    messages = [*_history(turns), {"role": "user", "content": question}]
    try:
        result = await router.complete(TaskClass.CHAT, await _system_prompt(session), messages)
    except RouterRefusal as refusal:
        return Turn(question, str(refusal), "no model answered", refused=True)
    origin = "local" if result.local else "cloud"
    return Turn(question, result.text, f"{result.backend}: {result.model} ({origin})")


def _answer_html(text: str, known: set[str]) -> str:
    """Escaped, redacted answer text; fingerprints of real findings become links."""
    safe = html.escape(redact(text))

    def link(match: re.Match[str]) -> str:
        fp = match.group(0)
        return f'<a href="/findings/{fp}"><code>{fp}</code></a>' if fp in known else fp

    return _FINGERPRINT.sub(link, safe)


async def _known_fingerprints(session: AsyncSession, turns: list[Turn]) -> set[str]:
    cited = {fp for t in turns for fp in _FINGERPRINT.findall(t.answer)}
    if not cited:
        return set()
    found = await session.execute(
        select(ReconciliationFinding.fingerprint).where(
            ReconciliationFinding.fingerprint.in_(cited)
        )
    )
    return set(found.scalars())


def _page(turns: list[Turn], known: set[str], token: str, who: Session) -> HTMLResponse:
    hidden = f'<input type="hidden" name="token" value="{html.escape(token)}">'
    talk = "".join(
        '<article class="turn">'
        f'<p class="asked">{html.escape(redact(t.question))}</p>'
        f'<div class="said{" refused" if t.refused else ""}">{_answer_html(t.answer, known)}</div>'
        f'<p class="quiet">{html.escape(t.source)}</p>'
        "</article>"
        for t in turns
    )
    intro = (
        ""
        if turns
        else "<p>Ask about what the harness has recorded: what runs where, what is wrong, "
        "what changed. Answers come from the inventory, not from a live look at the lab.</p>"
    )
    start_over = (
        f'<form method="post" action="/chat" class="reset">{hidden}'
        '<button name="reset" value="1" class="plain">Start a new conversation</button></form>'
        if turns
        else ""
    )
    body = (
        "<h1>Ask</h1>" + intro + talk + f'<form method="post" action="/chat" class="ask">{hidden}'
        '<label for="question">Your question</label>'
        f'<textarea id="question" name="question" rows="3" maxlength="{MAX_QUESTION_CHARS}" '
        "required autofocus></textarea>"
        "<button>Ask</button></form>"
        + start_over
        + f'<p class="quiet">Signed in as {html.escape(who.name)}. '
        "This conversation is kept in memory only.</p>"
    )
    return page("Ask", body, current="/chat", note=NOTE)


def mount_chat(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    login: BrowserLogin,
    router_factory: Callable[[], LLMRouter] | None = None,
    nav: tuple[tuple[str, str], ...] = (("/chat", "Ask"),),
) -> None:
    talks = Conversations()

    @app.get("/chat", response_class=HTMLResponse, dependencies=[Depends(with_nav(nav))])
    async def chat(who: Session = Depends(login.require)) -> HTMLResponse:  # noqa: B008
        turns = talks.turns(who.subject)
        async with sessionmaker() as session:
            known = await _known_fingerprints(session, turns)
        return _page(turns, known, login.form_token(who), who)

    @app.post("/chat")
    async def ask(request: Request) -> Response:
        who, form = await login.posted_form(request)
        back = RedirectResponse("/chat", status_code=303)
        if form.get("reset"):
            talks.clear(who.subject)
            return back
        question = (form.get("question") or "").strip()
        if not question:
            raise HTTPException(status_code=400, detail="ask something")
        if len(question) > MAX_QUESTION_CHARS:
            raise HTTPException(status_code=413, detail="question too long")
        lock = talks.lock(who.subject)
        if lock.locked():
            raise HTTPException(
                status_code=409, detail="your last question is still being answered"
            )
        async with lock:
            router = (router_factory or router_from_env)()
            try:
                async with sessionmaker() as session:
                    turn = await _ask(session, router, talks.turns(who.subject), question)
            finally:
                await router.aclose()
            talks.add(who.subject, turn)
        return back


__all__ = ["MAX_QUESTION_CHARS", "MAX_TURNS", "Conversations", "Turn", "mount_chat"]
