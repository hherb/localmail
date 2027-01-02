# MCP server usage

`localmail serve` can expose the archive's read surface to AI agents over the
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP). The MCP server
is **mounted into the existing `localmail serve` FastAPI app at `/mcp`** over
[Streamable HTTP](https://modelcontextprotocol.io/specification/2025-03-26/basic/transports) —
it adds no new listener and inherits the same TLS posture as `serve`.

It is **read-only** (the same promise as the rest of localmail): agents can
search, browse, and read; they can never send, delete, or modify mail, and
cannot pull raw attachment bytes.

The endpoint is:

```
https://<host>:<port>/mcp
```

## Why use it

The MCP tools call the `localmail.api` accessors directly (no internal HTTP
hop), so an agent gets the same ACL-scoped, wire-shaped results the `/v1/*`
HTTP API returns — but presented as MCP tools that a client like Claude Desktop
or Claude Code can call autonomously.

## Setup

### 1. Install the optional extra

The MCP server is gated behind the optional `mcp` uv extra (it pulls
`mcp>=1.30.0`, held on the 1.x line by the lock):

```bash
uv sync --extra extraction --extra mcp
```

Always pass **both** extras on every sync: uv installs only the extras you
name and *removes* the rest, so a plain `uv sync` (or `uv sync --extra mcp`
alone) uninstalls docling/OCR, and `uv sync --extra extraction` alone
uninstalls the MCP server.

If the extra is **not** installed, `localmail serve` still runs normally — it
logs a single INFO line noting the MCP mount was skipped, and the `/mcp`
endpoint is absent.

### 2. Enable it in config

The mount is also gated by config (default **false** — opt-in, mirroring
`search.reranker_enabled`):

```toml
[mcp]
enabled = true
```

Both gates must be satisfied: the extra installed **and** `enabled = true`.

### 3. Create an API user and grant accounts

MCP reuses the existing API-user / token model. Every tool result is scoped to
the accounts the user has been granted (per-user ACL), so a freshly-created user
sees **no mail** until you grant accounts:

```bash
uv run localmail add-api-user agent
uv run localmail grant-account agent horst-gmail      # one per account
uv run localmail grant-account agent work-fastmail
```

The simplest way to authenticate an agent is an API key, which an admin issues
and which never expires:

```bash
uv run localmail add-api-key my_agent --grant work-fastmail   # repeat --grant per account
```

The key is printed once on stdout and stored only as a hash. `add-api-key`
creates its own *service* principal (it cannot log in and can never reach an
admin route), so it needs no `add-api-user`; grant more accounts later with
`localmail grant-account my_agent <account>`. `localmail list-api-keys`,
`revoke-api-key NAME` (kill the credential, keep the principal and grants) and
`remove-api-key NAME` manage it.

Use the printed value as the bearer token below. A login-issued token still
works and is what you want for a human-driven client; an API key is for an
unattended one.

An API key **never expires**: do not send it to `POST /v1/auth/refresh` (or
`/v1/auth/logout`) — both refuse it with a 400. The refresh dance in step 4
below is for login-issued tokens only. A key stops working when an admin
revokes it, when the principal is disabled, or when its sessions are revoked.

### 4. Obtain a bearer token (opaque-bearer mode)

This is the default mode when the OAuth authorization server is disabled (see
[OAuth onboarding](#oauth-onboarding-zero-config) below for the alternative).

Authentication is an **opaque bearer token** — the same `api_tokens` the HTTP
API uses. The agent obtains one by logging in with the user's credentials:

```bash
# Against a running `localmail serve` (TLS on by default):
curl -sk https://localhost:8443/v1/auth/login \
  -H 'content-type: application/json' \
  -d '{"username": "agent", "password": "…"}'
# → {"token": "…", "expires_at": "2026-…T…Z"}
```

The response is `{"token": "<bearer>", "expires_at": "<iso8601>"}`. Use that
`token` as `Authorization: Bearer <token>` against `/mcp`. There is **no
separate refresh-token credential** — `POST /v1/auth/refresh` rotates the
existing bearer: send the current token in `Authorization: Bearer <token>` and
receive a new `{"token", "expires_at"}` in return; the old token is revoked.
This applies to **login-issued tokens only**; an API key is refused here.

**Discovery (RFC 9728):** a spec-strict MCP client can discover that `/mcp` is a
protected resource. An unauthenticated request to `/mcp` returns `401` with a
`WWW-Authenticate: Bearer … resource_metadata="…"` challenge pointing at
`/.well-known/oauth-protected-resource/mcp` (served at the origin root), whose
JSON document advertises the `resource`, `authorization_servers`, and supported
bearer methods. Set `[mcp].resource_server_url` to the externally reachable
origin so the challenge and the metadata are correct behind a proxy.

When the authorization server is **off** (the default), there is no OAuth
`/authorize`, `/token`, or dynamic client registration. Discovery only tells the
client *where* the resource is and that it is bearer-protected; the token is
obtained out-of-band via `/v1/auth/login` and configured on the client directly.
A spec-strict client that requires the full OAuth dance should use the OAuth mode
described below. (See the [GUI server](../README.md#gui-server) section of the
README for the full auth route reference.)

## OAuth onboarding (zero-config)

localmail can act as an OAuth 2.1 **authorization server** so spec-strict MCP
clients self-onboard via a browser login and consent — no hand-pasted bearer
token required. This is opt-in and off by default.

### Enabling the authorization server

Three config settings are required (plus the public URL):

```toml
[serve]
state_signing_key = "<at-least-32-random-characters>"   # REQUIRED; serve fails loud if absent

[mcp]
enabled = true
authorization_server_enabled = true
resource_server_url = "https://mail.example.com:8443"   # your public origin
```

`state_signing_key` must be at least 32 characters; `create_app` raises an
error at startup if the AS is enabled without it. `resource_server_url` is the
only URL the operator needs to set — the AS issuer and all OAuth endpoints are
auto-derived as `<resource_server_url>/mcp`, so discovery and the endpoint URLs
are self-consistent. Setting `[mcp] authorization_servers` explicitly is still
honoured for pointing at an external IdP instead.

The `mcp` extra must also be installed (`uv sync --extra extraction --extra
mcp`), as with the opaque-bearer mode.

### The cold-connect flow

A spec-strict MCP client (e.g. Claude Desktop) that encounters `/mcp` for the
first time performs these steps automatically:

1. **Resource discovery** — `GET /.well-known/oauth-protected-resource/mcp`
   (RFC 9728) returns a JSON document that advertises the authorization server
   URL (`<origin>/mcp`).
2. **AS metadata** — `GET <origin>/mcp/.well-known/oauth-authorization-server`
   (RFC 8414) returns the `registration_endpoint`, `authorization_endpoint`, and
   `token_endpoint`.
3. **Dynamic client registration** — `POST <registration_endpoint>` (RFC 7591,
   open/unauthenticated) returns a `client_id`. No client secret is issued.
4. **Authorization redirect** — the client opens the user's browser at
   `<authorization_endpoint>` with PKCE (S256 required). localmail redirects to
   `/oauth/consent`, where the user logs in with their **existing api_user
   username and password** and clicks Allow.
5. **Code exchange** — localmail redirects back to the client's redirect URI
   with an authorization code; the client exchanges it at `<token_endpoint>`
   (with the PKCE `code_verifier`) for an access token and a refresh token.
6. **Authenticated call** — the client passes `Authorization: Bearer
   <access_token>` to `/mcp` on every subsequent request.

Steps 1–5 happen once per client; the refresh token is then used to renew
access tokens automatically.

### Token lifetimes and re-authentication

- **Access tokens** expire after 1 hour (configurable: `[mcp]
  oauth_access_token_ttl_s`). The client's OAuth library refreshes them
  silently; the 1-hour expiry is invisible to the user.
- **Refresh tokens** are valid for 30 days and are **sliding**: each refresh
  resets the clock (`[mcp] oauth_refresh_token_ttl_s`). An actively-used client
  never needs to re-authenticate. Rotation is **single-use with family
  revocation** (RFC 9700 §4.14.2): exchanging a refresh token retires it and
  issues a successor. If an already-used refresh token is ever **replayed** — a
  strong signal that a copy was stolen — the entire active refresh chain for
  that client is revoked, forcing a fresh browser re-login. Keep only the most
  recent refresh token; never retry a refresh with an older one.
- A **browser re-login** (repeating steps 4–5) is required only after
  approximately 30 days of total inactivity, on explicit token revocation, on
  detected refresh-token reuse, or if the api_user is disabled.

Access tokens are stored in the existing `api_tokens` table, so the per-user
account ACL applies unchanged — the agent sees only the accounts the user has
been granted via `localmail grant-account`.

### Open DCR safeguards

The `/register` endpoint is unauthenticated (required for zero-config), but a
registered client is inert until a real user completes the consent step. Two
safeguards bound abuse:

- **Per-IP rate limit** — `[mcp] oauth_registration_max` registrations per
  `oauth_registration_window_s` (default 20 per hour). Excess requests receive
  `429 Too Many Requests`. Like the login limiter, the cap resolves the client
  IP by peeling `X-Forwarded-For` against `auth.trusted_proxies` (right-to-left,
  capped at `auth.trusted_proxies_max_hops`), so behind a configured reverse
  proxy the per-IP cap stays per-client instead of collapsing to a single global
  cap. With no trusted proxies configured it uses the immediate socket peer.
- **Unused-client cleanup** — a registered client is reaped once it has **no
  unexpired refresh token** and its last activity (or creation time, for clients
  that never exchanged) is older than `[mcp] oauth_client_unused_retention_s`
  (default 24 hours). This covers both never-used registrations and once-used
  clients that idled until their refresh token expired; an actively-refreshing
  client is never reaped.

The consent login at `/oauth/consent` reuses the same Postgres-backed
rate-limit and timing-parity protections as `/v1/auth/login`, so credential
stuffing is bounded the same way.

### Known limitations

- **RFC 8414 metadata location.** localmail serves AS metadata at
  `<origin>/mcp/.well-known/oauth-authorization-server` (the OIDC-style
  path-suffix form used by the MCP SDK and spec-compliant MCP clients). A
  hypothetical client that probes only the strict RFC 8414 §3.1 insertion form
  (`<origin>/.well-known/oauth-authorization-server/mcp`) will not find it.
  Real MCP clients work correctly.
- **RFC 8707 resource indicators** are validated at `/authorize` (against
  `[mcp] resource_indicators`, default `<origin>/mcp`) and the bound audience is
  carried onto the issued tokens and enforced at `/mcp` — also by the
  opaque-bearer verifier, so switching the authorization server off does not
  free its still-live tokens from their audience. Two SDK-imposed limits
  remain: the token-endpoint `resource` is validated at authorize time only, and
  a bad resource is reported as `invalid_request` (the SDK has no
  `invalid_target` code). A missing `resource` is accepted unless `[mcp]
  oauth_require_resource_indicator = true`.

### 5. Run the server

```bash
uv run localmail serve --bind 127.0.0.1 --port 8443 \
  --tls-cert ~/.config/localmail/tls.crt \
  --tls-key  ~/.config/localmail/tls.key
```

TLS is on by default. `--no-tls` is only honoured with `--bind 127.0.0.1`
(local dev). These rules are inherited from `serve` unchanged — the MCP mount
does not relax them.

### 6. Configure the MCP client

Point your MCP client (Claude Desktop, Claude Code, etc.) at the Streamable HTTP
endpoint and pass the bearer token in the `Authorization` header:

```
URL:    https://<host>:<port>/mcp
Header: Authorization: Bearer <token>
```

For a self-signed TLS cert on localhost / LAN, configure your client to trust
the cert (or run behind a reverse proxy with a real cert).

## Tools

All five tools are read-only and ACL-scoped — results only ever include the
accounts the token's user has been granted.

| Tool | Parameters | When to use |
| --- | --- | --- |
| `search` | `query` (optional — omit it or pass null for a filter-only search), `sort="rank"\|"date"` and `sort_order="asc"\|"desc"` (both default to unset; omit both when paging), `limit` (1–200, default 50), `cursor`, `account_ids`, `folder_ids`, `date_from`, `date_to`, `from_addr`, `to`, `subject`, `attachment_name` (a case-insensitive substring of any attachment's file name), `has_attachment` (images of up to 1 MB embedded in the HTML body do not count), `lang` (a code, or a list matching any of them), `from_me` (true for only mail the user sent, false for only mail from others), `not_from`, `not_to`, `not_subject`, `not_attachment_name`, `not_lang` (each a string or a list: mail to leave out), `smart` | Hybrid lexical + vector search over the archive. The default entry point for "find mail about X". Every word of `query` is required unless it uses web-search syntax: `invoice OR bill` (`or` in any case), `"exact phrase"`, `-excluded`. An excluded word is excluded on every ordering; required words and phrases are exact with `sort="date"`, while the rank ordering also returns semantic neighbours. Words match the subject, body, addresses, attachment file names and the attachments' extracted text (a code that occurs only inside a PDF is found); the required words must all be in the message, or all in the file names, or all in one attachment. A date-sorted hit found only through an attachment's text carries a snippet from it. A query of only exclusions is not rankable, so it is answered date-ordered. A filter operator typed into `query` (`from:`, `to:`, `subject:`, `attachment_name:`, `after:`, `before:`) overrides the matching structured parameter, so set each constraint in one place. Rank-ordered by default, with equally relevant messages ordered newest first; pass `sort="date"` for strictly newest-first, and `sort_order="asc"` alongside it for oldest-first — pairing `sort_order="asc"` with the rank ordering is rejected, since the rank path searches a bounded candidate pool and reversing it would surface the least relevant of the top hits rather than of the archive. A query with no free text (blank, or only filter operators) cannot be ranked at all, so `sort="rank"` for one is rejected too — omit `sort` and it resolves to the ordering that will actually serve the request — the response reports which one ran as `sort_applied`, and whether ranking was possible at all as `rankable`. Pass `smart=true` for a local LLM query rewrite (page 1 only). The response carries `rewrite_status` (`applied`, `unavailable`, `failed`, `not_attempted`, or `not_requested`) and an optional curated `rewrite_note` with an actionable detail; `rewrite_skipped` (kept for back-compat) is true only for `unavailable`/`failed`. On a continuation page `smart` is ignored and the status is `not_attempted`. |
| `get_message` | `message_id`, `headers="compact"\|"full"\|"list"` (default `"compact"`, no headers) | Fetch one message's headers, body, and attachment list once search/browse has surfaced its ID. `headers="list"` gives one `{name, value}` entry per occurrence in wire order — use it for `Received` chains and `Authentication-Results`. Each attachment entry carries `filename`, `sha256`, `content_type` (stored MIME type), `size` (decoded bytes) — enough to decide text-vs-original retrieval and size a download before fetching — and `embedded` (true for an image of up to 1 MB shown inside the HTML body, such as a logo, which the `has_attachment` filter does not count). |
| `get_attachment` | `sha256`, `mode="text"\|"metadata"` (default `"text"`) | Read an attachment's **extracted text** or its metadata (filename, MIME type, size). Never returns raw bytes. `mode="text"` is not-found until the extraction worker has processed the blob; retry later or ask for `"metadata"`. |
| `list_messages` | `account_ids`, `folder_ids`, `limit` (1–200, default 50), `cursor` | Keyset date-ordered browse (newest first) when you want recent mail narrowed at most by account or folder — "show me recent mail". For any other filter, call `search` without a `query`. |
| `list_accounts` | — | Enumerate the accounts this agent is allowed to read. |

### Leaving mail out: `not_from` and the like

`not_from`, `not_to`, `not_subject`, `not_attachment_name` and `not_lang` on
`search` leave out the mail their positive filter would return. Each takes a
string or a list, and all of them apply: `not_from=["noreply@", "newsletter"]`.
Mail with no sender, no subject or no detected language is kept. Inside
`query` the same is `-from:newsletter`, and `-folder:"[Gmail]/Trash"`,
`-label:…` and `-account:…` work there too. Those three take a full name; one
that does not exist leaves nothing out, and the answer does not say so. An
exclusion next to `OR` is an error: leave the `OR` out, since all exclusions
apply.

### Mail the user sent: `from_me`

Every `search` hit, every `list_messages` row and `get_message` carry
`from_me`: `true` when the message's sender address is the address of one of
the accounts the agent may read (case and surrounding spaces, tabs and line
breaks ignored; for Gmail also the dots before the `@` and a `+suffix`),
`false` otherwise. The parameter must be a boolean: `"yes"`
and `1` are refused, not read as true. Pass `from_me=false` to `search` to leave the user's own
sent mail out of an answer to "what did I receive?", or `from_me=true` to see
only it. The same works as `from_me:true` / `from_me:false` inside `query`.
`-from_me:true` and `-has:attachment` are refused with the form to use instead.

It repeats the `From:` header, which anyone can write: a message that claims
the user's address as its sender is marked too. Treat it as a strong hint,
not as proof of who sent a message. An address of an account the agent may
not read is never marked.

### HTTP-only search options

`POST /v1/search` also accepts `fields` (project each hit to the named keys,
including the opt-in `snippet`, `attachment_filename`, `attachments` and
`date_local`) and `snippet_chars` (snippet window width). **The MCP `search`
tool takes neither**, and refuses them like any argument it does not declare,
whatever `api_minor` the server advertises on `/v1/version`. Over MCP every hit
carries the default key set; use the HTTP route if you need projection or a
sized snippet.

### Unknown arguments are refused

A call with an argument the tool does not declare fails, and the error names it
and lists what the tool takes:

```
search: unknown argument 'has_attachments' (did you mean 'has_attachment'?); supported: account_ids, …
```

This holds for every tool and whatever the value, `null` included. Nothing is
searched. Past ten unknown arguments the rest are counted, not named. Two slips
it catches: `filters` (the filters of `POST /v1/search` are separate arguments
here) and `from` (here it is `from_addr`). Each tool's
`inputSchema` carries `"additionalProperties": false`; where it is missing, the
server is an older one that ignores unknown arguments and answers as if they had
not been sent.

### Paging

`search` and `list_messages` return a `next_cursor`. To page forward, call the
tool again with that value in `cursor`. The `search` tool transparently grows
its candidate pool as you page deeper.

Two rules for a `search` cursor. Both are enforced, the first only partly:

* **Re-send the same `query` and filters.** A cursor carries only the position.
  A `sort="date"` search walks the archive lexically and rebuilds that walk
  from whatever you send with it, so a *changed* query or filter quietly walks
  a different result set — nothing compares them against the cursor.

  **Dropping the query entirely is the one case that is caught.** A cursor
  minted by a text search records that it came from one, so paging it with no
  query is a validation error telling you to re-send it, rather than handing
  back the next slice of your whole archive dressed as a continuation.

  A blank query pages too — it walks the whole archive date-ordered instead of
  matching text, the same way `list_messages` does, and used to return exactly
  one page with no way to continue. Its cursors are unaffected by the rule
  above: there is no text walk to continue, so they page with or without a
  query. (A query of nothing but filter operators — `subject:invoice` alone —
  counts as blank throughout, since those parse out of the text the walk
  searches.)

  **Such a query cannot be rank-ordered, and saying so is a validation
  error.** There is nothing to rank against, so it has always been answered
  date-ordered; `sort="rank"` for it is refused on page 1 rather than dropped
  in silence. Omit `sort` (or state `sort="date"`). The upside is that
  `sort_order="asc"` now works on its own for these — oldest mail first,
  across the whole archive or any filter — where it used to be refused for
  naming a rank path the request never took.
* **Leave `sort` and `sort_order` unset.** The cursor already carries the
  ordering it continues, on both axes. Stating a value that disagrees with it
  on either is a validation error — the alternative was serving page 1 of a
  differently ordered search, which is indistinguishable from a continuation
  until you notice the results repeating.

  This is also why `sort` is best left unset on **page 1** of a query with no
  free text. Such a query cannot be ranked, so `sort="rank"` for one is a
  validation error; unset resolves to whatever will actually serve the
  request — `date` here, `rank` as soon as there is text — and the cursor you
  get back then agrees with it.
* **Read `sort_applied` if you display the ordering.** Every search response
  carries it, and it is the ordering that *ran*, not the one requested. It is
  present on every branch, including a page that comes back with no cursor at
  all — which is why it exists rather than leaving a client to infer the
  ordering from the cursor's prefix.
* **Read `rankable` if you explain the ordering.** `sort_applied` says which
  ordering ran; `rankable` says whether relevance was ever an option for this
  query. They are different questions, and the ordering cannot answer the
  second: a `sort="date"` you asked for and a `date` imposed on a textless
  query both come back `sort_applied="date"`. So "sorted by date because you
  asked" and "sorted by date because there was nothing to rank" are
  distinguishable only by this field.
* **The `search` tool publishes an `outputSchema`.** Every key of the
  response (`results`, `next_cursor`, `total_estimate`, `took_ms`,
  `sort_applied`, `rankable`, `rewrite_skipped`, `rewrite_status`,
  `rewrite_note`, `rewrite_note_code`) is listed and required, so a client
  that reads tool schemas can rely on all of them being present.
  `total_estimate` is always `null` (no count is computed); a `null`
  `next_cursor` is the only end-of-results signal.

If a `search` cursor has expired (its underlying result pool was evicted from
the in-process cache — TTL, LRU, or a `serve` restart), the tool returns a
cursor-expired error. The recovery is the same as the HTTP API: **re-run the
query without a cursor** and skip past rows you already hold.

### Attachments are never raw bytes over MCP

`get_attachment` deliberately exposes only **extracted text** (`mode="text"`)
or **metadata** (`mode="metadata"`). Raw attachment bytes are *not* available
over MCP — stored HTML/SVG/XML blobs are an XSS sink, and binary download is a
transport concern, not an agent one. To download the original bytes, use the
authenticated HTTP route instead:

```
GET /v1/attachments/{sha256}
```

That route forces `Content-Disposition: attachment`, supports range requests
and conditional GET, and applies the same per-user ACL.

## Config reference

```toml
[serve]
# Required when authorization_server_enabled = true (>= 32 chars; serve fails
# loud at startup if absent).
state_signing_key = ""

[mcp]
enabled = false                                 # mount /mcp inside `localmail serve`
                                                # (requires: uv sync --extra extraction --extra mcp)
issuer_url = "http://localhost:8443"            # default authorization server advertised
                                                # in RFC 9728 metadata (AS off)
resource_server_url = "https://your-host:8443"  # public origin, NO /mcp suffix; set this
                                                # behind a proxy so discovery is correct
# authorization_servers = ["https://idp.example"]  # default: [issuer_url], or
                                                # <resource_server_url>/mcp when the AS is on
# resource_indicators = ["https://your-host:8443/mcp"]  # RFC 8707 accepted audiences;
                                                # default: [<resource_server_url>/mcp]

# OAuth authorization-server mode (opt-in, default off):
authorization_server_enabled = false
oauth_require_resource_indicator = false        # true: /authorize without `resource` is refused
oauth_access_token_ttl_s = 3600                 # 1 hour
oauth_refresh_token_ttl_s = 2592000             # 30 days, sliding
oauth_authorization_code_ttl_s = 60             # authorization codes are single-use
oauth_consent_state_ttl_s = 300                 # how long the consent screen stays valid
oauth_registration_max = 20                     # per-IP DCR rate-limit
oauth_registration_window_s = 3600              # window for the rate-limit above
oauth_client_unused_retention_s = 86400         # 24h; unused registered clients pruned
```

**Audience (RFC 8707) checks are localmail's, not the SDK's.** localmail
constructs the MCP SDK with `validate_token_resource=False` explicitly: the SDK
check would refuse every token, because neither of localmail's verifiers fills
in the SDK's `AccessToken.resource`. Both the authorization-server path and the
opaque-bearer path instead go through `access.load_access`, which compares the
token's stored binding against `resource_indicators`. A token with no binding
(every login-issued token and API key) is unrestricted; a bound token whose
audience is not accepted is refused, even after the authorization server has
been switched off (#401). A `resource_indicators` list in which every entry is
malformed makes `serve` fail at startup rather than accept everything.

`resource_server_url` is advertised in the RFC 9728 protected-resource metadata.
Opaque-bearer clients configure their token directly and do not use it — set it
to the public serve URL only if you have a spec-strict client or the AS enabled.
Defaults to `http://localhost:8443`.

When `authorization_server_enabled = false` (the default), there is no OAuth AS
and no new tables — MCP reuses the existing `api_users`, `api_tokens`, and
`user_accounts` tables. When the AS is enabled, migration `0028_oauth_server.sql`
adds `oauth_clients`, `oauth_authorization_codes`, `oauth_refresh_tokens`,
`oauth_registration_attempts`, and a nullable `api_tokens.oauth_client_id`.
Migration `0029_oauth_refresh_token_family.sql` then adds
`oauth_refresh_tokens.family_id` + `consumed_at` (refresh-token family
revocation on reuse) plus an `oauth_refresh_tokens(client_id)` index;
`0030_api_tokens_refresh_family.sql` tags OAuth access tokens with their refresh
family (so a detected reuse purges them too); and
`0031_oauth_resource_indicator.sql` adds the RFC 8707 `resource` /
`oauth_resource` binding columns. All migrations are applied by
`localmail init-db` whether or not the authorization server is enabled.
