# CLAUDE.md — instructions for Claude Code sessions on this repo

A beta framework for homelab inventory, audit, recommendations, and
operator-gated execution. Async Python 3.12 + SQLAlchemy 2.0 + httpx + Typer. **L1
stance: propose, never apply.** L2 (execution) is the planned final phase,
gated by a deterministic trust gradient — see `docs/architecture.md`.

## Read first

Before any non-trivial change, skim:

- `docs/architecture.md` — locked decisions, including the trust gradient
- `docs/roadmap.md` — the six phases + acceptance criteria
- `docs/backlog.md` — the actual punch list (what's done vs. what's left)
- `docs/live-validation.md` — the live-fleet runbook; the suite is all
  mocks, so this is the only place the ACs meet real infrastructure
- `docs/harness-schema-slice1.md` — DB schema + forward-spec for L2 trust tables
- `docs/stability.md` — the public surfaces and what is promised about each;
  a change to a surface it names updates it in the same PR, and
  `tests/test_stability_doc.py` holds its CLI and MCP tables to the code

`README.md` is the operator-facing intro; the docs above are what to consult
when making implementation decisions. The same `docs/` folder is the mkdocs
site (getting-started, CLI reference, the trust-gradient explainer, the probe
and adapter guides): a behaviour change that an operator would notice updates
the relevant page in the same PR.

## Repo layout

```
src/homelab_helper/
├── adapters/       NetBox, KernelSSH, Proxmox, K8s, UniFi, Cloudflare,
│                   (factories.py builds each from the environment, once),
│                   Argo CD, OpenMediaVault — read-only at L1, except the
│                   Proxmox guest, K8s workload, Argo CD sync, UniFi DNS and
│                   KernelSSH node-update and Talos upgrade/rollback writes
│                   reserved for the executor
├── cli/            Typer apps; entry point in main.py (26 verbs incl.
│                   approvals, daemon, usage, digest)
├── db/             Models, enums, async session
├── engine/         Reconciler, AssertionEngine, ProbeRunner, fingerprint,
│                   placement/rebalance/bottlenecks/network_path planners,
│                   trust (decide) + executor + escalation + rollback (Phase 6),
│                   approval (Phase 7: HA phone-tap channel for CONFIRM),
│                   notify (after-the-fact notice for unattended runs),
│                   digest (8.6 weekly summary; contents chosen from rows),
│                   versions (Phase 8.1 version currency; EOL table in data/),
│                   backups (8.2 posture), category_findings (shared Phase 8 reconcile),
│                   storage (8.5 headroom trends, stale snapshots, clutter),
│                   usage (8.3 history: RRD rollups, retention, p95 summary;
│                   11.4: metrics-server readings as hourly workload samples),
│                   rightsizing (8.4: cores/memory from history),
│                   raid_health (9.5: host.raid → storage-health findings),
│                   disk_health (10.1: host.smart + history → storage-health),
│                   capacity (10.2: usage history → time-to-full / memory / CPU trends),
│                   baselines (10.3: per-subject percentile bands → anomaly findings),
│                   maintenance (10.4: drain → update → reboot → return as gated steps;
│                   11.3: the Talos plane, node by node, health-gated),
│                   schedule (9.6: per-probe/assertion cadences from a YAML file),
│                   retention (horizon for observations and discovery runs),
│                   discoverers (one runner per discovery source; CLI, daemon
│                   and MCP all run them through run_discovery),
│                   suggestions (8.7 idle capability, missing blocks),
│                   cluster_nodes (9.2: the one rule for "is this host a
│                   placement target"; rebalance/surplus/bottlenecks read it),
│                   guest_state (14.1: onboot guests stopped, restarts pending),
│                   tls_findings (14.1: scan fingerprints → tls-cert-expiring),
│                   playbooks (finding → proposal, deterministic), listener
│                   (asks about agent/playbook proposals), k8s_workloads,
│                   manifest (authoring schema for ProposalLog.artifact)
├── llm/            LLMRouter + backends, chat context, Narrator/Planner/
│                   Discovery agents (LLM never in any authorization path)
└── probes/         host.* + network.* plugins; register via entry points
├── migrations/     Alembic env + versions (shipped in the wheel; alembic.ini
│                   at the root is a dev convenience only)
status_api.py       GET /status and /healthz (`helper status serve`)
web_ui.py           read-only HTML pages on the same app (`helper serve`); GET only
web_auth.py         OIDC browser sign-in for those pages (code + PKCE, signed cookie)
web_approve.py      the one POST route (`helper serve --approvals`): records a WebAnswer row,
                    nothing else; the listener settles it. Never imports the executor
oidc.py             the signed-token check shared by web_auth and mcp_server/http
web_chat.py         the Ask page (`helper serve --chat`): the CLI's grounded chat, no tools,
                    nothing written; conversations in memory per signed-in person
mcp_server/        MCP tools over stdio (helper mcp serve), one module per domain;
                    http.py serves them over Streamable HTTP as an OAuth resource
                    server (--http), without the tools that execute
secrets.py          secret references (env:/file:/keyring:) + redact()
config.py           .env loading, per-user data/config dirs, source status
tests/              pytest, asyncio_mode = "auto"
├── data/           starter workload library, OS EOL table, and labs/ — the
│                   bundled `example` and `asymmetric` labs behind
│                   `helper discover replay` (all ship in the wheel)
fixtures/           operator-editable YAML examples (assertion starter,
                    network topology, service aliases)
```

