# Live-fleet validation — the sign-off gate

Everything in this repo is verified against mocks: `httpx.MockTransport` for
adapters, in-memory SQLite for the engine, loopback servers for the network
probes. That is deliberate — the suite must run anywhere, and it must never
touch someone's lab. It also means **no Phase 4, 5 or 6 acceptance criterion
has yet met real infrastructure.**

This runbook is that missing step. Almost all of it runs on the operator's
machine, inside the lab's network, against real credentials: it cannot run in
CI, and it cannot run from a cloud agent session — that is the point.

The exception is worth naming, because it is not a loophole. A criterion that
this particular fleet's *shape* hides — a cluster with no link asymmetry has no
asymmetry to report — can never be exercised here no matter how much real
hardware it meets. For those, a committed fixture supplies the shape and the
derivation runs through the same verbs (see P4-AC2). That is validation of the
derivation, not of the lab, and the table says which it got.

Four parts, in order:

1. **Phases 4–5** — read-only and advisory. Nothing here changes the lab.
2. **Phase 6** — the first real execution, against a guest created to be
   destroyed. Do not start it until part 1 passes.
3. **Phase 7** — an agent drafts, the daemon asks, you tap a phone.
4. **Phase 8** — a rolling node update. It has no inverse; read it first.

---

## Before you start

```bash
uv sync --all-extras --group dev
uv run helper config          # every source you intend to test should read "ready"
```

Use a **scratch database** so a validation run never mixes into your real
inventory, and so you can throw the whole thing away:

```bash
export HOMELAB_HELPER_DATABASE_URL="sqlite+aiosqlite:///$HOME/.homelab-validation.db"
export HOMELAB_HELPER_OPERATOR="$USER"
uv run helper db init
```

Record results as you go. A criterion that "sort of worked" is a fail — the
point of a gate is that it can stop things.

---

## Part 1 — Phases 4 & 5 (read-only)

### P4-AC1 · chat reaches the local model

```bash
uv run helper chat "what hosts do I have?"
```

**Pass:** answers from your actual inventory, footer shows the Ollama backend.
**Fail if:** it invents hosts, or silently uses a cloud backend.

### P4-AC2 · Ceph narration

> A fleet whose cluster nodes all share one link speed has no asymmetry to
> report, so `helper bottlenecks` is correctly silent and this criterion cannot
> be exercised against such a fleet at all. **Use the asymmetric fixture
> instead** (below): it supplies the topology your lab does not have, so the
> derivation runs through the same two verbs you would use live.

```bash
uv run helper bottlenecks                            # against your own fleet
uv run helper chat "what's wrong with my ceph cluster?"
```

**Pass:** cites the `CEPH_BOTTLENECK` finding, explains the asymmetry in your
own speeds, lists the four candidate mitigations.
**Fail if:** the mitigations are generic advice rather than derived from your
topology.

#### The asymmetric fixture — when your own fleet is symmetric

The bundled `asymmetric` lab is a three-node cluster with one node left at
1 GbE while the others run at 2.5 GbE. It needs no hardware, no credentials and
no SSH, so it runs in CI and in a cloud session as well as on your machine. Use
a throwaway database — this seeds synthetic hosts:

```bash
export HOMELAB_HELPER_DATABASE_URL="sqlite+aiosqlite:///$HOME/.homelab-asym.db"
uv run helper db init
uv run helper discover replay asymmetric
uv run helper bottlenecks
```

**Pass:** one `high` hit, `cluster-link-asymmetry` on cluster `ceph-lab`, naming
`ceph-c` at 1000 Mbps against `ceph-a`/`ceph-b` at 2500, and four mitigations —
CRUSH-reweight away from `ceph-c`, bring it to 2500 Mbps, relocate its OSDs to
`ceph-a`, or accept it as a cold tier.

The deterministic half of this is pinned by
`tests/test_lab_replay_asymmetric.py`, including the anti-hardcoding check:
change `ceph-c`'s `speed_mbps` and the recommendation moves with it; set it to
2500 and the analyser goes quiet. What the tests cannot cover is the narration
itself, so run that once against your own router:

