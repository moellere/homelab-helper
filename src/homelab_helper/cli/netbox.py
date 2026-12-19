"""``helper netbox ...`` subcommands — bridge into a live NetBox instance.

Reads credentials from the environment (``HOMELAB_HELPER_NETBOX_URL`` and
``HOMELAB_HELPER_NETBOX_TOKEN``). The verbs:

- ``health``       — ping NetBox, print version + plugin list.
- ``bootstrap``    — idempotently create the harness's custom fields and its
                     ownership tag.
- ``sync-host``    — push one harness Host row's CF values onto the matching
                     NetBox Device.
- ``sync-cluster`` — upsert a cluster's guests.
- ``sync-network`` — a host's interfaces and addresses, as harness-owned objects.
- ``sync-services`` — a host's fingerprinted ports, as harness-owned Services.
- ``sync-vlans``   — the UniFi networks, as harness-owned VLANs and prefixes.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import typer
from rich.console import Console
from rich.table import Table
from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

from homelab_helper.adapters import factories
from homelab_helper.adapters.netbox import (
    NetBoxAdapter,
    NetBoxAPIError,
    NetBoxConfig,
    NetBoxConfigError,
    PartPlacement,
    SyncInventoryResult,
)
from homelab_helper.adapters.netbox_owned import (
    OWNER_TAG_SLUG,
    NetworkSyncResult,
    OwnedSync,
    OwnedSyncResult,
    OwnerTagMissingError,
    sync_device_network,
    sync_device_services,
    sync_networks,
)
from homelab_helper.adapters.unifi import UniFiAPIError, UniFiConfigError
from homelab_helper.config import database_url as _database_url
from homelab_helper.db.enums import ResolutionScope
from homelab_helper.db.models import (
    Cluster,
    Host,
    Observation,
    PhysicalPart,
    Placement,
    ServiceEndpoint,
)
from homelab_helper.db.session import make_engine, make_sessionmaker
from homelab_helper.engine.netbox_vm_sync import sync_cluster_to_netbox
from homelab_helper.engine.reconciler import latest_host_observation

netbox_app = typer.Typer(
    name="netbox",
    help="NetBox bridge: bootstrap custom fields and sync harness state.",
    no_args_is_help=True,
)

console = Console()


def _load_adapter() -> NetBoxAdapter:
    try:
        return NetBoxAdapter(NetBoxConfig.from_env())
    except NetBoxConfigError as exc:
        console.print(f"[red]config error:[/red] {exc}")
        raise typer.Exit(code=2) from exc


@netbox_app.command(name="health")
def netbox_health() -> None:
    """Ping NetBox at ``/api/status/`` and print the version banner."""

    async def _go() -> int:
        adapter = _load_adapter()
        try:
            try:
                status = await adapter.health_check()
            except (NetBoxAPIError, httpx.HTTPError) as exc:
                console.print(f"[red]NetBox unreachable:[/red] {exc}")
                return 1
        finally:
            await adapter.aclose()
        version = status.get("netbox-version") or status.get("version") or "?"
        console.print(f"[green]NetBox reachable[/green]: version [bold]{version}[/bold]")
        plugins = status.get("plugins") or {}
        if plugins:
            console.print(f"[dim]plugins:[/dim] {', '.join(sorted(plugins))}")
        return 0

    raise typer.Exit(code=asyncio.run(_go()))


@netbox_app.command(name="bootstrap")
def netbox_bootstrap(
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would be created without making any API calls beyond list.",
    ),
) -> None:
    """Ensure the harness's custom fields exist on the configured NetBox.

    Idempotent: lists existing CFs first, only creates the ones the harness
    needs that aren't already present. Also creates the ``homelab-helper`` tag
    that marks the objects ``sync-network`` owns. Safe to re-run after upstream NetBox
    upgrades.
    """

    async def _go() -> int:
        adapter = _load_adapter()
        try:
            try:
                result = await adapter.bootstrap_custom_fields(dry_run=dry_run)
                tag_created = await OwnedSync(adapter, dry_run=dry_run).ensure_owner_tag()
            except NetBoxAPIError as exc:
                console.print(f"[red]NetBox API error:[/red] {exc}")
                return 1
        finally:
            await adapter.aclose()

        header = "[dim](dry run)[/dim] " if dry_run else ""
        console.print(
            f"{header}[green]{len(result.created)}[/green] created, "
            f"[dim]{len(result.already_present)}[/dim] already present, "
            f"[red]{len(result.failed)}[/red] failed "
            f"[dim](of {result.total} CFs)[/dim]"
        )
        for name in result.created:
            console.print(f"  [green]+[/green] {name}")
        for name in result.already_present:
            console.print(f"  [dim]=[/dim] {name}")
        for name, reason in result.failed:
            console.print(f"  [red]![/red] {name}  [dim]{reason}[/dim]")
        mark = "[green]+[/green]" if tag_created else "[dim]=[/dim]"
        console.print(
            f"  {mark} tag {OWNER_TAG_SLUG}  [dim](marks the objects the harness owns)[/dim]"
        )
        return 1 if result.failed else 0

    raise typer.Exit(code=asyncio.run(_go()))


async def _current_placements(session: AsyncSession, host: Host) -> list[PartPlacement]:
    """Read open Placement rows for ``host`` and project onto ``PartPlacement``."""
    rows = (
        await session.execute(
            select(Placement, PhysicalPart)
            .join(PhysicalPart, Placement.part_id == PhysicalPart.id)
            .where(Placement.host_id == host.id, Placement.to_date.is_(None))
            .order_by(Placement.slot)
        )
    ).all()
    out: list[PartPlacement] = []
    for placement, part in rows:
        out.append(
            PartPlacement(
                slot=placement.slot,
                part_kind=part.kind.value,
                serial=part.serial,
                wwid=part.wwid,
                manufacturer=part.manufacturer,
                model=part.model,
                capacity_bytes=part.capacity_bytes,
            )
        )
    return out


def _print_inventory_result(result: SyncInventoryResult, *, dry_run: bool) -> None:
    header = "[dim](dry run)[/dim] " if dry_run else ""
    console.print(
        f"{header}[bold]inventory[/bold]: "
        f"[green]{len(result.created)}[/green] created, "
        f"[yellow]{len(result.updated)}[/yellow] updated, "
        f"[red]{len(result.deleted)}[/red] deleted, "
        f"[dim]{len(result.unchanged)}[/dim] unchanged"
    )
    for slot in result.created:
        console.print(f"  [green]+[/green] {slot}")
    for slot in result.updated:
        console.print(f"  [yellow]~[/yellow] {slot}")
    for slot in result.deleted:
        console.print(f"  [red]-[/red] {slot}")


@netbox_app.command(name="sync-host")
def netbox_sync_host(
    hostname: str = typer.Argument(..., help="Harness hostname (must exist locally)."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print what would happen without sending writes to NetBox."
    ),
    skip_fields: bool = typer.Option(
        False, "--skip-fields", help="Skip the cf_* custom-field PATCH."
    ),
    skip_inventory: bool = typer.Option(
        False, "--skip-inventory", help="Skip the InventoryItem placement sync."
    ),
) -> None:
    """Push a harness Host row's CF values + part placements onto NetBox.

    Matches by ``Device.name == Host.hostname``. The harness never creates
    Devices — operator owns Device creation in NetBox first. Missing Devices
    are reported with a clear "create the Device, then re-run" message.

    By default this runs two passes:

    1. ``custom_fields`` PATCH on the Device (power policy, arch, capabilities…).
    2. ``InventoryItem`` sync — current open ``Placement`` rows are mirrored
       under the Device. Items with ``discovered=True`` not in the harness's
       active set are deleted; new placements create; matching slots with
       diverged fields update.

    ``--skip-fields`` / ``--skip-inventory`` constrain either pass.
    """

    async def _go() -> int:
        db_engine = make_engine(_database_url())
        try:
            sm = make_sessionmaker(db_engine)
            async with sm() as session:
                host = (
                    await session.execute(select(Host).where(Host.hostname == hostname))
                ).scalar_one_or_none()
                if host is None:
                    console.print(f"[red]no harness Host named {hostname!r}[/red]")
                    return 2

                placements = await _current_placements(session, host)

                adapter = _load_adapter()
                try:
                    return await _run_sync_passes(
                        adapter,
                        host,
                        placements,
                        skip_fields=skip_fields,
                        skip_inventory=skip_inventory,
                        dry_run=dry_run,
                    )
                finally:
                    await adapter.aclose()
        finally:
            await db_engine.dispose()

    raise typer.Exit(code=asyncio.run(_go()))


@netbox_app.command(name="sync-cluster")
def netbox_sync_cluster(
    name: str = typer.Argument(..., help="Harness cluster name (must exist locally)."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview NetBox writes; don't persist id write-back."
    ),
) -> None:
    """Sync a harness cluster's VirtualMachine rows into NetBox; write NetBox ids back.

    Reads the cluster + VMs already persisted by ``helper discover proxmox
    --persist`` and upserts them into the matching NetBox cluster (which the
    operator owns — a missing one is reported, not created). The resulting
    ``netbox_cluster_id`` / ``netbox_vm_id`` are written back onto the harness
    rows so later syncs match by id. ``--dry-run`` previews and rolls back.
    """

    async def _go() -> int:
        db_engine = make_engine(_database_url())
        try:
            sm = make_sessionmaker(db_engine)
            async with sm() as session:
                cluster = (
                    await session.execute(select(Cluster).where(Cluster.name == name))
                ).scalar_one_or_none()
                if cluster is None:
                    console.print(f"[red]no harness cluster named {name!r}[/red]")
                    return 2

                adapter = _load_adapter()
                try:
                    result = await sync_cluster_to_netbox(
                        session, adapter, cluster, when=datetime.now(UTC), dry_run=dry_run
                    )
                finally:
                    await adapter.aclose()

                if not result.found:
                    console.print(f"[yellow]netbox:[/yellow] {result.reason}")
                    return 1
                if not dry_run:
                    await session.commit()
                diverged = (
                    f", [yellow]{len(result.diverged)} diverged (skipped)[/yellow]"
                    if result.diverged
                    else ""
                )
                console.print(
                    f"[green]synced[/green] {name}: {len(result.created)} created, "
                    f"{len(result.updated)} updated, {len(result.unchanged)} unchanged"
                    + diverged
                    + (" [dim](dry-run, rolled back)[/dim]" if dry_run else " (ids written back)")
                )
                return 0
        finally:
            await db_engine.dispose()

    raise typer.Exit(code=asyncio.run(_go()))


def _print_owned(result: OwnedSyncResult, *, dry_run: bool) -> None:
    header = "[dim](dry run)[/dim] " if dry_run else ""
    console.print(
        f"{header}[bold]{result.kind}[/bold]: "
        f"[green]{len(result.created)}[/green] created, "
        f"[yellow]{len(result.updated)}[/yellow] updated, "
        f"[red]{len(result.deleted)}[/red] deleted, "
        f"[dim]{len(result.unchanged)}[/dim] unchanged, "
        f"{len(result.conflicts)} conflict(s)"
    )
    for key in result.created:
        console.print(f"  [green]+[/green] {key}")
    for key in result.updated:
        console.print(f"  [yellow]~[/yellow] {key}")
    for key in result.deleted:
        console.print(f"  [red]-[/red] {key}")
    for key, reason in result.conflicts:
        console.print(f"  [magenta]![/magenta] {key}  [dim]{reason}[/dim]")


def _print_network_result(result: NetworkSyncResult, *, dry_run: bool) -> None:
    _print_owned(result.interfaces, dry_run=dry_run)
    _print_owned(result.addresses, dry_run=dry_run)
    if result.proposed_primary_ip:
        console.print(
            f"[dim]the Device has no primary IPv4;[/dim] {result.proposed_primary_ip} "
            "[dim]is the candidate (set it in NetBox, the harness never does)[/dim]"
        )


@netbox_app.command(name="sync-network")
def netbox_sync_network(
    hostname: str = typer.Argument(..., help="Harness hostname (must exist locally)."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print what would happen without sending writes to NetBox."
    ),
) -> None:
    """Mirror a host's observed interfaces and addresses onto its NetBox Device.

    Reads the latest ``host.network`` observation (``helper discover host``).
    Every object it creates carries the ``homelab-helper`` tag, and only tagged
    objects are ever changed or deleted: an interface or address the operator
    entered is reported as a conflict and left alone. The Device's primary IP
    is proposed, never set. Exit code 3 when there are conflicts.
    """

    async def _go() -> int:
        db_engine = make_engine(_database_url())
        try:
            sm = make_sessionmaker(db_engine)
            async with sm() as session:
                host = (
                    await session.execute(select(Host).where(Host.hostname == hostname))
                ).scalar_one_or_none()
                if host is None:
                    console.print(f"[red]no harness Host named {hostname!r}[/red]")
                    return 2
                observed = await latest_host_observation(
                    session, host.id, "host.network.interfaces"
                )
                preferred = host.primary_ip
            if not isinstance(observed, list):
                console.print(
                    f"[yellow]skipped:[/yellow] no host.network observation for {hostname!r}. "
                    f"Run `helper discover host {hostname}` first."
                )
                return 1
            adapter = _load_adapter()
            try:
                device = await adapter.get_device_by_name(hostname)
                if device is None:
                    console.print(
                        f"[yellow]skipped:[/yellow] no NetBox Device named {hostname!r}. "
                        "Create the Device in NetBox first, then re-run."
                    )
                    return 0
                result = await sync_device_network(
                    adapter, device, observed, preferred_ip=preferred, dry_run=dry_run
                )
            except OwnerTagMissingError as exc:
                console.print(f"[red]{exc}[/red]")
                return 2
            except NetBoxAPIError as exc:
                console.print(f"[red]NetBox API error:[/red] {exc}")
                return 1
            finally:
                await adapter.aclose()
            _print_network_result(result, dry_run=dry_run)
            return 3 if result.conflicts else 0
        finally:
            await db_engine.dispose()

    raise typer.Exit(code=asyncio.run(_go()))


async def _host_addresses(session: AsyncSession, host: Host) -> list[str]:
    """The host's primary IP and every global address it last reported."""
    ips = [host.primary_ip] if host.primary_ip else []
    observed = await latest_host_observation(session, host.id, "host.network.interfaces")
    for iface in observed if isinstance(observed, list) else []:
        ips.extend(a.get("ip") for a in iface.get("addresses") or [] if a.get("ip"))
    return list(dict.fromkeys(ips))


