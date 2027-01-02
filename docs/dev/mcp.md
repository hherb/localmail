# MCP server

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

## MCP server (search Phase 3)

Remote, multi-user MCP server exposing the archive's read surface to AI
agents. Mounted into the existing `serve` FastAPI app at `/mcp` over
**Streamable HTTP** — no new listener; TLS and the `--no-tls`/`--bind
127.0.0.1` rules inherit from `serve` unchanged. Endpoint URL:
`https://<host>:<port>/mcp`. Operator/agent guide:
[docs/mcp-usage.md](../../docs/mcp-usage.md). No new migration (reuses
`api_users` / `api_tokens` / `user_accounts`).

- **Auth = opaque bearer reusing `api_tokens`.** `LocalmailTokenVerifier`
  ([src/localmail/mcp/auth.py](../../src/localmail/mcp/auth.py)) wraps the existing
  `api.auth.verify_token` and carries the user id in `AccessToken.subject`. The
  sync DB lookup is offloaded via `anyio.to_thread.run_sync` so the verifier
  never blocks the event loop. Agents get a token from `POST /v1/auth/login`
  (refresh: `/v1/auth/refresh`) and pass `Authorization: Bearer <token>` to
  `/mcp` — there is **no** OAuth authorization-server flow; clients configure the
  token directly.