## Toolchain — every command goes through `uv`

```bash
# One-time / after pulling
uv sync --all-extras --group dev --group docs

# Before every commit (CI runs all five; if any fails, fix it)
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest -q
uv run mkdocs build --strict   # the docs site; a broken link is a red build

# Preview the docs site
uv run mkdocs serve

# Quick auto-fix during dev
uv run ruff check --fix src tests
uv run ruff format src tests

# Run the CLI
uv run helper <verb>

# DB lifecycle
uv run helper config init  # per-user .env template (~/.config/homelab-helper)
uv run helper db init      # alembic upgrade + register entry-point probes
uv run helper db status
uv run helper db reset --yes  # DESTRUCTIVE; dev only
```

CI (`.github/workflows/ci.yml`) runs lint → format → mypy → pytest on
Python 3.12 (matches `.python-version`) and again on 3.13, plus a strict docs
build, on push + PR against `main`. Don't push red commits. The docs site (`mkdocs.yml`,
pages under `docs/`, CLI reference generated from the Typer app via
`cli/main.py::click_app`) publishes to GitHub Pages from `main` through
`.github/workflows/docs.yml`. Releases are tag-driven (`.github/workflows/release.yml`, see
`docs/releasing.md`): the tag must match `pyproject.toml`'s version.

## Workflow

- **Branches:** one unit of work per branch, cut fresh from `main` with a
  descriptive `claude/*` name. Squash-merge means a merged branch holds only
  merged history — restart it from `main` for the next unit.
- **Commits:** never amend an existing commit unless explicitly asked. Pre-
  commit hooks live in `.pre-commit-config.yaml`; install with
  `uv run pre-commit install` if you want them local.
- **Releases.** Claude may bump the version, open the release-prep PR, and —
  once that PR is merged and `main` is green — create and push the
  `v<version>` tag when the user has asked for that release by version
  ("release 1.0.0rc1", "cut rc2"). A pre-release (`a`/`b`/`rc`) on an
  explicit ask needs no further confirmation; a final `X.Y.0` is confirmed
  once more before the tag. Never retag, never delete a tag, never `--force`.
  The `pypi` environment's required reviewer is the operator's final click;
  Claude says when the publish job is waiting on it.
- **PRs are drafts until the user says merge.** Open the draft, report CI,
  wait for the word; the user merges (or says "merge when green").
- **Never commit secrets.** No `.env` files, no NetBox tokens, no SSH keys.
  (`.env` at the repo root is auto-loaded at runtime and gitignored.)

## Load-bearing architecture invariants

These exist for safety reasons; violating them is the kind of thing that
silently corrupts state. Read carefully.

### 1. Reconciler — "absence of an observation must never auto-resolve"

When the reconciler's `_auto_resolve_findings` pass runs, it ONLY closes
findings whose category was observed this run. The ledger tracks
`categories_observed` and `active_fingerprints[category]` separately. An
absent probe observation must not silently look like "everything in that
category is now resolved." Test: `test_absent_observation_does_not_auto_resolve`.

### 2. Reconciler — close-on-this-host loop must filter by `PartKind`

Each lineage method's close-loop joins through `PhysicalPart` and filters by
the kind(s) it handles. Without the filter, reconciling DIMMs would close
storage/NIC placements. There's a regression test:
`test_dimm_reconcile_does_not_touch_storage_placements`. Same pattern for
storage and NIC.