```bash
uv run helper bottlenecks --narrate
```

**Pass:** the prose cites `ceph-c` and the measured speeds rather than
describing a hypothetical cluster. Then unset the scratch database — the
synthetic hosts must not reach your real inventory.

### P4-AC3 · conversational onboarding

```bash
uv run helper onboard
```

Walk through a host the harness has never seen.

**Pass:** interview → confirm → registered, then warm discovery runs and the
host appears in `helper host show`.

### P4-AC4 · MCP-driven discovery

Register the server in Claude Code, then ask it to discover a known host.

```bash
claude mcp add homelab -- uv run --directory "$PWD" helper mcp serve
```

**Pass:** the client calls the right tools and results land in the harness DB
(and NetBox, if you run the sync).
**Note:** `probe_host` refuses hosts the harness doesn't already know unless
`HOMELAB_HELPER_MCP_PROBE_ALLOW` is set. A refusal here is correct behaviour,
not a failure.

### P4-AC5 · strict-local refuses cleanly

```bash
uv run helper chat --privacy strict-local "design me a migration plan for my whole lab"
```

**Pass:** a clean refusal naming the required capability tier, your policy, and
the options. **Fail if:** it silently answers with a weaker local model — the
router must never downgrade quality without saying so.

### P4-AC6 · skill profile moves on its own

After several sessions talking about ZFS, Ceph and Kubernetes:

```bash
uv run helper skills
```

**Pass:** levels reflect the conversations without you setting them by hand.

### P5-AC1 · workload library

```bash
uv run helper plan workloads | tail -3
```

**Pass:** ≥50 entries.

### P5-AC2 · placement reasoning

```bash
uv run helper plan add-workload immich
```

**Pass:** names a host *and* its reasoning — arch constraint, RAM headroom, GPU
optionality, storage proximity.

### P5-AC3 · rebalance candidates

```bash
uv run helper plan rebalance
```

**Pass:** at least three plans with distinct tradeoffs (current hardware / one
move / one purchase). **Fail if:** any plan oscillates — a guest moving back
and forth between hosts is the bug this AC exists to catch.

### P5-AC4 · Ceph mitigations are generated

Compare `helper bottlenecks` output against the day-one report's four
mitigations (reweight, upgrade the slow link, relocate OSDs, accept).

**Pass:** the framework derives them from your topology.
**Fail if:** they look hardcoded — change a link speed and confirm the
recommendation changes with it.

On a symmetric fleet this is the same situation as P4-AC2: there is nothing to
generate. The asymmetric fixture under P4-AC2 covers it, and the
change-a-speed-and-watch-it-move check is a test rather than a manual step.

### P5-AC5 · surplus reasoning

```bash
uv run helper plan surplus
```

**Pass:** flags the node with real surplus and proposes the options (restart
the stopped guests, move the DIMMs, or accept it as reserve).

### P5-AC6 · the VPN path is refused

```bash
uv run helper plan path <site-b-host> <site-a-host>
```

**Pass:** refuses to place Ceph-replicated work across the link and explains
that the path inherits its worst hop's latency and reliability.

---

## Part 2 — Phase 6, first real execution

Stop here unless part 1 passed.

### Step 0 — fence the things that must never be touched

**Do this before granting anything.** An absolute boundary is the one control
no window and no override can cross, so it should exist before the first
execution, not after the first scare:

```bash
uv run helper trust boundary <your-nas>  propose --absolute --notes "never automate"
uv run helper trust boundary <your-router> propose --absolute --notes "never automate"
uv run helper trust show      # confirm they read "absolute (window-proof)"
```

### Step 1 — a guest you are willing to lose

Create a throwaway LXC on a non-critical node. Note its node, vmid, and that
it is running. Nothing below should ever name a guest you care about.

### Step 2 — confirm the floor holds

Create a pending action proposal for that guest (restart, `single-host`), then:

```bash
uv run helper exec list
uv run helper exec run <id>
```

**Pass:** refused at `propose`, with the reason trace. Check your Proxmox task
log: **there should be no API call at all** — a refused action must not touch
the target even to probe it.

### Step 3 — grant one cell, execute once

