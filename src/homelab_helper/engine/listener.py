"""Approval listener — asks the operator about agent- and playbook-drafted proposals.

Phase 7 slice 3. ``execute_proposal`` on the MCP surface asks for one proposal
while an agent waits. This is the operator-side counterpart for everything
drafted without an MCP session attached — a playbook pass, a cloud agent — so
those proposals still reach the phone. One pass:

1. pending action proposals whose ``proposed_by`` has one of the listened
   prefixes (``playbook:``, ``agent:`` by default);
2. skip any that were answered (a ``TrustHistory`` approval event with a
   responder — Approve or Deny is final). A prompt that *expired* is not an
   answer: it is asked again once ``REASK_AFTER`` has passed, up to
   ``MAX_ASKS`` times in all, because a missed notification is not a "no";
3. skip any the policy would refuse outright (PROPOSE / BLOCK, decided
   pessimistically) — nothing to ask;
4. ask about every remaining proposal **at once** — one prompt each, all on
   the phone together, all waiting the same window — then
5. re-read each proposal (another process may have decided it during the
   wait), record the answer on the audit spine, and run only the approved,
   still-pending ones through the executor, one at a time, each committed on
   its own. A Deny or an expired prompt is final for this pass even when the
   executor, with rollback verified, would have run the action unasked: the
   phone was asked, so its answer stands. The executor's gate, receipts and
   escalation apply unchanged.

``listener_lock`` keeps two passes from overlapping on Postgres (a pass can
outlast the cron interval while prompts wait).

Never consulted for anything above CONFIRM's authority; never passes an
override. The listener is a trigger, like the MCP tool, not an authority.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from homelab_helper.db.enums import AutonomyLevel, ProposalOutcome
from homelab_helper.db.models import ProposalLog, TrustHistory, WebAnswer
from homelab_helper.db.session import advisory_lock
from homelab_helper.engine.approval import ApprovalResult
from homelab_helper.engine.executor import (
    ActionManifest,
    ExecutionRefused,
    ManifestError,
    execute_proposal,
    parse_manifest,
    record_approval,
)
from homelab_helper.engine.trust import Decision, as_utc, decide, load_trust_context

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from homelab_helper.engine.approval import ApprovalChannel
    from homelab_helper.engine.notify import Notifier

DEFAULT_SOURCES: tuple[str, ...] = ("playbook:", "agent:")
REASK_AFTER = timedelta(hours=2)
MAX_ASKS = 3
LISTENER_LOCK_KEY = 0x484C4C53
"""Postgres advisory-lock key held for the length of one listener pass."""

Adapters = tuple[Any, Any, Any, Any, Any, Any]
AdaptersFor = Callable[[ActionManifest], Awaitable["Adapters | str"]]
"""Resolve ``(proxmox, k8s, argocd, unifi, ssh, talos)`` for one manifest, or a message naming what is missing."""


@dataclass
class ListenerResult:
    asked: list[str] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)
    declined: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    """Policy said PROPOSE / BLOCK — nothing to ask."""
    already_asked: int = 0
    unconfigured: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


async def _ask_state(session: AsyncSession, proposal: ProposalLog, now: datetime) -> str:
    """``ask`` | ``answered`` | ``waiting`` (expired recently, or out of asks)."""
    events = (
        (
            await session.execute(
                select(TrustHistory)
                .where(TrustHistory.proposal_id == proposal.id, TrustHistory.event == "approval")
                .order_by(TrustHistory.at)
            )
        )
        .scalars()
        .all()
    )
    if not events:
        return "ask"
    if any((e.detail or {}).get("responder") for e in events):
        return "answered"
    if len(events) >= MAX_ASKS:
        return "waiting"
    last = events[-1].at
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return "ask" if now - last >= REASK_AFTER else "waiting"


async def _pessimistic(session: AsyncSession, proposal: ProposalLog, m: ActionManifest) -> Decision:
    action = m.request(proposal.proposed_by)
    return decide(action, await load_trust_context(session, action))


async def ask_pending(
    session: AsyncSession,
    *,
    channel: ApprovalChannel,
    adapters_for: AdaptersFor,
    sources: tuple[str, ...] = DEFAULT_SOURCES,
    actor: str = "listener",
    limit: int = 20,
    notifier: Notifier | None = None,
) -> ListenerResult:
    """One listener pass over pending proposals from the listened sources."""
    result = ListenerResult()
    rows = (
        (
            await session.execute(
                select(ProposalLog)
                .where(ProposalLog.outcome == ProposalOutcome.PENDING)
                .order_by(ProposalLog.proposed_at)
            )
        )
        .scalars()
        .all()
    )
    candidates = [
        p
        for p in rows
        if (p.artifact or {}).get("kind") == "action"
        and any(p.proposed_by.startswith(src) for src in sources)
    ]

    # ``limit`` bounds the prompts sent, not the rows looked at: proposals that
    # will never be asked (answered, or at PROPOSE) must not use up the pass.
    now = datetime.now(UTC)
    ready: list[tuple[ProposalLog, ActionManifest, Decision, Adapters]] = []
    for proposal in candidates:
        if len(ready) >= limit:
            break
        pid = str(proposal.id)
        if await _ask_state(session, proposal, now) != "ask":
            result.already_asked += 1
            continue
        try:
            manifest = parse_manifest(proposal)
        except ManifestError as exc:
            result.errors.append(f"{pid[:8]}: {exc}")
            continue
        decision = await _pessimistic(session, proposal, manifest)
        if decision.level in (AutonomyLevel.PROPOSE, AutonomyLevel.BLOCK):
            result.refused.append(f"{pid[:8]} {manifest.cell_key} ({decision.level.value})")
            continue
        resolved = await adapters_for(manifest)
        if isinstance(resolved, str):
            result.unconfigured.append(f"{pid[:8]}: {resolved}")
            continue
        ready.append((proposal, manifest, decision, resolved))

    # Every prompt goes out together; each waits the channel's full window.
    async def _ask(item: tuple[ProposalLog, ActionManifest, Decision, Any]) -> ApprovalResult:
        proposal, manifest, decision, _ = item
        return await channel.request(
            manifest,
            decision,
            proposal_id=str(proposal.id),
            title=proposal.title,
            why=_why(proposal),
        )

    await session.commit()  # hold no transaction open across the prompt window
    answers = await asyncio.gather(*(_ask(item) for item in ready), return_exceptions=True)

    try:
        for (proposal, manifest, _decision, adapters), answer in zip(ready, answers, strict=True):
            pid = str(proposal.id)
            if isinstance(answer, BaseException):
                result.errors.append(f"{pid[:8]}: approval channel failed: {answer}")
                continue
            result.asked.append(pid[:8])
            await _settle(
                session,
                proposal,
                manifest,
                adapters,
                answer,
                result,
                actor=actor,
                notifier=notifier,
            )
    finally:
        for _p, _m, _d, (proxmox, _k8s, argocd, unifi, _ssh, _talos) in ready:
            for a in (proxmox, argocd, unifi):
                close = getattr(a, "aclose", None)
                if close is not None:
                    await close()
    return result


async def _settle(
    session: AsyncSession,
    proposal: ProposalLog,
    manifest: ActionManifest,
    adapters: Adapters,
    answer: ApprovalResult,
    result: ListenerResult,
    *,
    actor: str,
    notifier: Notifier | None,
) -> None:
    """Act on one answer: run it only if approved and still pending; commit either way."""
    pid = str(proposal.id)
    await session.refresh(proposal)  # another process may have decided it during the wait
    if not answer.approved or proposal.outcome is not ProposalOutcome.PENDING:
        await record_approval(session, answer, manifest=manifest, proposal=proposal, actor=actor)
        await session.commit()
        why = answer.summary if not answer.approved else f"now {proposal.outcome.value}"
        result.declined.append(f"{pid[:8]}: {why} — not executed")
        return
    proxmox, k8s, argocd, unifi, ssh, talos = adapters
    consulted: list[bool] = []

    async def _confirm(m: ActionManifest, d: Decision) -> ApprovalResult:
        consulted.append(True)
        return answer

    try:
        outcome = await execute_proposal(
            session,
            proposal,
            proxmox,
            actor=actor,
            confirm_cb=_confirm,
            override=None,
            k8s_adapter=k8s,
            argocd_adapter=argocd,
            unifi_adapter=unifi,
            ssh_adapter=ssh,
            talos_adapter=talos,
            notifier=notifier,
        )
    except ExecutionRefused as exc:
        if not consulted:
            await record_approval(
                session, answer, manifest=manifest, proposal=proposal, actor=actor
            )
        await session.commit()
        result.declined.append(f"{pid[:8]}: {exc}")
        return
    if not consulted:  # the final decision was AUTONOMOUS; the yes still goes on record
        await record_approval(session, answer, manifest=manifest, proposal=proposal, actor=actor)
    await session.commit()
    note = f" ({outcome.notification})" if outcome.notification else ""
    result.executed.append(f"{pid[:8]} {manifest.cell_key} -> {outcome.outcome}{note}")


WEB_CHANNEL = "web"
WEB_APPROVERS_VAR = "HOMELAB_HELPER_WEB_APPROVERS"
WEB_ANSWER_TTL = REASK_AFTER
"""An approval the listener could not pick up within this long is not acted on."""


def _web_approvers() -> frozenset[str]:
    """Names allowed to approve on the web; empty means anyone who could sign in."""
    raw = os.environ.get(WEB_APPROVERS_VAR, "")
    return frozenset(n.strip() for n in raw.split(",") if n.strip())


async def settle_web_answers(
    session: AsyncSession,
    *,
    adapters_for: AdaptersFor,
    actor: str = "listener",
    notifier: Notifier | None = None,
) -> ListenerResult:
    """Act on the answers people gave on the web pages (``WebAnswer`` rows).

    The same rules as a tap on the phone: one answer for one proposal, the
    policy decided pessimistically first so a PROPOSE or BLOCK cell runs
    nothing whoever approved, the answer recorded on the audit spine as an
    ``approval`` event (channel ``web``, the signed-in person as responder),
    and an approved, still-pending proposal run through the executor with no
    override. A name outside ``HOMELAB_HELPER_WEB_APPROVERS``, when that is
    set, cannot approve.
    """
    result = ListenerResult()
    allowed = _web_approvers()
    waiting = (
        (
            await session.execute(
                select(WebAnswer)
                .where(WebAnswer.settled_at.is_(None))
                .order_by(WebAnswer.answered_at)
            )
        )
        .scalars()
        .all()
    )
    for row in waiting:
        proposal = await session.get(ProposalLog, row.proposal_id)
        before = set(_lines(result))
        try:
            await _settle_web_answer(
                session, row, proposal, allowed, result, adapters_for, actor, notifier
            )
        except ManifestError as exc:
            result.errors.append(f"{str(row.proposal_id)[:8]}: {exc}")
        new = [line for line in _lines(result) if line not in before]
        row.settled_at = datetime.now(UTC)
        row.outcome = (new[-1] if new else "no action")[:255]
        await session.commit()
    return result


def _lines(result: ListenerResult) -> list[str]:
    return [*result.declined, *result.refused, *result.errors, *result.executed]


async def _settle_web_answer(
    session: AsyncSession,
    row: WebAnswer,
    proposal: ProposalLog | None,
    allowed: frozenset[str],
    result: ListenerResult,
    adapters_for: AdaptersFor,
    actor: str,
    notifier: Notifier | None,
) -> None:
    pid = str(row.proposal_id)
    if proposal is None or proposal.outcome is not ProposalOutcome.PENDING:
        state = "gone" if proposal is None else proposal.outcome.value
        result.declined.append(f"{pid[:8]}: proposal is {state} — web answer not used")
        return
    manifest = parse_manifest(proposal)
    detail: dict[str, Any] = {"subject": row.subject, "answered_at": row.answered_at.isoformat()}
    permitted = True
    if row.approved and allowed and row.responder not in allowed:
        permitted = False
        detail["reason"] = f"{row.responder} is not in {WEB_APPROVERS_VAR}"
    elif row.approved and datetime.now(UTC) - as_utc(row.answered_at) > WEB_ANSWER_TTL:
        permitted = False
        detail["reason"] = "the approval is too old to act on; answer again"
    answer = ApprovalResult(
        approved=row.approved and permitted,
        channel=WEB_CHANNEL,
        responder=row.responder,
        detail=detail,
    )
    result.asked.append(pid[:8])
    if answer.approved:
        decision = await _pessimistic(session, proposal, manifest)
        if decision.level in (AutonomyLevel.PROPOSE, AutonomyLevel.BLOCK):
            await record_approval(
                session, answer, manifest=manifest, proposal=proposal, actor=actor
            )
            result.refused.append(f"{pid[:8]} {manifest.cell_key} ({decision.level.value})")
            return
        resolved = await adapters_for(manifest)
        if isinstance(resolved, str):
            result.unconfigured.append(f"{pid[:8]}: {resolved}")
            result.errors.append(f"{pid[:8]}: {resolved} — not executed")
            return
        try:
            await _settle(
                session,
                proposal,
                manifest,
                resolved,
                answer,
                result,
                actor=actor,
                notifier=notifier,
            )
        finally:
            proxmox, _k8s, argocd, unifi, _ssh, _talos = resolved
            for a in (proxmox, argocd, unifi):
                close = getattr(a, "aclose", None)
                if close is not None:
                    await close()
        return
    await record_approval(session, answer, manifest=manifest, proposal=proposal, actor=actor)
    result.declined.append(f"{pid[:8]}: {answer.summary} — not executed")


def listener_lock(engine: AsyncEngine) -> AbstractAsyncContextManager[bool]:
    """The listener's advisory lock for one pass; yields ``False`` if another pass has it."""
    return advisory_lock(engine, LISTENER_LOCK_KEY)


def _why(proposal: ProposalLog) -> str | None:
    """The finding's first sentence, from a playbook draft's description."""
    text = (proposal.description or "").strip()
    if not text:
        return None
    last = [line for line in text.splitlines() if line.strip()][-1]
    return last.split(". ")[0]


__all__ = [
    "DEFAULT_SOURCES",
    "LISTENER_LOCK_KEY",
    "MAX_ASKS",
    "REASK_AFTER",
    "WEB_APPROVERS_VAR",
    "WEB_CHANNEL",
    "AdaptersFor",
    "ListenerResult",
    "ask_pending",
    "listener_lock",
    "settle_web_answers",
]
