# Web pages

`helper serve` puts what the harness knows in a browser: what is wrong, what is
waiting on you, what it did, and what runs where. By default the pages only
read, and you approve from the phone or the terminal. With `--approvals` a
signed-in person can also answer a waiting action from the page.

```bash
helper serve                          # http://127.0.0.1:8710/
helper serve --host 0.0.0.0 --port 8710
helper serve --approvals              # adds Approve and Deny; needs sign-in
helper serve --chat                   # adds a page for asking about the lab; needs sign-in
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

Bind to `127.0.0.1` (the default) and only that machine can. To serve more
than that, pick one of two ways in.

**Sign in with your identity provider (recommended).** The pages send a
browser with no session to your OIDC provider (Authentik, Keycloak, …) and let
it back in only as a member of a group you name. The helper stores no
password.

1. At the provider, create an OAuth2/OIDC application (authorization code with
   PKCE) that puts the user's groups in the ID token, and allow the redirect
   URI `<PUBLIC_URL>/oidc/callback`.
2. In the helper's `.env`:

   ```bash
   HOMELAB_HELPER_WEB_OIDC_ISSUER=https://id.example.com/application/o/homelab-pages/
   HOMELAB_HELPER_WEB_OIDC_CLIENT_ID=the-client-id
   HOMELAB_HELPER_WEB_OIDC_PUBLIC_URL=https://helper-pages.example.com
   HOMELAB_HELPER_WEB_OIDC_GROUPS=lab-operators
   ```

   `HOMELAB_HELPER_WEB_OIDC_CLIENT_SECRET` only if the provider issued one
   (a literal or a `file:`/`keyring:`/`env:` reference).
   `HOMELAB_HELPER_WEB_OIDC_GROUPS_CLAIM` defaults to `groups`.
   `HOMELAB_HELPER_WEB_OIDC_SESSION_SECRET` (32 characters or more) signs the
   session cookie; leave it unset and a random key is made at start, so a
   restart signs everyone out.

A session lasts eight hours. `/signout` ends it in this browser. An account
outside the allowed groups is told so and gets no session.

**A shared token.** With `HOMELAB_HELPER_STATUS_TOKEN` set and no sign-in
configured, the browser asks for a user name and password: the password is the
token and the user name is ignored. It says "someone who knows the token", not
who.

`/status` always uses the token (`Authorization: Bearer`), signed in or not: a
dashboard tile cannot sign in. Once sign-in is configured the token no longer
opens the pages.

Put TLS in front of either on any network you do not trust. The pages show
finding titles, host names and addresses, and the targets of actions; values
the harness knows to be secrets are replaced with `***`.

## Approving from the page

`helper serve --approvals` adds Approve and Deny to each row of "Waiting on
you". It needs the sign-in above (the command refuses to start without it): an
answer is recorded under a person's name, never under a shared token.

A click does one thing: it records your answer. The web process builds no
adapter, holds no credential that can change anything, and cannot run an
action. The approval listener (`helper daemon`, on the host that does hold the
credentials) picks the answer up at its next pass and treats it exactly like a
tap on the phone:

- policy is decided first. Where the action's cell is at `PROPOSE` or blocked,
  nothing runs, whoever approved;
- the answer goes on the trust history as an `approval` event with channel
  `web` and your name as the responder, and onto the receipt;
- an approved action that is still pending runs through the executor, with no
  override. A Deny runs nothing.

So expect a delay of up to one listener interval between the click and the
action. The row shows "waiting for the listener" until then, and afterwards
the outcome appears under "Actions taken". An approval the listener could not
pick up within two hours is not acted on; answer again.

One answer per proposal: while an answer is waiting, a second one is refused.

`HOMELAB_HELPER_WEB_APPROVERS` (comma-separated user names, set where the
listener runs) narrows who can approve: an approval from anyone else is
recorded as refused and runs nothing. Unset, anyone who can sign in can
approve. The listener settles web answers even with no phone channel
configured.

The form is accepted only from a signed-in session, with the token that
session's page carried, and from the pages' own origin (`PUBLIC_URL`).

## Asking about the lab

`helper serve --chat` adds an "Ask" page: the same grounded chat as
`helper chat`, behind the sign-in above (the command refuses to start without
it, because a question spends your model budget and, depending on your privacy
policy, sends the inventory to a cloud model).

A question goes to the LLM you configured for the CLI, under the same
`HOMELAB_HELPER_LLM_PRIVACY` policy, with the reconciled inventory as its
grounding. Under each answer the page names the model that gave it and whether
it was local or cloud. A fingerprint the model cites becomes a link when a
finding with that fingerprint exists, so you can check the claim against the
row; one that links nowhere was not found.

What it does not do:

- The model has no tools. It cannot draft a proposal, answer an approval or
  look at the lab; it reads what discovery last recorded.
- Nothing is saved. A conversation (the last 12 exchanges) lives in the
  server's memory, per signed-in person, and is gone on restart. "Start a new
  conversation" drops it sooner.
- With no model configured or reachable, the page says which backends were
  tried and why none answered.

## What the pages cannot do

Without `--approvals` or `--chat` there is no button: every route is a `GET`,
and a test holds the app to that. Each flag adds exactly one route that is not:
one records an answer, the other returns text. Either way no route acknowledges a finding, starts a
run, or grants, elevates or overrides anything on the trust gradient, and the
web process never imports the executor.
