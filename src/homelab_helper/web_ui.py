"""Web UI — read-only pages over the harness database (Phase 16.1).

``helper serve`` mounts these on the status endpoint's app. Every page is a
``GET`` rendered from persisted rows: no adapter is built, nothing on the
network is contacted, so the pages work with every source down. There is no
route here that acknowledges a finding, approves a proposal or touches the
trust gradient, and ``tests/test_web_ui.py`` holds the app to GET-only and to
never importing the executor or an LLM. With ``helper serve --approvals`` the
"Waiting on you" page also draws Approve and Deny forms; the route they post
to lives in ``web_approve`` and only records the answer.

The pages are plain server-rendered HTML with one stylesheet and no script of
their own (the diagram page loads the same pinned mermaid.js as ``helper
diagram --format html``; without it the page still shows the source). Every
value is HTML-escaped and passed through ``secrets.redact``.
"""

from __future__ import annotations

import html
import json
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from homelab_helper import __version__
from homelab_helper.db.enums import FindingSeverity, ProposalOutcome
from homelab_helper.db.models import (
    ExecutionReceipt,
    Host,
    MaintenanceRun,
    ProposalLog,
    ReconciliationFinding,
    WebAnswer,
)
from homelab_helper.engine.diagram import MERMAID_CDN, build_model, render_mermaid
from homelab_helper.engine.status import OPEN_STATUSES, snapshot
from homelab_helper.engine.trust import as_utc
from homelab_helper.secrets import redact

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PAGE_LIMIT = 200
_SEVERITY_RANK = {s.value: i for i, s in enumerate(FindingSeverity)}
_NAV = (
    ("/", "Overview"),
    ("/findings", "Findings"),
    ("/approvals", "Waiting on you"),
    ("/receipts", "Actions taken"),
    ("/runs", "Maintenance"),
    ("/hosts", "Hosts"),
    ("/diagram", "Diagram"),
)
_extra_nav: ContextVar[tuple[tuple[str, str], ...]] = ContextVar("extra_nav", default=())


def with_nav(extra: tuple[tuple[str, str], ...]) -> Callable[[], Awaitable[None]]:
    """A route dependency that adds links to the navigation of the page being built."""

    async def _set() -> None:
        _extra_nav.set(extra)

    return _set


