"""TLS expiry findings from a network scan, resolved only for what the scan looked at."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from homelab_helper.db.base import Base
from homelab_helper.db.enums import FindingStatus
from homelab_helper.db.models import ReconciliationFinding
from homelab_helper.db.session import make_engine, make_sessionmaker, session_scope
from homelab_helper.engine.tls_findings import observed_tls_targets, reconcile_tls_expiry

PANEL = (22, 443, 8443)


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


def _tls(port: int, days: int | None) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    if days is not None:
        evidence["tls"] = {
            "subject": "nas.example",
            "issuer": "ca",
            "sans": [],
            "days_remaining": days,
        }
    return {"port": port, "hint": "https", "evidence": evidence}


def _host(ip: str, *services: dict[str, Any]) -> dict[str, Any]:
    return {"ip": ip, "open_ports": [s["port"] for s in services], "services": list(services)}


async def _open_targets(sessionmaker) -> set[str]:
    async with session_scope(sessionmaker) as s:
        rows = (await s.execute(select(ReconciliationFinding))).scalars().all()
        return {r.affected[0]["target_id"] for r in rows if r.status is not FindingStatus.RESOLVED}


def test_observed_targets_are_tls_reads_and_closed_panel_ports() -> None:
    host = _host("10.0.1.10", _tls(443, 200), _tls(8443, None))
    assert observed_tls_targets(host["ip"], host["open_ports"], host["services"], PANEL) == {
        ("host", "10.0.1.10:443"),
        ("host", "10.0.1.10:22"),
    }


async def test_a_one_host_scan_resolves_nothing_on_other_hosts(sessionmaker) -> None:
    async with session_scope(sessionmaker) as s:
        first = await reconcile_tls_expiry(
            s, [_host("10.0.1.10", _tls(443, 5)), _host("10.0.1.11", _tls(443, 20))], PANEL
        )
    assert first.counts()["opened"] == 2

    async with session_scope(sessionmaker) as s:
        second = await reconcile_tls_expiry(s, [_host("10.0.1.10", _tls(443, 300))], PANEL)
    assert second.counts()["resolved"] == 1
    assert await _open_targets(sessionmaker) == {"10.0.1.11:443"}


async def test_failed_handshake_and_unscanned_port_keep_the_finding(sessionmaker) -> None:
    async with session_scope(sessionmaker) as s:
        await reconcile_tls_expiry(
            s, [_host("10.0.1.10", _tls(443, 5), _tls(9443, 5))], (*PANEL, 9443)
        )
    # 443 answers but the certificate could not be read; 9443 is outside this scan's panel.
    async with session_scope(sessionmaker) as s:
        again = await reconcile_tls_expiry(s, [_host("10.0.1.10", _tls(443, None))], PANEL)
    assert again.counts()["resolved"] == 0

    # 443 is now closed on a host the scan did reach.
    async with session_scope(sessionmaker) as s:
        closed = await reconcile_tls_expiry(s, [_host("10.0.1.10")], PANEL)
    assert closed.counts()["resolved"] == 1
    assert await _open_targets(sessionmaker) == {"10.0.1.10:9443"}
