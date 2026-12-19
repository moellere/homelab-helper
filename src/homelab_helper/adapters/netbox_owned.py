"""Owned sync — what the harness may create, change and delete in NetBox.

NetBox is the operator's inventory. Beyond the ``cf_*`` values on a Device,
the harness writes only objects it created itself, and it knows them by one
marker: the tag ``homelab-helper`` (``helper netbox bootstrap`` creates it).

The rule, for every object kind synced through this module:

- absent in NetBox            -> created, carrying the tag
- present, tagged, differing  -> the compared fields are patched
- present, tagged, identical  -> left alone (a second sync is a no-op)
- present, **not tagged**     -> a conflict to report; never patched, never deleted
- tagged, no longer observed  -> deleted, unless a veto says an operator's
                                 object depends on it (then a conflict)

An operator who wants to take an object over removes the tag; from then on
the harness reports it and leaves it alone. ``dry_run`` reads and plans but
sends no write.

Phase 15.2 projects one thing through it: a host's interfaces and addresses,
from the ``host.network.interfaces`` observation. The Device itself is the
operator's, so its primary IP is only *proposed* in the result.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from homelab_helper.adapters.netbox import NetBoxAdapter

OWNER_TAG_SLUG = "homelab-helper"
OWNER_TAG_NAME = "homelab-helper"
OWNER_TAG_DESCRIPTION = "Created and maintained by homelab-helper; remove the tag to take it over."

_UNMARKED = f"exists in NetBox without the {OWNER_TAG_SLUG} tag; left alone"

# Plumbing that comes and goes with containers and guests; never inventory.
_EPHEMERAL_PREFIXES: tuple[str, ...] = (
    "br-",
    "docker",
    "virbr",
    "veth",
    "tap",
    "tun",
    "wg",
    "tailscale",
    "cilium",
    "cni",
    "flannel",
    "lxc",
    "lxd",
    "fwbr",
    "fwpr",
    "fwln",
)

_SPEED_TYPES: dict[int, str] = {
    100: "100base-tx",
    1000: "1000base-t",
    2500: "2.5gbase-t",
    5000: "5gbase-t",
    10000: "10gbase-t",
    25000: "25gbase-x-sfp28",
    40000: "40gbase-x-qsfpp",
    100000: "100gbase-x-qsfp28",
}


class OwnerTagMissingError(RuntimeError):
    """The ownership tag does not exist yet; ``helper netbox bootstrap`` creates it."""

    def __init__(self) -> None:
        super().__init__(
            f"NetBox has no {OWNER_TAG_SLUG!r} tag. Run `helper netbox bootstrap` first."
        )


@dataclass
class OwnedSyncResult:
    """What one object kind's sync did (or, under ``dry_run``, would do)."""

    kind: str
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    conflicts: list[tuple[str, str]] = field(default_factory=list)

    @property
    def changed(self) -> int:
        return len(self.created) + len(self.updated) + len(self.deleted)


@dataclass
class NetworkSyncResult:
    interfaces: OwnedSyncResult = field(default_factory=lambda: OwnedSyncResult("interface"))
    addresses: OwnedSyncResult = field(default_factory=lambda: OwnedSyncResult("address"))
    proposed_primary_ip: str | None = None
    """Set when the Device has no primary IPv4 and the host has an obvious one."""

    @property
    def changed(self) -> int:
        return self.interfaces.changed + self.addresses.changed

    @property
    def conflicts(self) -> int:
        return len(self.interfaces.conflicts) + len(self.addresses.conflicts)


def is_owned(obj: Mapping[str, Any]) -> bool:
    """Whether a NetBox object carries the ownership tag."""
    return any(
        isinstance(tag, dict) and tag.get("slug") == OWNER_TAG_SLUG for tag in obj.get("tags") or []
    )


def _flat(value: Any) -> Any:
    """NetBox answers a choice as ``{value, label}`` and a relation as ``{id, ...}``."""
    if isinstance(value, dict):
        if "value" in value:
            return value["value"]
        if "id" in value:
            return value["id"]
    return value


