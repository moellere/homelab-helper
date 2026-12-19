"""Guest state — a guest that should be running and is not, or awaits a restart.

Two ``DRIFT_CANDIDATE`` categories, both read from Proxmox and nothing else:

- ``guest-stopped``: the guest's own config says ``onboot`` and it is observed
  stopped. Proxmox's start-at-boot flag is the operator's declaration that the
  guest is meant to run; no other signal counts. A template, a locked guest
  (a stop-mode backup holds it down on purpose) and a guest with a
  ``STOPPED_BY_DESIGN`` / ``DECOMMISSIONING`` intent are left alone.
- ``guest-restart-pending``: a running QEMU guest whose pending view holds a
  CPU or memory change that only a full stop/start applies.

Each guest is observed per category only when its read succeeded, so a config
that could not be fetched neither opens nor resolves anything. A guest absent
from a trusted listing was deleted at the source and its findings resolve.
The ``guest-start`` playbook drafts from these; the trust gate decides the rest.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from homelab_helper.db.enums import (
    FindingKind,
    FindingSeverity,
    FindingStatus,
    IntentState,
    IntentTargetType,
)
from homelab_helper.db.models import OperationalIntent, ReconciliationFinding
from homelab_helper.engine.category_findings import (
    CategoryIssue,
    category_of,
    reconcile_category_findings,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from homelab_helper.adapters.proxmox import ProxmoxAdapter

STOPPED = "guest-stopped"
RESTART_PENDING = "guest-restart-pending"
CATEGORIES = (STOPPED, RESTART_PENDING)
TARGET_TYPE = "guest"

RESIZE_KEYS = frozenset({"cores", "sockets", "vcpus", "memory", "cpu"})
"""Pending QEMU keys a restart is proposed for: the ones a resize or cpu-type change writes."""

_CONCURRENCY = 8


def _flag(value: Any) -> bool:
    return str(value).strip() in ("1", "True", "true")


def note_guest_config(vm: dict[str, Any], config: dict[str, Any]) -> None:
    """Record what the stopped-guest check needs from a config that was read."""
    vm["onboot"] = _flag(config.get("onboot", 0))
    vm["lock"] = str(config["lock"]) if config.get("lock") else None


async def annotate_pending_resizes(adapter: ProxmoxAdapter, vms: list[dict[str, Any]]) -> None:
    """Add ``pending_resize`` to each running QEMU guest whose pending view was read."""
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def annotate(vm: dict[str, Any]) -> None:
        try:
            async with gate:
                view = await adapter.vm_config(
                    str(vm["node"]), int(vm["vmid"]), "qemu", pending=True
                )
        except Exception:
            return
        vm["pending_resize"] = {
            key: {"current": row.get("value"), "pending": row.get("pending")}
            for key, row in view.items()
            if key in RESIZE_KEYS and row.get("pending") is not None
        }

    await asyncio.gather(
        *(
            annotate(vm)
            for vm in vms
            if vm.get("node")
            and vm.get("vmid") is not None
            and (vm.get("type") or "qemu") == "qemu"
            and vm.get("status") == "running"
            and not vm.get("template")
        )
    )


def _target(cluster: str, vm: dict[str, Any]) -> str:
    return f"{cluster}/{vm.get('vmid')}"


def _evidence(vm: dict[str, Any]) -> dict[str, Any]:
    return {
        "node": str(vm.get("node")),
        "vmid": int(vm["vmid"]),
        "vm_kind": str(vm.get("type") or "qemu"),
        "name": str(vm.get("name") or vm.get("vmid")),
    }


def guest_state_issues(
    cluster: str,
    vms: list[dict[str, Any]],
    *,
    stopped_by_design: frozenset[str] | set[str] = frozenset(),
) -> tuple[list[CategoryIssue], dict[str, set[tuple[str, str]]]]:
    """Issues plus, per category, the guests that category evaluated this run."""
    issues: list[CategoryIssue] = []
    seen: dict[str, set[tuple[str, str]]] = {c: set() for c in CATEGORIES}
    for vm in vms:
        if vm.get("vmid") is None or not vm.get("node") or vm.get("template"):
            continue
        target = _target(cluster, vm)
        label = f"{vm.get('type') or 'qemu'}/{vm['vmid']} ({vm.get('name') or 'unnamed'})"
        if "onboot" in vm:
            seen[STOPPED].add((TARGET_TYPE, target))
            if (
                vm["onboot"]
                and vm.get("status") == "stopped"
                and not vm.get("lock")
                and str(vm["vmid"]) not in stopped_by_design
            ):
                issues.append(
                    CategoryIssue(
                        kind=FindingKind.DRIFT_CANDIDATE,
                        category=STOPPED,
                        target_type=TARGET_TYPE,
                        target_id=target,
                        severity=FindingSeverity.MEDIUM,
                        title=f"{label} on {vm['node']} starts at boot but is stopped",
                        description=(
                            f"{label} has onboot set in Proxmox, so it is meant to run, and "
                            f"it is stopped on {vm['node']}. Start it, clear onboot, or "
                            "declare it stopped by design."
                        ),
                        evidence=_evidence(vm),
                    )
                )
        if "pending_resize" in vm:
            seen[RESTART_PENDING].add((TARGET_TYPE, target))
            pending = vm["pending_resize"]
            if pending:
                changes = ", ".join(
                    f"{k} {v['current']} -> {v['pending']}" for k, v in sorted(pending.items())
                )
                issues.append(
                    CategoryIssue(
                        kind=FindingKind.DRIFT_CANDIDATE,
                        category=RESTART_PENDING,
                        target_type=TARGET_TYPE,
                        target_id=target,
                        severity=FindingSeverity.LOW,
                        title=f"{label} on {vm['node']} needs a restart to apply {changes}",
                        description=(
                            f"{label} is running with a pending change ({changes}) that "
                            "QEMU applies only at a full stop and start."
                        ),
                        evidence={**_evidence(vm), "pending": pending},
                    )
                )
    return issues, seen


async def _stopped_by_design(session: AsyncSession, now: datetime) -> set[str]:
    """VMIDs whose VM/LXC intent says the guest is meant to be down."""
    rows = (
        (
            await session.execute(
                select(OperationalIntent).where(
                    OperationalIntent.target_type.in_((IntentTargetType.VM, IntentTargetType.LXC)),
                    OperationalIntent.intent.in_(
                        (IntentState.STOPPED_BY_DESIGN, IntentState.DECOMMISSIONING)
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    out: set[str] = set()
    for row in rows:
        review = row.review_at
        if review is not None and review.tzinfo is None:
            review = review.replace(tzinfo=UTC)
        if review is not None and review <= now:
            continue
        out.add(row.target_id.rsplit(":", 1)[-1])
    return out


async def _gone_targets(
    session: AsyncSession, cluster: str, listed: set[str]
) -> set[tuple[str, str]]:
    """Targets of this cluster's open guest findings whose guest left the listing."""
    rows = (
        (
            await session.execute(
                select(ReconciliationFinding).where(
                    ReconciliationFinding.kind == FindingKind.DRIFT_CANDIDATE,
                    ReconciliationFinding.status.in_(
                        (FindingStatus.OPEN, FindingStatus.ACKNOWLEDGED)
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    gone: set[tuple[str, str]] = set()
    for row in rows:
        if category_of(row) not in CATEGORIES:
            continue
        for a in row.affected or []:
            tid = str(a.get("target_id") or "")
            if (
                a.get("target_type") == TARGET_TYPE
                and tid.startswith(f"{cluster}/")
                and tid not in listed
            ):
                gone.add((TARGET_TYPE, tid))
    return gone


async def reconcile_guest_state(
    session: AsyncSession,
    cluster: str,
    vms: list[dict[str, Any]],
    *,
    when: datetime | None = None,
    listing_trusted: bool = True,
) -> dict[str, int]:
    """Open and resolve the two guest-state categories; returns activity counts."""
    now = when or datetime.now(UTC)
    issues, seen = guest_state_issues(
        cluster, vms, stopped_by_design=await _stopped_by_design(session, now)
    )
    gone: set[tuple[str, str]] = set()
    if listing_trusted:
        listed = {_target(cluster, vm) for vm in vms if vm.get("vmid") is not None}
        gone = await _gone_targets(session, cluster, listed)
    totals = {"opened": 0, "reopened": 0, "updated": 0, "resolved": 0}
    for category in CATEGORIES:
        result = await reconcile_category_findings(
            session,
            FindingKind.DRIFT_CANDIDATE,
            [i for i in issues if i.category == category],
            {category},
            when=now,
            observed_targets=seen[category] | gone,
        )
        for key, n in result.counts().items():
            totals[key] += n
    return totals


__all__ = [
    "CATEGORIES",
    "RESIZE_KEYS",
    "annotate_pending_resizes",
    "guest_state_issues",
    "note_guest_config",
    "reconcile_guest_state",
]
