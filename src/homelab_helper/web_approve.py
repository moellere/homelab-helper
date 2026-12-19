"""Approve or Deny from the "Waiting on you" page (Phase 16.2).

The one route on the web app that is not a ``GET``, mounted only by ``helper
serve --approvals`` and only when browser sign-in is configured. It writes a
``WebAnswer`` row and nothing else: this process builds no adapter, holds no
write credential and never imports the executor. The approval listener, on
the host that does hold them, reads the row, puts the answer on the audit
spine and runs an approved proposal through the same gate as a tap on the
phone (``engine/listener.settle_web_answers``).

A post is accepted only from a signed-in session, with the form token that
session's page carried, and from this site's own origin.
"""

from __future__ import annotations

import uuid  # noqa: TC003 - FastAPI resolves the route annotation at runtime
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from homelab_helper.db.enums import ProposalOutcome
from homelab_helper.db.models import ProposalLog, WebAnswer

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from homelab_helper.web_auth import BrowserLogin

MAX_FORM_BYTES = 4096
ANSWERS = {"approve": True, "deny": False}


def _origin(url: str) -> str:
    scheme, _, rest = url.partition("://")
    return f"{scheme}://{rest.split('/', 1)[0]}".lower()


def mount_approvals(
    app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], login: BrowserLogin
) -> None:
    site = _origin(login.cfg.public_url)

    @app.post("/approvals/{proposal_id}/answer")
    async def answer(proposal_id: uuid.UUID, request: Request) -> Response:
        who = login.session(request)
        if who is None:
            raise HTTPException(status_code=401, detail="sign in first")
        if _origin(request.headers.get("origin", "")) != site:
            raise HTTPException(status_code=403, detail="posted from another site")
        raw = await request.body()
        if len(raw) > MAX_FORM_BYTES:
            raise HTTPException(status_code=413, detail="form too large")
        form = {k: v[-1] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
        if not login.form_token_ok(who, form.get("token")):
            raise HTTPException(status_code=403, detail="form expired; reload the page")
        if form.get("answer") not in ANSWERS:
            raise HTTPException(status_code=400, detail="answer must be approve or deny")
        async with sessionmaker() as session:
            proposal = await session.get(ProposalLog, proposal_id)
            if proposal is None or (proposal.artifact or {}).get("kind") != "action":
                raise HTTPException(status_code=404, detail="no such proposal")
            if proposal.outcome is not ProposalOutcome.PENDING:
                raise HTTPException(status_code=409, detail="that proposal is already decided")
            row = (
                await session.execute(select(WebAnswer).where(WebAnswer.proposal_id == proposal_id))
            ).scalar_one_or_none()
            if row is not None and row.settled_at is None:
                raise HTTPException(status_code=409, detail="that proposal already has an answer")
            if row is None:
                row = WebAnswer(proposal_id=proposal_id)
                session.add(row)
            row.approved = ANSWERS[form["answer"]]
            row.responder = who.name
            row.subject = who.subject
            row.answered_at = datetime.now(UTC)
            row.settled_at = None
            row.outcome = None
            await session.commit()
        return RedirectResponse("/approvals", status_code=303)


__all__ = ["mount_approvals"]
