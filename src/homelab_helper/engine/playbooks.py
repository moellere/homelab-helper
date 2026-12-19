"""Remediation playbooks — findings become proposals, deterministically (Phase 7 slice 3).

A playbook is a pure mapping from one finding kind (and the identity its
``affected`` list carries) to one action manifest. The registry below is the
"Triage agent" the roadmap named, and it is deliberately not an LLM: a
finding's own fields decide which manifest is drafted, so nothing an
adversarial finding description says can pick a different action. An LLM may
*narrate* a finding (``helper findings narrate``); it never drafts here.

Drafting writes a PENDING ``ProposalLog`` (``proposed_by="playbook:<name>"``,
``finding_id`` set) and records the proposal on the finding's
``proposed_actions``. Policy and the operator decide from there, as for any
other proposal. Five guards keep this from looping or asking about noise:

- a finding must have persisted for ``min_age`` (default 15 min) before it is
  drafted for — a transient blip that the platform heals itself (an Argo CD app
  briefly OutOfSync under automated sync) never reaches a phone;
- one live proposal per finding — an existing PENDING proposal for the finding
  means nothing new is drafted;
- a cooldown after any decided proposal (accepted, rejected, deferred), so a
  fix that did not clear the finding is not retried every pass;
- a playbook marked ``redraft_after_success=False`` never drafts an action
  identical to one already executed for the same finding: a resize applied to a
  VM that has not restarted yet still *measures* as the old size, and drafting
  it again would only ask the operator for something already done;
- a pending playbook proposal whose finding has RESOLVED is withdrawn
  (``EXPIRED``) so the listener never asks about a problem that is gone.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from homelab_helper.db.enums import FindingKind, FindingStatus, ProposalOutcome
from homelab_helper.db.models import ProposalLog, ReconciliationFinding
from homelab_helper.engine.category_findings import category_of
from homelab_helper.engine.manifest import (
    ManifestError,
    build_argocd_artifact,
    build_artifact,
    build_k8s_upgrade_artifact,
    build_node_artifact,
    build_talos_artifact,
    build_workload_artifact,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_COOLDOWN = timedelta(hours=6)
DEFAULT_MIN_AGE = timedelta(minutes=15)


@dataclass(frozen=True)
class MaintenancePlan:
    """Which maintenance run a finding calls for. Fields only: planning reads the fleet."""

    plane: str
    node: str
    version: str | None = None

    @property
    def command(self) -> str:
        if self.plane == "talos":
            return f"helper maintenance plan-talos {self.node} --to {self.version}"
        return f"helper maintenance plan {self.node}"


@dataclass(frozen=True)
class PlannedRun:
    """A planner's answer for one finding."""

    run_id: str | None = None
    reason: str | None = None
    """Why no run was planned. The single-step draft is made instead."""
    deferred: bool = False
    """Another drafted run is still open: draft nothing for this finding yet."""


MaintenancePlanner = Callable[
    ["AsyncSession", MaintenancePlan, ReconciliationFinding], Awaitable[PlannedRun]
]


@dataclass(frozen=True)
class Draft:
    artifact: dict[str, Any]
    title: str
    blast_radius: str
    summary: str
    maintenance: MaintenancePlan | None = None
    """The rolling run this single step belongs to, when the fix is a whole-node procedure."""


Builder = Callable[[ReconciliationFinding], Draft | None]


@dataclass(frozen=True)
class Playbook:
    name: str
    finding_kind: FindingKind
    target_type: str
    build: Builder
    description: str
    redraft_after_success: bool = True
    """False when an executed draft's effect can lag its finding (see module docstring)."""


def _target(finding: ReconciliationFinding, target_type: str) -> str | None:
    for item in finding.affected or []:
        if item.get("target_type") == target_type and item.get("target_id"):
            return str(item["target_id"])
    return None


def _argocd_status(finding: ReconciliationFinding) -> dict[str, Any] | None:
    for ref in finding.evidence_refs or []:
        if ref.get("type") == "argocd_status":
            return ref
    return None