# The look: a rack label. Slate ink on cool paper, and one structural device,
# the rail down the left edge of a row, whose colour is the row's severity.
CSS = """
:root{--paper:#e9edf0;--panel:#f8fafb;--ink:#16242e;--quiet:#51626e;--rule:#b9c4cc;
--link:#1d4e89;--critical:#b3261e;--high:#c2570c;--medium:#8a6d00;--low:#51626e;
--info:#51626e;--ok:#1f6f4a;--attention:#8a6d00}
@media (prefers-color-scheme:dark){:root{--paper:#121b22;--panel:#1a2630;--ink:#e3eaee;
--quiet:#9fb0bb;--rule:#34444f;--link:#8ab8ee;--critical:#ff8a80;--high:#ffab6b;
--medium:#e6c84f;--low:#9fb0bb;--info:#9fb0bb;--ok:#6fd3a3;--attention:#e6c84f}}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);
font:16px/1.5 "Atkinson Hyperlegible","IBM Plex Sans","Segoe UI",system-ui,sans-serif;
font-variant-numeric:tabular-nums}
a{color:var(--link)}a:focus-visible{outline:3px solid var(--link);outline-offset:2px}
header{border-top:.5rem solid var(--health,var(--rule));background:var(--panel);
border-bottom:1px solid var(--rule)}
header nav,main{max-width:72rem;margin:0 auto;padding:0 1.25rem}
header nav{display:flex;flex-wrap:wrap;gap:.25rem 1.5rem;padding-block:.75rem}
header nav a{text-decoration:none;font-weight:600}
header nav a[aria-current]{color:var(--ink);text-decoration:underline;
text-underline-offset:.35em;text-decoration-thickness:2px}
main{padding-block:2rem 4rem}
h1{font-size:2.25rem;font-weight:700;line-height:1.15;margin:0 0 1rem;max-width:28ch;letter-spacing:-.01em}
h2{font-size:1.25rem;margin:2.5rem 0 .75rem}
p{max-width:70ch;margin:.5rem 0}
.quiet{color:var(--quiet)}
table{border-collapse:collapse;width:100%;background:var(--panel)}
th,td{text-align:left;padding:.55rem .75rem;border-bottom:1px solid var(--rule);
vertical-align:top}
th{font-weight:600;color:var(--quiet);font-size:.875rem}
tr.rail>:first-child{border-left:.4rem solid var(--rail,var(--rule))}
.critical{--rail:var(--critical)}.high{--rail:var(--high)}.medium{--rail:var(--medium)}
.low{--rail:var(--low)}.info{--rail:var(--info)}.succeeded{--rail:var(--ok)}
.failed{--rail:var(--critical)}.refused{--rail:var(--medium)}
.word{color:var(--rail);font-weight:600}
.turn{border-top:1px solid var(--rule);padding:.9rem 0;max-width:46rem}
.asked{font-weight:600;margin:0 0 .4rem}.said{white-space:pre-wrap;overflow-wrap:anywhere}
.said.refused{color:var(--quiet)}
.ask{display:grid;gap:.4rem;max-width:46rem;margin-top:1rem;justify-items:start}
.ask label{font-weight:600}
.ask textarea{font:inherit;width:100%;padding:.5rem;border:1px solid var(--rule);border-radius:.3rem;
background:var(--panel);color:var(--ink)}
.ask button,.reset button{font:inherit;font-weight:600;padding:.35rem .9rem;border-radius:.3rem;
cursor:pointer;border:1px solid var(--ink);background:var(--ink);color:var(--panel)}
.reset{margin-top:.75rem}.reset button.plain{background:transparent;color:var(--ink);font-weight:400}
.ask textarea:focus-visible,.ask button:focus-visible,.reset button:focus-visible{outline:2px solid var(--link);
outline-offset:2px}
.answer{margin-top:.6rem}.answer form{display:flex;gap:.5rem;flex-wrap:wrap}
.answer button{font:inherit;font-weight:600;padding:.35rem .9rem;border-radius:.3rem;cursor:pointer;
border:1px solid var(--ink);background:var(--ink);color:var(--panel)}
.answer button.deny{background:transparent;color:var(--ink)}
.answer button:focus-visible{outline:2px solid var(--link);outline-offset:2px}
.scroll{overflow-x:auto}
td code,td time,td .word,td a.name{white-space:nowrap}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.35rem 1.5rem;margin:1rem 0}
dt{color:var(--quiet)}dd{margin:0;overflow-wrap:anywhere}
pre{background:var(--panel);border:1px solid var(--rule);padding:1rem;overflow-x:auto;
font-size:.875rem}
code{font-size:.9em}
.facts{display:flex;flex-wrap:wrap;gap:.5rem 2.5rem;margin:1.5rem 0;padding:0;list-style:none}
.facts b{font-size:1.5rem;display:block;line-height:1.2}
footer{max-width:72rem;margin:0 auto;padding:1rem 1.25rem 2rem;color:var(--quiet);
font-size:.875rem}
@media (max-width:40rem){h1{font-size:1.75rem}th,td{padding:.45rem .5rem}}
"""


def _e(value: Any) -> str:
    """Escaped, redacted text for one value."""
    return html.escape(redact("" if value is None else str(value)))


def _when(dt: datetime | None, now: datetime) -> str:
    """``3 h ago`` with the exact UTC time on hover."""
    if dt is None:
        return '<span class="quiet">never</span>'
    stamp = as_utc(dt)
    seconds = max(0, int((now - stamp).total_seconds()))
    if seconds < 3600:  # noqa: PLR2004
        rough = f"{seconds // 60} min ago"
    elif seconds < 172800:  # noqa: PLR2004
        rough = f"{seconds // 3600} h ago"
    else:
        rough = f"{seconds // 86400} d ago"
    return f'<time datetime="{stamp.isoformat()}" title="{stamp:%Y-%m-%d %H:%M} UTC">{rough}</time>'


def _json(value: Any) -> str:
    return f"<pre>{_e(json.dumps(value, indent=2, sort_keys=True, default=str))}</pre>"


