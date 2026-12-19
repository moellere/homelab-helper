# Web pages

`helper serve` puts what the harness knows in a browser: what is wrong, what is
waiting on you, what it did, and what runs where. The pages only read. You
still approve from the phone or the terminal.

```bash
helper serve                          # http://127.0.0.1:8710/
helper serve --host 0.0.0.0 --port 8710
```

It is the [status endpoint](status-endpoint.md)'s process with pages added, so
`GET /status` and `GET /healthz` answer on the same port and a dashboard tile
keeps working. `helper status serve` is unchanged and serves the two JSON
routes only.

## The pages

| Page | What it shows |
|---|---|
| Overview (`/`) | The one-line summary, counts, and the most serious open findings. The band across the top is green, amber or red with the overall health. |
| Findings (`/findings`) | Open and acknowledged findings, most serious first; a link includes resolved and suppressed ones. Each opens to its description, evidence and suggested actions. |
| Waiting on you (`/approvals`) | Action proposals nobody has answered, with the short id to give `helper exec run`. |
| Actions taken (`/receipts`) | Every action the executor ran or refused, newest first, with the level it was decided at. |
| Maintenance (`/runs`) | Maintenance runs and where each step stands. |
| Hosts (`/hosts`) | The inventory; each host opens to its open findings and capabilities. |
| Diagram (`/diagram`) | The `helper diagram` picture. |

Every page is rendered from rows already in the database. No source is
contacted, so the pages load with Proxmox, the cluster and everything else
down, and they are as fresh as the last `helper discover` or daemon tick.

The diagram is drawn in the browser by mermaid.js, loaded from a public CDN.
On a machine with no internet access the page shows the Mermaid source
instead.

## Who can open them

Bind to `127.0.0.1` (the default) and only that machine can. To serve a LAN,
set `HOMELAB_HELPER_STATUS_TOKEN` (a literal or a `file:`/`keyring:`/`env:`
reference): the browser then asks for a user name and password. The password
is the token; the user name is ignored. The same token still works as
`Authorization: Bearer` for `/status`.

The token travels with every request, so put TLS in front of it (a reverse
proxy) on any network you do not trust. The pages show finding titles, host
names and addresses, and the targets of actions; values the harness knows to be
secrets are replaced with `***`.

## What the pages cannot do

There is no button. No route acknowledges a finding, approves a proposal,
starts a run, or grants, elevates or overrides anything on the trust gradient;
every route is a `GET`, and a test holds the app to that.