### 3. Findings — deterministic fingerprint + reopen-on-recurrence

Both the reconciler (`INVENTORY_GAP`) and the AssertionEngine (`CONFIG_DRIFT`)
use `make_fingerprint(kind, target_type, target_id, root_cause_token)` so the
same logical issue always hits the same row. A RESOLVED finding whose
fingerprint recurs flips back to OPEN with `first_seen` reset.
`AssertionEngine` keys by `(kind, scope_type, scope_target, "assertion:<name>")`;
the reconciler keys by `(kind, "host", <host_id>, "<category>:<slot>:<reason>")`.

### 4. NetBox sync — operator owns Devices

`sync_host` never creates Devices. NetBox owns canonical inventory facts
(site, role, primary IP, status); the harness owns the `cf_*` custom field
values. Missing Device → `SyncHostResult(found=False)` with a clear "create
the Device, then re-run" message. Same for `sync_inventory_items`: only
touches items with `discovered=True`, so operator-entered InventoryItems are
invisible to the diff. Everything else the harness creates in NetBox goes
through `adapters/netbox_owned.py` and carries the `homelab-helper` tag: an
untagged object is a conflict to report, never patched or deleted
(`test_operator_objects_are_never_patched_or_deleted`).

### 5. L2 / trust gradient — deterministic, never an LLM in the gate

`engine/trust.py::decide()` is the gate, and it is a pure function over frozen
dataclasses: action authorization is deterministic Python, never an LLM. LLMs
may *draft* manifests; policy decides whether they run. Two mechanical
regression tests enforce it (`test_decide_path_never_imports_llm`,
`test_executor_path_never_imports_llm`) — a subprocess asserts neither module
transitively imports `homelab_helper.llm`.

Every write path routes through `engine/executor.py`, which is the only caller
of an adapter's mutate methods (Proxmox `vm_power`/snapshots/`migrate_guest`/
`set_vm_config` (cpu-type, resize), K8s `rollout_restart`/`scale_workload`/`rollout_undo`, Argo CD
`sync_application`/`rollback_application`, UniFi `create/update/delete_dns_record`,
KernelSSH `apt_dist_upgrade`/`reboot_node`, Talos `upgrade_node`/`rollback_node`/`upgrade_k8s`);
adapter writes carry a
block comment saying so, and `tests/test_write_isolation.py` fails if any
other module names one — add every new write method to its `WRITE_METHODS`.
Agents draft manifests through `engine/manifest.py` (`build_artifact`) and the
MCP `propose_action` tool; the executor re-validates with its own
`parse_manifest` because that input is untrusted.
`engine/escalation.py` moves the cell floors *after* the fact — it never
participates in a decision in flight. The MCP surface can *read* the gradient
(`trust_status`, `list_receipts`, `pending_actions`) and has no tool that
grants, elevates, overrides, rolls back, or opens a window — mechanical tests
enforce that absence. Phase 7's `execute_proposal` MCP tool is a *trigger*,
not an authority: it calls the executor with `override=None` (pinned by
`test_execute_proposal_can_never_carry_an_override`), and at CONFIRM the
executor consults `engine/approval.py` — a human's tap on another device —
whose answer lands on `TrustHistory` as an `approval` event. A cell at PROPOSE
executes nothing through it (`test_execute_proposal_executes_nothing_at_propose`).
`engine/notify.py` runs *after* the receipt and escalation are flushed and
never raises into the executor — a lost notification must not alter what
happened or what was recorded. The playbook registry (`engine/playbooks.py`) is the "Triage agent" and it is
deliberately deterministic: a finding's fields pick the manifest, an LLM may
narrate a finding but never drafts a remediation. The listener and the daemon
(`cli/daemon.py`) are triggers like the MCP tool — never authorities. An answer
given on a web page is a `WebAnswer` row and nothing more until the listener
settles it by the same rules as a phone tap; the web process must stay unable
to import the executor.
When adding an action kind: manifest schema (`engine/manifest.py`) **and**
`parse_manifest`, a rollback strategy with a read-only verifier in
`engine/rollback.py`, `REVERSIBLE_ACTION_KINDS` in `engine/escalation.py` only
once that inverse is a tested write path, and the write-isolation list. An
action whose inverse does not exist takes the `no-inverse` strategy, whose
verifier always reports unverified *with the reason* — that degrades
AUTONOMOUS to CONFIRM and, with the kind absent from
`REVERSIBLE_ACTION_KINDS`, pins it below autonomy for good (`node-update` is
the first, `node-reboot` the second — its dispatch only succeeds once the node
is back online, quorate and reachable, never when the command returned). A
`MaintenanceRun` (`engine/maintenance.py`) is a sequencer, not an authority:
its steps are ordinary proposals executed through `execute_proposal`, each on
its own cell, and one operator consent is relayed to each CONFIRM. A playbook may
name the run a finding calls for and the daemon may plan it (`draft_run_for_finding`),
but a drafted run is only rows: nothing starts it but the operator. A node action's manifest carries a node name and nothing else:
what it runs is fixed in code, or a proposal becomes remote code execution
gated by one cell. Two ordering rules in the executor are
load-bearing, not stylistic: the gate runs **pessimistically first** (assuming
no rollback) so a refused action never touches the target even to probe it,
and rollback **capture** (which may snapshot — a write) happens only after the
action is authorized. Reversibility is a finding from `engine/rollback.py`,
never the manifest's `rollback.verified` claim. See `docs/architecture.md` "Trust
gradient (L2 authorization model)".

