"""Phase 14.3 — a playbook's draft becomes the whole maintenance run."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from homelab_helper.db.enums import (
    FindingKind,
    FindingStatus,
    MaintenanceStatus,
    ProposalOutcome,
)
from homelab_helper.db.models import MaintenanceRun, ProposalLog, ReconciliationFinding
from homelab_helper.db.session import session_scope
from homelab_helper.engine.listener import DEFAULT_SOURCES
from homelab_helper.engine.maintenance import (
    MaintenanceError,
    draft_run_for_finding,
    plan_talos_maintenance,
    withdraw_resolved_runs,
)
from homelab_helper.engine.playbooks import (
    MaintenancePlan,
    PlannedRun,
    run_playbooks,
)
from tests.test_maintenance import (  # noqa: F401
    GUESTS,
    NODE,
    NODES,
    make_proxmox,
    seed,
    sessionmaker,
)
from tests.test_talos_maintenance import CP, MEMBERS, NEW, _FakeCluster

if TYPE_CHECKING:
    import httpx

NOW = datetime.now(UTC)


def _updates_finding(node: str, fingerprint: str | None = None) -> ReconciliationFinding:
    return ReconciliationFinding(
        kind=FindingKind.VERSION_DRIFT,
        severity="low",
        fingerprint=fingerprint or f"pve-updates-{node}",
        title=f"{node}: 12 package updates pending",
        description="",
        affected=[{"target_type": "host", "target_id": node}],
        evidence_refs=[
            {"type": "category", "category": "pve-updates"},
            {"type": "evidence", "pending": 12},
        ],
        status=FindingStatus.OPEN,
        first_seen=NOW - timedelta(hours=1),
        last_seen=NOW,
    )


def _planner(requests: list[httpx.Request]) -> Any:
    async def plan(session: Any, plan: MaintenancePlan, finding: Any) -> PlannedRun:
        return await draft_run_for_finding(
            session,
            plan,
            finding,
            proxmox=lambda: make_proxmox(requests, guests=GUESTS, nodes=NODES),
            talos=lambda: _FakeCluster(MEMBERS),  # type: ignore[arg-type,return-value]
        )

    return plan


async def test_a_pve_updates_finding_drafts_the_whole_run_once(sessionmaker) -> None:  # noqa: F811
    async with session_scope(sessionmaker) as s:
        await seed(s)
        finding = _updates_finding(NODE)
        s.add(finding)
        await s.flush()

        first = await run_playbooks(s, when=NOW, planner=_planner([]))
        assert len(first.drafted_runs) == 1
        assert first.drafted == []
        run = (await s.execute(select(MaintenanceRun))).scalar_one()
        assert run.status is MaintenanceStatus.PLANNED
        assert run.created_by == "playbook"
        assert [st["kind"] for st in run.steps][3:5] == ["node-update", "node-reboot"]

        proposals = (await s.execute(select(ProposalLog))).scalars().all()
        assert len(proposals) == len(run.steps)
        assert {p.finding_id for p in proposals} == {finding.id}
        # The listener asks about playbook: and agent: proposals; a run's steps are neither.
        assert not any(p.proposed_by.startswith(DEFAULT_SOURCES) for p in proposals)
        action = finding.proposed_actions[0]
        assert action["maintenance_run_id"] == str(run.id)
        assert action["maintenance_command"] == f"helper maintenance run {str(run.id)[:8]}"

        again = await run_playbooks(s, when=NOW, planner=_planner([]))
        assert again.drafted_runs == []
        assert again.skipped_live == [finding.fingerprint]
        assert len((await s.execute(select(MaintenanceRun))).scalars().all()) == 1


async def test_without_a_planner_the_single_step_is_drafted_as_before(sessionmaker) -> None:  # noqa: F811
    async with session_scope(sessionmaker) as s:
        await seed(s)
        finding = _updates_finding(NODE)
        s.add(finding)
        await s.flush()
        result = await run_playbooks(s, when=NOW)
        assert len(result.drafted) == 1
        assert (
            finding.proposed_actions[0]["maintenance_command"] == f"helper maintenance plan {NODE}"
        )
        assert (await s.execute(select(MaintenanceRun))).scalars().all() == []


async def test_a_run_that_cannot_be_planned_leaves_nothing_and_falls_back(sessionmaker) -> None:  # noqa: F811
    async with session_scope(sessionmaker) as s:
        await seed(s)
        # pve2 is a known host with no SSH credentials: the plan refuses before any drain.
        finding = _updates_finding("pve2")
        s.add(finding)
        await s.flush()
        result = await run_playbooks(s, when=NOW, planner=_planner([]))
        assert result.drafted_runs == []
        assert len(result.runs_not_planned) == 1
        assert result.runs_not_planned[0].startswith(f"{finding.fingerprint}: ")
        assert len(result.drafted) == 1
        assert (await s.execute(select(MaintenanceRun))).scalars().all() == []
        proposals = (await s.execute(select(ProposalLog))).scalars().all()
        assert [p.proposed_by for p in proposals] == ["playbook:node-update"]


async def test_one_drafted_run_at_a_time_then_withdrawn_when_the_finding_resolves(
    sessionmaker,  # noqa: F811
) -> None:
    async with session_scope(sessionmaker) as s:
        host = await seed(s)
        first, second = _updates_finding(NODE), _updates_finding(NODE, "pve-updates-again")
        first.first_seen = NOW - timedelta(hours=2)
        s.add_all([first, second])
        await s.flush()
        result = await run_playbooks(s, when=NOW, planner=_planner([]))
        assert len(result.drafted_runs) == 1
        assert result.runs_deferred == [second.fingerprint]
        assert result.drafted == []

        assert await withdraw_resolved_runs(s) == []
        first.status = FindingStatus.RESOLVED
        await s.flush()
        run = (await s.execute(select(MaintenanceRun))).scalar_one()
        assert await withdraw_resolved_runs(s) == [str(run.id)]
        assert run.status is MaintenanceStatus.ABORTED
        proposals = (await s.execute(select(ProposalLog))).scalars().all()
        assert all(p.outcome is not ProposalOutcome.PENDING for p in proposals)
        assert host.hostname == NODE


async def test_a_run_someone_started_is_never_withdrawn(sessionmaker) -> None:  # noqa: F811
    async with session_scope(sessionmaker) as s:
        await seed(s)
        finding = _updates_finding(NODE)
        s.add(finding)
        await s.flush()
        await run_playbooks(s, when=NOW, planner=_planner([]))
        run = (await s.execute(select(MaintenanceRun))).scalar_one()
        run.status = MaintenanceStatus.RUNNING
        finding.status = FindingStatus.RESOLVED
        await s.flush()
        assert await withdraw_resolved_runs(s) == []
        assert run.status is MaintenanceStatus.RUNNING


async def test_a_kubernetes_only_run_is_one_step_and_needs_some_version(sessionmaker) -> None:  # noqa: F811
    import pytest

    cluster = _FakeCluster(MEMBERS)
    async with session_scope(sessionmaker) as s:
        with pytest.raises(MaintenanceError, match="version"):
            await plan_talos_maintenance(s, cluster, CP, None, actor="e")  # type: ignore[arg-type]
        run = await plan_talos_maintenance(
            s,
            cluster,  # type: ignore[arg-type]
            CP,
            None,
            actor="e",
            kubernetes="1.37.2",
        )
        assert [st["kind"] for st in run.steps] == ["k8s-upgrade"]
        assert run.plane == "talos"
        assert NEW  # the Talos target is not involved
