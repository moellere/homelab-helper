# NetBox custom fields

NetBox is the inventory you own. The harness treats it as canonical for the
facts an operator decides — site, role, primary IP, status — and never creates
or deletes a Device. What it adds is a set of custom fields on `dcim.device`,
prefixed `cf_`, for the facts it discovers or derives.

```bash
helper netbox health                   # version banner from /api/status/
helper netbox bootstrap --dry-run      # which fields would be created
helper netbox bootstrap                # create the missing ones; idempotent
helper netbox sync-host <hostname>     # push one Host's cf_* values and part placements
helper netbox sync-cluster <cluster>   # sync a cluster's guests; write NetBox ids back
helper netbox sync-network <hostname> --dry-run   # interfaces and addresses it would write
helper netbox sync-network <hostname>             # write them, as harness-owned objects
helper netbox sync-services <hostname> [--dry-run]  # fingerprinted ports as Services
helper netbox sync-vlans [--dry-run]                # UniFi networks as VLANs and prefixes
```

`sync-host` on a hostname with no Device is a clear "create the Device, then
re-run", not a creation. Inventory items it syncs are only the ones it
discovered; anything you entered by hand is invisible to its diff.

## The fields

The bootstrap creates these on `dcim.device`. **Written by** says who sets the
value: the harness on every `sync-host`, or you, by hand, with the harness
only ever reading it.

| Field | Type | Values | Written by |
|---|---|---|---|
| `cf_power_policy` | select | `always-on` · `wol-on-demand` · `manual` | harness, from the Host's power policy |
| `cf_expected_power_state` | select | `on` · `off` · `either` | harness, derived from the policy |
| `cf_discovery_source` | text | `manual` · `unifi` · `proxmox` · `k8s` · `kernel-probe` · … | harness |
| `cf_discovery_last_run` | datetime | UTC | harness, each discovery |
| `cf_last_verified` | date | | harness, from the date you last hand-confirmed the host |
| `cf_capabilities` | json | `{"mem_total_bytes": …, "cpu_model": …, "avx2": true, …}` | harness; the capability bag the planners read |
| `cf_arch` | select | `amd64` · `arm64` · `arm` · `other` | harness |
| `cf_hypervisor_type` | select | `proxmox` · `esxi` · `kvm-host` · `docker-host` · `bare-metal` · `talos` · `none` | **you** |
| `cf_power_draw_idle_watts` | decimal | watts at the wall | **you** |
| `cf_power_draw_max_watts` | decimal | watts at the wall | **you** |

The three you own are the three a probe cannot measure. The harness reads them
when they are set and says nothing when they are not.

## What the harness does not touch

Site, role, tenant, status, primary IP, device type, serial, asset tag: yours.
A `sync-host` sends a `custom_fields` patch and inventory-item changes for
discovered parts, and nothing else. If NetBox and the harness disagree about a
fact NetBox owns, NetBox wins and the harness shows you the difference as a
finding rather than overwriting it.

## Objects the harness owns

`bootstrap` also creates one tag, `homelab-helper`. Everything the harness
creates beyond custom fields carries it, and the tag is the whole ownership
rule:

| In NetBox | What a sync does |
|---|---|
| absent | creates it, tagged |
| tagged, differs from what was observed | patches the fields it compares |
| tagged, no longer observed | deletes it |
| **not tagged** | reports a conflict and writes nothing |

To take an object over, remove the tag: the harness then reports it and
leaves it alone. To hand one back, add the tag.

`sync-network` is the first command under that rule. It reads the host's last
`host.network` observation (`helper discover host <hostname>`) and mirrors:

- **Interfaces**: Ethernet-type links, bridges and bonds included, since they
  carry the host's addresses. Container and firewall plumbing (`veth*`,
  `tap*`, `docker*`, `fwbr*` and the like) is left out. The type comes from
  the name and the link speed, and the MTU is kept current. MAC addresses are
  not written.
- **Addresses**: every global address, assigned to its interface. Loopback and
  link-local addresses are left out. An address NetBox already holds on
  another object is reported, not moved.

An owned interface that has left the host is kept, and reported, when a cable
is attached to it or it carries an address you entered. The Device's primary
IP is yours: when it is unset the command names the candidate and stops there.
`--dry-run` prints the same lines and sends no write; the exit code is 3 when
anything was reported as a conflict.

`sync-services` and `sync-vlans` follow the same rule:

- **Services** (`sync-services <hostname>`): each TCP port the last
  `helper discover network` fingerprinted on the host's addresses becomes a
  Service on its Device, named from the fingerprint. The internal DNS names
  that resolve to the host are listed in the description. A host no scan has
  reached is skipped, never emptied.
- **VLANs and prefixes** (`sync-vlans`): each UniFi controller's enabled,
  non-WAN networks, read live. A VLAN is matched by its ID and a prefix by its
  network. Every owned row names its controller in its description
  (`homelab-helper: unifi/<name>`), and a sync only sees its own controller's
  rows, so two sites that both use VLAN 10 do not collide. Leave that
  description as it is. A controller that cannot be reached, or reports no
  networks, deletes nothing.

The [NetBox modelling walkthrough](netbox-modeling-walkthrough.md) is the
longer account of how a homelab maps onto NetBox's objects, and where each
fact's canonical home is.