### 6. Assertions observe — a verifier is never a write path

`engine/assertions.py` verifiers read. `http-check` sends GET or HEAD only;
`api-query` reaches the adapter reads named in `API_QUERIES` through the
factories named in `API_SOURCES`, never a method picked by string (two tests in
`tests/test_write_isolation.py` hold that); `file-hash` runs `sha256sum`.
`ssh-command` cannot be made read-only by construction, so it SKIPs unless the
operator sets `HOMELAB_HELPER_ASSERT_SSH_COMMANDS=1`. Assertions come only from
the operator's library file (`helper assert load`); no agent or MCP tool
creates one. Adding a query means adding it to `API_QUERIES`, and it must be a
read.

## Test patterns

- **Unit tests** use `make_engine("sqlite+aiosqlite:///:memory:")` plus
  `Base.metadata.create_all` — see `tests/test_reconciler.py` for the canonical
  fixture pattern (`engine`, `sessionmaker` fixtures, `session_scope` for the
  test body).
- **CLI tests** must use a **file-backed** SQLite via `tmp_path` + `monkeypatch`
  on `HOMELAB_HELPER_DATABASE_URL`. Each CLI invocation builds its own engine,
  so `:memory:` would be empty. See `tests/test_cli_assert.py` for the
  pattern.
- **Adapter tests** use `httpx.MockTransport` against an `httpx.AsyncClient`
  injected into the adapter. See `tests/test_netbox_adapter.py`. **Never** hit
  a live NetBox in tests.
- **Probe tests** use asyncio loopback servers (`asyncio.start_server`) on
  127.0.0.1 ephemeral ports. See `tests/test_network_probes.py`. Don't mock
  `asyncio.open_connection`.
- `pyproject.toml` sets `asyncio_mode = "auto"` — any `async def test_*` is
  picked up automatically, no `@pytest.mark.asyncio` needed.
- Rich tables wrap aggressively under CliRunner's narrow virtual terminal.
  Assert on **fingerprint columns** (no-wrap) or **footer counts** (`"2
  finding(s)"`), not on long title substrings — see `tests/test_cli_assert.py`
  for examples of resilient assertions.

## Common pitfalls

- **`scalar_one_or_none()` returns Any** when the session isn't typed.
  Annotate the session as `AsyncSession` (in TYPE_CHECKING block) and either
  cast the result or annotate the receiving variable. See
  `cli/discover.py::_resolve_host` for the clean pattern.
- **`httpx.Response.json()` returns Any.** Methods that pass it through a
  typed return need `cast("dict[str, Any]", ...)`. See `adapters/netbox.py`.
- **SQLAlchemy JSON columns require reassignment.** In-place mutation
  (`host.capabilities["k"] = v`) won't mark the row dirty. Always do
  `new = dict(host.capabilities or {}); new["k"] = v; host.capabilities = new`.
- **Owner-of-client flag** on adapters that accept an injected client. The
  adapter must not close a client it didn't create (tests would lose their
  MockTransport). See `NetBoxAdapter._owns_client`.
- **CLI commands that call `asyncio.run`** must wrap their `_go()` in a
  `try/finally` that `await engine.dispose()`. Otherwise the test suite leaks
  connections across runs.