def _table(head: Iterable[str], rows: list[tuple[str, list[str]]], *, empty: str) -> str:
    """``rows`` are ``(rail class, cells)``; cells are already-escaped HTML."""
    if not rows:
        return f'<p class="quiet">{html.escape(empty)}</p>'
    out = ['<div class="scroll"><table><thead><tr>']
    out.extend(f'<th scope="col">{html.escape(h)}</th>' for h in head)
    out.append("</tr></thead><tbody>")
    for rail, cells in rows:
        out.append(f'<tr class="rail {html.escape(rail)}">')
        out.extend(f"<td>{c}</td>" for c in cells)
        out.append("</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


READ_ONLY_NOTE = "These pages only read; approve and run from the phone or the CLI."
APPROVALS_NOTE = (
    "An answer given here is only recorded; the approval listener checks policy and runs it."
)


def page(
    title: str,
    body: str,
    *,
    current: str,
    health: str | None = None,
    note: str = READ_ONLY_NOTE,
) -> HTMLResponse:
    nav = "".join(
        f'<a href="{href}"{" aria-current=page" if href == current else ""}>{label}</a>'
        for href, label in (*_NAV, *_extra_nav.get())
    )
    style = (
        f' style="--health:var(--{health})"' if health in {"ok", "attention", "critical"} else ""
    )
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(title)} - homelab-helper</title>"
        '<link rel="stylesheet" href="/ui.css"></head><body>'
        f'<header{style}><nav aria-label="Pages">{nav}</nav></header>'
        f"<main>{body}</main>"
        f"<footer>homelab-helper {html.escape(__version__)}. {html.escape(note)}"
        "</footer></body></html>"
    )
    return HTMLResponse(doc, headers={"Cache-Control": "no-store"})


def _finding_rows(findings: Iterable[ReconciliationFinding], now: datetime) -> list[Any]:
    return [
        (
            f.severity.value,
            [
                f'<span class="word">{_e(f.severity.value)}</span>',
                f'<a href="/findings/{_e(f.fingerprint)}">{_e(f.title)}</a>',
                _e(f.kind.value),
                _e(f.status.value),
                _when(f.last_seen, now),
            ],
        )
        for f in findings
    ]


async def _overview(session: AsyncSession, now: datetime) -> HTMLResponse:
    snap = await snapshot(session, now=now)
    inv, disc, trust, rec = (
        snap["inventory"],
        snap["discovery"],
        snap["trust"],
        snap["receipts_24h"],
    )
    worst = (
        (
            await session.execute(
                select(ReconciliationFinding).where(ReconciliationFinding.status.in_(OPEN_STATUSES))
            )
        )
        .scalars()
        .all()
    )
    worst = sorted(worst, key=lambda f: (_SEVERITY_RANK.get(f.severity.value, 99), f.title))[:8]
    last = datetime.fromisoformat(disc["last_run_at"]) if disc["last_run_at"] else None
    body = (
        f"<h1>{_e(snap['headline'])}</h1>"
        f'<p class="quiet">{disc["runs_24h"]} discovery run(s) in the last day, '
        f"the latest {_when(last, now)}.</p>"
        '<ul class="facts">'
        f'<li><b>{snap["proposals"]["pending"]}</b><a href="/approvals">waiting on you</a></li>'
        f"<li><b>{rec['succeeded']} / {rec['failed']} / {rec['refused']}</b>"
        '<a href="/receipts">done, failed, refused today</a></li>'
        f'<li><b>{inv["hosts"]}</b><a href="/hosts">hosts</a></li>'
        f"<li><b>{inv['virtual_machines']}</b>guests</li>"
        f"<li><b>{inv['services']}</b>services</li>"
        f"<li><b>{trust['cells']}</b>trust cells, {trust['open_windows']} window(s) open</li>"
        "</ul>"
        "<h2>Most serious open findings</h2>"
        + _table(
            ("Severity", "Finding", "Kind", "Status", "Last seen"),
            _finding_rows(worst, now),
            empty="Nothing is open.",
        )
    )
    return page("Overview", body, current="/", health=snap["health"])


async def _findings(session: AsyncSession, now: datetime, show: str) -> HTMLResponse:
    stmt = select(ReconciliationFinding)
    if show != "all":
        stmt = stmt.where(ReconciliationFinding.status.in_(OPEN_STATUSES))
    rows = (
        (await session.execute(stmt.order_by(ReconciliationFinding.last_seen.desc()).limit(1000)))
        .scalars()
        .all()
    )
    rows = sorted(rows, key=lambda f: _SEVERITY_RANK.get(f.severity.value, 99))[:PAGE_LIMIT]
    toggle = (
        '<a href="/findings">Show only open</a>'
        if show == "all"
        else '<a href="/findings?show=all">Include resolved and suppressed</a>'
    )
    body = (
        f"<h1>{'All' if show == 'all' else 'Open'} findings</h1>"
        f'<p class="quiet">{len(rows)} shown, most serious first. {toggle}</p>'
        + _table(
            ("Severity", "Finding", "Kind", "Status", "Last seen"),
            _finding_rows(rows, now),
            empty="No findings. Run `helper discover` to look at the lab.",
        )
    )
    return page("Findings", body, current="/findings")