def _argocd_resync(finding: ReconciliationFinding) -> Draft | None:
    app = _target(finding, "argocd-app")
    status = _argocd_status(finding)
    if not app or status is None or status.get("sync") != "OutOfSync":
        return None
    try:
        artifact = build_argocd_artifact(application=app)
    except ManifestError:
        return None
    return Draft(
        artifact=artifact,
        title=f"Re-sync {app} (Argo CD drift)",
        blast_radius="single-service",
        summary=f"argocd-resync: sync application {app} to git",
    )


def _workload_restart(finding: ReconciliationFinding) -> Draft | None:
    wid = _target(finding, "workload")
    if not wid or wid.count("/") != 2:  # noqa: PLR2004 - namespace/kind/name
        return None
    namespace, kind, name = wid.split("/")
    try:
        artifact = build_workload_artifact(
            action_kind="workload-restart", namespace=namespace, kind=kind, name=name
        )
    except ManifestError:
        return None
    return Draft(
        artifact=artifact,
        title=f"Rollout restart {kind}/{name} in {namespace} (unhealthy)",
        blast_radius="single-service",
        summary=f"workload-restart: rollout restart {wid}",
    )


_RESIZE_CATEGORIES = {"cpu-grow", "cpu-shrink", "mem-grow", "mem-shrink"}
_MIB = 1024**2


def _rightsize(finding: ReconciliationFinding) -> Draft | None:
    """A rightsizing finding's proposed cores or memory → an executable resize.

    ``idle`` is deliberately not drafted: stopping or retiring a guest is the
    operator's call, not a sizing correction.
    """
    category = category_of(finding)
    if category not in _RESIZE_CATEGORIES:
        return None
    ev: dict[str, Any] = next(
        (dict(r) for r in finding.evidence_refs or [] if r.get("type") == "evidence"), {}
    )
    node, vmid, vm_kind = ev.get("node"), ev.get("vmid"), ev.get("vm_kind")
    if not node or not isinstance(vmid, int) or vm_kind not in ("qemu", "lxc"):
        return None
    name = ev.get("name") or f"{vm_kind}/{vmid}"
    cores: int | None = None
    memory_mib: int | None = None
    if category.startswith("cpu"):
        cores = ev.get("proposed_cores")
        if not isinstance(cores, int):
            return None
        change = f"cores {ev.get('allocated_cores'):g} → {cores}"
    else:
        proposed = ev.get("proposed_bytes")
        if not isinstance(proposed, int):
            return None
        memory_mib = proposed // _MIB
        change = f"memory {int(ev.get('allocated_bytes') or 0) // _MIB} → {memory_mib} MiB"
    try:
        artifact = build_artifact(
            action_kind="resize",
            node=str(node),
            vmid=vmid,
            vm_kind=str(vm_kind),
            cores=cores,
            memory_mib=memory_mib,
        )
    except ManifestError:
        return None
    return Draft(
        artifact=artifact,
        title=f"Resize {name}: {change}",
        blast_radius="single-host",
        summary=f"rightsize ({category}): {change}",
    )


def _node_update(finding: ReconciliationFinding) -> Draft | None:
    """A node with packages pending → an executable node update (and maintenance plan command).

    Only ``pve-updates``: a *mixed-versions* finding names the cluster, and the
    fix is updating each node, which this playbook already drafts one at a
    time. The draft says the node must be drained first, because the executor
    refuses an undrained node at dispatch — the proposal is honest about the
    prerequisite rather than failing when it is run.
    """
    if category_of(finding) != "pve-updates":
        return None
    node = _target(finding, "host")
    if not node:
        return None
    ev: dict[str, Any] = next(
        (dict(r) for r in finding.evidence_refs or [] if r.get("type") == "evidence"), {}
    )
    pending = ev.get("pending")
    try:
        artifact = build_node_artifact(node=node)
    except ManifestError:
        return None
    count = f"{pending} package(s)" if isinstance(pending, int) else "pending packages"
    return Draft(
        artifact=artifact,
        title=f"Update {node} ({count})",
        blast_radius="single-host",
        summary=(
            f"Apply {node}'s pending packages with apt dist-upgrade. Drain the node first "
            "(migrate its guests off) — the executor refuses an undrained node. There is no "
            "rollback: a package upgrade has no inverse, so this never runs unattended."
        ),
        maintenance=MaintenancePlan(plane="proxmox", node=node),
    )