- **Five ACL-scoped read tools** in
  [src/localmail/mcp/{server,tools,auth}.py](../../src/localmail/mcp/server.py), each
  calling `localmail.api` accessors directly (no HTTP hop, **no `wire.py`** — the
  api/ layer already returns the wire-shaped dicts, so HTTP routes and MCP tools
  share that serialization). Per-user ACL applies to every tool (results scoped
  to the token user's granted accounts).
  - `search(query="", sort=None|"rank"|"date", sort_order, limit, cursor,
    account_ids, folder_ids, date_from, date_to, from_addr, to, subject,
    attachment_name, has_attachment, lang, from_me, not_from, not_to, not_subject,
    not_attachment_name, not_lang, smart)` — `query` optional and nullable (#364);
    hybrid search; `smart=true` runs the Phase-4 LLM rewrite (page 1) and the
    response `rewrite_skipped` reflects whether it happened; page by re-calling
    with `next_cursor`; a cursor-expired error means re-run without a cursor.
  - `get_message(message_id, headers="compact"|"full"|"list")` — `"list"`
    returns one `{name, value}` entry per header occurrence in wire order,
    for order-sensitive headers like `Received` (#379).
  - `get_attachment(sha256, mode="text"|"metadata")` — extracted text or
    metadata, **never raw bytes** (raw download stays the HTTP
    `/v1/attachments/{sha256}` route).
  - `list_messages(account_ids, folder_ids, limit, cursor)` — keyset
    date-ordered browse, newest first.
  - `list_accounts()`.
- **An undeclared tool argument is refused by name (#368)**, for every tool and
  whatever its value. The SDK's argument model drops extra arguments, so
  `has_attachments=true`, HTTP's `filters={…}` and HTTP's `from` all returned
  unfiltered results with nothing to say so. SDK 1.30.0 still has no option for
  it. `mcp/strict_tools.StrictFastMCP` overrides two **public** methods:
  `call_tool` checks the names against the tool's own published schema, and
  `list_tools` adds `additionalProperties: false` to it.
  - **Not the issue's workaround** (`_tool_manager`, `model_config["extra"]`,
    `model_rebuild`): that needs private attributes and the schema regenerated
    by hand, and its error is pydantic's, with no list of what is supported.
  - **The seam test is over the wire** (`test_mcp_end_to_end_acl_scoped`), for
    the refusal and for the closed schema: a unit test calls `call_tool` and
    `list_tools` itself and would stay green if the SDK stopped routing
    through them.
  - **A tool missing from the published list is refused as unknown**, not
    passed on unchecked: with no schema there is nothing to hold the call to.
    It cannot happen today (both read the same registry); it is what keeps a
    later `list_tools` that hides a tool from leaving it callable.
  - **Top-level names only.** Inside an object-valued argument the SDK would
    still drop an unknown key. No tool takes one, and
    `test_no_tool_takes_an_object_as_an_argument` fails when one does.
  - **At most ten unknown names are spelled out** (`MAX_NAMED`), then a
    count. The caller chooses how many it sends; 100,000 of them took 1.3 s
    of `difflib` on the event loop and 5.5 MB of answer. `/v1/search`'s
    filter keys get the same cap.
  - **A declared argument's *value* is a different matter (#510, open).** The
    SDK parses a string argument as JSON first, so `subject="null"` arrives
    as no filter at all, and `has_attachment` and `smart` are still lax where
    `from_me` is strict (#493).
  - The wording is `localmail.unknown_names.unknown_names_error`, shared with
    `/v1/search`'s filter keys (#364).
  - **`api_minor` was not bumped**: it is read over HTTP, and no `/v1` answer
    changed. An MCP client can read `additionalProperties` instead.
  - kastellan calls `/v1` only, never `/mcp` (its source was searched,
    2027-01-02).
- **Wiring**: `StrictFastMCP(token_verifier=…, auth=AuthSettings(issuer_url,
  resource_server_url, required_scopes=[]), stateless_http=True,
  json_response=True, streamable_http_path="/")`, mounted at `/mcp` in
  `create_app` (gated by `enable_mcp`; `_try_build_mcp`'s `ImportError` branch
  logs a skip line). **That branch does not make the extra optional for
  `serve`**: `serve/app.py` imports `serve.oauth.registration_guard` at module
  load, which imports `localmail.mcp.oauth`, whose package `__init__` imports
  `mcp/server.py` and so the `mcp` SDK — so without `--extra mcp`, `serve`
  fails with `ModuleNotFoundError: mcp` even when `[mcp] enabled = false`
  (the operational note in `docs/operations/macos-launchd-install.md`). The
  daemon (`run`) does not need it. The session
  manager is started in the app lifespan (`async with
  mcp_server.session_manager.run()`).
- **Config** `McpConfig` (`localmail.config`, `[mcp]`): `enabled` (default
  false), `issuer_url` / `resource_server_url` (default
  `http://localhost:8443`; advertised in the SDK's OAuth resource-metadata —
  opaque-bearer clients ignore them). `serve` CLI forwards `cfg.mcp`.
- **Three design reconciliations vs the spec**: (1) no `wire.py` (shaping
  already lives in api/); (2) ONE `search` tool, not three — `run_search` takes a
  single optional `cursor` and auto-grows the pool, paging = re-call with
  `next_cursor`; (3) `get_message(full_headers=…)`, not
  `include_body`/`include_attachments` (**corrected by #379**:
  `full_headers=False` is gone — the tool now takes
  `headers="compact"|"full"|"list"`; the reconciliation this bullet records,
  one parameter instead of two, is unchanged, only its shape widened from a
  bool to a three-mode axis).
- Tools return structured content; `SearchCursorExpired` / `NotFound` /
  `ValidationFailed` map to clean `ToolError`s. Raw attachment bytes are
  intentionally NOT exposed over MCP (HTTP `/v1/attachments` only). **Deferred
  follow-ups**: full OAuth 2.1 **authorization server** (`/authorize`, `/token`,
  dynamic client registration) — the *discovery surface* half of "Approach B"
  is now shipped (see next bullet); richer per-tool docstrings.
- **RFC 9728 protected-resource discovery (shipped — "Approach B" discovery half):**
  a spec-strict MCP client can discover `/mcp` as a protected resource without
  localmail becoming an OAuth authorization server (it stays opaque-bearer;
  tokens come from `/v1/auth/login` out-of-band). The pure module
  [src/localmail/mcp/discovery.py](../../src/localmail/mcp/discovery.py) holds
  `MCP_MOUNT_PATH`/`RESOURCE_NAME`, `mcp_resource_url(base)` (origin + `/mcp`,
  trailing-slash-safe), `resolve_authorization_servers(configured, issuer)`
  (`configured or [issuer_url]`), and the one SDK-touching wrapper
  `build_protected_resource_routes(config)` (function-level SDK import so the
  module stays import-safe). Two halves make the surface reachable: (1)
  `build_mcp_server` passes `AnyHttpUrl(mcp_resource_url(...))` as
  `AuthSettings.resource_server_url`, so the SDK's 401 `WWW-Authenticate`
  challenge advertises the canonical root URL
  `/.well-known/oauth-protected-resource/mcp`; (2) `create_app` registers the
  SDK's `create_protected_resource_routes` on the **top-level** app (public,
  via `_try_build_mcp` → `app.router.routes.extend(...)`) at that exact path —
  the SDK's own sub-mounted copy lands at the non-canonical
  `/mcp/.well-known/oauth-protected-resource/mcp` and is left alone (harmless).
  New config `McpConfig.authorization_servers: list[AnyHttpUrl] | None = None`
  (operator-configurable; defaults to `[issuer_url]`). `resource_server_url`
  stays the bare public origin (no `/mcp`; appended internally). No migration,
  no new dependency. Design:
  [docs/superpowers/specs/2026-06-10-mcp-protected-resource-discovery-design.md](../../docs/superpowers/specs/2026-06-10-mcp-protected-resource-discovery-design.md).
- **OAuth 2.1 authorization server (opt-in, shipped):** localmail can act as an
  OAuth AS so spec-strict MCP clients self-onboard via browser login + consent —
  no hand-pasted bearer token. Enabled with `[mcp] authorization_server_enabled =
  true`; requires `[serve] state_signing_key` (>= 32 chars — `create_app` fails
  loud at startup without it). The AS issuer is **auto-derived** as
  `<resource_server_url>/mcp` in `_try_build_mcp` (zero-config for the operator;
  an explicit `[mcp] authorization_servers` override is still honoured for
  pointing at an external IdP). Code sub-packages:
  `src/localmail/mcp/oauth/` — `consent_state.py` (HMAC-signed state token),
  `consent_forms.py` (pure login/consent form logic), `clients.py` (DCR
  registration + unused-client cleanup), `codes.py` (authorization code issue +
  exchange), `refresh.py` (sliding refresh token rotation), `access.py`
  (access token issue), `provider.py` (`load_access_token` wraps the existing
  `verify_token` so the ACL is unchanged), `registration.py` (per-IP rate-limit
  guard); `src/localmail/serve/oauth/` — `consent_router.py`
  (`/oauth/consent` login + allow/deny screens), `registration_guard.py`
  (per-IP middleware). Access tokens are stored in the existing `api_tokens`
  table (`provider.load_access_token` wraps `verify_token`) — the per-user ACL
  and `grant-account` grants are unchanged. Refresh tokens are sliding-rotated:
  each refresh resets the 30-day clock (`oauth_refresh_token_ttl_s`); a browser
  re-login is required only after ~30 days of inactivity, on revocation, or if
  the api_user is disabled. The consent login reuses the `/v1/auth/login`
  rate-limit + `DUMMY_PASSWORD_HASH` timing-parity protections — **including the
  `X-Forwarded-For` peeling (#220, resolved)**, which was the one half of that
  reuse never wired up: `post_consent` read `request.client.host` raw, so behind
  a configured reverse proxy every user collapsed into one per-IP bucket, and
  guessing spread across usernames went unthrottled while one noisy client
  locked everyone else out. It now calls the same
  `api.client_ip.resolve_client_ip` as `/v1/auth/login`, `/admin/login`, and the
  DCR guard (empty `trusted_proxies` = socket peer, unchanged). Open DCR (`POST
  /register`) is bounded by a per-IP rate-limit middleware
  (`oauth_registration_max` per `oauth_registration_window_s`, default 20/hour)
  and unused-client cleanup (`oauth_client_unused_retention_s`, default 24h).
  **Known limitations:** AS metadata is served at the OIDC-style path-suffix
  form `<origin>/mcp/.well-known/oauth-authorization-server`; the strict RFC 8414
  §3.1 insertion form `<origin>/.well-known/oauth-authorization-server/mcp` is
  NOT served (real MCP clients use the path-suffix form). Migration
  `0028_oauth_server.sql` adds `oauth_clients`, `oauth_authorization_codes`,
  `oauth_refresh_tokens`, `oauth_registration_attempts`, and nullable
  `api_tokens.oauth_client_id`. No new uv dependency (`mcp` extra already
  provides the AS machinery). Design:
  [docs/superpowers/specs/2026-06-15-mcp-oauth-authorization-server-design.md](../../docs/superpowers/specs/2026-06-15-mcp-oauth-authorization-server-design.md).
- **AS hardening tidy-ups (#182 review follow-ups M1/M2/M3, shipped):**
  - **M1 — disabled-user refresh containment:** `refresh.load_refresh` JOINs
    `api_users` and filters `disabled_at IS NULL` (mirroring `api.auth.verify_token`),
    so a disabled user's refresh token is treated as non-existent — both the SDK's
    `load_refresh_token` and `rotate_refresh` reject it. RFC 9700 §4.13. If the
    user is disabled in the window *between* the SDK's load and exchange,
    `provider._exchange_refresh_sync` fails closed with a `TokenError`
    (`invalid_grant`) raised after the connection context exits — it no longer
    asserts on the `None` rotation (which would have been an HTTP 500).
  - **M2 — broadened unused-client cleanup:** `clients.cleanup_unused` now reaps a
    client when it has **no unexpired refresh token** *and* its last activity
    (`COALESCE(last_used_at, created_at)`) is older than the retention window —
    covering once-used-then-idle clients, not just never-used ones. The
    `NOT EXISTS` live-refresh-token guard means an actively-refreshing client is
    never reaped (reaping its row would break the next `get_client`).
  - **M3 — DCR rate-limit proxy peeling:** `RegistrationRateLimit` takes an
    `auth_config` and resolves the client IP via the new pure
    `registration_guard.resolve_scope_client_ip` → shared `api.client_ip.resolve_client_ip`,
    so the per-IP `/register` cap peels `X-Forwarded-For` against
    `auth.trusted_proxies` exactly like the login limiter (empty config = socket
    peer, unchanged). Wired in `create_app` (`auth_config=auth_cfg`).
  - No new migration for M1/M2/M3.
- **Refresh-token family revocation on reuse (#183, #185, shipped):** rotation no
  longer hard-deletes the presented refresh token. Migration
  `0029_oauth_refresh_token_family.sql` adds `oauth_refresh_tokens.family_id`
  (`UUID NOT NULL DEFAULT gen_random_uuid()` — existing rows become singleton
  families) + `consumed_at TIMESTAMPTZ` (NULL = live; set = rotated tombstone),
  plus indexes on `family_id` and `client_id` (the latter is **#185**, serving
  `cleanup_unused`'s correlated `NOT EXISTS`). `refresh.rotate_refresh` now
  returns a `RotateResult(outcome, new_token)` enum: it **tombstones** the
  presented token (UPDATE `consumed_at`) and mints a successor in the **same
  family** (`outcome="rotated"`); replaying an already-consumed token is reuse
  (a stolen-copy signal, RFC 9700 §4.14.2) → it `DELETE`s the **whole family**
  and returns `outcome="reuse"`; an absent/expired/disabled-user token is
  `outcome="unknown"` (natural, never nukes the family — the M1 disabled-user
  containment now lands here). `refresh.load_refresh` filters
  `consumed_at IS NULL` so tombstones never load as live;
  `refresh.sweep_consumed` GCs consumed tombstones past their own `expires_at`
  (opportunistic, called on the rotation path — reuse stays detectable for the
  token's full lifetime). `clients.cleanup_unused`'s live-token guard gained
  `AND r.consumed_at IS NULL` so a not-yet-expired tombstone can't keep an
  abandoned client alive (the M2 interaction). `provider._exchange_refresh_sync`
  switches on the outcome: `reuse` commits the family DELETE, logs a WARNING
  (`refresh-token reuse detected; revoked family for client_id=…`, no token
  leakage), and raises `TokenError("invalid_grant")`; `unknown` rolls back and
  raises. **Concurrency:** the tombstone UPDATE carries an
  `AND consumed_at IS NULL` guard + `rowcount == 1` claim check, so two
  concurrent rotations of the same live token are serialised by the row lock —
  exactly one claims it and mints a successor; the loser's guarded UPDATE
  matches 0 rows (the token was consumed out from under it = a reuse signal) and
  revokes the family. No double-successor, no `SELECT FOR UPDATE` needed.
  Design:
  [docs/superpowers/specs/2026-06-16-oauth-refresh-token-family-revocation-design.md](../../docs/superpowers/specs/2026-06-16-oauth-refresh-token-family-revocation-design.md).
- **Access-token family containment on reuse (closes the prior accepted
  limitation):** the family DELETE used to revoke refresh tokens only — access
  tokens already minted along the chain lived in `api_tokens` with no family
  correlation and stayed valid at `/mcp` until their ≤1h TTL. Migration
  `0030_api_tokens_refresh_family.sql` adds nullable
  `api_tokens.oauth_refresh_family_id` (UUID, partial index `WHERE … IS NOT
  NULL`). OAuth-minted access tokens are tagged with their refresh family
  (`access.mint_access(family_id=…)` — the code-exchange path reads the family
  via `load_refresh` after minting the refresh token; the rotation path reuses
  the `row.family_id` it already loads). On reuse detection
  (`RotateResult.family_id`, populated on the `reuse` outcome) the provider's
  reuse branch calls `access.revoke_access_family(family_id)` **inside the same
  transaction** as the refresh-family DELETE and **before** the commit, so both
  purges are atomic; the reuse WARNING gains `(access tokens purged=%d)`.
  Reuse-only — normal rotation predecessors still expire by their ≤1h TTL (eager
  revocation would break in-flight requests). Login tokens (`/v1/auth/login`,
  `oauth_refresh_family_id IS NULL`) are structurally immune to the family purge.
  `refresh.py` still touches only `oauth_refresh_tokens` (it reports `family_id`
  as data); `access.py` owns `api_tokens`; the provider orchestrates both. Design:
  [docs/superpowers/specs/2026-06-16-access-token-family-containment-design.md](../../docs/superpowers/specs/2026-06-16-access-token-family-containment-design.md).
- **Authorization-code single-use survives a failed exchange (#219):**
  `provider._exchange_code_sync` **commits the `consume_code` DELETE on its own**
  before minting anything. The burn and the mint used to share one transaction,
  so every failure path after the DELETE — the disabled-user branch's explicit
  `conn.rollback()`, or psycopg's rollback-on-exception from
  `mint_refresh`/`mint_access`/`touch_last_used` — took the DELETE with it and
  **resurrected the code** for the rest of its TTL, violating RFC 6749 §4.1.2. A
  client auto-retry (or a replay by anyone holding a copy) could then still
  exchange it; PKCE bounded the blast radius, which is why this was Medium not
  High. The trade is deliberate and in the right direction: a post-burn failure
  now costs the user a fresh consent round trip rather than leaving a replayable
  code. Contrast `refresh.rotate_refresh`, which needs no such split because its
  failure branches have no pending writes to lose. The concurrency guarantee is
  unchanged — a second exchange's DELETE blocks on the row lock, then matches 0
  rows and raises `invalid_grant`.
- **RFC 8707 resource indicators (shipped):** `/authorize` validates the
  client's `resource` against a configurable accepted set
  (`McpConfig.resource_indicators`, default
  `[mcp_resource_url(resource_server_url)]`) via the pure
  `mcp/oauth/resource_indicator.py`
  (`canonicalize_resource`/`resolve_accepted_resources`/`decide_resource`); the
  bound resource is carried through the consent blob →
  `oauth_authorization_codes.resource` → onto the minted access
  (`api_tokens.oauth_resource`) + refresh (`oauth_refresh_tokens.resource`)
  tokens, and enforced at `/mcp` in `access.load_access` (NULL = unrestricted;
  `/v1` REST unchanged). A missing `resource` is accepted (and bound to the
  first accepted resource) unless `oauth_require_resource_indicator = true`, in
  which case it's rejected with `invalid_request`. Migration
  `0031_oauth_resource_indicator.sql` adds the three `resource`/`oauth_resource`
  columns. **Accepted SDK limitations:** the SDK swallows the token-endpoint
  `resource` (validated at authorize time only) and lacks an `invalid_target`
  error code (a bad resource → `invalid_request`).
  - **The opaque-bearer verifier enforces the binding too (#401).** Flipping
    `authorization_server_enabled` off swaps the AS provider for
    `LocalmailTokenVerifier`, but the `api_tokens` rows the AS minted stay live
    for their TTL (`oauth_access_token_ttl_s`: default 1 h, no upper bound).
    The verifier used to call `verify_token` alone, so
    those tokens were accepted with their audience unchecked. It now calls
    `access.load_access` with the same accepted set, so there is one predicate
    for both branches. That set comes from `discovery.accepted_resources_for(config)`,
    which the provider also uses. `accepted_resources` is keyword-only with no
    default: `None` means "skip the check", so it must not be reachable by
    omission (#234). One more PK SELECT per opaque `/mcp` request, as the AS path
    already paid. An all-malformed `resource_indicators` now also fails the
    opaque build, which `create_app` already handles by closing the pool. Pinned
    in `tests/test_mcp_auth.py`, including through `build_mcp_server`. Three
    mutations each fail: skipping the check, an empty set, and a hard-coded
    wrong audience.
    - **Those three covered the *derived* audience only (review of #406).**
      No test configured `resource_indicators`, so making
      `accepted_resources_for` ignore it, or bypassing it in `server.py` or
      `provider.py`, survived every MCP test — and the all-malformed claim
      above had no test either. Both verifiers are now pinned with a
      configured indicator, and the opaque build's `ValueError` is pinned
      (`https://h/mcp#x`: a fragment passes pydantic and canonicalizes to
      nothing). Each of the three bypasses fails its own test.
    - **`load_access` fails closed when its binding read finds no row.** It
      verifies, then re-reads `api_tokens` for the binding; a row deleted in
      between read as "unbound", honouring a bound token as unrestricted.
      Pre-existing on the AS path, now shared by both.
    - **`load_access`'s own `accepted_resources` has no default now**, not
      only the verifier's: the rule held at the verifier and not at the
      function a third caller would reach. Tests that skip the check write
      `accepted_resources=None`.
- **Integration test** [tests/test_mcp_integration.py](../../tests/test_mcp_integration.py):
  runs uvicorn in a thread + a real `mcp` client over Streamable HTTP, asserting
  the 5-tool list + ACL scoping (marked `integration`, skipped if the `mcp`
  client isn't installed).