async def _fingerprints(session: AsyncSession, ips: list[str]) -> list[dict[str, Any]] | None:
    """The newest ``network.host.services`` reading per address; ``None`` when none was scanned."""
    found: list[dict[str, Any]] | None = None
    for ip in ips:
        value = (
            await session.execute(
                select(Observation.value)
                .where(Observation.key == "network.host.services", Observation.target_id == ip)
                .order_by(Observation.recorded_at.desc(), Observation.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if isinstance(value, list):
            found = [*(found or []), *value]
    return found


@netbox_app.command(name="sync-services")
def netbox_sync_services(
    hostname: str = typer.Argument(..., help="Harness hostname (must exist locally)."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print what would happen without sending writes to NetBox."
    ),
) -> None:
    """Mirror a host's fingerprinted TCP ports as Services on its NetBox Device.

    Reads the last ``helper discover network`` fingerprint of the host's
    addresses; the internal DNS names that resolve to it go in each Service's
    description. Only Services carrying the ``homelab-helper`` tag are changed
    or deleted. A host no scan has reached is skipped, never emptied.
    """

    async def _go() -> int:
        db_engine = make_engine(_database_url())
        try:
            sm = make_sessionmaker(db_engine)
            async with sm() as session:
                host = (
                    await session.execute(select(Host).where(Host.hostname == hostname))
                ).scalar_one_or_none()
                if host is None:
                    console.print(f"[red]no harness Host named {hostname!r}[/red]")
                    return 2
                ips = await _host_addresses(session, host)
                fingerprints = await _fingerprints(session, ips)
                names = (
                    (
                        await session.execute(
                            select(ServiceEndpoint.hostname).where(
                                ServiceEndpoint.scope == ResolutionScope.INTERNAL,
                                ServiceEndpoint.ip.in_(ips),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            if fingerprints is None:
                console.print(
                    f"[yellow]skipped:[/yellow] no network fingerprint of {hostname!r}. "
                    "Run `helper discover network <cidr>` first."
                )
                return 1
            adapter = _load_adapter()
            try:
                device = await adapter.get_device_by_name(hostname)
                if device is None:
                    console.print(
                        f"[yellow]skipped:[/yellow] no NetBox Device named {hostname!r}. "
                        "Create the Device in NetBox first, then re-run."
                    )
                    return 0
                result = await sync_device_services(
                    adapter, device, fingerprints, hostnames=list(names), dry_run=dry_run
                )
            except OwnerTagMissingError as exc:
                console.print(f"[red]{exc}[/red]")
                return 2
            except NetBoxAPIError as exc:
                console.print(f"[red]NetBox API error:[/red] {exc}")
                return 1
            finally:
                await adapter.aclose()
            _print_owned(result, dry_run=dry_run)
            return 3 if result.conflicts else 0
        finally:
            await db_engine.dispose()

    raise typer.Exit(code=asyncio.run(_go()))


@netbox_app.command(name="sync-vlans")
def netbox_sync_vlans(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print what would happen without sending writes to NetBox."
    ),
) -> None:
    """Mirror each UniFi controller's networks as VLANs and prefixes in NetBox.

    Reads the controllers live (a read). Each owned VLAN and prefix names its
    controller in its description, so one controller's sync never deletes
    another's. A controller that is unreachable, or answers with no networks,
    deletes nothing. Only objects carrying the ``homelab-helper`` tag are
    changed or deleted.
    """

    async def _go() -> int:
        try:
            controllers = factories.unifi_all()
        except UniFiConfigError as exc:
            console.print(f"[red]config error:[/red] {exc}")
            return 2
        adapter = _load_adapter()
        code = 0
        try:
            for controller in controllers:
                source = f"unifi/{controller.config.name}"
                try:
                    networks = await controller.list_networks()
                except (UniFiAPIError, httpx.HTTPError) as exc:
                    console.print(f"[red]{source} unreachable:[/red] {exc}")
                    code = 1
                    continue
                finally:
                    await controller.aclose()
                try:
                    result = await sync_networks(adapter, source, networks, dry_run=dry_run)
                except OwnerTagMissingError as exc:
                    console.print(f"[red]{exc}[/red]")
                    return 2
                except NetBoxAPIError as exc:
                    console.print(f"[red]NetBox API error:[/red] {exc}")
                    return 1
                console.print(f"[bold]{source}[/bold]")
                _print_owned(result.vlans, dry_run=dry_run)
                _print_owned(result.prefixes, dry_run=dry_run)
                if not result.reaped:
                    console.print("  [dim]no networks reported; nothing deleted[/dim]")
                if result.conflicts and code == 0:
                    code = 3
        finally:
            await adapter.aclose()
        return code

    raise typer.Exit(code=asyncio.run(_go()))


async def _run_sync_passes(
    adapter: NetBoxAdapter,
    host: Host,
    placements: list[PartPlacement],
    *,
    skip_fields: bool,
    skip_inventory: bool,
    dry_run: bool,
) -> int:
    """Lookup → optional CF PATCH → optional inventory sync. Returns exit code."""
    try:
        device = await adapter.get_device_by_name(host.hostname)
    except NetBoxAPIError as exc:
        console.print(f"[red]NetBox API error:[/red] {exc}")
        return 1
    if device is None:
        console.print(
            f"[yellow]skipped:[/yellow] no NetBox Device named {host.hostname!r}. "
            "Create the Device in NetBox first, then re-run."
        )
        return 0
    device_id = device["id"]
    header = "[dim](dry run)[/dim] " if dry_run else ""

    if not skip_fields:
        try:
            result = await adapter.sync_host(host, dry_run=dry_run)
        except NetBoxAPIError as exc:
            console.print(f"[red]NetBox API error:[/red] {exc}")
            return 1
        console.print(f"{header}[green]synced[/green] {host.hostname} → NetBox Device #{device_id}")
        table = Table(show_header=True, header_style="bold")
        table.add_column("custom field", no_wrap=True)
        table.add_column("value", overflow="fold")
        for k, v in result.patch.get("custom_fields", {}).items():
            table.add_row(k, repr(v))
        console.print(table)

    if not skip_inventory:
        try:
            inv_result = await adapter.sync_inventory_items(device_id, placements, dry_run=dry_run)
        except NetBoxAPIError as exc:
            console.print(f"[red]NetBox API error:[/red] {exc}")
            return 1
        _print_inventory_result(inv_result, dry_run=dry_run)
    return 0