- **Secret-valued settings are read via `secrets.secret_from_env`**, never
  `os.environ.get` directly: the value may be a `file:`/`keyring:`/`env:`/`op://`/`vault://`
  reference, and reading through the resolver is also what registers the
  value for `redact()`. Non-secret settings keep using `os.environ`.
- **Paths that ship in the wheel** live under `src/homelab_helper/` (migrations,
  `data/`); never resolve a path relative to the repo root from package code.
  The default database and config live in per-user dirs (`config.data_dir()`,
  `config.config_dir()`), and the test suite pins `HOMELAB_HELPER_HOME` to a
  temp dir so no test can touch a real one.

## Don't do

- Don't push to `main` directly; everything goes through a PR.
- Don't open a PR without the user asking.
- Don't bypass pre-commit / `--no-verify`. If a hook fails, fix the issue.
- Don't add destructive operations (`rm -rf`, `git reset --hard`, force-push)
  without explicit confirmation in the conversation.
- Don't introduce features beyond what the task requires. The repo is
  deliberately L1-only; new adapter write paths must route through gated
  code (or wait for Phase 6).
- Don't write multi-line docstrings or aggressive comments. The codebase
  conventions are: one-line attribute docstrings where helpful, methodical
  doc-string-as-spec at the top of new modules, no comments that just restate
  the code.

## Status snapshot

Build state by phase (see `docs/backlog.md` for the authoritative punch list):