```bash
uv run helper trust grant containers restart single-host confirm
uv run helper exec run <id>
```

**Pass:** prompts with the cell and reason trace; on consent the guest actually
restarts; `helper exec receipts` shows one `succeeded` receipt whose
`rollback` column names the strategy, and whose captured prior state says the
guest was running.

### Step 4 — undo it

```bash
uv run helper exec rollback <receipt-id>
```

**Pass:** the guest is driven back to its captured state, a second receipt
records the undo, and the original shows `rolled back`.

### Step 5 — a failure demotes the cell

Point a proposal at a vmid that does not exist and run it.

**Pass:** a `failed` receipt is written, the proposal stays pending, and
`helper trust show` shows the cell dropped to `propose` with `(probation)`.
Only an explicit re-grant clears it — confirm that too.

### Step 6 — the kill switch stops work in flight

```bash
uv run helper window open --reason "validation" --minutes 10 --host <node>
uv run helper exec run <id>        # at the confirm prompt, STOP
# in a second terminal:
uv run helper window kill --yes
# now answer the first prompt
```

**Pass:** the run refuses with "elevation window … closed before dispatch —
halting", and nothing was dispatched.

### Step 7 — clean up

```bash
uv run helper window kill --yes
uv run helper trust show          # revoke grants you don't want to keep
```

Destroy the throwaway guest. Keep the scratch database if you want the
receipts as evidence; delete it otherwise.

---

## Part 3 — Phase 7, an agent triggers and you tap

Needs Part 2 signed off, a phone with the Home Assistant companion app, and
the throwaway guest from Part 2 still around (or a second one).

### Step 0 — point the approval channel at your phone

```bash
export HOMELAB_HELPER_APPROVAL_NOTIFY_SERVICE=notify.mobile_app_<your phone>   # from HA's notify services
export HOMELAB_HELPER_APPROVAL_DEVICE_IDS=<device id>    # whose tap counts; see trust-gradient.md, "Asking on your phone"
export HOMELAB_HELPER_APPROVAL_TIMEOUT_S=300
uv run helper config                 # Home Assistant URL/token must be configured too
```

### Step 1 — the trigger does nothing at the floor

From an MCP client with the `homelab` server, or the Python REPL:

```
propose_action("migrate", node="<src>", vmid=<throwaway>, vm_kind="qemu",
               title="validate migrate", target_node="<dst>")
execute_proposal("<id>")
```

Expected: `{"refused": "decision is propose for cell hypervisor/migrate/single-host …", "next": "an operator runs `helper exec run …`"}`,
`helper exec receipts` shows nothing new, `helper trust history` shows nothing new.

### Step 2 — grant CONFIRM, trigger, tap Approve

```bash
uv run helper trust grant hypervisor migrate single-host confirm
```

Call `execute_proposal("<id>")` again. Your phone shows **homelab-helper:
approve this action?** with Approve / Deny. Tap **Approve**.

Expected: the tool returns `outcome: succeeded` with a receipt id; the guest
is on `<dst>` in the Proxmox UI; `helper trust history` has an `approval`
event naming the channel and your device; `helper exec receipts` shows the
receipt with `strategy: prior-node`.

### Step 3 — roll it back

```bash
uv run helper exec rollback <receipt-id> --yes
```

Expected: the guest migrates back to `<src>`; the original receipt is marked
rolled back and linked to the undo receipt.

### Step 4 — Deny and timeout both leave it pending

Propose the migrate again, trigger it, tap **Deny**. Expected: `refused:
declined via home-assistant …`, proposal still pending, an `approval` event
with `approved: false`. Trigger once more and let the notification sit past
the timeout. Expected: the same refusal with `no answer within …s`.

### Step 5 — a workload restart, if you run Kubernetes

Pick a stateless Deployment you can bounce.

```bash
uv run helper trust grant containers workload-restart single-service confirm
```

```
propose_workload_action("workload-restart", namespace="<ns>", kind="deployment",
                        name="<name>", title="validate rollout restart")
execute_proposal("<id>")
```