def _cluster_upgrade(finding: ReconciliationFinding) -> Draft | None:
    """A ``talos-eol`` or ``k8s-eol`` finding → an upgrade draft + ``maintenance plan-talos`` command."""
    cat = category_of(finding)
    if cat not in ("talos-eol", "k8s-eol"):
        return None
    ev: dict[str, Any] = next(
        (dict(r) for r in finding.evidence_refs or [] if r.get("type") == "evidence"), {}
    )
    nodes = [str(n) for n in (ev.get("nodes") or []) if n]
    target_version = ev.get("recommended_version")
    if not nodes or not isinstance(target_version, str) or not target_version:
        return None
    first = nodes[0]
    try:
        if cat == "talos-eol":
            artifact = build_talos_artifact(
                node=first, version=target_version, hostnames=tuple(nodes)
            )
            return Draft(
                artifact=artifact,
                title=f"Upgrade Talos node {first} -> {target_version}",
                blast_radius="single-host",
                summary=(
                    f"Upgrade Talos on {first} to {target_version} "
                    f"(or plan the full rolling run across {', '.join(nodes)})."
                ),
                maintenance=MaintenancePlan(plane="talos", node=first, version=target_version),
            )
        artifact = build_k8s_upgrade_artifact(control_plane=first, version=target_version)
        return Draft(
            artifact=artifact,
            title=f"Upgrade Kubernetes -> {target_version} via {first}",
            blast_radius="cluster",
            summary=f"k8s-upgrade: upgrade Kubernetes control plane via {first} to {target_version}",
        )
    except ManifestError:
        return None


def _guest_start(finding: ReconciliationFinding) -> Draft | None:
    """A ``guest-stopped`` or ``guest-restart-pending`` drift finding → start or restart the guest."""
    cat = category_of(finding)
    if cat not in ("guest-stopped", "guest-restart-pending"):
        return None
    ev: dict[str, Any] = next(
        (dict(r) for r in finding.evidence_refs or [] if r.get("type") == "evidence"), {}
    )
    node, vmid, vm_kind = ev.get("node"), ev.get("vmid"), ev.get("vm_kind")
    if not node or not isinstance(vmid, int) or vm_kind not in ("qemu", "lxc"):
        return None
    name = ev.get("name") or f"{vm_kind}/{vmid}"
    action_kind = "start" if cat == "guest-stopped" else "restart"
    try:
        artifact = build_artifact(
            action_kind=action_kind,
            node=str(node),
            vmid=vmid,
            vm_kind=str(vm_kind),
        )
    except ManifestError:
        return None
    verb = "Start" if action_kind == "start" else "Restart"
    reason = (
        "expected running, observed stopped" if action_kind == "start" else "apply pending resize"
    )
    return Draft(
        artifact=artifact,
        title=f"{verb} {name} ({reason})",
        blast_radius="single-service",
        summary=f"guest-start ({action_kind}): {vm_kind}/{vmid} on {node}",
    )