| Phase | State |
|---|---|
| 1 — Inventory & discovery | Core complete; two probes open (`host.raid`/`host.shares`, dmidecode DIMM depth) — both now Phase 9.5. The replay fixture landed (`helper discover replay`). |
| 2 — Continuous agent / time-series | **Deliberately deferred** (several planners note "lands with Phase-2 time-series") |
| 3 — Management-plane adapters | Complete (6 adapters, split-brain, drift, stray-config) |
| 4 — Conversational + MCP | Complete (router, chat, narrator, onboard, skills, MCP server); Web UI deferred to 4.5 |
| 5 — Planning & recommendations | Build complete (all six ACs implemented) |
| 9 — Road to 1.0 | 9.1: the bundled `asymmetric` lab closes P5-AC4 and P4-AC2's derivation through the real CLI; the rest is operator time on hardware. 9.2 done: placement targets are cluster nodes by one shared rule, daemon defaults follow `helper config`, examples carry no lab names. 9.3 done: mkdocs site, getting-started led by `discover replay` (labs now ship in the wheel), generated CLI reference, trust-gradient explainer, probe/adapter guides, NetBox field reference, strict build in CI. 9.4 done: `docs/stability.md` names every public surface and its promise, with a deprecation policy; CI runs 3.12 and 3.13. 9.5 (last Phase-1 probes), 9.6 (`schedule.yaml` cadences) and 9.7a (status endpoint + `helper status`) done; 9.7b (Web UI) is optional and deliberately unbuilt. 1.0.0rc1 published 10/10/2026, 1.0.0 and 1.0.1 released 10/12/2026, 1.0.2 released 10/15/2026, 1.0.3 released 10/24/2026, 1.0.4 released 10/25/2026, 1.0.5 released 11/06/2026, 1.0.6 released 11/11/2026, 1.0.7 released 11/15/2026, 1.0.8 and 1.0.9 released 11/16/2026, 1.1.0 released 11/22/2026, 1.1.1 released 11/26/2026, 1.2.0 prepared 12/19/2026 (tag pending the operator's confirmation) |
| 10 — Predictive operations | Complete (10/12/2026): disk health from `host.smart` history, capacity trends (time-to-full, memory/CPU lines), per-subject baselines → anomaly findings, maintenance runs (drain → update → reboot → return) with `plan --resume` for a run that stopped after its drain |
| 11 — Talos as a managed plane | Complete (10/12/2026): `talos-upgrade` (verified inverse: `talosctl rollback`, the first node action that can earn AUTONOMOUS), `k8s-upgrade` (cluster radius, no inverse), Talos maintenance runs (control planes then workers, `talosctl health` between steps), workload usage from metrics-server. Live rows wait on the next upstream release |
| 12 — Workload depth, live verifiers | Built and live-validated except the multi-site and expected-window cases (11/22/2026, `docs/live-validation.md`): Kubernetes workloads kept on the cluster row and rightsized, RAID lineage, the four live assertion verifiers (observe-only; `ssh-command` is off until `HOMELAB_HELPER_ASSERT_SSH_COMMANDS=1`), a Ceph gate between Proxmox maintenance steps that waits for recovery, hour-of-day baselines, multi-instance Home Assistant. |
| 13 — Continuous verification, backup depth | Built; backups, probes and image checks live-validated, playbooks and `op://`/`vault://` not (11/22/2026): off-site and declared backup targets, `discover restore-drill`, GPU and TLS probe depth, unpinned-image and drive-thermal checks, `guest-start` and `cluster-upgrade` playbooks, `op://` / `vault://` references. `tls-cert-expiring` and appliance-version findings were wired in Phase 14.1; NetBox interface/VLAN/service sync is Phase 15 |
| 14 — Close the loops | Build complete. 14.1 built (12/19/2026): `tls-cert-expiring` from `discover network`, `appliance-eol` for openmediavault, `guest-stopped` / `guest-restart-pending` from `discover proxmox`. 14.2 built (12/19/2026): `discover usage` reads each running VM's `/proc/meminfo` through the guest agent, and a VM's `mem-grow` is judged on that series alone. 14.3 built (12/19/2026): the daemon's playbook pass drafts the whole `MaintenanceRun` for a `pve-updates` or `talos-eol` finding (`--maintenance-runs`), and `plan-talos --kubernetes` alone plans a Kubernetes-only upgrade. 14.4 built (12/19/2026): MCP `record_restore_drill`, backlog reconciled, print-warden validated live. Live rows for 14.1–14.3 wait on a real expiring certificate, a week of guest-memory readings and a node with updates pending. Phase 16 is the Web UI |
| 15 — NetBox deep sync | Build complete (12/19/2026), mock-tested only (no NetBox in the operator's lab): the `homelab-helper` tag is the ownership marker (`helper netbox bootstrap` creates it), `adapters/netbox_owned.py` creates, patches and deletes only tagged objects and reports an untagged same-name object as a conflict, and `helper netbox sync-network <host> [--dry-run]` mirrors interfaces and addresses. Primary IP is proposed, never set. 15.3: `sync-vlans` (each UniFi controller's networks as VLANs and prefixes, scoped per controller by description) and `sync-services <host>` (fingerprinted TCP ports as Services on the Device) |
| 16 — Web UI | Build complete. 16.1 built (12/19/2026): `helper serve` adds read-only pages (overview, findings, waiting on you, actions taken, maintenance, hosts, diagram) to the status endpoint's app; GET only, rendered from rows, escaped and redacted. 16.2 built (12/19/2026): browser sign-in (`web_auth.py`, OIDC code flow with PKCE, group allowlist, signed session cookie) and, with `helper serve --approvals`, Approve / Deny on the page: `web_approve.py` only records a `WebAnswer`, and `engine/listener.settle_web_answers` decides policy first, records the `approval` event (channel `web`) and runs it through the executor with `override=None`. The web process never imports the executor, the listener or `mcp_server` (`test_the_web_process_never_imports_the_executor_or_the_tools`). 16.3 built (12/19/2026): `helper serve --chat` adds an Ask page (`web_chat.py`), the CLI chat's router, policy and prompt with no tools; cited fingerprints link only to findings that exist. Live: pages served behind a real identity provider; an approval from a page and a chat answer not yet confirmed |
| 6 — L2 execution & trust gradient | Build complete: schema + `decide()` (A), executor + receipts + Proxmox power write path (B), auto-escalation (C), snapshot/rollback orchestrator (D), elevation windows + kill switch + boundaries (E), per-action override + read-only MCP trust surface (F), agent-side `propose_action` + manifest schema + secret references (agent-access items 4–6). All six ACs implemented; live-fleet validation outstanding |

Live-fleet validation: Phases 4–7 are signed off against the operator's lab
(`docs/live-validation.md` sign-off table); the operator's lab runs
`containers/workload-restart/single-service` at AUTONOMOUS. Open: the first
maintenance run's resumed finish on pve3, and the Phase 11 rows, which wait on
the next Talos / Kubernetes patch release.
Packaging is release-ready: `helper` works from `uv tool install` (per-user
data/config dirs, packaged migrations and workload library), and a `v*` tag
publishes to PyPI (`docs/releasing.md`).

When in doubt, search `docs/backlog.md` — every committed-but-incomplete item
has a sub-list of what's left.