Tap **Approve**. Expected: pods roll; the receipt's `rollback_state` has
`strategy: rollout-undo` and the revision it will return to; `helper exec
rollback <receipt-id> --yes` runs `kubectl rollout undo` to that revision.

### Step 6 — the slice-2 surfaces, as needed

Each follows the same shape — grant CONFIRM, propose, trigger, tap, check the
receipt, `helper exec rollback` — on a target you can afford to touch:

- `hypervisor cpu-type single-host`: `propose_action("cpu-type", node=, vmid=,
  vm_kind="qemu", cpu_type="x86-64-v3", …)` on the throwaway guest; the change
  shows under the guest's *Pending* tab until its next stop/start.
- `hypervisor resize single-host` / `containers resize single-host`:
  `propose_action("resize", node=, vmid=, vm_kind=, cores=… and/or memory_mib=…)`,
  or let `helper plan rightsize --persist` + the `rightsize` playbook draft it.
  A VM shows the change under *Pending* until its next stop/start; a container
  changes live. Rollback sets the prior cores/memory (and balloon) back.
- `containers argocd-sync single-service`: `propose_argocd_sync("<app>", …)` on
  an app that is already Synced (a no-op sync); rollback returns to the same
  history entry.
- `dns dns-record single-service`: `propose_dns_record("validate.lan",
  "10.0.0.250", …)`; rollback deletes the record it created.

`helper approvals show` lists what each pending proposal would get and the
answers so far.

Run 10/03/2026 (lab): all three approved from the phone within a few
seconds; cpu-type showed as *pending* on guest 102 and rolled back; the DNS
record appeared on the SiteB controller and rolled back by deletion; the Argo
CD sync ran as a no-op on `app-example-reconciler`. Finding: that app has
**automated sync**, and Argo CD refuses its rollback API while it is on — so the
verifier now reports such apps as unverifiable (AUTONOMOUS degrades to CONFIRM)
and the undo of a sync there is a git revert, which stays human. A timed-out
request (no tap within 300 s) was recorded as declined and changed nothing.

### Step 7 — the proactive loop (slice 3)

```bash
uv run helper discover k8s                      # now also opens workload-unhealthy findings
uv run helper daemon run --once --no-ask        # discovery + playbooks: see what gets drafted
uv run helper approvals show                    # which drafts would ask you
uv run helper daemon run --once                 # the listener asks about them; tap on the phone
```

Expected: a drifted Argo CD app or an unhealthy workload produces exactly one
pending proposal (`proposed_by` = `playbook:…`), a second pass drafts nothing
new, the listener asks once and never re-asks a denied one.

### Step 8 — the unattended run announces itself (slice 4)

```bash
uv run helper trust grant containers workload-restart single-service autonomous   # or let the streak promote it
uv run helper daemon run --once           # a drafted restart now runs with no tap …
# … and the phone shows "✓ homelab-helper: Rollout restart …" with the undo one-liner
uv run helper exec rollback <receipt>     # optional; a confirmed rollback is silent
```

Draft the proposal **after** the grant: the cron listener asks about any pending
agent proposal on its next tick, and a question that timed out at CONFIRM is
never run unattended later, even once the cell is AUTONOMOUS.

Expected: the receipt exists before the notification arrives (`helper exec
receipts`); the notice names the cell, the target, `unattended`, and
`helper exec rollback <id>`. Break the next one on purpose (scale a workload
that does not exist) and the "✗" notice reports the failure and the
demotion to PROPOSE.

### Step 9 — clean up

Revoke the grants unless you want to keep them (`helper trust show`),
unset the approval service if you do not want agents able to ask.

---

## Part 4 — a maintenance run on one node (Phases 8 and 10.4)

`node-update` and `node-reboot` are the two actions with **no inverse**. There
is no rollback, no snapshot and no undo: if a dist-upgrade breaks a node, or a
node does not come back from its reboot, you recover it by hand. So neither can
be auto-promoted and neither runs unattended — every one is a decision you make.

A **maintenance run** is that decision made once for the whole procedure. It
plans one node's drain → update → reboot → return as ordinary proposals and
executes them in order; every step still passes `decide()` on its own cell and
leaves its own receipt, and the first failed or refused step ends the run.