PLAYBOOKS: tuple[Playbook, ...] = (
    Playbook(
        name="argocd-resync",
        finding_kind=FindingKind.DRIFT_CANDIDATE,
        target_type="argocd-app",
        build=_argocd_resync,
        description="Argo CD reports the app out of sync or unhealthy → sync it to git.",
    ),
    Playbook(
        name="guest-start",
        finding_kind=FindingKind.DRIFT_CANDIDATE,
        target_type="guest",
        build=_guest_start,
        description="An expected-running guest is stopped (or awaits a post-resize reboot) → start or restart it.",
    ),
    Playbook(
        name="workload-restart",
        finding_kind=FindingKind.WORKLOAD_UNHEALTHY,
        target_type="workload",
        build=_workload_restart,
        description="A settled workload has fewer ready replicas than desired → rollout restart.",
    ),
    Playbook(
        name="rightsize",
        finding_kind=FindingKind.RIGHTSIZING,
        target_type="guest",
        build=_rightsize,
        description="Usage history says a guest's cores or memory are wrong → resize to the proposed value.",
        redraft_after_success=False,
    ),
    Playbook(
        name="node-update",
        finding_kind=FindingKind.VERSION_DRIFT,
        target_type="host",
        build=_node_update,
        description="A node has packages pending → apt dist-upgrade it, once drained.",
    ),
    Playbook(
        name="cluster-upgrade",
        finding_kind=FindingKind.VERSION_DRIFT,
        target_type="cluster",
        build=_cluster_upgrade,
        description="Talos or Kubernetes minor is past/near EOL → draft the upgrade and rolling maintenance plan.",
    ),
)


def playbook_for(finding: ReconciliationFinding) -> Playbook | None:
    for pb in PLAYBOOKS:
        if pb.finding_kind is finding.kind and _target(finding, pb.target_type):
            return pb
    return None


@dataclass
class PlaybookResult:
    drafted: list[str] = field(default_factory=list)
    """``"<playbook> → <proposal id>"`` per new proposal."""
    skipped_live: list[str] = field(default_factory=list)
    """Findings that already have a pending proposal."""
    skipped_cooldown: list[str] = field(default_factory=list)
    """Findings whose last proposal was decided within the cooldown."""
    skipped_young: list[str] = field(default_factory=list)
    """Findings not yet open for ``min_age``."""
    withdrawn: list[str] = field(default_factory=list)
    """Pending playbook proposals expired because their finding resolved."""
    skipped_done: list[str] = field(default_factory=list)
    """Findings whose identical action was already executed (awaiting its effect)."""
    drafted_runs: list[str] = field(default_factory=list)
    """``"<playbook> → run <id>"`` per maintenance run drafted in place of a single step."""
    runs_not_planned: list[str] = field(default_factory=list)
    """``"<fingerprint>: <reason>"`` where a run could not be planned and the step was drafted."""
    runs_deferred: list[str] = field(default_factory=list)
    """Findings waiting on another drafted run to finish."""
    no_playbook: int = 0


async def _already_done(
    session: AsyncSession, finding: ReconciliationFinding, artifact: dict[str, Any]
) -> bool:
    accepted = (
        (
            await session.execute(
                select(ProposalLog).where(
                    ProposalLog.finding_id == finding.id,
                    ProposalLog.outcome == ProposalOutcome.USER_ACCEPTED,
                )
            )
        )
        .scalars()
        .all()
    )
    return any((p.artifact or {}).get("action") == artifact.get("action") for p in accepted)


