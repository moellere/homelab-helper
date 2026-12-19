"""Guest-state findings: onboot guests observed stopped, running guests awaiting a restart."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from homelab_helper.db.base import Base
from homelab_helper.db.enums import FindingKind, FindingStatus, IntentState, IntentTargetType
from homelab_helper.db.models import OperationalIntent, ReconciliationFinding
from homelab_helper.db.session import make_engine, make_sessionmaker, session_scope
from homelab_helper.engine.category_findings import category_of
from homelab_helper.engine.guest_state import (
    annotate_pending_resizes,
    guest_state_issues,
    reconcile_guest_state,
)
from homelab_helper.engine.playbooks import playbook_for
from homelab_helper.engine.virt_reconcile import annotate_guest_storage


@pytest.fixture
async def engine():
    eng = make_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
def sessionmaker(engine):
    return make_sessionmaker(engine)


def _vm(vmid: int, status: str = "running", **extra: Any) -> dict[str, Any]:
    return {
        "vmid": vmid,
        "name": f"guest{vmid}",
        "node": "pve-a",
        "type": "qemu",
        "status": status,
        "template": False,
        **extra,
    }


async def _open(sessionmaker) -> dict[str, str]:
    async with session_scope(sessionmaker) as s:
        rows = (await s.execute(select(ReconciliationFinding))).scalars().all()
        return {
            f"{category_of(r)}:{r.affected[0]['target_id']}": r.status.value
            for r in rows
            if r.status is not FindingStatus.RESOLVED
        }


def test_only_an_onboot_guest_that_is_stopped_and_unlocked_is_an_issue() -> None:
    vms = [
        _vm(101, "stopped", onboot=True, lock=None),
        _vm(102, "stopped", onboot=False, lock=None),
        _vm(103, "stopped", onboot=True, lock="backup"),
        _vm(104, "running", onboot=True, lock=None),
        _vm(105, "stopped", onboot=True, lock=None, template=True),
        _vm(106, "stopped"),  # config unread: not evaluated
        _vm(107, "stopped", onboot=True, lock=None),
    ]
    issues, seen = guest_state_issues("lab", vms, stopped_by_design={"107"})
    assert [(i.category, i.target_id) for i in issues] == [("guest-stopped", "lab/101")]
    assert issues[0].evidence == {
        "node": "pve-a",
        "vmid": 101,
        "vm_kind": "qemu",
        "name": "guest101",
    }
    assert ("guest", "lab/106") not in seen["guest-stopped"]
    assert ("guest", "lab/105") not in seen["guest-stopped"]
    assert ("guest", "lab/102") in seen["guest-stopped"]


class _FakeProxmox:
    def __init__(self, pending: dict[int, Any], configs: dict[int, dict[str, Any]] | None = None):
        self.pending, self.configs, self.pending_reads = pending, configs or {}, []

    async def list_storage(self) -> list[dict[str, Any]]:
        return []

    async def vm_config(
        self, node: str, vmid: int, kind: str, *, pending: bool = False
    ) -> dict[str, Any]:
        if not pending:
            return self.configs[vmid]
        self.pending_reads.append(vmid)
        view = self.pending[vmid]
        if isinstance(view, Exception):
            raise view
        return view


async def test_config_read_records_onboot_and_lock() -> None:
    vms = [_vm(101), _vm(102), _vm(103)]
    fake = _FakeProxmox(
        {}, {101: {"onboot": 1}, 102: {"onboot": "0", "lock": "backup"}, 103: {"cores": 2}}
    )
    await annotate_guest_storage(fake, vms)  # type: ignore[arg-type]
    assert [(v["onboot"], v["lock"]) for v in vms] == [
        (True, None),
        (False, "backup"),
        (False, None),
    ]


async def test_pending_view_is_read_only_for_running_qemu_guests() -> None:
    vms = [
        _vm(101),
        _vm(102),
        _vm(103),
        _vm(104, "stopped"),
        _vm(105, type="lxc"),
    ]
    fake = _FakeProxmox(
        {
            101: {
                "memory": {"key": "memory", "value": 4096, "pending": 8192},
                "description": {"key": "description", "value": "a", "pending": "b"},
            },
            102: {"cores": {"key": "cores", "value": 2}},
            103: RuntimeError("boom"),
        }
    )
    await annotate_pending_resizes(fake, vms)  # type: ignore[arg-type]
    assert sorted(fake.pending_reads) == [101, 102, 103]
    assert vms[0]["pending_resize"] == {"memory": {"current": 4096, "pending": 8192}}
    assert vms[1]["pending_resize"] == {}
    assert "pending_resize" not in vms[2]

    issues, seen = guest_state_issues("lab", vms)
    assert [(i.category, i.target_id) for i in issues] == [("guest-restart-pending", "lab/101")]
    assert seen["guest-restart-pending"] == {("guest", "lab/101"), ("guest", "lab/102")}


async def test_findings_open_then_resolve_only_for_guests_that_were_read(sessionmaker) -> None:
    stopped = [
        _vm(101, "stopped", onboot=True, lock=None),
        _vm(102, "stopped", onboot=True, lock=None),
        _vm(103, pending_resize={"cores": {"current": 2, "pending": 4}}),
    ]
    async with session_scope(sessionmaker) as s:
        counts = await reconcile_guest_state(s, "lab", stopped)
    assert counts["opened"] == 3

    # 101 started; 102's config and 103's pending view could not be read this run.
    later = [_vm(101, onboot=True, lock=None), _vm(102, "stopped"), _vm(103)]
    async with session_scope(sessionmaker) as s:
        counts = await reconcile_guest_state(s, "lab", later)
    assert counts["resolved"] == 1
    assert await _open(sessionmaker) == {
        "guest-stopped:lab/102": "open",
        "guest-restart-pending:lab/103": "open",
    }


async def test_a_deleted_guest_resolves_only_under_a_trusted_listing(sessionmaker) -> None:
    async with session_scope(sessionmaker) as s:
        await reconcile_guest_state(s, "lab", [_vm(101, "stopped", onboot=True, lock=None)])
    other = [_vm(200, onboot=False, lock=None)]
    async with session_scope(sessionmaker) as s:
        counts = await reconcile_guest_state(s, "lab", other, listing_trusted=False)
    assert counts["resolved"] == 0
    async with session_scope(sessionmaker) as s:
        counts = await reconcile_guest_state(s, "other-cluster", other)
    assert counts["resolved"] == 0
    async with session_scope(sessionmaker) as s:
        counts = await reconcile_guest_state(s, "lab", other)
    assert counts["resolved"] == 1


async def test_stopped_by_design_intent_suppresses_until_its_review_date(sessionmaker) -> None:
    now = datetime.now(UTC)
    async with session_scope(sessionmaker) as s:
        s.add_all(
            [
                OperationalIntent(
                    target_type=IntentTargetType.VM,
                    target_id="pve-a:101",
                    intent=IntentState.STOPPED_BY_DESIGN,
                    declared_by="op",
                ),
                OperationalIntent(
                    target_type=IntentTargetType.VM,
                    target_id="pve-a:102",
                    intent=IntentState.STOPPED_BY_DESIGN,
                    declared_by="op",
                    review_at=now - timedelta(days=1),
                ),
            ]
        )
    vms = [
        _vm(101, "stopped", onboot=True, lock=None),
        _vm(102, "stopped", onboot=True, lock=None),
    ]
    async with session_scope(sessionmaker) as s:
        await reconcile_guest_state(s, "lab", vms, when=now)
    assert await _open(sessionmaker) == {"guest-stopped:lab/102": "open"}


async def test_guest_findings_leave_other_drift_findings_alone_and_feed_the_playbook(
    sessionmaker,
) -> None:
    now = datetime.now(UTC)
    async with session_scope(sessionmaker) as s:
        s.add(
            ReconciliationFinding(
                kind=FindingKind.DRIFT_CANDIDATE,
                severity="medium",
                fingerprint="argo-app",
                title="app drift",
                description="",
                affected=[{"target_type": "argocd-app", "target_id": "app"}],
                evidence_refs=[],
                status=FindingStatus.OPEN,
                first_seen=now,
                last_seen=now,
            )
        )
        await reconcile_guest_state(
            s,
            "lab",
            [
                _vm(101, "stopped", onboot=True, lock=None),
                _vm(103, pending_resize={"cores": {"current": 2, "pending": 4}}),
            ],
        )
    async with session_scope(sessionmaker) as s:
        await reconcile_guest_state(s, "lab", [_vm(101, onboot=True, lock=None), _vm(103)])
        rows = (await s.execute(select(ReconciliationFinding))).scalars().all()
        by_fp = {r.fingerprint: r for r in rows}
        assert by_fp["argo-app"].status is FindingStatus.OPEN
        # 103's pending view was not read on the second run, so its finding is still open.
        pending = next(r for r in rows if category_of(r) == "guest-restart-pending")
        assert pending.status is FindingStatus.OPEN
        playbook = playbook_for(pending)
        assert playbook is not None
        assert playbook.name == "guest-start"
        draft = playbook.build(pending)
        assert draft is not None
        assert draft.artifact["action"]["action_kind"] == "restart"