async def _finding(session: AsyncSession, now: datetime, fingerprint: str) -> HTMLResponse:
    f = (
        await session.execute(
            select(ReconciliationFinding).where(ReconciliationFinding.fingerprint == fingerprint)
        )
    ).scalar_one_or_none()
    if f is None:
        raise HTTPException(status_code=404, detail="no finding with that fingerprint")
    affected = ", ".join(f"{a.get('type', '?')} {a.get('id', '?')}" for a in f.affected or [])
    body = (
        f"<h1>{_e(f.title)}</h1>"
        f'<p class="{_e(f.severity.value)}"><span class="word">{_e(f.severity.value)}</span>, '
        f"{_e(f.status.value)}</p>"
        f"<p>{_e(f.description)}</p>"
        "<dl>"
        f"<dt>Kind</dt><dd>{_e(f.kind.value)}</dd>"
        f"<dt>Affects</dt><dd>{_e(affected) or '<span class=quiet>not recorded</span>'}</dd>"
        f"<dt>First seen</dt><dd>{_when(f.first_seen, now)}</dd>"
        f"<dt>Last seen</dt><dd>{_when(f.last_seen, now)}</dd>"
        f"<dt>Fingerprint</dt><dd><code>{_e(f.fingerprint)}</code></dd>"
        + (f"<dt>Notes</dt><dd>{_e(f.notes)}</dd>" if f.notes else "")
        + "</dl>"
        + ("<h2>Evidence</h2>" + _json(f.evidence_refs) if f.evidence_refs else "")
        + ("<h2>Suggested actions</h2>" + _json(f.proposed_actions) if f.proposed_actions else "")
        + f"<p class=quiet>To act on it: <code>helper findings show {_e(f.fingerprint[:12])}</code></p>"
    )
    return page(f.title, body, current="/findings")


def _answer_cell(p: ProposalLog, given: WebAnswer | None, token: str, now: datetime) -> str:
    """The Approve / Deny form for one proposal, or what was already answered."""
    if given is not None and given.settled_at is None:
        word = "Approved" if given.approved else "Denied"
        return (
            f'<span class="word">{word}</span> by {_e(given.responder)}, '
            f"{_when(given.answered_at, now)}"
            '<br><span class="quiet">Waiting for the listener to pick it up.</span>'
        )
    last = (
        f'<br><span class="quiet">Last answer: {_e(given.outcome)}</span>'
        if given is not None and given.outcome
        else ""
    )
    return (
        f'<form method="post" action="/approvals/{_e(str(p.id))}/answer">'
        f'<input type="hidden" name="token" value="{_e(token)}">'
        '<button name="answer" value="approve">Approve</button>'
        '<button name="answer" value="deny" class="deny">Deny</button>'
        f"</form>{last}"
    )