async def _blocking_proposal(
    session: AsyncSession, finding: ReconciliationFinding, cooldown: timedelta, now: datetime
) -> str | None:
    rows = (
        (
            await session.execute(
                select(ProposalLog)
                .where(ProposalLog.finding_id == finding.id)
                .order_by(ProposalLog.proposed_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for p in rows:
        if p.outcome is ProposalOutcome.PENDING:
            return "live"
        if p.outcome in (
            ProposalOutcome.USER_ACCEPTED,
            ProposalOutcome.USER_REJECTED,
            ProposalOutcome.USER_DEFERRED,
        ):
            decided = p.outcome_at or p.proposed_at
            if decided.tzinfo is None:
                decided = decided.replace(tzinfo=UTC)
            if now - decided < cooldown:
                return "cooldown"
            return None
    return None


async def _withdraw_stale(session: AsyncSession, now: datetime) -> list[str]:
    rows = (
        (
            await session.execute(
                select(ProposalLog)
                .join(ReconciliationFinding, ReconciliationFinding.id == ProposalLog.finding_id)
                .where(
                    ProposalLog.outcome == ProposalOutcome.PENDING,
                    ProposalLog.proposed_by.like("playbook:%"),
                    ReconciliationFinding.status == FindingStatus.RESOLVED,
                )
            )
        )
        .scalars()
        .all()
    )
    for p in rows:
        p.outcome = ProposalOutcome.EXPIRED
        p.outcome_at = now
    return [str(p.id) for p in rows]


def _age(finding: ReconciliationFinding, now: datetime) -> timedelta:
    seen = finding.first_seen
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return now - seen


async def run_playbooks(
    session: AsyncSession,
    *,
    when: datetime | None = None,
    cooldown: timedelta = DEFAULT_COOLDOWN,
    min_age: timedelta = DEFAULT_MIN_AGE,
    planner: MaintenancePlanner | None = None,
) -> PlaybookResult:
    """Draft a proposal for every OPEN finding a playbook covers, with the guards above.

    With a ``planner``, a draft that belongs to a rolling procedure becomes the
    whole maintenance run instead of its one step. The planner reads the fleet;
    this function and the playbooks still decide only from the finding's fields.
    """
    now = when or datetime.now(UTC)
    result = PlaybookResult()
    result.withdrawn = await _withdraw_stale(session, now)
    findings = (
        (
            await session.execute(
                select(ReconciliationFinding)
                .where(ReconciliationFinding.status == FindingStatus.OPEN)
                .order_by(ReconciliationFinding.first_seen)
            )
        )
        .scalars()
        .all()
    )
    for finding in findings:
        pb = playbook_for(finding)
        if pb is None:
            result.no_playbook += 1
            continue
        draft = pb.build(finding)
        if draft is None:
            result.no_playbook += 1
            continue
        if _age(finding, now) < min_age:
            result.skipped_young.append(finding.fingerprint)
            continue
        blocker = await _blocking_proposal(session, finding, cooldown, now)
        if blocker == "live":
            result.skipped_live.append(finding.fingerprint)
            continue
        if blocker == "cooldown":
            result.skipped_cooldown.append(finding.fingerprint)
            continue
        if not pb.redraft_after_success and await _already_done(session, finding, draft.artifact):
            result.skipped_done.append(finding.fingerprint)
            continue
        if planner is not None and draft.maintenance is not None:
            planned = await planner(session, draft.maintenance, finding)
            if planned.deferred:
                result.runs_deferred.append(finding.fingerprint)
                continue
            if planned.run_id is not None:
                finding.proposed_actions = [
                    *[a for a in (finding.proposed_actions or []) if a.get("playbook") != pb.name],
                    {
                        "summary": f"Maintenance run drafted for {draft.maintenance.node}.",
                        "playbook": pb.name,
                        "maintenance_run_id": planned.run_id,
                        "maintenance_command": f"helper maintenance run {planned.run_id[:8]}",
                    },
                ]
                result.drafted_runs.append(f"{pb.name} → run {planned.run_id}")
                continue
            result.runs_not_planned.append(f"{finding.fingerprint}: {planned.reason}")
        proposal = ProposalLog(
            proposed_by=f"playbook:{pb.name}",
            finding_id=finding.id,
            title=draft.title[:512],
            description=f"{pb.description}\n\nFinding: {finding.title}\n{finding.description or ''}".strip(),
            artifact=draft.artifact,
            affected=list(finding.affected or []),
            blast_radius=draft.blast_radius,
        )
        session.add(proposal)
        await session.flush()
        action_entry: dict[str, Any] = {
            "summary": draft.summary,
            "playbook": pb.name,
            "proposal_id": str(proposal.id),
        }
        if draft.maintenance is not None:
            action_entry["maintenance_command"] = draft.maintenance.command
        finding.proposed_actions = [
            *[a for a in (finding.proposed_actions or []) if a.get("playbook") != pb.name],
            action_entry,
        ]
        result.drafted.append(f"{pb.name} → {proposal.id}")
    await session.flush()
    return result


__all__ = [
    "DEFAULT_COOLDOWN",
    "DEFAULT_MIN_AGE",
    "PLAYBOOKS",
    "Draft",
    "MaintenancePlan",
    "MaintenancePlanner",
    "PlannedRun",
    "Playbook",
    "PlaybookResult",
    "playbook_for",
    "run_playbooks",
]
