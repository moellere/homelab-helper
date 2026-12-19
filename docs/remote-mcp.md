# MCP for hosted clients

`helper mcp serve` speaks stdio: a client on the same machine launches it. A
hosted client (the Claude apps on the web and phone, for one) connects from
its vendor's servers instead, so it needs a public HTTPS URL and a sign-in.
`helper mcp serve --http` is that server.

```bash
helper mcp serve --http                       # http://127.0.0.1:8720/mcp, no sign-in, loopback only
helper mcp serve --http --host 0.0.0.0        # refused until OAuth is configured
```

## Sign-in

The helper runs no authorization server and stores no password. It checks
tokens from the identity provider you already have (Authentik, Keycloak, any
OIDC provider that issues JWT access tokens).

1. **Identity provider.** Create an OAuth2/OIDC application (authorization
   code with PKCE) whose access tokens are JWTs signed with RS256 or ES256 and
   carry the user's groups. Allow the client's redirect URI (for Claude:
   `https://claude.ai/api/mcp/auth_callback`). Put the people who may use the
   helper remotely in one group.
2. **Public hostname.** Route a hostname on port 443 to the helper's port (a
   tunnel or a reverse proxy).
3. **Settings**, in the helper's `.env`:

   ```bash
   HOMELAB_HELPER_MCP_OAUTH_ISSUER=https://id.example.com/application/o/homelab-helper/
   HOMELAB_HELPER_MCP_OAUTH_AUDIENCE=the-oauth-client-id
   HOMELAB_HELPER_MCP_OAUTH_RESOURCE=https://helper.example.com/mcp
   HOMELAB_HELPER_MCP_OAUTH_GROUPS=lab-operators
   ```

   `ISSUER` and `AUDIENCE` must equal the token's `iss` and `aud`. `GROUPS` is
   a comma-separated allowlist; a token in none of them is refused.
   `HOMELAB_HELPER_MCP_OAUTH_JWKS_URL` is read from the issuer's
   `/.well-known/openid-configuration` unless set, and
   `HOMELAB_HELPER_MCP_OAUTH_SCOPES` (default `openid profile`) is what the
   server tells a client to ask for. It must include the scope that puts the
   groups in the token: a client that asks for no scope gets a token without
   them and is refused.
   `HOMELAB_HELPER_MCP_OAUTH_GROUPS_CLAIM` (default `groups`) is where the
   token lists groups.
4. **Client.** Add the `RESOURCE` URL as a custom connector. If the provider
   cannot register clients by itself, enter the client ID by hand.

A request without a valid token gets a 401 that names the metadata document
(`/.well-known/oauth-protected-resource/mcp`), which is how the client finds
your provider. Only the public hostname in `RESOURCE` is accepted as a `Host`
header; add others with `--allowed-host`.

## What a remote client can do

Everything the stdio server offers, less the two tools that run something:
`execute_proposal` and `execute_maintenance_run`. A remote agent reads the
inventory and findings, runs read-only discovery, and drafts proposals. The
[approval listener](trust-gradient.md) then asks your phone about a drafted
proposal and runs it where the credentials live, so the public process never
needs an SSH key.

`--allow-execute` puts the two tools back. The gate does not change with it:
`decide()` still rules, a cell at PROPOSE still runs nothing, and CONFIRM
still waits for your tap. It does mean the process serving the internet must
hold whatever credentials those actions use.

Run it where the read credentials already are, next to the daemon. The same
process can serve several people: the allowlist is the group, not a shared
secret.