### Before the first one

```bash
uv run helper discover versions        # 8.1 names which nodes are behind
uv run helper trust show               # the cells the steps will land on
```

Grant what the steps need, at CONFIRM: `hypervisor migrate single-host`
(and `shutdown` / `start` if any guest lives on node-local storage),
`containers migrate single-host` for containers, `host-os node-update
single-host`, `host-os node-reboot single-host`. Consider revoking the two
`host-os` grants afterwards until the next maintenance window.

### Per node

```bash
uv run helper maintenance plan pve2            # drafts the steps; nothing moves
uv run helper maintenance run <id>              # one consent, then step by step
```

The Talos cluster has the same shape (Phase 11.3) with `talosctl rollback` as
each node step's inverse:

```bash
uv run helper trust grant host-os talos-upgrade single-host confirm
uv run helper trust grant containers k8s-upgrade cluster confirm   # only with --kubernetes
uv run helper maintenance plan-talos 10.0.6.13 --to v1.14.3     # control planes, then workers
uv run helper maintenance run <id>                                 # health-gated between nodes
uv run helper exec rollback <receipt-id>                           # one node back to its prior release
uv run helper maintenance show <id>             # where it got to, with receipts
```

The plan migrates every running guest to the emptiest cluster-mate with room
(a `no-new-guests` host is never a target; a guest whose volumes are on
node-local storage is shut down instead), then `node-update`, then
`node-reboot` — whose dispatch only succeeds once the node is online, quorate
and answering SSH again, and fails after 15 minutes otherwise — then brings
everything back. One consent at the prompt is relayed to every step's CONFIRM;
over MCP (`execute_maintenance_run`) the phone is asked once for the run.

**Pass:** one receipt per step, in order; `maintenance show` ends `succeeded`
with every guest back where it was; `helper discover versions` no longer names
the node; a step whose cell sits at PROPOSE is refused and the run stops there
with the remaining proposals rejected (check `exec list`: nothing from that run
is left pending).

**Stop if:** a node does not come back (the run has already stopped — the
reboot receipt says `failed: … did not come back`), a dist-upgrade exits
non-zero, or quorum drops. There is no undo — recover that node before planning
another.

---

## Sign-off

✅ validated · ⏳ not yet run · ⚪ not observable on this fleet, with the reason.
A criterion only this lab's shape hides is not `⚪` if a fixture can supply that
shape — see the asymmetric fixture under P4-AC2.

