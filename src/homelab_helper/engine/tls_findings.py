"""TLS certificate expiry — a network scan's fingerprints → ``tls-cert-expiring`` findings.

A scan covers some addresses and some ports, so resolution is scoped to exactly
what it looked at: an open finding for ``ip:port`` resolves only when that host
was fingerprinted this run and the port was either read as TLS again (and is no
longer near expiry) or was in the scan's panel and found closed. A host the
scan did not reach, a port outside the panel, and a TLS handshake that failed
are all absent observations and resolve nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homelab_helper.db.enums import FindingKind
from homelab_helper.engine.category_findings import (
    CategoryIssue,
    CategoryResult,
    reconcile_category_findings,
)
from homelab_helper.probes.network.fingerprint import tls_expiry_issues

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

CATEGORY = "tls-cert-expiring"


def observed_tls_targets(
    ip: str, open_ports: Iterable[int], services: list[dict[str, Any]], panel: Iterable[int]
) -> set[tuple[str, str]]:
    """The ``ip:port`` targets one fingerprinted host settled this run."""
    still_open = {int(p) for p in open_ports}
    read_as_tls = {
        int(s["port"])
        for s in services
        if s.get("port") is not None and isinstance((s.get("evidence") or {}).get("tls"), dict)
    }
    closed = {int(p) for p in panel} - still_open
    return {("host", f"{ip}:{port}") for port in read_as_tls | closed}


async def reconcile_tls_expiry(
    session: AsyncSession,
    hosts: list[dict[str, Any]],
    panel: Iterable[int],
    *,
    when: datetime | None = None,
) -> CategoryResult:
    """``hosts``: one ``{"ip", "open_ports", "services"}`` per host whose fingerprint succeeded."""
    ports = tuple(panel)
    issues: list[CategoryIssue] = []
    observed: set[tuple[str, str]] = set()
    for h in hosts:
        issues += tls_expiry_issues(h["ip"], h["services"])
        observed |= observed_tls_targets(h["ip"], h["open_ports"], h["services"], ports)
    return await reconcile_category_findings(
        session,
        FindingKind.VERSION_DRIFT,
        issues,
        {CATEGORY},
        when=when,
        observed_targets=observed,
    )


__all__ = ["CATEGORY", "observed_tls_targets", "reconcile_tls_expiry"]