class OwnedSync:
    """The create / patch / delete rule above, over one NetBox adapter."""

    def __init__(self, adapter: NetBoxAdapter, *, dry_run: bool = False) -> None:
        self._adapter = adapter
        self._dry_run = dry_run
        self._tag_id: int | None = None

    async def owner_tag(self) -> dict[str, Any] | None:
        found = await self._adapter._paginate("/api/extras/tags/", params={"slug": OWNER_TAG_SLUG})
        return found[0] if found else None

    async def ensure_owner_tag(self) -> bool:
        """Create the tag if it is missing. Returns whether it was (or would be) created."""
        if await self.owner_tag() is not None:
            return False
        if not self._dry_run:
            await self._adapter._request(
                "POST",
                "/api/extras/tags/",
                json={
                    "name": OWNER_TAG_NAME,
                    "slug": OWNER_TAG_SLUG,
                    "description": OWNER_TAG_DESCRIPTION,
                },
            )
        return True

    async def _require_tag_id(self) -> int:
        if self._tag_id is None:
            tag = await self.owner_tag()
            if tag is None:
                raise OwnerTagMissingError
            self._tag_id = int(tag["id"])
        return self._tag_id

    async def upsert(
        self,
        result: OwnedSyncResult,
        path: str,
        existing: Mapping[str, dict[str, Any]],
        desired: Mapping[str, dict[str, Any]],
        *,
        compared: tuple[str, ...],
    ) -> dict[str, int]:
        """Create what is absent, patch what is ours and differs. Returns ``{key: id}``.

        ``desired[key]`` is the full create payload; only ``compared`` fields are
        ever patched. A key created under ``dry_run`` has no id and is absent
        from the returned map.
        """
        ids: dict[str, int] = {}
        for key, payload in desired.items():
            current = existing.get(key)
            if current is None:
                result.created.append(key)
                if not self._dry_run:
                    tag_id = await self._require_tag_id()
                    made = await self._adapter._request(
                        "POST", path, json={**payload, "tags": [tag_id]}
                    )
                    ids[key] = int(made["id"])
                continue
            ids[key] = int(current["id"])
            if not is_owned(current):
                result.conflicts.append((key, _UNMARKED))
                continue
            patch = {
                f: payload[f]
                for f in compared
                if f in payload and _flat(current.get(f)) != payload[f]
            }
            if not patch:
                result.unchanged.append(key)
                continue
            result.updated.append(key)
            if not self._dry_run:
                await self._adapter._request("PATCH", f"{path}{current['id']}/", json=patch)
        return ids

    async def reap(
        self,
        result: OwnedSyncResult,
        path: str,
        existing: Mapping[str, dict[str, Any]],
        desired: Mapping[str, Any],
        *,
        veto: Callable[[dict[str, Any]], str | None] | None = None,
    ) -> None:
        """Delete what is ours and no longer desired. Unmarked objects are not even reported."""
        for key, current in existing.items():
            if key in desired or not is_owned(current):
                continue
            reason = veto(current) if veto is not None else None
            if reason is not None:
                result.conflicts.append((key, reason))
                continue
            result.deleted.append(key)
            if not self._dry_run:
                await self._adapter._request("DELETE", f"{path}{current['id']}/")


# --------------------------------------------------------------- projection


def interface_type(iface: Mapping[str, Any]) -> str:
    """NetBox interface type for one observed interface."""
    name = str(iface.get("name") or "")
    if name.startswith(("vmbr", "br")):
        return "bridge"
    if name.startswith("bond"):
        return "lag"
    if "." in name:
        return "virtual"
    speed = iface.get("speed_mbps")
    return _SPEED_TYPES.get(speed, "other") if isinstance(speed, int) else "other"