async def _approvals(
    session: AsyncSession, now: datetime, form_token: str | None = None
) -> HTMLResponse:
    rows = (
        (
            await session.execute(
                select(ProposalLog)
                .where(ProposalLog.outcome == ProposalOutcome.PENDING)
                .order_by(ProposalLog.proposed_at)
                .limit(PAGE_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    actions = [p for p in rows if (p.artifact or {}).get("kind") == "action"]
    given: dict[Any, WebAnswer] = {}
    if form_token is not None and actions:
        found = await session.execute(
            select(WebAnswer).where(WebAnswer.proposal_id.in_([p.id for p in actions]))
        )
        given = {a.proposal_id: a for a in found.scalars()}
    table = _table(
        ("Proposal", "Reach", "Proposed by", "Waiting since", "Id"),
        [
            (
                "",
                [
                    _e(p.title)
                    + (
                        f'<br><span class="quiet">{_e(p.description)}</span>'
                        if p.description
                        else ""
                    )
                    + (
                        f'<div class="answer">{_answer_cell(p, given.get(p.id), form_token, now)}'
                        "</div>"
                        if form_token is not None
                        else ""
                    ),
                    _e(p.blast_radius),
                    _e(p.proposed_by),
                    _when(p.proposed_at, now),
                    f"<code>{_e(str(p.id)[:8])}</code>",
                ],
            )
            for p in actions
        ],
        empty="Nothing is waiting on you.",
    )
    how = (
        "Approve or deny here, from the phone notification, or run "
        if form_token is not None
        else "Approve from the phone notification, or run "
    )
    body = (
        "<h1>Waiting on you</h1>"
        "<p>Actions the harness has drafted and will not run without your word. "
        f"{how}<code>helper exec run &lt;id&gt;</code>.</p>"
        + (
            '<p class="quiet">An approval is acted on at the listener\'s next pass, and only '
            "where policy allows the action at all.</p>"
            if form_token is not None
            else ""
        )
        + table
    )
    return page(
        "Waiting on you",
        body,
        current="/approvals",
        note=APPROVALS_NOTE if form_token is not None else READ_ONLY_NOTE,
    )


async def _receipts(session: AsyncSession, now: datetime) -> HTMLResponse:
    rows = (
        (
            await session.execute(
                select(ExecutionReceipt)
                .order_by(ExecutionReceipt.executed_at.desc())
                .limit(PAGE_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    table = _table(
        ("Outcome", "Action", "Target", "Decided at", "By", "When"),
        [
            (
                r.outcome,
                [
                    f'<span class="word">{_e(r.outcome)}</span>'
                    + (f'<br><span class="quiet">{_e(r.error)}</span>' if r.error else ""),
                    _e((r.action or {}).get("action_kind")),
                    _e(json.dumps((r.action or {}).get("target", {}), sort_keys=True, default=str)),
                    _e(r.decision_level.value),
                    _e(r.actor),
                    _when(r.executed_at, now),
                ],
            )
            for r in rows
        ],
        empty="The harness has not run anything yet.",
    )
    body = "<h1>Actions taken</h1><p>Every action the executor ran or refused, newest first.</p>"
    return page("Actions taken", body + table, current="/receipts")


async def _runs(session: AsyncSession, now: datetime) -> HTMLResponse:
    rows = (
        (
            await session.execute(
                select(MaintenanceRun).order_by(MaintenanceRun.created_at.desc()).limit(PAGE_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    table = _table(
        ("Node", "Plane", "Status", "Steps", "Planned by", "Created"),
        [
            (
                "",
                [
                    _e(r.node),
                    _e(r.plane),
                    _e(r.status.value),
                    _e(
                        ", ".join(
                            f"{s.get('name') or s.get('kind') or '?'}: {s.get('state', '?')}"
                            for s in r.steps or []
                        )
                    ),
                    _e(r.created_by),
                    _when(r.created_at, now),
                ],
            )
            for r in rows
        ],
        empty="No maintenance runs. Plan one with `helper maintenance plan <node>`.",
    )
    body = (
        "<h1>Maintenance runs</h1><p>Drain, update, reboot and return, one gated step at a "
        "time. A planned run starts only with <code>helper maintenance run &lt;id&gt;</code>.</p>"
    )
    return page("Maintenance", body + table, current="/runs")


async def _hosts(session: AsyncSession, now: datetime) -> HTMLResponse:
    rows = (await session.execute(select(Host).order_by(Host.hostname))).scalars().all()
    table = _table(
        ("Host", "Address", "Architecture", "Power", "Found by", "Last discovered"),
        [
            (
                "",
                [
                    f'<a class="name" href="/hosts/{_e(h.hostname)}">{_e(h.hostname)}</a>',
                    _e(h.primary_ip),
                    _e(h.arch.value),
                    _e(h.power_policy.value),
                    _e(h.discovery_source.value),
                    _when(h.discovery_last_run, now),
                ],
            )
            for h in rows
        ],
        empty="No hosts yet. Run `helper discover` to find them.",
    )
    return page("Hosts", f"<h1>{len(rows)} hosts</h1>" + table, current="/hosts")


async def _host(session: AsyncSession, now: datetime, hostname: str) -> HTMLResponse:
    h = (await session.execute(select(Host).where(Host.hostname == hostname))).scalar_one_or_none()
    if h is None:
        raise HTTPException(status_code=404, detail="no host with that name")
    open_rows = (
        (
            await session.execute(
                select(ReconciliationFinding).where(ReconciliationFinding.status.in_(OPEN_STATUSES))
            )
        )
        .scalars()
        .all()
    )
    ids = {str(h.id), h.hostname}
    mine = [f for f in open_rows if any(a.get("id") in ids for a in f.affected or [])]
    caps = sorted((h.capabilities or {}).items())
    body = (
        f"<h1>{_e(h.hostname)}</h1><dl>"
        f"<dt>Address</dt><dd>{_e(h.primary_ip) or '<span class=quiet>unknown</span>'}</dd>"
        f"<dt>Architecture</dt><dd>{_e(h.arch.value)}</dd>"
        f"<dt>Power</dt><dd>{_e(h.power_policy.value)}</dd>"
        f"<dt>Found by</dt><dd>{_e(h.discovery_source.value)}</dd>"
        f"<dt>Last discovered</dt><dd>{_when(h.discovery_last_run, now)}</dd>"
        + (f"<dt>Notes</dt><dd>{_e(h.notes)}</dd>" if h.notes else "")
        + "</dl><h2>Open findings</h2>"
        + _table(
            ("Severity", "Finding", "Kind", "Status", "Last seen"),
            _finding_rows(mine, now),
            empty="Nothing open on this host.",
        )
        + "<h2>What it can do</h2>"
        + _table(
            ("Capability", "Value"),
            [
                ("", [_e(k), _e(json.dumps(v, default=str) if not isinstance(v, str) else v)])
                for k, v in caps
            ],
            empty="No capabilities recorded. Run `helper discover host` against it.",
        )
    )
    return page(h.hostname, body, current="/hosts")


async def _diagram(session: AsyncSession) -> HTMLResponse:
    src = render_mermaid(await build_model(session))
    body = (
        "<h1>What runs where</h1>"
        f'<pre class="mermaid">{_e(src)}</pre>'
        f"<details><summary>Mermaid source</summary><pre>{_e(src)}</pre></details>"
        f'<script src="{MERMAID_CDN}"></script>'
        "<script>window.mermaid&&mermaid.initialize({startOnLoad:true,theme:"
        "matchMedia('(prefers-color-scheme: dark)').matches?'dark':'default'});</script>"
    )
    return page("Diagram", body, current="/diagram")


def mount_ui(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    guard: Callable[..., object],
    form_token: Callable[[Request], str] | None = None,
    extra_nav: tuple[tuple[str, str], ...] = (),
) -> None:
    """Add the pages to ``app``. ``guard`` is the token check, applied to every page.

    ``form_token`` (only with ``--approvals``) makes the form token for the
    person a request comes from; with it the approvals page draws its forms.
    """
    deps = [Depends(guard), Depends(with_nav(extra_nav))]

    def _now() -> datetime:
        return datetime.now(UTC)

    @app.get("/ui.css", include_in_schema=False)
    async def stylesheet() -> Response:
        return Response(CSS, media_type="text/css")

    @app.get("/", dependencies=deps, response_class=HTMLResponse)
    async def overview() -> HTMLResponse:
        async with sessionmaker() as session:
            return await _overview(session, _now())

    @app.get("/findings", dependencies=deps, response_class=HTMLResponse)
    async def findings(show: str = "open") -> HTMLResponse:
        async with sessionmaker() as session:
            return await _findings(session, _now(), show)

    @app.get("/findings/{fingerprint}", dependencies=deps, response_class=HTMLResponse)
    async def finding(fingerprint: str) -> HTMLResponse:
        async with sessionmaker() as session:
            return await _finding(session, _now(), fingerprint)

    @app.get("/approvals", dependencies=deps, response_class=HTMLResponse)
    async def approvals(request: Request) -> HTMLResponse:
        token = form_token(request) if form_token is not None else None
        async with sessionmaker() as session:
            return await _approvals(session, _now(), token)

    @app.get("/receipts", dependencies=deps, response_class=HTMLResponse)
    async def receipts() -> HTMLResponse:
        async with sessionmaker() as session:
            return await _receipts(session, _now())

    @app.get("/runs", dependencies=deps, response_class=HTMLResponse)
    async def runs() -> HTMLResponse:
        async with sessionmaker() as session:
            return await _runs(session, _now())

    @app.get("/hosts", dependencies=deps, response_class=HTMLResponse)
    async def hosts() -> HTMLResponse:
        async with sessionmaker() as session:
            return await _hosts(session, _now())

    @app.get("/hosts/{hostname}", dependencies=deps, response_class=HTMLResponse)
    async def host(hostname: str) -> HTMLResponse:
        async with sessionmaker() as session:
            return await _host(session, _now(), hostname)

    @app.get("/diagram", dependencies=deps, response_class=HTMLResponse)
    async def diagram() -> HTMLResponse:
        async with sessionmaker() as session:
            return await _diagram(session)


__all__ = ["CSS", "PAGE_LIMIT", "mount_ui", "page"]
