"""Owned sync: the harness changes only what carries its tag.

A small stateful fake NetBox answers the adapter's real httpx calls, so the
tests assert on what NetBox would hold afterwards and on every write sent.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from typer.testing import CliRunner

from homelab_helper.adapters import factories
from homelab_helper.adapters.netbox import NetBoxAdapter, NetBoxConfig
from homelab_helper.adapters.netbox_owned import (
    OWNER_TAG_SLUG,
    OwnedSync,
    OwnerTagMissingError,
    desired_addresses,
    desired_interfaces,
    interface_type,
    network_scope,
    parse_version,
    sync_device_network,
    sync_device_services,
    sync_networks,
)
from homelab_helper.cli import netbox as cli_netbox
from homelab_helper.cli.main import app
from homelab_helper.db.base import Base
from homelab_helper.db.enums import (
    Architecture,
    DiscoverySource,
    IntentTargetType,
    PowerPolicy,
    PowerState,
    PrivilegeLevel,
    ResolutionScope,
)
from homelab_helper.db.models import (
    DiscoveryRun,
    Host,
    Observation,
    Probe,
    Service,
    ServiceEndpoint,
)
from homelab_helper.db.session import make_engine, make_sessionmaker, session_scope

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()

TAG = {"id": 7, "name": OWNER_TAG_SLUG, "slug": OWNER_TAG_SLUG}
DEVICE = {"id": 1, "name": "node0", "primary_ip4": None}

_COLLECTIONS = {
    "/api/extras/tags/": "tags",
    "/api/dcim/interfaces/": "interfaces",
    "/api/ipam/ip-addresses/": "addresses",
    "/api/dcim/devices/": "devices",
    "/api/ipam/vlans/": "vlans",
    "/api/ipam/prefixes/": "prefixes",
    "/api/ipam/services/": "services",
}


class FakeNetBox:
    """Enough of the NetBox REST surface for interfaces, addresses and tags."""

    def __init__(self, *, tag: bool = True, version: str = "4.3.2") -> None:
        self.version = version
        self.vlans: list[dict[str, Any]] = []
        self.prefixes: list[dict[str, Any]] = []
        self.services: list[dict[str, Any]] = []
        self.tags: list[dict[str, Any]] = [dict(TAG)] if tag else []
        self.devices: list[dict[str, Any]] = [dict(DEVICE)]
        self.interfaces: list[dict[str, Any]] = []
        self.addresses: list[dict[str, Any]] = []
        self.writes: list[tuple[str, str, dict[str, Any] | None]] = []
        self._next_id = 100

    def add_interface(self, name: str, *, owned: bool, device: int = 1, **extra: Any) -> int:
        self._next_id += 1
        self.interfaces.append(
            {
                "id": self._next_id,
                "name": name,
                "device": {"id": device},
                "type": {"value": "other", "label": "Other"},
                "mtu": None,
                "cable": None,
                "tags": [dict(TAG)] if owned else [],
                **extra,
            }
        )
        return self._next_id

    def add_address(self, address: str, *, owned: bool, iface: int | None) -> int:
        self._next_id += 1
        self.addresses.append(
            {
                "id": self._next_id,
                "address": address,
                "assigned_object_type": "dcim.interface" if iface else None,
                "assigned_object_id": iface,
                "tags": [dict(TAG)] if owned else [],
            }
        )
        return self._next_id

    def add(self, collection: str, *, owned: bool, **fields: Any) -> int:
        self._next_id += 1
        getattr(self, collection).append(
            {"id": self._next_id, "tags": [dict(TAG)] if owned else [], **fields}
        )
        return self._next_id

    def _device_of(self, addr: dict[str, Any]) -> int | None:
        for iface in self.interfaces:
            if iface["id"] == addr.get("assigned_object_id"):
                return int(iface["device"]["id"])
        return None

    def _list(self, name: str, params: httpx.QueryParams) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = getattr(self, name)
        if "slug" in params:
            rows = [r for r in rows if r["slug"] == params["slug"]]
        if "name" in params:
            rows = [r for r in rows if r["name"] == params["name"]]
        if "address" in params:
            rows = [r for r in rows if r["address"] == params["address"]]
        if "device_id" in params:
            wanted = int(params["device_id"])
            if name == "interfaces":
                rows = [r for r in rows if r["device"]["id"] == wanted]
            elif name == "services":
                rows = [r for r in rows if r.get("_device") == wanted]
            else:
                rows = [r for r in rows if self._device_of(r) == wanted]
        return rows

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        if path == "/api/status/":
            return httpx.Response(200, json={"netbox-version": self.version})
        for prefix, name in _COLLECTIONS.items():
            if not path.startswith(prefix):
                continue
            rows: list[dict[str, Any]] = getattr(self, name)
            rest = path[len(prefix) :].strip("/")
            if request.method == "GET":
                found = self._list(name, request.url.params)
                return httpx.Response(
                    200, json={"count": len(found), "next": None, "results": found}
                )
            self.writes.append((request.method, path, body))
            if request.method == "POST":
                self._next_id += 1
                made = {"id": self._next_id, **body}
                made["tags"] = [dict(TAG) for _ in body.get("tags", [])]
                if name == "interfaces":
                    made["device"] = {"id": body["device"]}
                    made["type"] = {"value": body["type"], "label": body["type"]}
                    made.setdefault("cable", None)
                if name == "services":
                    made["_device"] = body.get("parent_object_id", body.get("device"))
                    made["protocol"] = {"value": body["protocol"], "label": "TCP"}
                rows.append(made)
                return httpx.Response(201, json=made)
            target = next(r for r in rows if r["id"] == int(rest))
            if request.method == "PATCH":
                target.update(body)
                return httpx.Response(200, json=target)
            rows.remove(target)
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": f"unhandled {path}"})

    def adapter(self) -> NetBoxAdapter:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url="http://netbox.example/"
        )
        return NetBoxAdapter(NetBoxConfig(url="http://netbox.example/", token="t"), client=client)


def _iface(name: str, *, speed: int | None = 1000, addrs: tuple[str, ...] = (), **kw: Any) -> dict:
    addresses = []
    for a in addrs:
        ip, prefix = a.split("/")
        addresses.append(
            {"family": "inet6" if ":" in ip else "inet", "ip": ip, "prefix": int(prefix)}
        )
    return {
        "name": name,
        "mac": "aa:bb:cc:00:00:01",
        "mtu": 1500,
        "operstate": "UP",
        "link_type": "ether",
        "master": None,
        "speed_mbps": speed,
        "addresses": addresses,
        **kw,
    }


OBSERVED = [
    _iface("eno1", speed=2500),
    _iface("vmbr0", speed=None, addrs=("10.0.6.20/24", "fe80::1/64")),
    _iface("veth1a2b", speed=10000),
    _iface("tailscale0", speed=None, link_type="none", addrs=("100.64.0.5/32",)),
]


# ------------------------------------------------------------- projection


def test_interface_type_from_name_and_speed() -> None:
    assert interface_type({"name": "eno1", "speed_mbps": 2500}) == "2.5gbase-t"
    assert interface_type({"name": "vmbr0"}) == "bridge"
    assert interface_type({"name": "bond0", "speed_mbps": 1000}) == "lag"
    assert interface_type({"name": "eno1.20", "speed_mbps": 1000}) == "virtual"
    assert interface_type({"name": "eth0", "speed_mbps": 123}) == "other"


def test_projection_drops_plumbing_and_link_local() -> None:
    ifaces = desired_interfaces(OBSERVED)
    assert set(ifaces) == {"eno1", "vmbr0"}
    assert ifaces["eno1"] == {"name": "eno1", "type": "2.5gbase-t", "mtu": 1500}
    assert desired_addresses(OBSERVED, set(ifaces)) == {"10.0.6.20/24": "vmbr0"}


# ------------------------------------------------------------------- sync


async def test_first_sync_creates_tagged_objects_and_second_is_a_noop() -> None:
    nb = FakeNetBox()
    async with nb.adapter() as adapter:
        first = await sync_device_network(adapter, DEVICE, OBSERVED, preferred_ip="10.0.6.20")
        assert sorted(first.interfaces.created) == ["eno1", "vmbr0"]
        assert first.addresses.created == ["10.0.6.20/24"]
        assert first.conflicts == 0
        assert first.proposed_primary_ip == "10.0.6.20/24"
        assert all(body and body["tags"] == [7] for _, _, body in nb.writes)
        vmbr0 = next(i for i in nb.interfaces if i["name"] == "vmbr0")
        assert nb.addresses[0]["assigned_object_id"] == vmbr0["id"]

        nb.writes.clear()
        second = await sync_device_network(adapter, DEVICE, OBSERVED)
        assert second.changed == 0
        assert sorted(second.interfaces.unchanged) == ["eno1", "vmbr0"]
        assert nb.writes == []


async def test_dry_run_sends_no_write() -> None:
    nb = FakeNetBox()
    async with nb.adapter() as adapter:
        result = await sync_device_network(adapter, DEVICE, OBSERVED, dry_run=True)
    assert sorted(result.interfaces.created) == ["eno1", "vmbr0"]
    assert result.addresses.created == ["10.0.6.20/24"]
    assert nb.writes == []


async def test_operator_objects_are_never_patched_or_deleted() -> None:
    nb = FakeNetBox()
    nb.add_interface("eno1", owned=False)  # same name as an observed interface
    stale = nb.add_interface("ilo", owned=False)  # not observed at all
    nb.add_address("10.0.6.99/24", owned=False, iface=stale)
    before = json.dumps([nb.interfaces, nb.addresses], sort_keys=True)
    async with nb.adapter() as adapter:
        result = await sync_device_network(adapter, DEVICE, OBSERVED)
    assert [k for k, _ in result.interfaces.conflicts] == ["eno1"]
    assert result.interfaces.created == ["vmbr0"]
    assert result.interfaces.deleted == []
    assert result.addresses.deleted == []
    # Every write is a create; nothing that existed before was touched.
    assert {method for method, _, _ in nb.writes} == {"POST"}
    after = [
        [i for i in nb.interfaces if i["name"] in {"eno1", "ilo"}],
        [a for a in nb.addresses if a["address"] == "10.0.6.99/24"],
    ]
    assert json.dumps(after, sort_keys=True) == before


async def test_owned_objects_are_patched_and_reaped() -> None:
    nb = FakeNetBox()
    eno1 = nb.add_interface("eno1", owned=True, mtu=9000)
    gone = nb.add_interface("eno2", owned=True)
    nb.add_address("10.0.6.21/24", owned=True, iface=gone)
    async with nb.adapter() as adapter:
        result = await sync_device_network(adapter, DEVICE, OBSERVED)
    assert result.interfaces.updated == ["eno1"]
    assert result.interfaces.deleted == ["eno2"]
    assert result.addresses.deleted == ["10.0.6.21/24"]
    patch = next(body for method, path, body in nb.writes if method == "PATCH")
    assert patch == {"type": "2.5gbase-t", "mtu": 1500}
    deletes = [path for method, path, _ in nb.writes if method == "DELETE"]
    assert deletes[0].startswith("/api/ipam/ip-addresses/")  # address before its interface
    assert {i["name"] for i in nb.interfaces} == {"eno1", "vmbr0"}
    assert next(i for i in nb.interfaces if i["id"] == eno1)["mtu"] == 1500


async def test_owned_interface_with_cable_or_operator_address_is_kept() -> None:
    nb = FakeNetBox()
    nb.add_interface("eno3", owned=True, cable={"id": 4})
    carrier = nb.add_interface("eno4", owned=True)
    nb.add_address("10.0.6.50/24", owned=False, iface=carrier)
    async with nb.adapter() as adapter:
        result = await sync_device_network(adapter, DEVICE, OBSERVED)
    assert sorted(k for k, _ in result.interfaces.conflicts) == ["eno3", "eno4"]
    assert result.interfaces.deleted == []
    assert not [w for w in nb.writes if w[0] == "DELETE"]


async def test_address_held_elsewhere_is_a_conflict() -> None:
    nb = FakeNetBox()
    other = nb.add_interface("eth0", owned=True, device=2)
    nb.add_address("10.0.6.20/24", owned=True, iface=other)
    async with nb.adapter() as adapter:
        result = await sync_device_network(adapter, DEVICE, OBSERVED)
    assert [k for k, _ in result.addresses.conflicts] == ["10.0.6.20/24"]
    assert result.addresses.created == []
    assert len(nb.addresses) == 1
    assert nb.addresses[0]["assigned_object_id"] == other


async def test_primary_ip_is_never_written_and_not_proposed_when_set() -> None:
    nb = FakeNetBox()
    device = {**DEVICE, "primary_ip4": {"id": 9, "address": "10.0.6.20/24"}}
    async with nb.adapter() as adapter:
        result = await sync_device_network(adapter, device, OBSERVED)
    assert result.proposed_primary_ip is None
    assert not [w for w in nb.writes if w[1].startswith("/api/dcim/devices/")]


async def test_missing_tag_stops_a_real_sync_before_any_write() -> None:
    nb = FakeNetBox(tag=False)
    async with nb.adapter() as adapter:
        with pytest.raises(OwnerTagMissingError):
            await sync_device_network(adapter, DEVICE, OBSERVED)
    assert nb.writes == []


async def test_ensure_owner_tag_is_idempotent() -> None:
    nb = FakeNetBox(tag=False)
    async with nb.adapter() as adapter:
        assert await OwnedSync(adapter, dry_run=True).ensure_owner_tag() is True
        assert nb.writes == []
        assert await OwnedSync(adapter).ensure_owner_tag() is True
        assert await OwnedSync(adapter).ensure_owner_tag() is False
    assert [t["slug"] for t in nb.tags] == [OWNER_TAG_SLUG]


# ------------------------------------------------------ VLANs and prefixes

NETWORKS = [
    {"name": "Default", "vlan_id": None, "subnet": "10.0.0.1/24", "purpose": "corporate"},
    {"name": "IoT", "vlan_id": 20, "subnet": "10.0.20.1/24", "purpose": "corporate"},
    {"name": "Guest", "vlan_id": 30, "subnet": None, "purpose": "vlan-only"},
    {"name": "Internet", "vlan_id": None, "subnet": "203.0.113.2/30", "purpose": "wan"},
    {"name": "Old", "vlan_id": 40, "subnet": "10.0.40.1/24", "enabled": False},
]


async def test_networks_become_vlans_and_prefixes_then_noop() -> None:
    nb = FakeNetBox()
    async with nb.adapter() as adapter:
        first = await sync_networks(adapter, "unifi/default", NETWORKS)
        assert first.vlans.created == ["20", "30"]
        assert first.prefixes.created == ["10.0.0.0/24", "10.0.20.0/24"]
        iot = next(v for v in nb.vlans if v["vid"] == 20)
        assert next(p for p in nb.prefixes if p["prefix"] == "10.0.20.0/24")["vlan"] == iot["id"]
        assert "vlan" not in next(p for p in nb.prefixes if p["prefix"] == "10.0.0.0/24")
        assert iot["description"] == network_scope("unifi/default")

        nb.writes.clear()
        second = await sync_networks(adapter, "unifi/default", NETWORKS)
        assert second.vlans.changed == second.prefixes.changed == 0
        assert nb.writes == []


async def test_network_sync_leaves_operator_and_other_source_rows() -> None:
    nb = FakeNetBox()
    nb.add("vlans", owned=False, vid=20, name="things", description="")
    nb.add("vlans", owned=False, vid=99, name="lab", description="")
    nb.add("prefixes", owned=False, prefix="10.0.0.0/24", description="mine")
    other = network_scope("unifi/cabin")
    nb.add("vlans", owned=True, vid=30, name="Cabin guest", description=other)
    nb.add("prefixes", owned=True, prefix="10.9.0.0/24", description=other)
    stale = network_scope("unifi/default")
    nb.add("vlans", owned=True, vid=50, name="Gone", description=stale)
    async with nb.adapter() as adapter:
        result = await sync_networks(adapter, "unifi/default", NETWORKS)
    assert [k for k, _ in result.vlans.conflicts] == ["20"]
    assert [k for k, _ in result.prefixes.conflicts] == ["10.0.0.0/24"]
    assert result.vlans.created == ["30"]  # the cabin's VLAN 30 is not this source's
    assert result.vlans.deleted == ["50"]
    assert result.prefixes.deleted == []
    assert {(v["vid"], v["name"]) for v in nb.vlans} == {
        (20, "things"),
        (99, "lab"),
        (30, "Cabin guest"),
        (30, "Guest"),
    }
    assert not [w for w in nb.writes if w[0] == "PATCH"]


async def test_empty_network_answer_deletes_nothing() -> None:
    nb = FakeNetBox()
    nb.add("vlans", owned=True, vid=20, name="IoT", description=network_scope("unifi/default"))
    async with nb.adapter() as adapter:
        result = await sync_networks(adapter, "unifi/default", [])
    assert result.reaped is False
    assert nb.writes == []
    assert len(nb.vlans) == 1


# --------------------------------------------------------------- services

FINGERPRINTS = [
    {"port": 22, "hint": "ssh", "service": "OpenSSH"},
    {"port": 8006, "hint": "https", "service": None},
]


def test_parse_version() -> None:
    assert parse_version("4.2.9") == (4, 2)
    assert parse_version("4.3.0-beta1") == (4, 3)
    assert parse_version(None) == (99, 0)


@pytest.mark.parametrize(
    ("version", "parent"),
    [
        ("4.3.2", {"parent_object_type": "dcim.device", "parent_object_id": 1}),
        ("4.1.7", {"device": 1}),
    ],
)
async def test_services_created_for_the_netbox_version(version: str, parent: dict) -> None:
    nb = FakeNetBox(version=version)
    async with nb.adapter() as adapter:
        result = await sync_device_services(
            adapter, DEVICE, FINGERPRINTS, hostnames=["pve.example.internal"]
        )
        assert result.created == ["22/tcp", "8006/tcp"]
        body = nb.writes[0][2]
        assert body is not None
        assert body.items() >= parent.items()
        assert body["name"] == "OpenSSH"
        assert body["ports"] == [22]
        assert body["description"] == "pve.example.internal"
        assert nb.services[1]["name"] == "https"

        nb.writes.clear()
        again = await sync_device_services(
            adapter, DEVICE, FINGERPRINTS, hostnames=["pve.example.internal"]
        )
        assert again.changed == 0
        assert nb.writes == []


async def test_services_respect_ownership() -> None:
    nb = FakeNetBox()
    tcp = {"value": "tcp"}
    nb.add("services", owned=False, name="my ssh", ports=[22], protocol=tcp, _device=1)
    nb.add("services", owned=False, name="ipmi", ports=[623], protocol=tcp, _device=1)
    nb.add("services", owned=True, name="old", ports=[9090], protocol=tcp, _device=1)
    nb.add("services", owned=True, name="stale name", ports=[8006], protocol=tcp, _device=1)
    async with nb.adapter() as adapter:
        result = await sync_device_services(adapter, DEVICE, FINGERPRINTS)
    assert [k for k, _ in result.conflicts] == ["22/tcp"]
    assert result.updated == ["8006/tcp"]
    assert result.deleted == ["9090/tcp"]
    assert {s["name"] for s in nb.services} == {"my ssh", "ipmi", "https"}


# -------------------------------------------------------------------- CLI


@pytest.fixture
async def seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'owned.db'}"
    monkeypatch.setenv("HOMELAB_HELPER_DATABASE_URL", url)
    engine = make_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_scope(make_sessionmaker(engine)) as s:
        host = Host(
            hostname="node0",
            primary_ip="10.0.6.20",
            arch=Architecture.AMD64,
            power_policy=PowerPolicy.ALWAYS_ON,
            expected_power_state=PowerState.ON,
            discovery_source=DiscoverySource.KERNEL_PROBE,
        )
        bare = Host(
            hostname="node1",
            arch=Architecture.AMD64,
            power_policy=PowerPolicy.ALWAYS_ON,
            expected_power_state=PowerState.ON,
            discovery_source=DiscoverySource.KERNEL_PROBE,
        )
        s.add_all([host, bare])
        await s.flush()
        probe = Probe(
            name="host.network",
            version="0.1.0",
            module_path="test:host.network",
            required_privilege=PrivilegeLevel.USER,
            produces_keys=[],
        )
        s.add(probe)
        await s.flush()
        run = DiscoveryRun(
            host_id=host.id,
            probe_id=probe.id,
            probe_name=probe.name,
            probe_version=probe.version,
            privilege_level=PrivilegeLevel.USER,
        )
        s.add(run)
        await s.flush()
        s.add(
            Observation(
                run_id=run.id,
                key="network.host.services",
                value=FINGERPRINTS,
                target_id="10.0.6.20",
            )
        )
        service = Service(name="pve")
        s.add(service)
        await s.flush()
        s.add(
            ServiceEndpoint(
                service_id=service.id,
                scope=ResolutionScope.INTERNAL,
                hostname="pve.example.internal",
                ip="10.0.6.20",
                resolver="unifi",
            )
        )
        s.add(
            Observation(
                run_id=run.id,
                key="host.network.interfaces",
                value=OBSERVED,
                target_type=IntentTargetType.HOST,
                target_id=str(host.id),
            )
        )
    await engine.dispose()


def test_cli_sync_network_dry_run_then_real(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    nb = FakeNetBox()
    nb.add_interface("eno1", owned=False)
    monkeypatch.setattr(cli_netbox, "_load_adapter", nb.adapter)

    dry = runner.invoke(app, ["netbox", "sync-network", "node0", "--dry-run"])
    assert dry.exit_code == 3, dry.stdout
    assert "dry run" in dry.stdout
    assert "1 conflict(s)" in dry.stdout
    assert nb.writes == []

    real = runner.invoke(app, ["netbox", "sync-network", "node0"])
    assert real.exit_code == 3, real.stdout
    assert {i["name"] for i in nb.interfaces} == {"eno1", "vmbr0"}
    assert "10.0.6.20/24" in real.stdout


def test_cli_sync_network_without_observation(
    seeded: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    nb = FakeNetBox()
    monkeypatch.setattr(cli_netbox, "_load_adapter", nb.adapter)
    result = runner.invoke(app, ["netbox", "sync-network", "node1"])
    assert result.exit_code == 1
    assert "discover host" in result.stdout
    assert nb.writes == []


def test_cli_bootstrap_creates_the_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    nb = FakeNetBox(tag=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/extras/custom-fields/"):
            if request.method == "GET":
                return httpx.Response(200, json={"count": 0, "next": None, "results": []})
            return httpx.Response(201, json={"id": 1})
        return nb.handler(request)

    def factory() -> NetBoxAdapter:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://netbox.example/"
        )
        return NetBoxAdapter(NetBoxConfig(url="http://netbox.example/", token="t"), client=client)

    monkeypatch.setattr(cli_netbox, "_load_adapter", factory)
    result = runner.invoke(app, ["netbox", "bootstrap"])
    assert result.exit_code == 0, result.stdout
    assert [t["slug"] for t in nb.tags] == [OWNER_TAG_SLUG]


def test_cli_sync_services(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    nb = FakeNetBox()
    monkeypatch.setattr(cli_netbox, "_load_adapter", nb.adapter)
    dry = runner.invoke(app, ["netbox", "sync-services", "node0", "--dry-run"])
    assert dry.exit_code == 0, dry.stdout
    assert nb.writes == []
    real = runner.invoke(app, ["netbox", "sync-services", "node0"])
    assert real.exit_code == 0, real.stdout
    assert {s["ports"][0] for s in nb.services} == {22, 8006}
    assert nb.services[0]["description"] == "pve.example.internal"

    unscanned = runner.invoke(app, ["netbox", "sync-services", "node1"])
    assert unscanned.exit_code == 1
    assert "discover network" in unscanned.stdout


class _Controller:
    def __init__(self, name: str, networks: list[dict[str, Any]] | None) -> None:
        self.config = type("Cfg", (), {"name": name})()
        self._networks = networks

    async def list_networks(self) -> list[dict[str, Any]]:
        if self._networks is None:
            raise httpx.ConnectError("down")
        return self._networks

    async def aclose(self) -> None:
        return None


def test_cli_sync_vlans_per_controller(monkeypatch: pytest.MonkeyPatch) -> None:
    nb = FakeNetBox()
    nb.add("vlans", owned=True, vid=7, name="Kept", description=network_scope("unifi/cabin"))
    monkeypatch.setattr(cli_netbox, "_load_adapter", nb.adapter)
    monkeypatch.setattr(
        factories,
        "unifi_all",
        lambda: [_Controller("default", NETWORKS), _Controller("cabin", None)],
    )
    result = runner.invoke(app, ["netbox", "sync-vlans"])
    assert result.exit_code == 1, result.stdout  # one controller was unreachable
    assert "unifi/cabin unreachable" in result.stdout
    assert sorted(v["vid"] for v in nb.vlans) == [7, 20, 30]