def desired_interfaces(observed: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``{name: payload}`` for the interfaces worth recording (no device id yet)."""
    out: dict[str, dict[str, Any]] = {}
    for iface in observed:
        name = iface.get("name")
        if not isinstance(name, str) or not name:
            continue
        if iface.get("link_type") != "ether" or name.startswith(_EPHEMERAL_PREFIXES):
            continue
        payload: dict[str, Any] = {"name": name, "type": interface_type(iface)}
        if isinstance(iface.get("mtu"), int):
            payload["mtu"] = iface["mtu"]
        out[name] = payload
    return out


def desired_addresses(observed: list[dict[str, Any]], names: set[str]) -> dict[str, str]:
    """``{"ip/prefix": interface name}`` — global addresses on the recorded interfaces."""
    out: dict[str, str] = {}
    for iface in observed:
        name = iface.get("name")
        if name not in names:
            continue
        for addr in iface.get("addresses") or []:
            try:
                parsed = ipaddress.ip_interface(f"{addr.get('ip')}/{addr.get('prefix')}")
            except ValueError:
                continue
            if parsed.ip.is_loopback or parsed.ip.is_link_local:
                continue
            out[parsed.with_prefixlen] = str(name)
    return out


def _interface_veto(unowned_address_ifaces: set[int]) -> Callable[[dict[str, Any]], str | None]:
    def veto(iface: dict[str, Any]) -> str | None:
        if iface.get("cable"):
            return "no longer observed, but a cable is attached in NetBox; left alone"
        if int(iface["id"]) in unowned_address_ifaces:
            return "no longer observed, but it carries an address the harness does not own"
        return None

    return veto


def _propose_primary(
    device: Mapping[str, Any], addresses: Mapping[str, str], preferred: str | None
) -> str | None:
    if device.get("primary_ip4"):
        return None
    v4 = [a for a in addresses if ipaddress.ip_interface(a).version == 4]  # noqa: PLR2004
    for candidate in v4:
        if preferred and candidate.split("/")[0] == preferred:
            return candidate
    return v4[0] if len(v4) == 1 else None


async def sync_device_network(
    adapter: NetBoxAdapter,
    device: Mapping[str, Any],
    observed: list[dict[str, Any]],
    *,
    preferred_ip: str | None = None,
    dry_run: bool = False,
) -> NetworkSyncResult:
    """Project a host's observed interfaces and addresses onto its NetBox Device."""
    sync = OwnedSync(adapter, dry_run=dry_run)
    result = NetworkSyncResult()
    device_id = int(device["id"])

    want_ifaces = {
        name: {**payload, "device": device_id}
        for name, payload in desired_interfaces(observed).items()
    }
    have_ifaces = {
        str(i["name"]): i
        for i in await adapter._paginate("/api/dcim/interfaces/", params={"device_id": device_id})
    }
    iface_ids = await sync.upsert(
        result.interfaces,
        "/api/dcim/interfaces/",
        have_ifaces,
        want_ifaces,
        compared=("type", "mtu"),
    )

    want_addr_names = desired_addresses(observed, set(want_ifaces))
    have_addrs = {
        str(a["address"]): a
        for a in await adapter._paginate("/api/ipam/ip-addresses/", params={"device_id": device_id})
    }
    want_addrs: dict[str, dict[str, Any]] = {}
    for address, iface_name in want_addr_names.items():
        if address not in have_addrs:
            elsewhere = await adapter._paginate(
                "/api/ipam/ip-addresses/", params={"address": address}
            )
            if elsewhere:
                result.addresses.conflicts.append(
                    (address, "already in NetBox, unassigned or on another object; left alone")
                )
                continue
        payload: dict[str, Any] = {
            "address": address,
            "status": "active",
            "assigned_object_type": "dcim.interface",
        }
        if iface_name in iface_ids:
            payload["assigned_object_id"] = iface_ids[iface_name]
        want_addrs[address] = payload
    await sync.upsert(
        result.addresses,
        "/api/ipam/ip-addresses/",
        have_addrs,
        want_addrs,
        compared=("assigned_object_id",),
    )
    # Addresses go before their interfaces; a conflicted address counts as still wanted.
    await sync.reap(result.addresses, "/api/ipam/ip-addresses/", have_addrs, want_addr_names)
    unowned_on = {
        int(a["assigned_object_id"])
        for a in have_addrs.values()
        if not is_owned(a) and a.get("assigned_object_id") is not None
    }
    await sync.reap(
        result.interfaces,
        "/api/dcim/interfaces/",
        have_ifaces,
        want_ifaces,
        veto=_interface_veto(unowned_on),
    )

    result.proposed_primary_ip = _propose_primary(device, want_addr_names, preferred_ip)
    return result