| Criterion | Result | Notes |
|---|---|---|
| P4-AC1 chat grounded | ✅ 10/03/2026 | 17 hosts named from inventory, cloud footer honest. Found: the footer said "cloud" but not that Ollama had been tried and was unreachable — `RouterResult.skipped` + a `skipped:` line (PR #52). |
| P4-AC2 Ceph narration | ✅ 10/09/2026 | Not observable on this fleet by construction: pve0–3 are symmetric 1 GbE, Ceph HEALTH_OK, nas01 on 10 GbE, so the analyser is correctly silent. the bundled `asymmetric` lab supplies the asymmetry — `discover replay` + `bottlenecks` produce the `CEPH_BOTTLENECK` finding a narrator would cite, through the real CLI, with no hardware (`tests/test_lab_replay_asymmetric.py`). Narration ran 10/09/2026 against the asymmetric fixture through the router (Anthropic, prefer-local fell through): the prose named `ceph-c`, the 1000 vs 2500 Mbps links and all four mitigations with their trade-offs, and ended by saying nothing moves until the operator acts. |
| P4-AC3 onboard | ✅ 10/11/2026 | A fresh devbox clone the harness had never seen (`onboard1`, 10.0.1.227): one opening description, the interview confirmed and registered it, `--probe` ran warm discovery (47 observations; `smartctl` failed for want of sudo, as expected on a devbox) and `helper host show onboard1` had the host. Retired and destroyed afterwards. |
| P4-AC4 MCP discovery | ✅ 10/03/2026 | `probe_host pve3` from Claude Code: 4 probes, 33 observations, 0 failures, capability changes reconciled. |
| P4-AC5 strict-local refusal | ✅ 10/03/2026 | Names the tier, the policy, each backend's exclusion reason, and the three options. |
| P4-AC6 skill profile | ✅ mechanism 10/03/2026 | One Ceph/CSI question inferred `storage` + `container-orchestration` (basic, evidence 1). Longitudinal drift still to observe. |
| P5-AC1 workload library | ✅ 10/03/2026 | 67 entries. |
| P5-AC2 placement | ✅ 10/03/2026 | `immich` → pve0 with RAM headroom, threads, GPU optionality and photo-library data gravity; arm/RAM rejections explained. |
| P5-AC3 rebalance | ✅ after fix 10/03/2026 | First run: no migrations-only plan. Then: Proxmox guests planned onto a NAS, arm64 Pis and Talos workers, one VM ping-ponging. Three defects fixed (PR #51); now three plan classes, all moves within pve0–3, no repeated VM. |
| P5-AC4 Ceph mitigations | ✅ 10/09/2026 | Against the asymmetric fixture: all four mitigations derived from its facts — CRUSH-reweight away from `ceph-c`, bring it 1000→2500 Mbps, relocate its OSDs to `ceph-a`, accept it as a cold tier. The runbook's "fail if they look hardcoded" check is now a test rather than a manual step: change `ceph-c`'s speed and the recommendation moves with it; make it symmetric and the pattern goes quiet. |
| P5-AC5 surplus | ✅ 10/03/2026 | pve0: three stopped guests, 32 GiB spare DIMMs, three options. Gap: nas01 (a NAS running Docker) is also called surplus — the planner has no "not a hypervisor" notion; same root as the P5-AC3 targets defect. Fixed in Phase 9.2: only cluster nodes are candidates and the NAS is listed as not a placement target with the reason (`test_a_nas_with_spare_dimms_is_not_surplus`); re-run to confirm on the fleet. |
| P5-AC6 VPN path refused | ✅ 10/03/2026 | Needed a topology file (none existed): two sites, VPN 6 ms RTT measured, bandwidth a placeholder. `plan path pi2 pve0` → LAN-grade: no. |
| P6 steps 0–7 | ✅ by way of P7 (10/03/2026) | Grants, pessimistic gate, execution, receipts, rollback, override logging and demotion-on-reject all ran live during the Phase 7 sessions; step 5 and step 6 ran live 10/11/2026 against a `migrate` of a vmid that does not exist: step 6 first — window open, `exec run` stopped at the confirm prompt, `window kill --yes` from the side, answer `y` → `refused: elevation window … closed before dispatch — halting`, nothing dispatched; then step 5 without a window — Proxmox answered 500 on the migrate POST, a `failed` receipt was written, the proposal stayed pending, and `hypervisor/migrate/single-host` dropped to `propose (probation)` with a `demote` row on the audit spine and a phone notice. Re-grant pending. |
| P7 steps 0–6 | ✅ 10/03/2026 | lab: guest 102 (devbox clone) migrated pve0→pve3→pve0 and rolled back to pve3; `homepage` deployment restarted (rev 19) and undone (rev 20 from 18); Approve, Deny and both undo paths exercised from a Pixel; every answer on `trust history`. Finding: Android shows the buttons only when the notification is expanded — hint + `clickAction: noAction` added. |
| P7 step 7 (proactive loop) | ✅ 10/03/2026 | app-wirestudio resync drafted by `argocd-resync`, asked by the listener, approved from the phone, executed (receipt actor `listener`). Found: Synced/Degraded apps got a useless resync (fixed: OutOfSync only); app-of-apps blipped OutOfSync under automated sync and the phone was asked before Argo healed it (fixed: 15-min debounce + withdrawal). Daemon now runs from cron every 15 min. |
| P8 / P10.4 maintenance run (one node) | ✅ 10/12/2026 (record reconstructed) | Two runs on pve3. `01a12d91` drained five guests (dc01, builder-vm, builder-lxc, proxy-lxc → pve1; remote-desktop-lxc → pve2) and refused at the update step — no host row carried an SSH `credentials_ref` (fixed: #95). `01a12e11` (`plan --resume`, #97) then ran end to end at 03:04:44–03:05:57 UTC: `apt dist-upgrade` (nothing pending), `systemctl reboot` (pve3 down 03:04:45, back 03:05:28), then the five returns — but the SSH session it was started from dropped as the last migrate returned, SIGHUP killed the CLI before its commit, and the harness kept **no record**: the proof is pve3's journal and the pveproxy access logs, not a receipt. Fixed: `maintenance run` / `exec run` ignore SIGHUP (#101), runs commit per step (#100). The refusal's demotion of `host-os/node-update` is also fixed (#100). |
| P10.4 maintenance runs, three nodes | ✅ 11/26/2026, after fixes | Three nodes updated to the same kernel, every guest back, Ceph and etcd healthy; each run ended `failed` on a false failure, finished by hand or a `--resume` plan. The first stopped after its update on a dead terminal (`EIO`), then its reboot failed because the harness's Proxmox URL was that node. Two runs failed at the return `start` of a Talos control plane its node's `onboot` had already started. One was refused at the update a second after the control plane's shutdown returned, on a stale cluster listing. All four fixed. |
| P11.1 talos-upgrade (one node) | ⏳ waits on a release | Every node runs Talos v1.14.2, the newest release (10/12/2026); the first patch release is the live test — `propose_talos_upgrade` on one worker, `helper exec run`, then `helper exec rollback` to see `talosctl rollback` bring the prior release back. |
| P11.2 k8s-upgrade | ⏳ waits on a release | Kubernetes 1.37.1 is stable-1.37; the next patch is the live test, as the closing step of a Talos maintenance run. |
| P11.3 Talos maintenance run | ⏳ waits on a release | `helper maintenance plan-talos 10.0.6.13 --to <next>`: three control planes, then three workers, health-gated. |
| P11.4 workload usage | ✅ 10/12/2026 | `helper discover usage` recorded 67 workloads from 118 pods on the first run (prometheus 1.3 GiB, authentik-server 0.15 cores …); an hourly cron now feeds the history, so a workload baseline forms after two weeks. |
| P7 step 8 (unattended run notice) | ✅ 10/05/2026 | `containers/workload-restart/single-service` granted AUTONOMOUS; an agent-drafted restart of `homepage/deployment/homepage` ran from `helper daemon run --once` with no tap (rev 20 → 21, receipt actor `listener`, rollback `rollout-undo` verified); the phone showed the ✓ notice with `unattended` and the `helper exec rollback` line, after the receipt. Failure/demotion path not forced live — it needs a write that fails after a read that succeeds; pinned by tests. Cell left at AUTONOMOUS by the operator's choice. Found: the 15-min cron listener asked about the proposal while the cell was still CONFIRM, the ask timed out, and the listener then (correctly) refused to run it unattended after the grant — draft *after* granting. |
| P12-AC1 workloads persisted and rightsized | ✅ 11/22/2026, on a copy | Run against a copy of the lab database with the live adapters, so nothing was written to the lab. `discover k8s` kept 66 workloads on the cluster row, `plan rightsize` gave 55 workload recommendations, and the diagram drew them. |
| P12-AC2 live verifiers and RAID lineage | ✅ 11/22/2026, on a copy | One assertion of each kind against real targets: `http-check` passed (and read 53 days left on a public certificate), `file-hash` passed, `api-query` passed on cluster quorum. `ssh-command` skipped by default and passed with `HOMELAB_HELPER_ASSERT_SSH_COMMANDS=1`. A POST and a write-method query were refused as errors. Found: `cluster_status` is a mapping, so the key is `quorate`, not `0.quorate`. A re-probe of the NAS linked its three array members to their drives, and `host show` names the array on each. |
| P12-AC3 maintenance ergonomics | ✅ 11/22/2026, live | One node through a full run with the Ceph gate between steps: five guests migrated off, `apt dist-upgrade` (55 packages), reboot onto the new kernel, five guests back; 12 steps, 12 receipts, `maintenance show` ends `succeeded`, Ceph `HEALTH_OK` and quorate afterwards, no packages pending. Found before the run: the gate checked once, which would have stopped every run right after the reboot while Ceph recovered; it now waits up to ten minutes. Also seen: a node whose Talos control plane is on node-local disk needs `hypervisor shutdown` and `start` granted before its plan can run. The clean container migrations promoted `containers/migrate/single-host` to AUTONOMOUS. Guest-agent memory is not built. |
| P12-AC4 time-of-day baselines, multi-site | partial | `discover anomalies` ran clean with a window declared in `HOMELAB_HELPER_BASELINE_WINDOWS`, and ignored malformed entries; no subject was quiet inside its window, so no finding was seen. Only one Home Assistant instance is configured for the harness. |
| P13-AC1 backup depth, restore drills | ✅ 11/22/2026, on a copy | `discover restore-drill` recorded a drill. Two targets declared in `HOMELAB_HELPER_BACKUP_TARGETS` each opened `backup-target-uncovered`, as they should with no recorded run. Six Home Assistant backup sensors were read and none was stale. |
| P13-AC2 probe depth, image and firmware currency | ✅ 11/22/2026, on a copy, after a fix | `discover versions` opened one `image-tag-unpinned` finding, correctly. `host.gpu` recorded the bound driver on an integrated GPU (no VRAM or busy state to read there). Found: the TLS inspection only worked with a test's injected inspector. On a real port a plain-HTTP 400 passed for the service, and a verifying handshake never saw a self-signed or expired certificate. Fixed, after which the probe read subject, SANs, issuer and expiry from two internal ports, one of them 136 days expired. `tls-cert-expiring` and appliance-version findings are still not opened by any pass. |
| P13-AC3 daemon cadences, new playbooks | not exercised | The pass that opens the `guest-start` playbook's findings arrived in Phase 14.1 (row below), and no Talos or Kubernetes release was near end of life for `cluster-upgrade`. |
| P13-AC4 NetBox deep sync, secret references | not exercised | `op://` and `vault://` need their CLIs, which this lab does not use. The NetBox sync was removed pending an ownership marker. |
| P14-AC1 findings that had no caller | partial, 12/19/2026, reads only | Against the live adapters with no database write: the guest-state pass evaluated 20 of 21 guests (one template) and found none stopped or awaiting a restart; the NAS reported openmediavault 8, in support, so `appliance-eol` was observed with no issue. Not yet seen: a real certificate inside its warning window, and a start-at-boot guest observed stopped. |
| P14-AC2 guest-agent memory | partial, 12/19/2026, reads only | Every running VM (8 of 8) answered the `/proc/meminfo` read through its guest agent, Talos nodes included. One node the hypervisor showed 96% full was 71% in use by its own kernel's count. A `mem-grow` verdict needs a week of hourly readings. |
| P14-AC3 playbook-drafted maintenance run | ⏳ waits on updates | Needs a node with packages pending. |
| P14-AC4 restore drill over MCP, print-warden | ✅ 12/19/2026, reads only | The print-warden source read a live warden (status api 1) into a scratch database and opened the two findings it should: a Klipper shutdown with its classified cause, and an available update. The MCP restore drill is covered by tests only. |
| P15-AC1..AC3 owned NetBox sync (interfaces, addresses, Services, VLANs, prefixes) | ☐ not run | No NetBox in the operator's lab. Covered by tests against a fake NetBox seeded with same-named operator objects; a live run should also settle whether 4.2+ wants MAC addresses as their own objects. |

Open as of 10/12/2026:

- **The pve3 maintenance run** — done (see the row): the fleet is in the
  intended end state and the procedure ran, but the receipts were lost to a
  terminal hangup. The next node with real updates pending is the first run
  that will leave a complete record.
- **Phase 11 live rows** wait on upstream: the cluster already runs the newest
  Talos and Kubernetes patch releases. When one ships, the Talos maintenance
  run is the test for 11.1–11.3 at once.
- **Workload usage** — recorded; the baseline forms once two weeks of hourly
  samples exist.

Phase 7 is signed off end to end; the first unattended execution ran 10/05/2026
and `containers/workload-restart/single-service` is live at AUTONOMOUS.
