# GUI server

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

## GUI server (Phase 1 of GUI)

Network-reachable HTTPS API exposing the same functionality as the search
subsystem, plus account/folder/message/attachment read paths and bearer-token
auth. See [docs/superpowers/specs/2026-05-17-localmail-gui-design.md](../../docs/superpowers/specs/2026-05-17-localmail-gui-design.md)
for the full design.

- Code lives under `src/localmail/api/` (transport-free service library) and
  `src/localmail/serve/` (FastAPI HTTP wrapper).
- The MCP server (planned) will import `localmail.api` directly — no HTTP hop.
- Migration `0014_api_users.sql` adds `api_users` + `api_tokens`. Tokens are
  stored as SHA-256 hashes; raw bearer is only returned at login/refresh.
- Migration `0016_user_accounts.sql` adds the per-user `(user_id, account_id)`
  ACL join table. Every service-layer accessor under `src/localmail/api/`
  takes a required keyword-only `allowed_account_ids: list[int]` so the SQL
  boundary applies `WHERE account_id = ANY(%s)` on every read. Routes
  resolve the list once per request via `localmail.api.acl.allowed_account_ids`.
  See [docs/superpowers/specs/2026-05-18-per-user-account-acl-design.md](../../docs/superpowers/specs/2026-05-18-per-user-account-acl-design.md).
- **Login rate-limiting (Postgres-backed, #7)**: migration
  `0019_api_login_attempts.sql` adds an append-only audit table read by
  three sliding-window caps — global, per-IP, per-user. Every login
  attempt (success + failure) is one INSERT; the check is a single SELECT
  with three `FILTER (...)` aggregates. Caps + windows + retention live
  in `LocalmailConfig.auth` so there are no module-level magic numbers in
  `api/auth.py`. The in-memory dicts that preceded this design were
  per-process and lost the security promise the moment `uvicorn
  --workers N` came into scope; the DB-backed table keeps the limits
  consistent across workers and across `serve` restarts. Cleanup is
  best-effort, gated by a Postgres advisory lock
  (`_SWEEP_ADVISORY_LOCK_KEY`) so concurrent workers don't pile up
  DELETEs. **Reverse-proxy support**: `auth.trusted_proxies` (CIDR list)
  + `auth.trusted_proxies_max_hops` enable right-to-left peeling of
  `X-Forwarded-For` for the per-IP cap. Empty default = unchanged
  behaviour (the socket peer is used). The same CIDR list governs both
  admission (is the immediate peer a trusted proxy?) and peeling
  (which XFF entries to skip). Design + threat model in
  [docs/superpowers/specs/2026-05-21-trust-proxy-headers-design.md](../../docs/superpowers/specs/2026-05-21-trust-proxy-headers-design.md).
  Do NOT also set `uvicorn --forwarded-allow-ips`; it rewrites
  `request.client.host` before our admission check and collapses it.
- **Session revocation covers all four credential kinds**: bumping
  `api_users.sessions_invalidated_at` (via `localmail
  revoke-admin-sessions USERNAME`, the `/admin/users` panel, or
  `POST /v1/admin/users/{id}/revoke-sessions`) is enforced in **four**
  independent SELECTs, each comparing the credential's own issue time
  against the cutoff. All four are required for revocation to be
  terminal; drop any one and the operator's "I cut off that leaked
  credential" belief is false:
  - **admin cookies** — `get_admin_user` (`to_timestamp(issued_at) <
    sessions_invalidated_at` → `SessionInvalidated` → 303 to
    `/admin/login`). See the #113 bullet below.
  - **bearer tokens** — `api.auth.verify_token` (`t.created_at >=
    u.sessions_invalidated_at`). Covers every `/v1/*` endpoint, `/mcp`
    (`mcp.auth.LocalmailTokenVerifier` and `oauth.access.load_access` both
    wrap `verify_token`), and the desktop GUI. Without it a leaked bearer
    stayed valid for its full TTL — up to 30 days.
  - **OAuth refresh tokens** — `mcp.oauth.refresh.load_refresh`
    (`r.created_at >= u.sessions_invalidated_at`). Without it the bearer
    check above buys only ~1 hour: the client presents its refresh token,
    `access.mint_access` stamps the successor `created_at = now()` (past the
    cutoff, so valid), and a fresh 30-day sliding refresh comes with it. A
    revoked token lands on `rotate_refresh`'s **`unknown`** outcome, not
    `reuse` — revocation is an operator action, not evidence of a stolen
    copy, so the family is left intact.
  - **OAuth authorization codes** — `mcp.oauth.codes.load_code`
    (`c.created_at >= u.sessions_invalidated_at`, plus `u.disabled_at IS
    NULL`), added by **#236**. The window is only
    `oauth_authorization_code_ttl_s` (default 60 s) wide and codes are
    single-use + PKCE-bound, but exchanging one mints an access + refresh
    pair stamped `created_at = now()` — past the cutoff, hence valid — so
    an honoured code hands back exactly the credentials the operator just
    cut off. The `disabled_at` half was the older gap of the two:
    `load_refresh` has mirrored `verify_token` on it since the M1
    hardening (#182); `load_code` never did.

    **The load-time check is no longer the only one (#241, resolved).** The SDK
    drives load and exchange as two separate calls, so the load's verdict is
    already stale by exchange time. A *disabled* user was caught indirectly on
    the second leg (the minted refresh reads back absent through `load_refresh`
    → `user_vanished`), but `sessions_invalidated_at` was not: the successor
    carries `created_at = now()`, past the cutoff, so the exchange completed and
    handed back exactly the credentials the operator had cut off.

    The fix re-decides validity **inside the burn**. `codes.consume_code` is one
    CTE — `DELETE … RETURNING user_id, created_at, expires_at` joined LEFT to
    `api_users` — returning `ConsumeResult(burned, still_valid)` under a single
    snapshot, so no revocation can land between the two halves. `still_valid` is
    **one** field covering every reason (expiry, missing/disabled user,
    revocation) rather than one per reason: the caller's question is "may I
    honour this?", and splitting the answer invites honouring a burn that
    satisfied two conditions out of three — the safe-by-default shape of #234
    and #67. **Expiry is re-decided here too**, for the same staleness reason as
    revocation; the window is much narrower (a code can only cross its own
    deadline, never be revoked mid-round-trip), so that conjunct is defence in
    depth, but it is what lets the burn stand alone rather than assume its
    caller checked.

    A missing user row is closed by an explicit `u.id IS NOT NULL`, and that
    line is **not** redundant. The intuitive reading — LEFT JOIN misses, so the
    predicate is NULL, so `COALESCE(…, FALSE)` fails closed — is wrong, and this
    shipped that way first: against the all-NULL row both `disabled_at IS NULL`
    and `sessions_invalidated_at IS NULL` are TRUE, so the predicate returns
    TRUE and no COALESCE ever fires. `ON DELETE CASCADE` on
    `oauth_authorization_codes.user_id` makes the branch unreachable today (a
    deleted user takes its codes with it, so nothing is burned), which is
    exactly why the guard reads as unnecessary until someone relaxes that FK.
    Pinned by `test_consume_of_an_orphaned_code_reports_it_invalid`, which drops
    the FK inside the test transaction to construct the orphan.

    **Burning is unconditional, and that is the point.** Making the DELETE itself
    conditional on the user — the shape #241's issue text first proposed — would
    leave a revoked user's code *unburned* and replayable for the rest of its
    TTL, breaking the single-use invariant #219 established
    (`test_failed_exchange_still_burns_the_code`). Single-use and user-validity
    are separate concerns; the code always dies, validity is reported beside it.

    The **rotation** path needed a narrower fix. `rotate_refresh` already re-ran
    the full `load_refresh` predicate at the top of the exchange leg, so the
    SDK's stale load was re-decided — but the claim UPDATE and the mint are
    separate statements after it, each taking its own READ COMMITTED snapshot.
    The claim now carries the revocation predicate as an `EXISTS`, making the
    whole decision one statement. A failed claim is then **disambiguated** by
    re-reading `_raw_state`: consumed → `reuse` (theft, delete the family),
    otherwise → `unknown`. Conflating them would delete a token family the
    operator never targeted, over an action they took on purpose.

    The predicate itself is now the pure
    [src/localmail/api/revocation_sql.py](../../src/localmail/api/revocation_sql.py)`::credential_valid_sql(user=, credential=)`,
    shared by all five sites (`verify_token`, `load_refresh`, `load_code`,
    `consume_code`, the rotation claim). #241 *was* a place where the wording had
    been applied to the load but not the consume, so one authority for it is what
    stops the next such gap from being invisible.

  `NULL` means "never revoked" and is the default, so nothing changes for a
  user who has never been revoked. The cutoff is a moment, not a ban:
  credentials minted *after* it authenticate normally, which is what makes
  "revoke, then log in again" work. Login-issued tokens
  (`oauth_refresh_family_id IS NULL`) and OAuth-issued ones are treated
  identically here.
- **API keys are a fifth credential kind, and deliberately not a fifth code
  path (migration `0036`).** A key is an `api_tokens` row with `api_key_name`
  set and `expires_at NULL`, minted against a dedicated **service user**
  (`api_users.is_service`). Because the principal is an ordinary `api_users`
  row, the per-account ACL, `disabled_at` and `sessions_invalidated_at` all
  reach it with no code of their own — which is the whole reason it is not its
  own table. Design:
  [docs/superpowers/specs/2026-08-24-admin-api-keys-design.md](../../docs/superpowers/specs/2026-08-24-admin-api-keys-design.md).
  - **The CHECK is the load-bearing half of the migration.** Dropping
    `NOT NULL` from `expires_at` alone would let a *login* token be minted with
    no expiry — an immortal interactive credential, produced by a one-line bug,
    with nothing failing. `api_tokens_only_keys_are_immortal` scopes "may live
    forever" to API keys, in the database.
  - **The pairing is 1:1**, enforced by the partial unique index
    `api_tokens_one_key_per_service_user` — keyed on `user_id` alone, because
    `(user_id, api_key_name)` would permit the many-keys-per-principal model
    that overlapping-key rotation needs and this design defers. Everything
    therefore addresses a key by its **principal's id**: `api_tokens`' primary
    key is `token_sha256`, a hash *of* the credential — not presentable as a
    bearer, since verification hashes what is presented and compares, but still
    not something to put in a URL or a log line.
  - **Rule 1 — a key never reaches an admin route.** `require_admin()`'s bearer
    branch refuses `user.is_api_key` **before** consulting `is_admin`. The
    guard sits at the point of use, not at mint time, because a service user can
    be promoted after its key was minted. `users.set_admin` also refuses to
    promote a service row, but the runtime gate is what carries the invariant —
    its test promotes by direct SQL precisely because the UI will not.
    - **The test must assert the refusal's wording, not its 403.** A key on a
      *non-admin* principal is refused by the pre-existing `is_admin` branch
      too, so `test_an_api_key_cannot_mint_another` passed with Rule 1 deleted
      outright; only `test_api_key_admin_bar.py`'s admin-principal test caught
      it. Both assert the detail string now. Mutation-proven, in both
      directions.
    - **`grant-admin` was the unguarded half of the promotion surface, and the
      promotion was not the damage.** `admin.auth.grant_admin` (the CLI) had no
      `is_service` check, and `active_admin_count` counted the bot — so the
      last-admin guard then permitted demoting the only human, leaving an
      archive with **no usable administrator**: Rule 1 refuses the bot's key
      everywhere and Rule 2 refuses its login, and recovery is shell-side only.
      Excluding service rows from the count is what makes the guard hold
      whatever put `is_admin` on the row, which is why that is the fix rather
      than the guard alone; `grant_admin` shares `users.reject_service_row`
      (renamed from `_reject_service_row`, imported inside the function because
      `users` imports `UserNotFound` from `auth`) rather than restating it.
  - **The point-of-use gate is necessary and not sufficient, because the
    credential can change kind under it — the mint is where that is closed.**
    Rule 1 judges the credential in hand. `verify_token` accepts keys, so
    `refresh_token` handed one back an *ordinary session token* — a different
    credential, of a different kind, reporting `is_api_key = False` — and
    deleted the key. Three consequences, and the design asserted none of them
    could happen because it had reasoned about the *lookup* rather than its
    callers ("`verify_token` changes in exactly two places, and it is the only
    place either change is needed"). Revocation stopped being terminal
    (`revoke_key` and the panel's Revoke button both key on
    `api_key_name IS NOT NULL`, so the operator saw a keyless bot and was
    offered nothing to revoke); Rule 1 itself fell for any service row carrying
    `is_admin`, the laundered token walking through `require_admin()` and able
    to mint further keys; and a well-behaved bot doing the documented refresh
    destroyed its own unrecoverable credential.
    - The guard is therefore in **`auth.issue_token`**, whose INSERT is an
      `INSERT … SELECT` filtered on `is_service IS FALSE`, raising the named
      `SessionCredentialRefused` (a `ValidationFailed`, so `/v1` answers 400)
      when it matches no row — never a bare `assert`, which vanishes under
      `python -O`. It has exactly two production callers, `login` (already
      closed by Rule 2) and `refresh_token`, so one guard closes both **by
      construction** and a third caller cannot rediscover the hole. Adding an
      `is_api_key` check inside `refresh_token` alone was rejected for that
      reason. Same one-authority call as `login_eligible_sql`.
    - `refresh_token` **also** refuses a key up front, so a bot gets "API keys
      do not expire and must not be refreshed" rather than a message about
      minting. The mint guard is what makes it safe; this is what makes it kind.
    - **`logout` refuses a key too.** It deletes the presented row, so a
      generic client's shutdown-logout silently destroyed an unrecoverable
      credential — the same class of surprise, and the reason it is a refusal
      rather than a documented self-revoke path. Retiring a key is an
      administrator's act (`revoke_key`), which is also the only one that
      leaves the principal and its grants standing for a re-key.
    - **`revoke_key` sweeps every token the principal holds**, not just the
      `api_key_name IS NOT NULL` row. Under the 1:1 model a service user holds
      zero or one credential and it is always a key, so anything else there is
      a laundered token. Migration 0036 and `issue_token`'s guard shipped
      together, so no upgrading archive can hold one and the sweep is defence
      in depth — note the panel's
      Revoke button is gated on `has_key` and would not offer it in that state,
      while the CLI and the JSON route both do. Its `is_service` predicate is
      load-bearing for the
      same reason `delete_key_principal`'s is: without it, sweeping becomes a
      second, unguarded way to cut off a *person's* sessions.
  - **Rule 2 — a service user cannot log in.** Four lookups verify a password
    against `api_users` (`api.auth.login`, `api.admin.auth.authenticate_admin`,
    `serve.oauth.consent_router`'s inline consent check, and
    `api.auth.change_password`), and they carried the `disabled_at IS NULL`
    wording by copy. The pure
    [src/localmail/api/login_eligible_sql.py](../../src/localmail/api/login_eligible_sql.py)
    is now the one authority, adding `is_service IS FALSE`. The unusable random
    password hash is *not* the protection — `users.set_password` is one admin
    click away from making it usable, which is why that too refuses a service
    row.
    - **The consent-router site had no behavioural test, and the reason given
      for that was false.** It was pinned by an AST check that the route
      *calls* `login_eligible_sql`, which a mutation calling it and discarding
      the result satisfies — the whole file stayed green, while the same
      mutation on `api.auth.login` failed. The comment said driving the real
      route needs a full PKCE client; `test_serve_oauth_consent.py` already
      POSTs `/oauth/consent` end to end, and that is where the pin lives now.
      Honouring the consent mints an authorization code, which exchanges into
      an access + refresh pair for a principal that must never hold one.
  - **The mint guard covers two writers, not one.** `issue_token`'s docstring
    claimed to be "the one place a session credential comes into existence";
    `mcp.oauth.access.mint_access` is the other, reaching `api_tokens` with a
    bare `user_id`. It was closed only by Rule 2's consent gate three modules
    away — defence in depth, not the construction the claim needs — so it
    carries the same `is_service IS FALSE` predicate now.
    - **`access.revoke_access` is hardened for the reason `logout` is.**
      `verify_token` accepts keys, so `load_access_token` resolves one and the
      OAuth revocation endpoint reaches it, destroying an unrecoverable
      credential on a machine client's routine shutdown. The SDK's
      `token.client_id == client.client_id` check blocks it today only because
      DCR ids are `uuid4` and a key resolves to the `localmail` sentinel — a
      coincidence of two constants. The `api_key_name IS NULL` predicate is the
      rule.
  - **CSRF on `/v1/admin/api-keys` was unexercised, on every route.** Every
    test there authenticates with a *bearer*, and `check_csrf` returns
    immediately for bearer — so replacing all four calls with `pass` left the
    file green, on a cross-site key-mint and key-delete surface reachable with
    the admin session cookie. The pins are cookie-driven now, including the
    method binding (#122), matching `test_serve_admin_users.py`.
  - **A key that no longer authenticates must not read "active".**
    `set_disabled` and `revoke_sessions` both kill a key through
    `credential_valid_sql`, and neither is refused — both are legitimate
    operator actions. What was wrong is that the panel rendered only `has_key`,
    so the operator saw "active" while the bot got a bare 401 with nothing to
    diagnose. `ApiKeySummary` carries `disabled` and `revoked` **separately**,
    because the remedies differ (re-enable the principal; revoke and re-mint,
    a key being unrecoverable). The two are a hand-maintained restatement of
    `credential_valid_sql`'s halves, pinned against `verify_token` by
    `test_reported_state_matches_whether_the_key_verifies` — the
    `ALLOWLISTED_WHERE_SQL` arrangement.
  - **`CreatedKey.raw_key` is `field(repr=False)`.** It is the credential's
    only plaintext existence, and the default dataclass repr renders it in
    full — so one `logging.info("%s", created)`, a debugging `{{ created }}`,
    or a frame-locals error reporter leaks it with nothing failing. The four
    call sites are disciplined; this is what makes discipline unnecessary.
  - **Revoke and delete are separate operations, deliberately.** `revoke_key`
    drops the token and keeps the principal, so re-minting under the same name
    restores service with the grants intact — that is the rotation path, and it
    is why `list_keys` is driven from `api_users` rather than `api_tokens` (a
    revoked bot holds no token row and must stay visible).
    `delete_key_principal` removes the bot; its `is_service IS TRUE` predicate
    is load-bearing, since the route is addressed by user id and would
    otherwise become a second way to delete a person.
    - **That guard's refusal is `NotAnApiKeyPrincipal` (#319)**, raised by
      `revoke_key`, `delete_key_principal` and `set_grant` when the id is a
      person's. It subclasses `ApiKeyNotFound`, so the three JSON routes
      (404) and the CLI map it as before, now with a detail naming the
      person case. The panel's revoke and delete handlers used to catch it
      as "already gone" and re-render the table as if it had succeeded; it now shows a
      `role="alert"` notice, still on a 200 so htmx swaps it (#148); a
      repeated (double-clicked) revoke or delete still shows none, pinned.
      Since #462 that branch also logs one WARNING on
      `localmail.serve.admin` (the buttons render for service rows only, so
      it means a hand-crafted POST), and `revoke-api-key`/`remove-api-key`
      name the username typed (`'amy' is a person's account, not an API
      key`) rather than the service's `user id=N`. `ApiKeyNotFound` still derives from bare `Exception`, not
      `api.errors.NotFound`; every route catches it explicitly, so that is
      latent.
  - **`create_key` runs in one transaction.** A failure after the principal is
    created would leave a row that the operator's retry then collides with.
    Its check-then-INSERT is still not atomic, so a concurrent mint (a
    double-clicked Create) loses at the partial unique index; that
    `UniqueViolation` maps to `ApiKeyFieldError` rather than escaping as a 500
    that bypasses the routers' 400 contract and reads as an inert button.
    **Its name validation had nothing behind it** — deleting the
    `api_key_name_error` call left all 44 API-key tests green, because the
    panel's own blank check answers one layer up and neither the JSON route
    (`name: str`, no `min_length`) nor the CLI validates at all.
  - **A service row is visible as one wherever users are listed.**
    `UserSummary`/`UserDetail` carry `is_service`, `/admin/users` badges it,
    and `localmail list-api-users` marks it `[service]`. They stay **listed** —
    hiding them trades one false impression for another — but the two controls
    that dead-end at `reject_service_row`'s 400, Reset password and Promote,
    render disabled through `action_flags`. **Promote reached the wire as a
    500 until the routers learned to catch it**: `UserFieldError` is a bare
    `ValueError`, and while `POST /users/{id}/password` mapped it to 400,
    `PATCH /v1/admin/users/{id}` and the panel's `admin-toggle` caught only
    `UserNotFound`/`LastAdminError` — so the guard `action_flags`' own
    docstring calls "UX only; not enforcement" was an unhandled exception on
    the path that carries it, and under HTMX that is #148's inert button. Its `is_service` parameter is
    keyword-only with no default (#234's shape): `False` re-enables both, so
    it must not be reachable by forgetting to write it.
  - **The panel's account checklist adds; it never replaces.** Re-keying an
    existing bot only ever grants (`create_key`'s reuse branch is additive by
    design, so re-keying cannot silently narrow), while a form of unticked
    boxes reads as a replacement. The fix is a note under the checklist, not a
    grants-editing route — take a grant away with `localmail revoke-account`.
- **Admin session revocation (#113)**: migration
  `0022_api_users_sessions_invalidated_at.sql` adds a nullable
  `sessions_invalidated_at TIMESTAMPTZ` column on `api_users`. The
  admin-cookie dependency (`localmail.serve.admin.dependencies.require_admin_session`)
  passes the session token's `issued_at` into `get_admin_user`; the
  service does `to_timestamp(issued_at) < sessions_invalidated_at`
  in the same SELECT and raises `SessionInvalidated` when the token
  predates the revocation moment — translated to a 303 redirect to
  `/admin/login`. NULL means "never revoked" and is the default.
  Operators bump the column shell-side via
  `localmail revoke-admin-sessions USERNAME`; admin privileges are
  untouched (use `revoke-admin` for that). The **cookie** check is
  opt-in: callers that don't pass `issued_at` (CLI lookups, smoke
  paths) skip the comparison entirely so they keep working on a
  revoked user. The bearer and refresh checks above are *not* opt-in
  — they are unconditional predicates in the token lookup itself.
- **DB-canonical accounts + admin CRUD (Sub-plan 2A)**: migration
  `0020_accounts_canonical.sql` makes `accounts` the write-authoritative
  store for IMAP configuration — adding `folder_allow`, `folder_deny`,
  `folder_deny_flags` (RFC 6154 flag-based denial), `sync_enabled`,
  `updated_at`; lifting NOT NULL from `imap_host`/`imap_port`; extending
  `auth_method` to include `'archive'`; and adding the
  `accounts_live_requires_host` check constraint so live accounts always
  carry a host. The v1 daemon does not yet honour `sync_enabled` (deferred
  to Sub-plan 2A.2 along with TOML→DB seed and CLI rewiring). The service
  layer in
  [`src/localmail/api/admin/accounts.py`](../../src/localmail/api/admin/accounts.py)
  exposes `list_accounts`, `get_account`, `create_account`,
  `update_account`, `delete_account` (cascade-or-refuse: refuses when
  messages exist unless `force=True`), `store_password`,
  `clear_secret`, and `probe_connection` (renamed from `test_connection`
  to avoid pytest auto-collection). The web OAuth flow for Gmail accounts
  lives in
  [`src/localmail/api/admin/oauth.py`](../../src/localmail/api/admin/oauth.py)
  — `start_oauth` returns a Google consent URL and writes a stateless
  HMAC-signed state token via
  [`src/localmail/api/admin/oauth_state.py`](../../src/localmail/api/admin/oauth_state.py)
  (`encode_state`/`decode_state`: JSON payload + `base64url(hmac_sha256(key,
  payload))`); `complete_oauth` verifies the state, exchanges the code,
  and persists the refresh token — closes #114 (`[serve].state_signing_key`
  now has a real consumer). HTTP routes for CRUD + password + test-connection
  live under `/v1/admin/accounts` (the test-connection URL keeps the
  `test-connection` name for API consistency even though the Python function
  is `probe_connection`); OAuth routes are `POST
  /v1/admin/accounts/{id}/oauth/start` and `GET /admin/oauth/callback`. The
  callback reads `state`/`code` via `get_unscrubbed_query_params(request)`
  because `ScrubSensitiveQueryParamsMiddleware` would otherwise redact them.
  Cookie `Path` is `"/"` — required so the admin session cookie reaches
  `/v1/admin/*` routes; SameSite=Lax + per-route CSRF tokens
  (`X-CSRF-Token` header) remain the primary CSRF defences. The JSON-router
  CSRF token is bound to `(user_id, "<METHOD>:<action-url>")` —
  `check_csrf` derives the method from `request.method` via
  `serve/admin/csrf.py::csrf_action`, so a token minted for `PATCH` on a
  shared URL can't be replayed against `DELETE` (#122). No `/v1/*` machine
  endpoint reads cookies (machine clients use `Authorization: Bearer …`),
  so the broader cookie scope adds no smuggling surface — pinned by
  [tests/test_session_cookie_scope.py](../../tests/test_session_cookie_scope.py),
  which walks the FastAPI dependant tree and fails if any non-`/v1/admin/*`
  route under `/v1/` reads the session cookie or depends on
  `require_admin_session` (#121). The OAuth flow's
  `gmail_oauth.client_secrets_file` is threaded in from
  `app.state.gmail_client_secrets_file` (set by `create_app`'s
  `gmail_client_secrets_file=`) — the service layer never calls
  `load_config()` per request (#120). When that path is unset,
  `oauth.py::_build_flow` raises `OAuthNotConfigured` (a
  `RuntimeError` subclass), which `oauth_start` maps to a clean
  **503** "Gmail OAuth is not configured" rather than letting a bare
  `RuntimeError` escape as a 500 (#126); the callback's broad
  `except Exception` already catches it as a failed-redirect.
  Account-row reads use psycopg
  `class_row` (name-based column→field mapping, not positional unpack), and
  `AccountInUse` subclasses `ValueError` like its sibling
  `AccountFieldError` (#119, #123).
- **TOML→DB seed (Sub-plan 2A.2 slice 1, shipped):** `init-db` now merges
  `config.toml` `[[accounts]]` into the `accounts` table after migrations
  apply — idempotent, keyed by `name`, **DB-canonical** (existing rows are
  never overwritten; a drifted TOML value logs a WARNING naming the fields
  and is otherwise ignored). Implemented as a pure planner
  (`account_seed.plan_account_seed`) + thin IO wrapper
  (`account_seed.seed_accounts`, inserting via `create_account` to reuse
  validation, reading existing rows via the new public
  `api.admin.accounts.list_accounts_full`); `init-db` echoes
  `seeded accounts: inserted=N skipped=M drifted=K` and maps a malformed
  block's `AccountFieldError` to a clean non-zero `ClickException` (whole
  seed runs in one uncommitted transaction, so a failure leaves no partial
  rows). **Sub-plan 2A.2b shipped (DB-canonical daemon):** the daemon now
  reads its account set from the `accounts` table — `Daemon.__init__`
  enumerates live, `sync_enabled` accounts via
  `api.admin.accounts.list_syncable_accounts` and maps each row to an
  `AccountConfig` through the pure `daemon_accounts.account_config_from_row`
  adapter (archive + `sync_enabled = FALSE` rows spawn no threads — 2A.2c
  folded in). The DB `account_id` is carried on `WorkerContext`, so the
  IDLE/poll workers use `ctx.account_id` and no longer call `upsert_account`.
  Per-account `poll_seconds` TOML overrides are no longer honoured
  by the daemon (no DB column); the daemon-wide `cfg.daemon.poll_seconds`
  applies to every account. **The initial account set is read at
  `Daemon.__init__`** (a one-shot `psycopg.connect`, before the pool opens,
  since pool sizing depends on the count). **Changes after that are picked up
  live (2B.1, superseding the "next restart" wording this entry used to
  carry):** `run_forever` reconciles every `[daemon] reload_seconds` (default
  30) through the pure `daemon_reconcile.plan_reconcile`, which diffs the
  running bundles against the DB keyed on `accounts.updated_at` and spawns,
  tears down or respawns accordingly — so a config edit or a credential touch
  that bumps `updated_at` respawns that account's threads. It also drains
  `daemon_commands` (`reload-now`, `restart-account`, `drain-stop`, 2B.3) at
  the top of each tick, and a dedicated autocommit connection `LISTEN`s on
  `daemon_commands` so an enqueue wakes the loop at once
  (`command_listen_enabled`, `command_listen_poll_seconds`). Heartbeats
  (`heartbeat.py`, 2B.2) are what `GET /v1/admin/daemon` and
  `localmail daemon status` report as liveness. The pool is resized after a
  reconcile that changes the account count (`Daemon._resize_pool`), unless
  `daemon.pool_max_size` pins it.
  **Sub-plan 2A.2d shipped (DB-canonical CLI):** `list-accounts`,
  `add-account`, `oauth-login`, `remove-account`, and the one-shot `localmail
  sync` now read/write the `accounts` table via `api.admin.accounts` instead of
  `cfg.accounts`. `sync.py:upsert_account` is **deleted** (no callers remain);
  `sync.sync_account` now takes an explicit `account_id: int` resolved by the
  caller (it never creates the account row). `add-account` / `oauth-login`
  resolve a name via the pure `cli_account_resolve`
  (`Found`/`SeedThenUse`/`NotFound`); a name absent from the DB but present in
  `config.toml` is seeded via `create_account` + the shared
  `account_seed.account_create_kwargs` mapping (CLI helper
  `cli._resolve_account_row`). `remove-account` is **secrets-only by default**
  (DB row untouched, back-compat); `--delete-row` deletes the row, `--force`
  cascades when messages reference it. One-shot `sync` (bare) iterates
  `list_syncable_accounts` like the daemon; `--account NAME` resolves via
  `get_account_by_name` and syncs even a paused (`sync_enabled = FALSE`)
  account, rejecting archive accounts. `backfill-internal-date` was left
  TOML-driven by 2A.2d and moved onto the same DB resolution (the shared
  `cli._live_account_rows`) by #415, whose repair it is: both hosts carry
  accounts in the DB that `config.toml` does not. No new migration.
- **`sync_enabled` CLI setter (follow-up to 2A.2):** `enable-account NAME` /
  `disable-account NAME` toggle `accounts.sync_enabled` via the pure planner
  `cli_sync_toggle.plan_sync_toggle` (reject / noop / apply). Name resolution is
  DB-only (no TOML seed — toggling presupposes the row exists); archive rows are
  rejected (the daemon never syncs them); an account already in the target state
  is a no-op that leaves `updated_at` untouched. Both commands share the
  `cli._apply_sync_toggle` helper, which only calls `update_account` on the
  `apply` branch. No new migration (`sync_enabled` ships in `0020`).
- **Account CRUD admin screens (Sub-plan 2A.3, shipped — closes #125):**
  server-rendered HTMX screens at `/admin/accounts` for list, create, edit,
  delete, store-password, test-connection, enable/disable sync, and Gmail OAuth
  "Connect". Code: thin HTML router
  [`serve/admin/accounts_panel_router.py`](../../src/localmail/serve/admin/accounts_panel_router.py)
  (~330 lines) + pure form logic
  [`serve/admin/account_forms.py`](../../src/localmail/serve/admin/account_forms.py)
  (unit-tested in isolation via `tests/test_account_forms.py`). Templates under
  `serve/admin/templates/accounts/` (`list.html`, `form.html`,
  `_form_fields.html`, `_row.html`, `_test_result.html`, `_secret_status.html`,
  `_delete_confirm.html`);
  auth-method field toggle in the served static file
  [`serve/admin/static/accounts-panel.js`](../../src/localmail/serve/admin/static/accounts-panel.js)
  (CSP `script-src 'self'`, no inline JS). Each mutating action carries a
  **method-bound** CSRF token via `csrf_token_for_method` — the explicit closure
  of #125 (the shared mint from 2B.5 now has its first non-daemon consumer).
  Backend change: `probe_connection` now supports `oauth2` accounts — threads
  `gmail_client_secrets_file` into the existing XOAUTH2 path; a missing refresh
  token surfaces as a clean `AccountFieldError` (→ inline error fragment), never a 500.
  Validation errors render **inline beside the offending field** (`_form_fields.html`,
  HTTP 400 + HTMX swap); successful create/update returns `HX-Redirect` to the
  edit page. On OAuth completion the callback redirects to
  `/admin/accounts/{id}?oauth=success`. Archive accounts are rejected by
  test-connection (same as before). **No new migration** (reuses `sync_enabled`
  from `0020`).
- **Friendly test-connection failures (#158, resolved):** a *genuine* connect
  failure (wrong host/port/password, DNS, TLS) raises `OSError` /
  `imaplib.IMAP4.error` / `imapclient.exceptions.IMAPClientError`, which used to
  escape both `probe_connection`'s narrow `except RuntimeError` and the routes'
  `except AccountFieldError` as a **500**. The classification tuple
  `accounts.CONNECT_FAILURE_EXC_TYPES` names exactly those types and lives next
  to `probe_connection`; the service still does **not** catch it (its contract is
  to raise on connect failure — the broadening is deliberately **at the
  transport routes**). The HTML route
  (`accounts_panel_router.py::test_connection`) renders the `_test_result.html`
  error fragment (HTTP 200, `ctx["error"]`); the JSON `/v1` route
  (`accounts_router.py::test_connection`) mirrors it as a clean **400** with the
  error detail (uniform with the existing `AccountFieldError → 400` mapping).
  Both paths keep `probe_connection`'s builtin transient-classification
  narrowness intact.
- **User-management admin screens (Sub-plan 2A.4, shipped):** server-rendered
  HTMX screens at `/admin/users` + a JSON `/v1/admin/users` router, sharing one
  service layer
  [`src/localmail/api/admin/users.py`](../../src/localmail/api/admin/users.py):
  list/create/delete users, per-account ACL grant/revoke (a checklist over every
  account on the edit screen), `is_admin` toggle, admin session revocation,
  admin password reset (no old password), and enable/disable (`disabled_at`).
  Two lock-out guards: the **count-based last-admin** rule lives in the service
  (the pure `would_orphan_last_admin` predicate + an IO wrapper reading
  `count(*) WHERE is_admin IS TRUE AND disabled_at IS NULL`; raises
  `LastAdminError`), and the **identity-based self-action** rule (no self-demote,
  no self-delete) lives in the routers (compared `uid == admin.id`, returns
  **409**). Both guards map to **409** (mirroring the accounts cascade-refuse
  409); validation maps to **400**. The edit screen also renders unsafe controls
  `disabled` server-side via `action_flags` — UX only; a hand-crafted POST still
  hits the guards. Pure form logic in
  [`serve/admin/user_forms.py`](../../src/localmail/serve/admin/user_forms.py)
  (unit-tested in `tests/test_user_forms.py`). Method-bound CSRF throughout (a
  PATCH token can't replay on DELETE). **No new migration** — reuses
  `is_admin`/`disabled_at`/`sessions_invalidated_at` + `user_accounts` (0016).
  Closes the `/admin/users` 404.
- **Imports admin screens (Sub-plan 2A.5, shipped):** server-rendered HTMX
  screens at `/admin/imports` + a JSON `/v1/admin/imports` router, sharing the
  service layer
  [`src/localmail/api/admin/imports.py`](../../src/localmail/api/admin/imports.py):
  list/create/cancel import jobs, per-job status, and `reconcile_orphaned_jobs`
  (called at serve startup to move any `running` jobs left over from a crash into
  `failed`). Closes the last 404 admin nav link (`/admin/imports`).
  The new `src/localmail/importer/` package contains:
  `paths.py` (`resolve_import_path` — config-allowlist guard using `realpath`;
  empty `roots` = imports disabled, raises `ImportNotAllowed`),
  `sources.py` (`iter_mbox`/`iter_maildir` → `ImportedMessage` named-tuples;
  received-date from the mbox `From_` envelope line for mbox sources, maildir
  file mtime for maildir sources),
  `job_state.py` (pure predicates `is_stale`/`is_terminal`/`should_checkpoint`),
  `runner.py` (`run_import` — streams a source through `sync.process_one_message`
  with per-message SAVEPOINT isolation, periodic progress flush +
  `last_progress_at` heartbeat, cooperative cancel via the `cancel_requested`
  column, and guaranteed terminal status write on exit).
  Migration `0026_import_jobs.sql` adds the `import_jobs` table (columns:
  `id`, `account_id`, `source_kind`, `source_path`, `status`, `inserted`,
  `skipped`, `failed`, `error_msg`, `created_at`, `last_progress_at`) plus a
  partial unique index `ON import_jobs ((TRUE)) WHERE status IN ('pending','running')`
  — the single-active busy-guard that prevents two concurrent imports.
  Imports target a pre-created **archive** account (dropdown on the create form);
  the service layer is admin-global (NOT per-user ACL-scoped, consistent with the
  accounts and users admin services). Source paths must reside under a directory
  in `[imports].roots` (empty = imports disabled); paths are resolved server-side
  only. Received date from the source (mbox envelope / maildir mtime) is stored
  in `messages.internal_date`. Three-layer mid-import failure visibility: runner
  sets terminal `failed` + `error_msg` on unhandled errors; `last_progress_at`
  stall detection (panel shows red past `[imports].stale_seconds`); and
  `reconcile_orphaned_jobs` at serve startup clears any `running` rows from a
  prior crash. The import worker runs in-serve as a plain thread started by
  `start_job`; `localmail import <path> --account NAME --kind {mbox,maildir}`
  invokes the same `run_import` synchronously from the CLI. Re-import is
  idempotent — already-imported messages are skipped via the existing per-account
  Message-Id / raw-SHA256 dedup. **Migration `0026_import_jobs.sql`** (2A.5).
  **Checkpoint cadence (#163, resolved):** the runner used to flush progress +
  poll cancel only on `c.processed % checkpoint_every == 0`, so a sub-`checkpoint_every`
  import showed `0/0/0/0` until the terminal write and its Cancel button was inert,
  and a small-count-but-slow import (few huge attachments) was unresponsive for a
  long time. The flush/poll decision now lives in the pure predicate
  `job_state.should_checkpoint(processed, processed_at_last_checkpoint,
  seconds_since_checkpoint, checkpoint_every, checkpoint_seconds)`, which fires on
  three independent triggers: the **first** processed message (immediate progress +
  cancellability), the **count** cadence (`checkpoint_every`, unchanged), and a new
  **time** cadence (`[imports].checkpoint_seconds`, default 2 — decouples
  responsiveness from per-message cost). `<= 0` disables a cadence; the first-message
  flush always fires. `run_import` tracks `processed_at_last_checkpoint` +
  `last_checkpoint_at` and takes an injectable `clock` (default `time.monotonic`)
  so the time branch is deterministically unit-tested. `checkpoint_seconds` threads
  from config through `start_job` and all three callers (CLI, JSON router, HTML panel
  router). No new migration.
  **Concurrent-CLI-safe reconcile (#162, resolved):** `reconcile_orphaned_jobs`
  ran at serve startup and flipped **every** active (`pending`/`running`) row to
  `failed`, on the assumption that an active row could only be an orphaned
  in-serve worker thread. But `localmail import` runs the same `run_import`
  **synchronously in a separate process** with its own `running` row — so a serve
  restart mid-CLI-import clobbered the live job's status *and* released the
  single-active busy-guard (`import_jobs_single_active_uniq`), opening a window
  for a panel-initiated import to run concurrently. Migration
  `0027_import_jobs_owner.sql` adds nullable `owner_host` / `owner_pid`, recorded
  at `create_job` time — the creating process is the running process for both the
  CLI (one process) and the in-serve panel (the worker thread runs in the serve
  process), so `os.getpid()` at create is the pid whose liveness reconcile must
  check. `reconcile_orphaned_jobs(conn, *, current_host=None, pid_alive=...)` now
  selects active rows and reaps one only when its owner is verifiably gone, via
  the pure predicate `importer/ownership.py::should_reap` (reap iff `owner_pid IS
  NULL` — legacy/never-started; else keep when `owner_host != current_host`; else
  reap iff `not pid_alive`). `pid_is_alive` is the single liveness syscall
  (`os.kill(pid, 0)`), isolated so `should_reap` stays pure and unit-tested;
  `current_host` / `pid_alive` are injectable for deterministic DB tests. A live
  CLI import (pid alive) now survives a serve restart, keeping the busy-guard
  held; orphaned serve **and** CLI jobs (pid dead) are still reaped. **Accepted
  limitation:** pid reuse can rarely keep a dead job's row until the next restart
  (self-heals; low probability on single-host). **Migration
  `0027_import_jobs_owner.sql`** (#162).
  **The terminal status write is retried, then reported (#442).**
  `runner._mark_terminal` tries `_write_terminal` up to `[imports]
  terminal_write_attempts` times, `terminal_write_backoff_s` apart (5 tries,
  4 × 10 s waits; `sleep` injectable), then logs one ERROR naming the job and
  the remedy and raises `TerminalStatusUnwritten`. The row then stays active
  (`pending` if the worker connection never opened, else `running`).
  - **The ERROR spells out the row it meant to write** (`_terminal_sql`:
    status, counters, quoted `error_msg`) as the manual `UPDATE`, because
    both remedies otherwise lose the outcome: serve-restart reaping records
    `failed` / "interrupted", which mislabels a completed import and drops a
    contention failure's "re-run" reason. `run_import` refuses
    `terminal_write_attempts < 1`, which would write nothing and log nothing. Before, one failed write escaped the in-serve
  thread as Python's unhandled-thread dump, and the row stayed `running`
  holding the single-active guard. `start_job`'s thread target swallows that
  exception (already logged); the CLI turns it into a `ClickException`.
  - **The `completed`/`cancelled` write sits in the `try`'s `else`**, so its
    exhaustion is not retried as `failed` by the handler (operator ruling):
    the data is committed, and a second retry window would only double the
    wait and the ERROR. #439's "failure after the final commit" test now
    drives the one such failure left, the worker connection's `close()`.
  - The two tunables are required keywords on `run_import`/`start_job`,
    threaded from `cfg.imports` at all three callers like
    `checkpoint_seconds`, and each caller is pinned by a spy test with
    non-default values. `start_job` hands the thread a `functools.partial`
    rather than `args`/`kwargs` so mypy checks them against `run_import`.
    Tests pass `_TW` (one try, no wait).
- **DaemonSupervisor + HTTP + CLI (Sub-plan 2B.4, shipped):** two control
  planes for the sync daemon. **Plane B** (process lifecycle) lives in
  [src/localmail/serve/daemon_supervisor.py](../../src/localmail/serve/daemon_supervisor.py):
  `DaemonSupervisor` owns `localmail run` via `subprocess.Popen`
  (`start`/`stop`/`restart`/`status`/`recent_log_lines`), a state machine
  `stopped → starting → running → stopping → stopped` with `crashed` for an
  unexpected child exit (detected by the stdout reader thread hitting EOF while
  state is still `running`), and a bounded ring buffer (`deque(maxlen)`) of the
  child's combined stdout/stderr. `stop()` is SIGTERM → wait
  `daemon.shutdown_grace_seconds` → SIGKILL, and deliberately **releases the
  lock before waiting** so the reader thread can never deadlock against the
  grace wait. `ExternalDaemonSupervisor` is the stub for
  `[serve] supervise_daemon = false` (systemd deploy): `status()` reports
  `external`; lifecycle ops raise `SupervisorUnavailable`. Pure helpers
  (`resolve_runtime_dir`, `socket_path`, `default_daemon_argv`,
  `status_to_dict`) are shared by serve + CLI so both derive the same socket
  path / launch argv / wire shape. The child is launched as
  `python -m localmail run` (portable — `src/localmail/__main__.py` shim, no
  PATH dependence). The **control socket**
  ([src/localmail/serve/daemon_control_socket.py](../../src/localmail/serve/daemon_control_socket.py))
  is newline-delimited JSON over a Unix socket at
  `${runtime_dir}/localmail-supervisor.sock` (mode 0600): `handle_control_request`
  is a pure dispatcher (supervisor in, dict out, never raises),
  `ControlSocketServer` wraps it with an accept loop, `send_control_request` is
  the client half the CLI uses. `create_app` builds the supervisor on
  `app.state.daemon_supervisor` (real when `supervise_daemon`, stub otherwise)
  **side-effect-free** — the child spawns only on an explicit `start()`, and the
  control socket binds only in the lifespan when `enable_control_socket=True`
  (the `serve` CLI path), so TestClient apps never bind a shared socket. HTTP
  routes ([src/localmail/serve/admin/daemon_router.py](../../src/localmail/serve/admin/daemon_router.py),
  admin-gated, method-bound CSRF): `GET /v1/admin/daemon` fuses supervisor
  process state + `daemon_heartbeats` + recent log (`supervise_daemon_externally`
  derives from the supervisor's own `state == external`, not config, so a
  swapped stub reports correctly); `POST /v1/admin/daemon/{start,stop,restart}`
  (Plane B; 409 on the external stub); `POST /v1/admin/daemon/reload` and `POST
  /v1/admin/accounts/{id}/restart-sync` (Plane A → `enqueue_command` reusing 2B.3,
  not re-implemented; restart-sync 404s an unknown account before enqueue). CLI
  ([src/localmail/daemon_cli.py](../../src/localmail/daemon_cli.py), registered via
  `main.add_command(daemon_group)`): `localmail daemon {status,reload,restart-account}`
  work against the DB planes even when externally supervised;
  `{start,stop,restart}` go over the socket and exit non-zero with a clear note
  when `supervise_daemon=false` (external) or the socket is unreachable (serve
  not running). `status` always prints heartbeats; an unreachable socket is
  reported, not a failure. **No new migration** (reuses 0023 heartbeats + 0024
  commands).
- **Async lifecycle + admin panel (Sub-plan 2B.5, shipped — closes the 2B arc):**
  lifecycle ops no longer block a request/socket worker (#146). `DaemonSupervisor`
  grows `request_start()`/`request_stop()`/`request_restart()` that set the
  **transitional** state synchronously (`starting`/`stopping`) under `_lock`,
  then run the existing blocking `start()`/`stop()`/`restart()` body on **one
  dedicated lifecycle thread**; a second lifecycle op while one is in flight
  raises `SupervisorUnavailable` (the **busy-guard**, keyed on
  `_lifecycle_thread.is_alive()`, not state). The blocking variants stay (used by
  `close()` on serve shutdown — teardown must block — and by tests).
  `ExternalDaemonSupervisor` has matching `request_*` stubs that raise.
  `DaemonSupervisorT = DaemonSupervisor | ExternalDaemonSupervisor` is the shared
  param type. HTTP `POST /v1/admin/daemon/{start,stop,restart}` now call
  `request_*` and return **202** with the transitional status; the busy-guard /
  external stub both surface as **409**. The control socket dispatcher and the
  `localmail daemon {start,stop,restart}` CLI likewise use `request_*`; the CLI
  **polls `status` until the op settles** (`running`/`stopped`) — `--no-wait`
  skips the poll. CLI poll constants live in `daemon_cli.py`
  (`_LIFECYCLE_POLL_INTERVAL_S`, `_START_SETTLE_TIMEOUT_S`, reuses
  `_LIFECYCLE_TIMEOUT_BUFFER_S` + `_STATUS_TIMEOUT_S`). The GET-route fusion is
  extracted into `daemon_router.build_daemon_view(supervisor, conn, *,
  stale_seconds)` — the single source shared by the JSON route and the HTML
  panel. **Admin panel** at `/admin/daemon`
  ([src/localmail/serve/admin/daemon_panel_router.py](../../src/localmail/serve/admin/daemon_panel_router.py),
  mounted at `/admin`): a full page + a self-polling HTMX partial at
  `/admin/_partials/daemon-status` (the `#daemon-status` div re-carries its
  `hx-get`/`hx-trigger="every {{DAEMON_PANEL_POLL_SECONDS}}s"` after each
  `outerHTML` swap). Status table is red past `heartbeat_stale_seconds` (server
  `stale` flag, no client clock); lifecycle buttons are **disabled when
  `supervise_daemon_externally`**; Plane-A reload + per-account restart-sync
  buttons stay enabled. Each mutating control carries its own **method-bound**
  CSRF token via the reusable
  [serve/admin/csrf.py](../../src/localmail/serve/admin/csrf.py)`::csrf_token_context`
  helper (returns `csrf_token_for` legacy single-arg + `csrf_token_for_method`
  — the latter is the shared #125 mint, consumed by the account screens in 2A.3).
  Restart-sync buttons are deduped per account (idle+poll workers share one).
  The `/v1/admin/*` endpoints stay pure machine-JSON (no HTMX content
  negotiation); the panel polls the dedicated HTML partial. **No new migration.**
  **2B.5 follow-ups resolved (#148, #149):** the panel's mutating buttons use
  `hx-swap="none"`, so a rejected control (busy-guard **409**, CSRF **400**)
  used to look inert; the served static
  [admin/static/daemon-panel.js](../../src/localmail/serve/admin/static/daemon-panel.js)
  now binds an `htmx:afterRequest` listener (filtered to `verb === "post"` so
  the 2s status poll doesn't toast) that surfaces a transient toast in the
  `#daemon-toast` region. That region lives in `daemon/panel.html` **outside**
  the self-swapping `#daemon-status` fragment so the poll's `outerHTML` swap
  can't wipe an in-flight message. The JS is a served file (not inline / not an
  htmx `hx-on::`) because the `/admin` CSP is `script-src 'self'` with no
  `unsafe-inline`/`unsafe-eval`. **#149:** `DaemonSupervisor.close()` sets a
  `_closing` flag under `_lock` before its blocking `stop()`, and `start()`
  checks it under `_lock` as the single spawn chokepoint — so an async
  `request_restart` caught between its `stop()` and `start()` halves at serve
  shutdown can no longer re-spawn an orphaned child. The flag-set and the spawn
  are serialised by `_lock`: start() either sees the flag and skips, or spawned
  first and close's stop() reaps it.
- **Supervisor lifecycle robustness (#221 A–E, shipped):** five defects sharing
  the supervisor/shutdown area.
  - **A — the two shutdown budgets were the same number meaning different
    things.** `run_forever`'s teardown joined every thread with its *own*
    `shutdown_grace_seconds` timeout — idle then poll per account, sequentially —
    so the real worst case was `2 × accounts × grace`, while
    `DaemonSupervisor.stop()` waited exactly one `grace` before SIGKILL. With two
    or more accounts an ordinary stop or restart **SIGKILLed a healthy child**.
    The new [src/localmail/shutdown_budget.py](../../src/localmail/shutdown_budget.py)
    owns both halves so they cannot drift apart again: `wind_down_threads` sets
    **every stop event before the first join** (the load-bearing part — signalled
    up front the workers wind down concurrently, so the budget bounds the
    *slowest* rather than their sum) and spends the budget as one wall-clock
    deadline via the pure `remaining_seconds`; `supervisor_kill_after` derives the
    supervisor's kill deadline as the child's budget + `SUPERVISOR_KILL_MARGIN_S`,
    covering the fixed work *after* the last join (pool close, final log line,
    interpreter teardown). `remaining_seconds` clamps at 0 because
    `Thread.join(timeout=<negative>)` returns immediately rather than raising —
    a negative remainder would silently skip every remaining join while looking
    like a wait. **`Daemon._teardown_account` deliberately keeps its own
    per-account timeout**: that path removes *one* account from a daemon that
    keeps running, so it has no global deadline to share. `wind_down_threads`
    lives beside the arithmetic rather than in `daemon.py` because it is the sole
    consumer of `remaining_seconds` and the counterpart to
    `supervisor_kill_after` — splitting them is how the budgets drifted apart in
    the first place.
  - **B — `supervisor.close()` blocked the asyncio event loop** for up to the
    grace period on serve shutdown; now `await anyio.to_thread.run_sync(...)`.
    Nothing was scheduled during that wait, and a process supervisor that
    SIGKILLed the parent mid-wait orphaned the already-SIGTERMed child. Pinned by
    a source assertion in `test_serve_shutdown_not_blocking.py` (building a real
    app needs a DB) plus a demonstration of the property on the same primitive.
  - **C — `request_*` after `close()` stuck the state machine at `starting`
    forever.** `request_start` set STARTING, then the background `start()` saw
    `_closing` and returned *without* touching the state, so the admin panel
    showed a daemon that was never coming. All three `request_*` now refuse via
    the shared `_admit_lifecycle_request` guard **before any state is written**.
    The blocking `start()` **keeps its silent no-op** — #149's guard is what an
    in-flight async restart lands on during teardown and it must not raise there.
  - **D — `send_control_request` wrapped only `connect()`.** A peer that accepted
    and then stalled raised a bare `socket.timeout`; one that hung up mid-write a
    `BrokenPipeError`. Both are `OSError`, both escaped `daemon_cli.py`'s
    `except ControlSocketError`, and both showed the operator a traceback. The
    **whole exchange** is wrapped now.
  - **E — control-socket bind/chmod TOCTOU.** `bind()` ran before
    `os.chmod(path, 0o600)`, so the socket briefly existed at whatever the process
    umask allowed — and anything that connects through it can stop the daemon.
    Bind now runs under a private umask, restored in `finally` (including on bind
    failure — the umask is process-global, and leaking `0o177` would silently make
    every later file the serve process writes owner-only). The chmod stays as belt
    to that braces.
- The page cache namespaces cursors by `user_id` so a search cursor minted
  by user A and replayed by user B is treated as a cache miss — preventing
  cross-user pool leakage.
- TLS is on by default; `--no-tls` is only accepted with `--bind 127.0.0.1`.
- The HTTP server and the sync daemon never call each other — they share
  Postgres and can run independently.
- **Attachment download policy (#32 phase 1)**: `/v1/attachments/{sha256}`
  always emits `Content-Disposition: attachment` with both the legacy
  ASCII `filename=` and the RFC 5987 `filename*=UTF-8''…` form, so the
  browser is forced into a download (never inline render — the XSS sink
  in stored HTML/SVG blobs). MIME types in `_INLINE_RISKY_MIMES`
  (`text/html`, `application/xhtml+xml`, `image/svg+xml`, `text/xml`,
  `application/xml`) are clamped to `application/octet-stream` on the
  wire as defense in depth (the DB row is untouched). These invariants
  apply to **every** response — full GET, 206 Partial Content, *and*
  416 — so a proxy or client can never be tricked into rendering a
  ranged slice inline.
- **Range support (#54, phase 2 of #32)**: `/v1/attachments/{sha256}`
  advertises `Accept-Ranges: bytes` and honours `Range: bytes=…` per
  RFC 9110 §14.1. Parsing lives in
  [`src/localmail/api/range_requests.py`](../../src/localmail/api/range_requests.py)
  as a pure module (no IO, no FastAPI) so it's reusable by future
  transports (MCP, etc.). Contract:
    - Single closed range (`bytes=0-9`), open-ended (`bytes=10-`), and
      suffix (`bytes=-10`) → 206 with `Content-Range: bytes start-end/total`.
    - End past EOF is **clamped** to `size - 1` (RFC 9110 §14.1.2).
    - Start past EOF or suffix-of-0 → 416 with `Content-Range: bytes */N`.
    - Unparseable Range headers fall through to 200 full-response (RFC
      permissive branch — servers MAY ignore unsupported syntax).
    - Multi-range (`bytes=0-9,20-29`) also falls through to 200 — we
      don't emit `multipart/byteranges`; single-range covers PDF/video
      seek and connection-resume, which is all the GUI needs.
  Streaming uses `.seek(start)` + bounded chunked `read()` (never slurps
  the whole blob into memory) and still goes through `open_attachment_bytes`,
  so the per-user ACL applies to ranged requests too.
- **Short-read detection (#58)**: both `_stream_full` and `_stream_range`
  in [`src/localmail/serve/routes/attachments.py`](../../src/localmail/serve/routes/attachments.py)
  count bytes actually yielded and call `_log_truncation()` (WARNING on
  the `localmail.serve` logger, message
  `attachment stream truncated: sha256=… expected=… sent=…`) when the
  on-disk blob runs out before the DB-recorded `attachment_blobs.size_bytes`
  (or, on the 206 path, before the requested slice length). Headers are
  already flushed at that point, so the response is short and the client
  sees a stalled / prematurely-closed connection — the log is the only
  ops signal. Don't try to "patch up" the wire here. If a downstream
  consumer ever needs a pre-stream sanity check, add a `stat()` gate
  before the headers go out; the issue body for #58 explicitly scoped
  that out as not necessary. (The streamers live in
  `serve/routes/blob_response.py` since slice D; the path above is
  historical.)
- **The other stream failures are logged too, and the open comes last
  (#386).** Both streamers go through one `_stream_slice`, which never
  reads past its slice — so a file *longer* than `size_bytes` is cut at the
  size and logged as `attachment stream overran`, where it used to overrun
  `Content-Length` and make h11 abort with no localmail line. An `OSError`
  mid-read is logged at ERROR (`attachment stream read failed`, with the
  bytes sent) and re-raised. The trailing one-byte overrun probe is the
  exception: it runs after the whole body is sent, so an error there is
  logged (`overrun probe failed`) and **not** re-raised — re-raising drops a
  download that succeeded. Every line names `sha256=…`, and on the index
  route `message_id=… index=…` too (`blob_response(log_context=…)`), since
  one blob is shared by many messages. Both routes call
  `_open_blob_file_at` **after** the `with pool.connection()` block: the
  sha route used to open before `get_attachment_filename`, so a DB error
  there (or the commit on exit) dropped the handle unclosed until GC. Still
  after `not_modified`, so the #62 spies are unaffected. `mime_type` is
  typed `str | None` on the three blob-row accessors, matching the
  nullable column.
- **Conditional GET — ETag / If-None-Match / If-Range (#59)**: the
  attachment route advertises a **strong** ETag of `"<sha256-hex>"` on
  every 200 / 206 / 416 response — content-addressable URLs make the
  ETag canonically strong and immutable, so it can be cached
  indefinitely. Parsing lives in
  [`src/localmail/api/conditional.py`](../../src/localmail/api/conditional.py)
  as a pure module (no IO, no FastAPI) for the same reason
  `range_requests.py` is — future transports (MCP, etc.) reuse it.
  Comparison rules per RFC 9110:
    - `If-None-Match` (§13.1.2) uses **weak** compare. `*`, exact
      strong, and weak (`W/"…"`) variants of the current SHA all match
      → 304 Not Modified with **no body**, carrying only the `ETag`
      header (no Content-Disposition / Accept-Ranges / Content-Length
      — §15.4.5 representation-metadata rules). Evaluated **before**
      Range, so a 304 never degrades to 206 even when both headers
      are present.
    - `If-Range` (§13.1.5) uses **strong** compare. On match, the
      Range proceeds and a 206 is served as today. On mismatch (weak
      tag, HTTP-date, garbage, or simply the wrong SHA) the Range is
      **ignored** and a full 200 is served — never stitch a resumed
      download onto a stale prefix.
    - `If-Range` without `Range` is a no-op (RFC 9110 forbids it; we
      tolerate it gracefully).
  Note that the ETag is `"<sha>"` quoted — `etag_for_sha256` returns
  exactly that; don't double-quote. The pure helpers are
  intentionally generic over `etag` so non-SHA streaming endpoints
  could reuse them.
- **304 short-circuit skips file-open + filename lookup (#62)**: the
  `stream_blob` route uses a cheap two-step probe before deciding to
  serve a body. First `get_attachment_blob_info` (DB-only: ACL +
  `attachment_blobs` row → `(mime, size, path)`, no `Path.exists()`,
  no JSONB filename scan). Then `if_none_match_satisfies` → if it
  fires, return 304 and never call `open_attachment_bytes` /
  `get_attachment_filename`. Only the body-carrying path pays for the
  file open and the JSONB scan that picks the per-message original
  filename. **The probe runs the same ACL check as
  `open_attachment_bytes`**, so a caller without a grant still sees
  404 — never 304 — even when their `If-None-Match` would otherwise
  satisfy. Tested by
  [`test_serve_attachments_conditional.py::test_304_does_not_call_open_attachment_bytes_or_filename`](../../tests/test_serve_attachments_conditional.py)
  (spy-on-imports asserts zero invocations) and
  [`test_304_acl_denied_returns_404_not_304`](../../tests/test_serve_attachments_conditional.py)
  (no grant → 404 even with matching If-None-Match). When adding any
  new conditional-GET endpoint, follow the same probe → conditional
  → expensive-IO ordering; never put the expensive call before the
  precondition check.
- **200/206 body path reuses the probe's row (#64, #67)**: the route
  uses the ACL-cleared `(mime, size, path)` tuple from
  `get_attachment_blob_info` directly. The file open goes through the
  module-private `_open_blob_file_at(path, sha256_hex)` helper in
  `api/attachments.py`, which does only `Path.exists()` + `Path.open('rb')`
  and has no `conn` parameter at all — so the ACL check cannot be
  forgotten "by accident". End-to-end on a 200 there is exactly one
  `_caller_can_read_blob` call and one `attachment_blobs` SELECT
  (the probe's), enforced by
  [`test_200_runs_exactly_one_acl_check`](../../tests/test_serve_attachments_conditional.py).
  `_open_blob_file_at` raises `NotFound` if the file is missing so a
  blob deleted between probe and open surfaces cleanly rather than
  as a mid-stream `FileNotFoundError`. `get_attachment_filename`
  remains a separate JSONB scan — same predicate shape, different
  query — and is out of scope for the #64 ACL-collapse acceptance.
  All three blob-row accessors (`get_attachment_metadata`,
  `get_attachment_blob_info`, `open_attachment_bytes`) share a single
  private `_lookup_blob_row` helper (#65). `open_attachment_bytes`
  itself is safe-by-default — it always runs the ACL EXISTS predicate
  and has no `prefetched=` kwarg (#67 removed the prior footgun).
- **ID typing (#33)**: every entity ID is a **string on the wire** in
  both directions — response bodies emit `str(id)` and path/query
  parameters accept digit-strings only. `localmail.api.ids.parse_int_id`
  is the single boundary cast: route handlers call it on `account_id` /
  `message_id` / `since` cursor and surface a uniform `400
  /problems/validation-failed` on non-digit input (including `+`/`-`,
  whitespace, decimals, hex prefixes, Unicode digits). The api/ layer
  still takes `int`, so the cast happens exactly once per request. When
  adding a new ID-bearing endpoint or MCP tool, declare the parameter
  as `str` and call `parse_int_id(...)`; never accept `int` directly
  from the wire, and never bypass the helper.
- **Message headers are served per occurrence, in wire order (#379).** `?headers=full`
  emitted the `messages.headers` JSONB verbatim, which groups by wire spelling:
  order across names is lost (89.1% of 2,746 **sampled** messages carry a
  repeated name), case variants split into separate keys (5.1% of the same
  sample), and the values are frozen at sync time (11.6% of 900 sampled disagree
  with a fresh parse — whitespace only, all of it). Those three are samples; the
  read-ceiling figure below is a census, and the denominators are kept because
  a later reader will otherwise re-cite them as archive-wide. The
  rule is the pure [src/localmail/header_block.py](../../src/localmail/header_block.py):
  one sequence of `HeaderEntry`, of which `full` is `group_entries(...)` and
  `list` is `entries_to_wire(...)`, so **the two modes cannot disagree** —
  `parser._headers_dict` is that grouping too, which keeps the stored column and
  the wire on **one rule**. That is a claim about the rule, not about the values:
  the column is a sync-time snapshot and is exactly what the 11.6% measures, so
  do not read it as "the two agree". Read as a bounded `raw_bytes` prefix
  (`HEADER_BLOCK_READ_BYTES`, 64 KiB; 0 of 129,590 live messages need more,
  p95 is 8.7 KB) because that column carries the attachments (p99 2.6 MB, max
  35 MB); a block that does not end inside it is **re-read in full with a
  WARNING**, never silently truncated. **The ceiling and the judge are one
  rule**: `PREFIX_READ_BYTES` is the ceiling plus one and `prefix_is_truncated`
  reads that same byte, so the SQL cannot ask for a length the caller then
  misjudges — written apart, a block that exactly fills the ceiling reads as
  complete. The re-read calls the **total** `header_block_of_whole`, so there is
  no None branch to invent a `b""` fallback for; an empty block would serve an
  empty header list, indistinguishable from a message that genuinely has none.
  An unknown mode is a **400** naming the
  three (it used to be a silent compact, indistinguishable from an old server
  ignoring `list`), refused ahead of the empty-ACL short-circuit so it is never
  disguised as a 404. **`api_minor` is 1** — its first move — because an old
  server cannot refuse the new mode. **The detail row is read with `dict_row`**,
  not positionally: the SELECT's shape is conditional on the mode, so an index
  would have to agree with a column list two branches away (#119/#123 made the
  same call).
  - **`messages.headers` is a sync-time snapshot, not a read path (#383).**
    The read path no longer touches it, so migration `0039` dropped its GIN
    index (`messages_headers_gin`, 355 MB on the Mac, more than the table's
    heap, maintained on every INSERT for no query). The column is kept on
    purpose: it is what the parser saw at sync time, which a re-parse of
    `raw_bytes` does not reproduce (the 11.6% above). Do not add a reader
    that treats it as current; parse `raw_bytes` (`header_block`). Pinned by
    `tests/test_messages_headers_snapshot.py`.
  - **Consequences filed, not fixed:** the per-occurrence broad catch moved
    onto the serving path still discards its exception, and now runs per
    request rather than once at sync (#382); and the `substring()` prefix
    read may not be cheap if `raw_bytes` is LZ4-compressed in TOAST, which is
    partly answered by #426's `date_local` timing (#384; see that entry).
  - **A lone surrogate in a header value is replaced, at the same seam as the
    NUL strip (#380).** The #314 fallback keeps a header's raw text, which for
    8-bit bytes is surrogate-escaped, and Starlette's `JSONResponse` raises
    `UnicodeEncodeError` on it — a 500 after the handler succeeded. The
    sync-time JSONB insert rejected the same value (Postgres: "Unicode low
    surrogate must follow a high surrogate"), so until this fix such a
    message was a **poison pill**, and #379 had moved the serving guarantee
    off the database onto `header_block`.
    - **The fallback decodes the escaped bytes as UTF-8 with `"replace"`**
      (`header_block._decode_raw`), exactly as `email.utils._sanitize` does on
      the success path, then every value passes `pgtext.replace_surrogates` as
      a backstop. **Replacing each escaped byte was the first cut and review
      caught it**: raw UTF-8 (`caf\xc3\xa9`, RFC 6532's common case) came out
      `caf��` where the success path says `café`, and a truncated sequence
      got one U+FFFD per byte instead of one per sequence. The two agree only
      on bytes that are invalid one by one, which is all the first test used.
    - **It changes sync, not only serving.** `parser._headers_dict` is the
      same walk, so such a message is now stored, U+FFFD and all, in
      `messages.headers`, and an existing `failed_messages` row of that
      cause succeeds on `retry-failed` (the Mac archive had none). Pinned at
      `process_one_message` (`tests/test_sync_header_fallback.py`), through
      both HTTP modes and the MCP serializer
      (`tests/test_header_fallback_wire.py`), all by raising at the policy
      seam, since 3.13 parses the forms 3.12 chokes on.
  - **Two invariants here change no answer, so they are pinned structurally**
    (both mutations survived the whole suite when found). A `truncated=True`
    prefix that still holds the separator must be served *from it* — that is
    every message over the ceiling, i.e. every attachment-bearing one — or each
    such request pays a full `raw_bytes` re-read under a WARNING that states the
    opposite of the truth. And the `substring(...)` bound is the only thing
    stopping a 35 MB column being pulled on a header fetch; dropping it changes
    no response, so `test_the_header_read_is_bounded_and_only_paid_when_headers_are_wanted`
    asserts the statement the cursor is given, with `compact` as the control.
- **Attachments are addressable by position (kastellan slice D).** Design:
  [docs/superpowers/specs/2026-09-17-message-attachment-index-design.md](../../docs/superpowers/specs/2026-09-17-message-attachment-index-design.md).
  `GET /v1/messages/{id}/attachments/{index}[/text]`; `api_minor` is **2**.
  The resolver (`api.attachments.resolve_message_attachment`) reads
  `m.attachments -> %s::int` under the **message** ACL. Two index values never
  reach that query, both measured: a **negative** index is refused (Postgres `->`
  indexes from the end, so `-> -1` is the *last* entry — `parse_int_id` refuses
  it on the wire, and the accessor refuses it again for library callers), and
  one past **`MAX_JSONB_INDEX`** (int4) is a 404 decided without a query
  (the shipped SQL casts with `%s::int`, so an oversized index raises
  `NumericValueOutOfRange: integer out of range`, a 500; the uncast form
  would instead raise `jsonb -> bigint does not exist` — either way a 500).
  - **The only behavioural difference from the sha route is the name.** The
    `Content-Disposition` carries the resolved entry's own filename. Measured:
    888 in-message `(message, sha)` groups carry one blob under two names, and
    1,109 blobs carry several names across messages; `get_attachment_filename`
    picks the earliest carrier, so the sha route is wrong for the rest.
  - **The streaming rules live in `serve/routes/blob_response.py`**, shared by
    both routes. **The file open stays at each call site**, after
    `not_modified`: the #62 tests spy on each route module's
    `_open_blob_file_at`, and an open moved into the helper would make every
    `calls == []` pass whether or not a file was opened. Each
    `_open_blob_file_at` spy has a positive control proving it intercepts;
    the sha route's `get_attachment_filename` spy does not.
  - **Text is paged by character** through the pure
    [src/localmail/text_window.py](../../src/localmail/text_window.py), on both text
    routes. `next_offset` is server-computed because JS `.length` counts UTF-16
    units — 8 of 9,303 live extractions contain astral characters. Offsets and
    limits are clamped at `MAX_TEXT_CHARS` (2³⁰) because `substring()` takes
    int4; the clamp changes no answer. **A window is not cheaper in the database**:
    the text is TOAST-compressed (the 2.1 MB maximum is stored as 388 KB), so
    every window decompresses all of it — 3 ms first page, 8 ms last, against
    2 ms for the whole. Paging buys response size, not DB time.
  - **MCP is untouched**: `get_attachment_text` keeps its signature and
    delegates to `get_attachment_text_page(…, window=TextWindow())`. Pinned
    against a silent cap by a 300,000-character text — every other fixture
    is shorter than any plausible page size.
  - **`TextPage` refuses a page that does not advance.** Clients loop on
    `next_offset`, so `__post_init__` checks it against `offset +
    len(text)` and `total`, and that it moves. It can only fail if
    Postgres' `length()` and Python's `len()` stop counting the same thing;
    a loud 500 then beats every paging client spinning (`QueueCounts`'
    reasoning).
  - **A malformed stored entry is the shared 404, and one WARNING.** The
    column has no CHECK, so the resolver refuses a non-object entry, a
    non-string or malformed `sha256` (a number used to be a **500**:
    `_parse_sha256_hex` worded its refusal with `len()`), and serves a
    non-string `filename` as no name. The wire cannot tell these from a
    missing message, by design; the log can. A short array stays silent.
    The stored hash is lowercased so the ETag matches the sha route's.
  - **Review fixes that reach both routes**: `_open_blob_file_at` no longer
    puts the blob's filesystem path in the 404 detail (it is logged instead)
    and catches `FileNotFoundError` on the open itself, so a file deleted
    between probe and open is a 404, not a 500; a NULL `mime_type` is served
    as `application/octet-stream` rather than raising on `.lower()`; and
    `parse_int_id` maps Python's 4300-digit `int()` limit to a 400.
- **Search hits can be projected and their snippet sized (kastellan slice E).**
  Design:
  [docs/superpowers/specs/2026-09-19-search-hit-projection-design.md](../../docs/superpowers/specs/2026-09-19-search-hit-projection-design.md).
  `POST /v1/search` takes `fields` (each hit gets exactly the named keys) and
  `snippet_chars` (window width, `1..search.snippet_max_chars`, default cap
  1000). `api_minor` is **3**. The rules are the pure
  [src/localmail/api/search_projection.py](../../src/localmail/api/search_projection.py).
  - **`HIT_FIELDS` is pinned equal to `_to_api_result`'s keys plus `snippet`**
    (plus `OPT_IN_FIELDS` since #426, of which `snippet` is one).
    A hit key added later cannot go missing from the projection, and no name
    can be permitted that the hit never carries.
  - **`snippet` is selectable only.** The default response stays
    byte-identical, which is why `snippet_html` keeps its misleading name.
    (**Since #493** a default hit also carries `from_me`.)
  - **The width is per page, not per pool.** `_build_results` builds snippets
    from the full cached source text, so a continuation takes its own width
    with no re-retrieval. `_build_results`' `snippet_width` is keyword-only
    **with no default**, so omitting it is a `TypeError`: *a default* would
    let a call site forget it and silently serve the configured width to a
    caller who asked for another. Pinned by a signature test — every call
    site passes it today, so a default would otherwise leave the suite
    green.
  - **The cap is an argument, not a second rule (#390).** The *policy* split
    is real and stays: an operator's `snippet_max_chars` bounds what a
    **network** caller may ask for, while `make_snippet` is correct for any
    positive width, so a library caller asking for a 5,000-character window
    is not doing anything wrong. What was wrong is that slice E expressed
    that by hand-writing the **type check and the floor twice**, once per
    layer, in two wordings — so `"10"` earned a different sentence at each
    end, and a decision to accept (say) an integral `float` could land at one
    layer and silently not at the other. The rule is now the pure
    [src/localmail/search/snippet_width.py](../../src/localmail/search/snippet_width.py)`::snippet_width_error`,
    which takes the cap as `max_chars`, **keyword-only with no default**:
    `None` means uncapped, which is the *permissive* reading, so it must be
    written rather than arrived at by forgetting the argument (#234's shape).
    `run_search` passes `searcher.config.snippet_max_chars`;
    `Searcher._snippet_width` passes `None`.
    - **It lives under `search/`, not beside its api consumer**, because
      `search/` must not import `api/` — that would be the first `search →
      api` edge in the tree, and the Searcher is the layer with no cap.
      `api/search_projection.py` rules on `fields` only now.
    - **No wire behaviour changed**: the capped branch emits the same two
      sentences the api boundary always did. The *Searcher's* wording moved
      (`"must be a positive integer"` → the shared type/floor pair), which
      is the one behaviour change #390 sanctions. **Asserted literally**,
      because that is the claim: rewriting the capped sentence used to leave
      154 tests passing, the route-level refusals asserting only loose
      needles (`"snippet_chars"`, `"1000"`) that survive any rewording.
    - **Only the *type* refusal is worded once.** The **floor** refusal
      differs by layer on purpose — a capped caller is told the range, an
      uncapped one only the floor, since naming a ceiling they do not have
      sends them to a limit that does not apply — and
      `test_the_uncapped_floor_refusal_does_not_invent_a_ceiling` requires
      it. Out-of-range does not reach a library caller at all. Three
      docstrings claimed "an identical mistake cannot earn two wordings",
      which `snippet_chars=0` falsifies; they say *type* now.
    - **Bound by differential tests at both ends, plus a structural one.**
      `tests/test_snippet_width.py` drives `run_search`'s gate and
      `Searcher._snippet_width` and requires each to refuse exactly what the
      rule refuses, with the rule's own message — the
      `ALLOWLISTED_WHERE_SQL` ↔ `is_allowlisted` arrangement. `None` is the
      one value both layers may disagree about, and they disagree for the
      same reason: it means *unstated* at the call site, so it never reaches
      the rule.
    - **The structural pin reads the AST, and its first cut had two holes** —
      each found by mutation, not by reading, which is the point. It grepped
      two message literals across `api/search_projection.py` and
      `searcher.py`: it scanned the module #390 moved the rule **out of**
      and *not* `api/search.py`, which now holds the capped gate, so an
      identically-worded copy at the real boundary passed it; and its
      forbidden set held the two *type* wordings and **neither floor**
      wording, so a verbatim third copy of the floor rule passed it too.
      Both survived the whole suite. The rule is now
      [tests/_snippet_width_rules.py](../../tests/_snippet_width_rules.py)`::snippet_width_duplication_error`,
      which reads the *shape* a copy must take — an `isinstance` test or an
      ordering comparison touching a snippet-named value — across all four
      consumers, and **reports a consumer it was not handed** rather than
      silently scanning less than it claims. Ordering only: `is not None` is
      how both gates spell "unstated". Either side of the comparison counts
      — `n > cfg.snippet_max_chars` is the same hand-written cap as
      `snippet_chars < 1`, and requiring a literal opposite missed it. AST
      rather than text for `_mentions_version_option`'s reason: every one of
      those modules explains #390 in its own prose.
  - **`snippet_chars` is typed `Any` on the wire, not `int` (nor `int | bool`,
    nor `ge`/`le`).** A bare `int` field lets pydantic's lax coercion silently
    turn a JSON `"5"` or `5.0` into the integer `5` — a 200 under a request
    that never named an integer — and a genuinely non-numeric value (`1.5`,
    `"abc"`) got pydantic's own 422 with an array `detail`, never the pure
    rule's problem+json 400 (since #370 the route class makes that a 400
    too, but naming a location rather than the rule — and it cannot help the
    coercion half, which never fails). `int | bool` fixed only the `bool` half (a
    JSON `true` used to coerce to `1`). `Any` reaches every JSON value into
    `snippet_width_error` unmodified, so that pure rule is the one authority:
    bool, non-int, and out-of-range are all its call. The *type* refusal is
    worded once for the wire and for library callers alike; the floor's is
    not, and out-of-range does not reach a library caller at all (see the
    bullet above). **`null` is "unstated", not "anything else"**: the gate is
    `if snippet_chars is not None`, matching `query`/`sort`/`cursor`/`fields`,
    and the shipped field description promised a 400 it does not give — it
    names the default now.
  - **`project_hit` re-checks its precondition by calling the gate's rule,
    not by paraphrasing it (#392).** It documented "``fields`` must already
    have passed ``fields_error``" and then enforced a hand-written **subset**
    of that judgement — names outside `HIT_FIELDS`, and nothing else. So an
    **empty** `fields`, the one shape `fields_error` explicitly calls *"a
    caller bug, not a request"*, passed through and returned hits carrying no
    keys at all, silently; and with several unknown names the `KeyError`
    named an arbitrary one, the guard iterating a `set`. Unreachable from the
    wire (`run_search` gates first, and `project_hit` has one caller), which
    is why it is a totality fix rather than a live defect — but the gate and
    the use are ~250 lines apart in one function with nothing between them
    carrying the fact of validation, which is the whole reason the
    precondition is written down. It delegates now and raises `ValueError`
    with the rule's own message. A validated `HitFields` newtype was
    **rejected**: the gap a newtype closes is a second call site forgetting
    to validate, and `project_hit` never leaves `run_search`'s frame — the
    repo reaches for by-construction types when a value *crosses* something
    (`KeysetCursor.walk`, `FiniteScores`, `ExtractedText`), and none of those
    conditions hold here.
    - **`fields` is materialised once, and the first cut of the fix was not.**
      It read `list(fields)` for the delegated check and `set(fields)` for the
      projection — two traversals, so a one-shot iterable is drained by the
      first, the second sees nothing, and the comprehension returns a hit with
      **no keys**: verbatim the outcome #392 exists to end, reintroduced by
      #392's own fix for a different input shape. The guard it replaced was
      single-traversal *by accident* (it read `set(fields)` first and iterated
      that), which is why nothing caught it. Not wire-reachable — `run_search`
      passes the pydantic `list[str]` and the parameter is `Sequence[str]` —
      but **CI runs no mypy step**, so that annotation gates nothing, exactly
      as this file already records for ruff. Pinned now; nothing in the suite
      passed a non-re-iterable before.
    - **The cost is `O(len(fields) × len(HIT_FIELDS))` per hit, not
      `O(len(HIT_FIELDS))`** — the docstring's own argument for why the
      delegation is affordable was the part that did not hold. `fields_error`
      walks the caller's list twice and tests membership against a **tuple**,
      and `len(fields)` is unbounded on the wire: no `max_length`, and
      duplicates are accepted by design, so every value is *valid* and the
      gate never trips. Measured, 200 hits: 20,000 names cost **212 ms**
      against `main`'s 27.7 ms. The exposure is **pre-existing** and ~8×
      amplified, fails slow rather than wrong, and capping the wire field is
      a contract change — **#394**, deliberately not folded into #390–#392.
    - **#394 capped it in `fields_error`, not on the wire field.**
      `MAX_FIELDS = 48` (4 × the 12 hit fields there were then — 15 since
      #426, and the cap deliberately did not move — written as a literal so
      adding a hit field does not silently move a documented limit), judged
      **before** any element is read so the gate's own cost is bounded, and
      membership is a `frozenset`. Not `Field(max_length=…)`: pydantic
      answered that with a 422 array `detail` (a 400 naming only a location
      since #370), where the rule answers problem+json naming the cap — and it sits ahead of the empty-ACL
      short-circuit with the rest of `fields_error`. Duplicates stay
      accepted. `api_minor` stays 3: only a list no honest caller sends
      changes answer. Hoisting the per-hit re-check out of `project_hit`
      was the other option and was rejected — it reopens #392.
  - **Both are gated ahead of the empty-ACL short-circuit** (#348's rule), and
    pinned from a grant-nothing caller.
  - **The date walk emits no snippet** (`_date_keyset_search`), so
    `snippet_chars` sizes nothing there. Giving it snippets is out of scope.
    The caller can still tell: `sort_applied == "date"` ⟺ the date walk ran
    ⟺ `snippet` is `""`, on every path. (**Corrected by #475**: a text
    walk's hit found only through an attachment now carries a snippet,
    sized by `snippet_chars`; every other date-walk hit still has none.)
  - **HTTP only — the MCP `search` tool takes neither.** `api_minor` is a
    server-wide advertisement, so an agent reading `3` and naming `fields`
    over `/mcp` has it **silently dropped**: FastMCP's `ArgModelBase` sets no
    `extra` and there is no per-tool hook (#368). Widening the MCP tool is
    its own slice; until then the version counter over-promises on that
    transport. (**Corrected by #368's fix**: refused by name now, not dropped;
    see `docs/dev/mcp.md`.)
  - **`snippet_width_chars` is floored at 1**, beside `snippet_max_chars`'s
    own `ge=1`. `_snippet_width` returns the configured width *unchecked*
    whenever a caller states nothing, so a non-positive default empties every
    snippet archive-wide — and negative is worse, since `make_snippet`'s
    no-match branch is `chunk_text[:width]`, which returns nearly the whole
    chunk. The relative rule (`max >= width`) does not cover it: `1000 >= 0`
    passes. A caller naming that same width explicitly gets a 400, which is
    the asymmetry the floor removes.
- **Browse & search pagination (PR #70)**:
  - `GET /v1/messages` is the canonical keyset browse endpoint, ordered
    `COALESCE(internal_date, date_sent) DESC NULLS LAST, id DESC` with
    an opaque `next_cursor` (URL-safe base64; `localmail.api.browse_cursor`).
    The GUI's initial mail-list load goes here, not `/v1/changes`.
  - `GET /v1/search` returns one of **two cursor flavours**, distinguished
    by prefix on the wire:
      - `"<token>:<page>"` — pool cursor for the hybrid retrieval pool,
        i.e. `sort=rank` with non-blank free text. Driven by
        `Searcher.continue_page` / `Searcher.grow_pool`. The route doubles
        `candidates_per_arm` up to `search.candidates_per_arm_max` (default
        800) when the page would advance past the cached pool; once the
        ceiling is hit `next_cursor` flips to `null`. **Correction:** this
        used to also read "and for `sort=date` with an empty query" — that
        was already stale when written. An empty query takes the keyset
        branch below regardless of `sort` and mints no pool cursor; see the
        `_date_sort_key` bullet under **`sort_order`** below for why that
        branch structurally cannot build one.
      - `"K|<base64>"` descending, `"KA|<base64>"` ascending — **and, since
        #326, `"KT|"` / `"KAT|"` for the same two directions when the walk
        carries free text**; the four are the `(direction, walk)` product
        and `api/search_cursor.py::_KEYSET_PREFIXES` is the table (annotated
        here in place, per the house convention, because this is the entry a
        reader hits first). Keyset
        cursor served by `Searcher._date_keyset_search` (one method now;
        formerly two near-identical ones, `_lexical_date_search` and the
        unpaginated `_list_recent_messages` — see **`sort_order`** below).
        It handles `sort=date` with any query and, regardless of `sort`,
        any blank query. With free text it matches the same FTS column as
        retrieval Arm 1 (`fts_v2 @@` the shared `build_lexical_tsquery`, i.e.
        `websearch_to_tsquery` since #419; since #426 both also match the
        attachment file names, `OR`-ed), so
        recall is identical to the lexical case; with none it walks the
        whole (filtered) archive date-ordered. No pool cap; unbounded
        scroll. Route dispatches on the prefix, which also carries the
        walk's direction.
  - **The cursor decides the continuation mode; a stated `sort` may not
    contradict it (#308).** `sort` defaulted to `"rank"` on the wire and was
    resolved to that default before the cursor could bear on the ordering —
    the cursor *was* read (`is_keyset_cursor` dispatched on it and the keyset
    was decoded and passed), it just lost. The Searcher
    picks its retrieval branch from `(sort, free_text)`, reading
    `keyset_cursor` in the lexical-date branch and nowhere else. So paging a
    `sort=date` search the documented way (`docs/mcp-usage.md`: "call the tool
    again with that value in `cursor`") dropped the cursor in silence and
    returned **page 1 of a rank-ordered hybrid search**, which looks like a
    continuation until the results repeat. Reported by an agent paging over
    MCP; the round trip is pinned end-to-end by
    `test_api_search_cursor_mode.py::test_paging_a_date_sorted_search_with_the_cursor_alone_advances`
    (it fails `['1','2','3'] == ['4','5','6']` against the pre-fix source).
    - The rule is the pure
      [src/localmail/api/search_cursor.py](../../src/localmail/api/search_cursor.py)`::resolve_cursor_plan`
      (renamed from `resolve_cursor_mode` when `sort_order` landed — see
      below — the rule it names is unchanged)
      — kept in the codec module so minting, matching, and *interpreting* stay
      together, the `blob_temps.py` / `sweep_pacing.py` call.
    - **`sort` is null-by-default on every transport**, so "omitted" is
      distinguishable from "asked for". An unstated sort must not out-vote the
      cursor; a *stated* one the cursor cannot serve is a **400**, because both
      other answers are silent — coercing ignores the caller, honouring drops
      the cursor. `DEFAULT_SORT` applies only when there is no cursor to
      inherit an ordering from.
    - **The MCP tool's own `sort="rank"` default was the half that mattered**
      and is easy to miss: `mcp/server.py` restates every parameter for the
      agent-facing schema, so fixing `run_search` alone would have left agents
      sending `"rank"` on their own behalf — turning the silent restart into a
      400 for the exact call the docs prescribe. Pinned by
      `test_mcp_server_build.py::test_search_declares_no_sort_default_of_its_own`,
      which reads the default off the published `inputSchema`.
    - **A keyset cursor with no `query` is rejected too.** That walk rebuilds
      its FTS predicate from the re-sent query; with none the Searcher answers
      from its empty-query recent-mail branch instead — the same restart, one
      branch over.
      - **"No query" is measured on `parse_query(free_text).free_text`, not on
        the request field** (review follow-up). `parse_query` lifts every
        filter operator out of the free text, so `subject:invoice` is
        non-blank as a request field and blank by the time the lexical branch
        tests it — the api gate admitted it as a keyset continuation, the
        branch declined the cursor, and the Searcher's guard fired **as a
        500**: a caller error rendered as an operator traceback, on the exact
        input class the gate exists to catch, under the adjacent invariant
        that a cursor problem is "409, never a 500". Two predicates for one
        rule is what allowed it; they ask the same question now. Composing
        the filters in first would change nothing — the tokens it adds are
        operators, which parse straight back out — and that equivalence is
        pinned, so the cheaper bare-text parse is what runs.
      - **The guard's exception is `KeysetCursorUnusable`, a named
        `ValueError` subclass**, and the keyset branch maps it to a 400 as a
        backstop. A subclass rather than the bare class because catching
        `ValueError` at that boundary would also catch what psycopg,
        `datetime` and the embedding backends raise — relabelling a real
        outage as a cursor problem and sending the caller to re-send a
        blameless query. With both predicates unified the catch is
        unreachable; it is there so a future divergence costs a 400 rather
        than a 500.
    - **Validation precedes the empty-ACL short-circuit.** That branch answers
      with an empty page, byte-identical to "you have reached the end of your
      results" — so a grant-nothing caller was told a contradictory request had
      succeeded and was complete. `resolve_cursor_plan` is pure and touches no
      cache, so it runs first; `_check_pool_sort`'s cache probe stays inside
      the pool branch, after the ACL check.
    - **The pool kind is checked against the pool, not against an invariant.**
      Pool cursors are only minted on the hybrid branch, which is unreachable
      with `sort="date"` — but encoding "pool ⟹ rank" in the route makes a
      future dispatch change silently wrong, so `PoolMetadata` carries the
      `sort` its pool was built with (no default: an unstated one would read as
      `rank` for a pool that is not) and `_check_pool_sort` compares. The probe
      is skipped when the caller stated nothing — nothing to contradict, no
      cache lookup spent.
      - **The *read* is `entry["sort"]`, not `entry.get("sort", "rank")`**
        (review follow-up). The defaultless field was undone one line below the
        comment forbidding it: the fallback made a date-built pool read as
        rank, which is what `_check_pool_sort` then makes a 400/200 call on —
        telling a caller who correctly asks for the pool's own sort that it is
        not the one they will get, and waving through the mismatch that is.
        A missing key is a bug in whichever `_cache.put` forgot it and belongs
        as a loud `KeyError` at the boundary that can still see it. All three
        readers (`get_pool_metadata`, `continue_page`, `grow_pool`) were
        brought over together, so the reporter cannot disagree with the two
        that serve the pages. Pinned by
        `test_pool_metadata_reports_the_sort_the_pool_was_actually_built_with`,
        which reaches past retrieval and puts a date pool in the cache — every
        other test of this field mocks it, so nothing exercised the real read.
      - **Since #328 the entry is a `PoolEntry`, so the forgotten key fails at
        the `put`, not the read.** The cache value was a `dict[str, Any]`
        written by hand-matched literals, so the loud `KeyError` above still
        surfaced in a *different* method, at continuation time. `PoolEntry`
        (`search/pool_entry.py`) is a frozen dataclass with **no defaults**,
        so a writer omitting a field is a `TypeError` where it writes;
        `grow_pool` rewrites it with `dataclasses.replace`. `PageCache` takes
        a keyword-only, defaultless `value_type` and refuses any other value
        at `put`, because CI runs no mypy (#285): a type hint alone would let
        a raw dict back in. Pinned per field by
        `tests/test_pool_entry.py::test_every_field_is_required`, plus the
        cache's refusal and the Searcher's wiring of it (each mutation-checked
        against its own test). The readers' `entry.get("sort", "rank")`
        mutation is no longer spellable, so its two `KeyError` pins were
        removed rather than ported.
        - **`PoolEntry.__post_init__` checks the two cross-field rules**
          (review of #454): `scores` parallel to `hydrated` (the readers'
          `zip(strict=True)`, moved to the writer) and #356's pair through
          `ordering_pair_error`, rankability derived from `parsed`. It is
          the fourth holder in `test_search_page_ordering_pair.py`. The
          signature pin `test_value_type_has_no_default` exists because a
          `value_type = object` default survived all 180 related tests, and
          `test_grow_pool_keeps_the_pool_s_sort_order` because a grow
          resetting `sort_order` did (every real pool is `desc`).
    - **`Searcher.search` raises on a `keyset_cursor` it will not read**,
      independently of the route: the drop is a property of the Searcher's own
      dispatch, and the CLI and library callers reach it without passing
      through `api/`. A named `ValueError`, not an `assert` (asserts vanish
      under `python -O` — `upsert_message`'s reasoning). The guard fires before
      any connection is opened, which its test asserts by handing the Searcher
      a pool that raises when touched.
    - **`sort=None` is resolved once, in `Searcher.search` (#312).**
      (**Corrected by #324**: "to `DEFAULT_SORT`, at the top" — it resolves
      through `sort_axes.resolve_sort`, which reads the query, so it happens
      immediately *after* `parse_query` rather than before it. Once, and in
      one place, which is the claim that matters here and is unchanged.)
      It used to be neither accepted nor rejected:
      it fell through the `== "date"` test into the hybrid branch, which is the
      right *ordering* by accident and the wrong *record* — the raw argument is
      what the pool is cached with, and `_check_pool_sort` reads that field
      back to decide a 400. A pool built by a `sort=None` caller reported its
      sort as `None`, so the very next paging request stating the sort it would
      actually be served was told the cursor continues a `None`-sorted search
      and rejected. Every read inside the function goes through
      `effective_sort`; a surviving raw read is the defect.
      - **`DEFAULT_SORT` lives beside the `SortMode` it ranges over**, and
        `api/search_cursor.py` imports it from there
        (**corrected**: this said `api/search.py`, which imports neither
        default — the module that resolves an unstated axis is the one that
        needs the constant, and that is `search_cursor.py`) —
        (**address corrected again by #323**: both moved out of
        `search/searcher.py` into
        [src/localmail/search/sort_axes.py](../../src/localmail/search/sort_axes.py),
        because `date_keyset.py` needs `SortOrder` at runtime and defining
        it twice is this same drift one level down. Co-location is
        unchanged — the two axes and their two defaults sit together — and
        `searcher.py` imports them, so `from localmail.search.searcher
        import SortMode` still resolves.)
        `api/search_cursor.py` can no longer define it, because two layers
        resolving "unstated" from two literals is the drift itself. The api
        layer still resolves it explicitly at its own boundary (pinned by
        `test_an_omitted_sort_still_means_rank_when_there_is_no_cursor`, which
        mocks the Searcher and so cannot see its resolution); that is not
        duplication now that both read the same constant.
      - **The signature is `SortMode | None = None`, not a removed default.**
        `allowed_account_ids` is keyword-only-with-no-default because no safe
        value exists for it (#234); a sort has one, so the fix is to make
        "unstated" mean it explicitly rather than to make it unspellable.
  - **Page-cache miss surfaces as HTTP 409 `/problems/search-cursor-expired`,
    never a 500.** TTL eviction, LRU eviction, and cross-user replay all
    take this path. The GUI re-runs the query without a cursor on 409 and
    appends past rows it already holds — keep this transparent recovery
    working when touching `serve/routes/search.py` or `api/search.py`.
    - **409 and 400 are different kinds, and the client must not treat them
      alike (#311).** A 409 is recoverable — the request was well formed and
      only the pool is gone. A 400 is *permanent for that cursor*: re-issuing
      the identical pair cannot succeed, so a client must retire the cursor.
      The GUI recovered from 409 only, leaving `cursor`/`hasMore` untouched on
      a 400 — and its `IntersectionObserver` re-fires `loadMore` on every
      scroll event while `hasMore` is true, so the fix #308 shipped turned a
      silent restart into a request loop behind an error banner.
      - The two rules are the pure
        [gui/src/lib/search_paging.ts](../../gui/src/lib/search_paging.ts) —
        `statedSort` (a request carrying a cursor states **no** sort, which is
        what `docs/mcp-usage.md` tells every other client) and
        `isCursorRejected` (any 400 from a paging request stops the scroll).
        Minting the request and interpreting its refusal live together for the
        reason `api/search_cursor.py` gives on the server side.
      - **Omitting the sort is the load-bearing half**: it makes the
        contradicting-sort 400 unreachable from the GUI rather than merely
        recoverable, since the store's `sort` is user-mutable while a cursor
        is live. The 409 recovery re-runs with **no** cursor, so it must keep
        stating the sort — mutation-pinned, because omitting it there silently
        flips a `sort=date` search back to rank.
      - **`loadMore` guards on `loading` as well as `loadingMore`.** A fresh
        search in flight has already bumped `#submitSeq`, so neither response
        discards the other and the page's rows are appended to a *different*
        query's results. `isCursorRejected` keys on the status alone and reuses
        `admin_error.httpStatusOf`; the message the user sees is the server's
        own problem+json `title: detail`, which `formatError` already renders —
        the wording stays server-side, as with `rewrite_note_code`.
  - **`reranker_enabled` defaults to `False`.** The cross-encoder is
    O(pool size) and the cursor's `grow_pool` doubles the pool on each
    miss (50 → 100 → … → 800). On CPU that overruns request timeouts.
    Operators on GPU opt back in via `[search] reranker_enabled = true`
    in `config.toml`. Don't quietly flip this default; the rerank fanout
    cost compounds with the pagination work.
  - **Known follow-ups (filed)**: #72 (`EXPLAIN ANALYZE` under the
    per-user ACL filter on `messages_recent_idx`). `grow_pool` on the
    `sort=rank` path can still surface duplicates when the cache is
    exhausted past pool 100 — covered by `sort=date` for the "show me
    everything" intent. (**Resolved by #426**: a grown pool leaves out every
    row already served — see the #426 entry.)
  - **Searcher public boundaries (#71)**: the api/ layer (and any
    future MCP layer) uses `searcher.get_pool_metadata(token, *,
    user_id)` and `searcher.config` — never reach into
    `searcher._cache` or `searcher._cfg`. The accessor's `user_id`
    scoping mirrors `continue_page` / `grow_pool` exactly. Tests in
    `tests/test_searcher_pool_metadata.py` enforce.
  - **The transports import the sort vocabulary; they do not restate it
    (#330).** The HTTP request model, `mcp/server.py` and `mcp/tools.py`
    each spelled `Literal["rank", "date"]` / `Literal["asc", "desc"]`, so
    a member added to `sort_axes.SortMode`/`SortOrder` reached neither
    published schema. They annotate with the aliases now, and the published
    schemas are byte-identical to before. `tests/test_sort_vocabulary.py`
    pins it twice:
    - **An AST rule** refuses any `Literal` outside `sort_axes.py` sharing
      **two or more** members with a vocabulary. Exact equality was the
      first cut, and review showed it blind to a copy left stale by a grown
      authority — which in `mcp/tools.py` nothing else sees, since
      `tool_search` publishes no schema. It resolves `Literal as L` aliases.
      Its negative control is built from `get_args`; hard-coded, it failed
      on the very growth #330 exists to allow.
    - **The published HTTP and MCP schemas** are compared with `get_args`,
      reading `const` as well as `enum`, which catches what the rule cannot
      see (a split `Literal["rank"] | Literal["date"]`, a plain `str`). The
      MCP half needs no database (an unopened pool).
    - **Not covered:** the GUI's TypeScript copies (they cannot import
      Python; `sort_display.asSortMode` degrades an unknown member) and the
      hand-written prose in `mcp/server.py`'s field descriptions.
    The issue's larger idea — `SortOrder` as a `str` Enum carrying its
    ORDER BY — was not done.
  - **`sort_order` is a second axis, orthogonal to `sort`, not a new
    `sort` member.** Design:
    [docs/superpowers/specs/2026-08-24-search-sort-order-design.md](../../docs/superpowers/specs/2026-08-24-search-sort-order-design.md);
    plan:
    [docs/superpowers/plans/2026-08-24-search-sort-order.md](../../docs/superpowers/plans/2026-08-24-search-sort-order.md).
    **Both carry corrections in place** — the spec prescribed the OR-form
    keyset predicate and called it the more index-friendly of the two, and
    both restate the refuted longest-first prefix rationale. They were
    unlinked from here, which is how that survived review; linking them is
    the house convention every other feature in this file follows.
    `POST /v1/search` and the MCP `search` tool accept
    `sort_order: "asc"|"desc"`, null-by-default like `sort`, resolved to
    `DEFAULT_SORT_ORDER = "desc"` once at the top of `Searcher.search` —
    the same one-authority-per-axis rule #312 established for `sort`.
    `DEFAULT_SORT_ORDER` lives beside `DEFAULT_SORT` in
    `search/sort_axes.py` (moved there from `search/searcher.py` by #323 —
    see the corrected note above);
    `api/search_cursor.py` imports it rather than restating `"desc"`
    (**corrected** from `api/search.py`, which imports neither default). Adding
    `date_asc`/`date_descending`-style members to `sort` instead was
    rejected: a third ordering criterion (relevance-then-date, sender,
    size) would double the enum again, and either `"date"` becomes an
    alias to carry forever or every current client breaks.
    - **`sort="rank"` + `sort_order="asc"` is a 400 — refused, not
      honoured, not silently ignored.** The rank path serves a **bounded
      candidate pool** (the top-K fused across the arms), so
      reversing it returns the least relevant *of the top hits*, not the
      least relevant mail in the archive — a result that looks meaningful
      and is an artifact of where the pool happened to stop.
      `sort_order="desc"` on `rank` is accepted (it's exactly what the
      rank path already serves); only `asc` is refused. Refusing rather
      than dropping it follows the rule this cluster keeps re-learning
      (#308, #312): a stated parameter the server will not honour is
      reported, never silently ignored. The guard fires **twice** —
      `api/search.py::run_search` raises `ValidationFailed` before any
      work starts (ahead of the empty-ACL short-circuit, for the same
      reason the cursor-mode guard is: that branch answers with an empty
      page, indistinguishable from "you've reached the end"), and
      `Searcher.search` raises its own named `SortOrderNotApplicable` (a
      `ValueError` subclass, not bare — so api/ can map exactly this to a
      400 without also catching what psycopg, `datetime`, and the
      embedding backends raise) before any connection is opened, since
      CLI and library callers reach the Searcher without passing through
      `api/`. Pinned by
      `tests/test_searcher_sort_order_guard.py::test_rank_with_ascending_order_is_refused_before_any_io`
      (asserts `pool.connection.assert_not_called()`) and
      `tests/test_api_search_sort_order.py::test_rank_with_ascending_is_refused_even_with_an_empty_acl`.
    - **The keyset cursor gained a second prefix, not a field on the
      payload.** `"K|<base64>"` keeps its existing meaning — descending —
      so no cursor already in flight changes meaning; `"KA|<base64>"` is
      ascending. Both share `api.browse_cursor`'s existing payload
      encoding, which `/v1/messages` also uses; encoding the direction
      inside that payload instead was rejected because it would have
      reached an endpoint this feature does not touch. **The two prefixes
      are disjoint by construction**: both end in the `|` terminator, so
      `"KA|…".startswith("K|")` is `False` and the converse is `False`
      too — no scan order can misclassify a cursor. (The implementation
      plan for this feature claimed the *opposite* — that a shortest-first
      scan would misclassify every ascending cursor as descending — which
      was simply wrong; do not propagate that reasoning here. The corrected
      version is the `#:` comment above `_KEYSET_PREFIXES` in
      `api/search_cursor.py` — **not** that module's docstring, which says
      nothing about disjointness, and **not**
      `tests/test_api_search_cursor_direction.py`, which asserts each
      prefix positively but pins no disjointness property. Both wrong
      pointers are corrected here; the refuted claim itself survives in
      the plan document, annotated in place. **Since #326 the property is
      asserted rather than only argued** —
      `test_api_search_cursor_walk.py::test_no_keyset_prefix_is_a_prefix_of_another`
      — so the comment is no longer the only record, though it remains the
      one that says *why*.) `resolve_cursor_mode` is
      renamed `resolve_cursor_plan`,
      returning `CursorPlan(mode, sort, sort_order)` — one function
      deciding both axes together rather than two functions each
      answering one, for the same reason the #308 follow-up defect
      happened in the first place: two predicates for one rule is what let
      the api gate and the retrieval branch disagree about what counted as
      a blank query.
      - **Since #327 it returns one type per mode** — `FreshPlan(sort,
        sort_order)`, `KeysetPlan(cursor)` (decoded; `sort`/`sort_order`
        are properties off the cursor) and `PoolPlan(cursor, stated_sort,
        stated_sort_order)` — and `run_search` is a `match` over them. The
        one class carried a resolved *default* ordering on pool mode, and
        the rank+asc refusal read it: a pool cursor paged with
        `sort_order="asc"` was refused for naming `sort='rank' (the
        default)` before the pool was consulted. A stated `asc` alone now
        reaches `_check_pool_sort` and is told the order the pool actually
        has (`this cursor continues a descending search`). A `PoolPlan` has
        no `sort` attribute, by design: only the cached pool knows.
        - **The rank+asc rule is one function, judged in the resolver**
          (review of #327): `sort_axes.sort_order_applicability_error(sort=,
          sort_order=, continuing_pool=)`, asked by `Searcher.search` and by
          `resolve_cursor_plan`'s fresh arm (the *resolved* pair) and pool
          arm (a *stated* pair only). The api copy had been hand-written, a
          prefix of the Searcher's. `continuing_pool` is keyword-only with
          no default and picks the remedy: "pass sort='date'" for a fresh
          request, "start a fresh sort='date' search" with a pool cursor,
          where sort='date' would contradict the pool and earn another 400.
          The fresh api message gained the Searcher's rationale sentence.
        - **A *stated* `sort="rank"` + `sort_order="asc"` on a pool cursor
          stays a 400 ahead of the empty-ACL short-circuit.** The first cut
          made it pool-judged, so a grant-nothing caller got a 200 empty
          page and an evicted pool a 409 for a pair no pool can hold (a
          fresh rank + asc is refused, so none is built). It is refused
          from the statement, with no cache probe.
        - **Wire consequences, all on edge paths:** a malformed **pool**
          cursor is a 400 ahead of the empty-ACL short-circuit (it was a
          200 for a grant-nothing caller; the keyset payload already was);
          `reject_pool_sort_mismatch`'s order half is reached end to end;
          and a stated `asc` with **no stated sort** on a pool cursor is
          left to the pool — a 200 empty page for a grant-nothing caller
          and a 409 for an evicted pool, where both were 400s. Deliberate:
          only the pool knows whether that `asc` contradicts it. Pinned in
          `tests/test_api_search_cursor_plan_types.py` and
          `tests/test_sort_axes.py`; the three refusal sites are each
          mutation-checked.
    - **Ascending SQL is `ASC NULLS FIRST, id ASC` — never `NULLS LAST` —
      and this is measured, not a style choice.** It is the exact reverse
      of `messages_recent_idx`'s `DESC NULLS LAST, id DESC`, so it is
      served by a backward index scan. **No migration, no new index.**
      Measured on the live 128,289-message archive: `ASC NULLS FIRST`
      plans as `Index Scan Backward` at **44 buffers** (0.83 ms); the
      `NULLS LAST` spelling of the same ascending order **full-sorts** at
      **33,372 buffers** (42 ms); and restricting to `IS NOT NULL` does
      **not** rescue the `NULLS LAST` form — that variant was measured
      too, and still full-sorts at 33,372 buffers (30 ms). Only the
      `NULLS FIRST` spelling matches the index. **Do not "normalise" this
      spelling to `NULLS LAST`.** Both directions' ORDER BY are written
      exactly once, in `searcher._DATE_ORDER_BY_SQL`, whose key type is
      `SortOrder` so mypy refuses a wrong literal — the dict lookup stays
      as the loud failure for the value mypy cannot see, since
      `_keyset_clause` tests `== "desc"` and would hand `"ASC"` the
      *ascending* predicate.
      - **The plan is pinned, not just measured**, by
        `tests/test_searcher_sort_order_plan.py`: it EXPLAINs the ORDER BY
        composed from that constant (never a copy) and requires
        `Index Scan Backward using messages_recent_idx` with no full Sort,
        across the blank-query, FTS-restricted and mid-keyset shapes,
        keeping the `NULLS LAST` spelling as the **negative control** — the
        role `--predicate-form pre75` plays in `run_browse_explain.py`, and
        what stops the assertion being tautological on the only
        date-ordered index the table has. The *functional* half was already
        covered (a `NULLS LAST` slip breaks the undated-first and reversal
        assertions), but the performance half — the whole basis of "no
        migration and no new index" — was not, and a slip there returns
        correct rows while full-sorting the archive on every page. It
        asserts the planner's **choice**, not merely eligibility: unlike
        `test_api_browse_plan.py` the ascending spelling wins at 300 rows
        with nothing hidden and `enable_seqscan` left on.
    - **The ORDER BY is only half the plan: the ascending keyset predicate
      is a row comparison, `ROW(expr, m.id) > ROW(%s, %s)`, never the
      OR-form.** This shipped as the OR-form and was caught in review of
      #322. The two are semantically identical — same rows, same order,
      and the OR-form *keeps* `Index Scan Backward` and adds no Sort, so
      every assertion the plan test then carried passed for it. What it
      loses is the range bound: the predicate plans as a per-tuple
      `Filter`, so each continuation page restarts at the head of the index
      and discards every preceding row. This is #75 exactly, on the search
      path, in newly written code — the entry #75 left in this file says
      *"Do NOT rewrite the predicate as the OR-form even though it's
      semantically equivalent — the planner does not optimize it."*
      Measured mid-walk on the live 128,306-message archive, page ~1250:
      **62.1 ms / 53,789 buffers / 64,001 rows removed by filter**, against
      **0.57 ms / 46 buffers** with `Index Cond` for the row comparison.
      Cost is linear in scroll depth (offset 1,000 → 1.5 ms; 10,000 → 12.7
      ms; 40,000 → 49.6 ms), so it is invisible on page 1 — **which is the
      only page the "no new index" measurements above cover.** Pinned by
      `test_the_ascending_keyset_predicate_composes_an_index_range_bound`,
      which requires an `Index Cond` naming the date expression and forbids
      a `Filter` naming it, with the OR-form kept as a **second** negative
      control beside the `NULLS LAST` one. Structural, not a timing: at
      fixture scale both forms are fast, and being invisible until
      production depth is the whole defect.
      - **Descending has it too now (#323, resolved).** The asymmetry was
        never in the *predicate* — both directions are row comparisons —
        but in the undated block. Ascending needs no `OR expr IS NULL`
        disjunct: under `NULLS FIRST` that block is behind the cursor and
        `ROW(NULL, id) > ROW(…)` is NULL, so those rows drop out on their
        own. Descending must *admit* the undated tail ahead of the cursor,
        which is what its `OR expr IS NULL` was for and what denied it the
        range bound. Re-measured on the live 128,324-message archive at the
        same depth: **70.383 ms / 54,230 buffers / 64,001 rows removed by
        filter** for the OR-form, against **0.040 ms / 48 buffers** with an
        `Index Cond`. The disjunct is gone; those rows arrive from a second
        **top-up statement in the same response**, which is the shape
        `api.browse.list_messages` has used for #75 since before this walk
        existed. Do not "restore symmetry" by putting the OR-form back on
        either side, and do not "fix" a short page by restoring the
        disjunct — that is the one edit both directions' tests are built to
        catch.
        - **The `ts is None` branches keep their shapes**, in both
          directions — but **they are not the same shape and do not plan
          alike**, and an earlier wording here claimed one mechanism for
          both. Measured, both halves of that were wrong. **Descending**
          (`expr IS NULL AND id < %s`) puts *both* conjuncts in the `Index
          Cond`; the `id` comparison is not residual, it is the index's
          second column. **Ascending** (`(expr IS NULL AND id > %s) OR expr
          IS NOT NULL`) must admit every dated row and so gets **no index
          bound at all** — it plans as a `Filter` over a backward index
          scan. That is still fine, and for the reason the old wording gave
          as a conclusion: what it discards is the undated rows already
          behind the cursor, so the residual is bounded by the size of the
          undated block rather than by archive size, and is only paid while
          the walk is inside that block. Splitting it into two phases would
          buy nothing and add a second transition to get right. Neither
          branch has a plan test — `test_searcher_sort_order_plan.py` covers
          dated cursors only — so `keyset_clause`'s docstring is their only
          record, which is why it now states the mechanism per direction.
        - **The rules moved to
          [src/localmail/search/date_keyset.py](../../src/localmail/search/date_keyset.py)**
          — ordering per direction, both keyset predicates,
          `UNDATED_TAIL_ONLY_SQL`, `needs_undated_top_up`, and the one
          `compose_date_keyset_sql` emitter both phases go through. Pure,
          no IO, unit-tested without a database in
          `tests/test_date_keyset.py`. That is the #77 convention one module
          over: a hand-written second statement is exactly the duplicate
          `compose_browse_sql` exists to prevent. `searcher.py` shrank
          from 1360 lines to 1315 — 147 lines of SQL rules moved out, and
          #326's walk field and guards added some back. (An earlier wording
          here said "lost 146 lines", which was the raw deletion count read
          as a size change.) `SortMode`/`SortOrder` and their defaults moved with them
          to [src/localmail/search/sort_axes.py](../../src/localmail/search/sort_axes.py),
          because `date_keyset` needs `SortOrder` at runtime for its ORDER
          BY completeness check and defining it twice is #312's drift one
          level down; `searcher.py` imports both modules, so every existing
          import path still resolves.
        - **The top-up's own plan is pinned** (review of #333). Plan quality
          is the whole subject of #323's descending half, and the statement
          it *added* was the one place unchecked.
          `test_the_undated_top_up_statement_is_index_bounded` requires an
          `Index Cond` naming the date expression, with
          `COALESCE(date_sent, internal_date) IS NULL` — the same rows,
          arguments swapped, so no index match — as the negative control.
          That is verbatim the slip `DATE_EXPR_SQL`'s comment warns about.
          Note `IS NOT DISTINCT FROM NULL` does **not** work as a control:
          Postgres rewrites it to `IS NULL` and keeps the bound.
        - **`keyset_clause` and `needs_undated_top_up` take no `order`
          parameter** (review of #333). Both read `keyset.order`. Passing it
          beside the cursor re-admitted the exact pairing that putting
          `order` *on* the cursor was meant to make unrepresentable — a
          descending position walked with the ascending predicate — and
          production was correct only because `Searcher.search` sets
          `effective_order = keyset_cursor.order` whenever a cursor exists,
          i.e. by one caller's discipline, which is the standard
          `encode_keyset_cursor` had already been raised above. The
          redundancy was total: neither function is reachable without a
          cursor in hand. Removing it immediately exposed two plan tests
          that had been building `order="desc"` cursors and passing `"asc"`
          alongside them.
        - **The top-up must land in the same response, not the next page.**
          Deferring it leaves every row count correct while costing one
          wasted round trip per walk, at exactly the boundary the cursor was
          minted for — so
          `test_a_descending_page_straddling_the_undated_tail_is_topped_up`
          asserts the straddling page is **full**, which is the only
          assertion that separates the two failure modes.
    - **Undated rows sort first ascending, not last.** Ascending is the
      exact reverse of descending — the undated tail becomes the undated
      head, same rows, reversed — which is what makes `asc ==
      reversed(desc)` a testable invariant. Undated-last in both
      directions was rejected: that isn't a reversal, and would need the
      two-phase dated-then-top-up query `browse.py` carries for #75, plus
      its own cursor flavour. The live archive has 0 undated rows of
      128,289, so correctness matters more here than the cosmetics — both
      date columns are nullable and archive imports can produce such rows.
      Pinned by
      `tests/test_searcher_sort_order_walk.py::test_ascending_is_exactly_reversed_descending`
      and `::test_undated_rows_sort_first_ascending`.
    - **A blank-query search now paginates, in both directions.** It used
      to return exactly one page and `next_cursor: null`, always, which
      made "my oldest mail about nothing in particular" close to useless —
      there was no way past the first 50 rows. `_list_recent_messages`
      (unpaginated) and `_lexical_date_search` (the `sort=date` lexical
      walk) turned out to be the same SELECT list, ORDER BY, and filter
      composition minus one FTS predicate, so they collapsed into the one
      `Searcher._date_keyset_search`, and the blank-query branch now mints
      and honours a keyset cursor exactly like the lexical one. The
      rank+asc 400 still applies uniformly to a blank query — a caller
      wanting oldest-first blank browse states `sort="date"`,
      `sort_order="asc"` explicitly, rather than the blank case being
      special-cased out of the rule, which would be invisible from the
      wire.
      - **Consequence: the two "keyset needs a query" guards added for
        #308 had to relax.** `resolve_cursor_plan`'s (then still named
        `resolve_cursor_mode`) rejection of a keyset cursor presented with
        a blank query, and `Searcher.search`'s
        `KeysetCursorUnusable` for the same shape, both existed because
        the blank-query branch used to *drop* the cursor and answer with
        its own page 1 — a restart wearing a continuation's clothes. Once
        that branch honours the cursor, the premise is gone: the cursor is
        continued, at the right position, and the old guards would forbid
        exactly the paging this change adds. They now fire only for the
        hybrid pool branch (`sort="rank"` with non-blank text), the one
        branch that still does not read `keyset_cursor`. **This does not
        weaken the #308 property** — the keyset cursor has never
        identified a query, only a `(ts, id)` position; changing
        `folder_ids` or the free text between pages was already undefined
        and unvalidated, and blanking the query is one instance of that,
        not a new class. What #308 forbids is the server silently
        answering a *differently ordered* question, and ordering is
        exactly what the cursor still carries — now on both axes. Rewritten:
        `test_api_search_cursor_mode.py::test_a_keyset_cursor_with_a_blank_query_continues_the_recent_mail_walk`,
        `::test_a_query_of_only_filter_operators_continues_the_walk_too`,
        and
        `test_searcher_keyset_guard.py::test_an_empty_query_now_reads_the_keyset_cursor`.
        - **That relaxation was wider than the feature needed, and #326
          narrowed it back.** The paragraph above is still right about the
          *general* case — a cursor is a position, and a changed query or
          `folder_ids` between pages was undefined before #322 and is
          undefined now. What it did not weigh is that one instance of it
          had been caught by construction, and is the **single most likely
          client mistake**: `docs/mcp-usage.md` tells agents to "re-send
          the same `query` and filters", so paging a text search with the
          query left out was being served as the next `limit` messages of
          the whole archive, dressed as a continuation. Silently.
          - The distinction now rides on the cursor. `KeysetCursor.walk`
            (`"text"` | `"archive"`, **no default**, for the reason `order`
            has none) records which walk minted the position, and the rule
            is the pure
            [src/localmail/search/keyset_walk.py](../../src/localmail/search/keyset_walk.py)
            — `walk_for_text` and `keyset_walk_error`, shaped like
            `account_names.py::account_name_error`: a message, or `None`,
            with the caller deciding what an error *is*
            (`ValidationFailed` at the api boundary, the named
            `KeysetCursorUnusable` inside the Searcher, which is what
            covers CLI and library callers).
          - **`_date_keyset_search` derives the branch and the stamp from
            one `walk_for_text` call**, so a cursor cannot claim a walk its
            query did not take. That derivation was the *unpinned* part —
            replacing `walk=walk` with a constant left every mocked test
            green — which is why the end-to-end tests against a seeded
            archive exist. Mutation-proven in both flavours.
          - **The Searcher-side guard is pinned too, and was not.** Deleting
            `Searcher.search`'s `keyset_walk_error` block left **127 tests
            green**: every HTTP and MCP test exercises the *api* gate, and
            `test_searcher_keyset_guard.py`'s shared `_CURSOR` is
            deliberately `walk="archive"`, so nothing anywhere handed a
            text-walk cursor to the Searcher with a blank query. That guard
            is the whole of the protection for CLI and library callers —
            the callers `run_search` by definition does not serve — and its
            two siblings in that file each had a test.
            `test_a_text_walk_cursor_with_a_blank_query_is_refused_before_any_io`
            closes it, with a positive control beside it so a guard that
            fires too broadly also fails.
          - **Both readings measure `parse_query(...).free_text`**, never
            the raw request field. Two predicates for one rule is what
            produced #308's own follow-up defect. **They do not, however,
            measure the same string**, and an earlier wording here said
            they "ask the same question", which is wrong in a way worth
            keeping written down: the api gate parses the query composed
            from the caller's filters (the raw `free_text` until #367),
            while `Searcher.search` parses
            `build_query_string(free_text, scoped_filters)` — the
            composition from the ACL-scoped filters, which carries the
            `account_id:` ACL tokens. They agree because
            `build_query_string` is **free-text-neutral**, which is a
            property of the composer and of neither guard, and is therefore
            pinned on the composer by
            `test_api_search.py::test_build_query_string_is_free_text_neutral`
            (every query shape × filter shape, quotes inside filter values
            included). CLAUDE.md claimed that equivalence for #308 and
            nothing pinned it.
            **The branch guard is the authority** — it sees the string the
            FTS predicate is actually built from; the gate exists to answer
            before any work is done, and before the empty-ACL branch can
            report a contradictory request as a completed one. The
            divergence was reachable with an unbalanced quote (`from:"`),
            which made `run_search`'s catch of `KeysetCursorUnusable` live.
            **#367 closed it**: `build_query_string` composes the filters
            first, so neutrality holds for every input the composition
            parses, and the gate parses only that composition. That catch
            is a backstop again.
          - **Only the text-cursor-plus-blank-query pair is refused.** An
            archive cursor continues under any query, because it has no FTS
            predicate to rebuild — so #322's blank-query pagination is
            untouched, pinned by its own positive control rather than left
            to argument. A rule broadened to every keyset cursor fails 8
            tests, including #322's.
          - **Wire:** two prefixes join the table, spelled `K` + `A` when
            ascending + `T` when the walk carries text (`K|`, `KA|`, `KT|`,
            `KAT|`). Disjointness still comes from the `|` terminator and
            is now **asserted**, not argued. `K|` and `KA|` keep their
            meanings and read as `archive` — the lenient half: a legacy
            cursor could have come from either walk, and the strict reading
            would manufacture a 400 for a caller correctly paging a
            blank-query walk. `encode_keyset_cursor` **raises** on an
            unmapped `(order, walk)` pair rather than falling through to a
            default; that is what surfaced two long-standing test fakes
            whose auto-`MagicMock` `next_keyset` was being minted into a
            garbage cursor.
            - **That raise's premise is now checked at import.** It calls
              itself unreachable "while the table covers the product of both
              Literals", and nothing verified the table did: widening either
              `Literal` without widening `_KEYSET_PREFIXES` type-checked,
              imported, and then failed on the **response** path — the
              cursor is minted last, and only `APIError` reaches the
              problem+json handler, so it surfaced as a 500 on a search that
              had already succeeded. `search_cursor.py` now carries the same
              `get_args` completeness check `date_keyset.DATE_ORDER_BY_SQL`
              carries for its one-axis table, plus a duplicate-pair check;
              the raise stays as the backstop for a value in *neither*
              `Literal`, which construction cannot catch, and is pinned by
              `test_an_unmappable_pair_is_refused_rather_than_mislabelled`.
          - `resolve_cursor_plan` takes `free_text` again and now decodes
            the whole cursor rather than scanning its prefix, which also
            moves a malformed **payload** ahead of the empty-ACL
            short-circuit — where this module already said such a request
            belongs. (`run_search` used to decode a second time, to avoid a
            third field on `CursorPlan`; since #327 the decoded cursor rides
            on `KeysetPlan`/`PoolPlan` and it decodes once.)
          - **That gate's `parse_query` was a 500 on two paths that used to
            answer 200** (review of #333). `QueryParseError` — raised for a
            malformed `after:`/`before:` date and an empty `lang:` — is a
            bare `ValueError`, caught nowhere in `src/`, and `serve.app`
            registers a handler for `APIError` only. Moving the parse above
            the empty-ACL short-circuit and onto the pool-cursor branch
            widened a pre-existing fresh-path defect to two branches that
            never parsed `free_text` at all, and it reached MCP as an
            exception no `ToolError` mapping covers.
            `query="invoice after:last-week"` is exactly what an LLM agent
            emits. The rule is `api.search._gate_query` (named
            `_gate_free_text` until #367 folded the raw-field parse into the
            composed one), which translates it to `ValidationFailed`; **one
            call, unconditional, at the top of `run_search`**, so it covers
            the fresh path too rather than needing a second catch. Pinned by
            `tests/test_api_search_malformed_query.py` across all four
            branches, with a positive control.
      - **Both sort axes are membership-checked at runtime** (review of
        #333). `date_keyset` reasons explicitly that CI runs no mypy step so
        a wrong literal must be caught at runtime, and applied that to
        `sort_order` twice plus an import-time check — but both its checks
        are on the date branch only, so the rank branch validated neither
        axis, and `sort` was never validated anywhere. Both were silent, and
        `sort` twice over: `sort="Date"` fell through the `== "date"` test
        into the hybrid branch, serving **rank ordering** *and*
        `next_keyset=None`, so the walk ended after one page; and
        `sort_order="ASC"` missed the exact-match rank+asc refusal, so the
        rank path neither honoured, validated, nor reported it —
        contradicting that guard's own docstring. Resolved once, at the top
        of `Searcher.search`, right after both axes are resolved and before
        either is read. A plain `ValueError` rather than a named subclass:
        HTTP and MCP both declare these as `Literal`s, so it cannot arrive
        from the wire and there is no api/ mapping to be caught by; worded
        like `date_keyset`'s sibling checks so the two cannot drift.
        Reachable from CLI and library callers only. Pinned by
        `tests/test_searcher_sort_axis_validation.py`.
      - **A query with no free text cannot be ranked, and saying so is a
        400 on page 1 (#324, resolved).** Such a query — blank, or made only
        of filter operators, the branch predicate being evaluated *after*
        `parse_query` lifts them out, so `subject:invoice` is one — has
        always been served by the date walk, because the lexical arms
        early-return with no terms and the vector arms would rank by
        distance to the embedding of the empty string. The stated `sort`
        was therefore dropped, silently. #322 gave that walk a cursor
        recording `KEYSET_SORT = "date"`, which turned the silent drop into
        a contradiction the caller met one page later: `{"query": "",
        "sort": "rank"}` was **accepted on page 1** and its own cursor
        **refused on page 2**. Option (2) of the issue: report it where the
        caller can still act on it. Do **not** "fix" it instead by having
        the cursor record the sort the caller *stated* rather than the one
        that ran — a cursor claiming an ordering it did not walk is #308
        itself.
        - **The rule is the pure
          [src/localmail/search/sort_axes.py](../../src/localmail/search/sort_axes.py)**,
          two halves co-located for the reason `keyset_walk.py` gives:
          `resolve_sort` says what will run, `sort_applicability_error`
          says whether the caller was told, and split they are two
          predicates for one question. The error half is shaped like
          `account_names.account_name_error` — a message, or `None`, with
          the caller deciding what an error *is* (`ValidationFailed` at the
          api boundary, the named `SortNotApplicable` inside the Searcher),
          so the wording cannot drift between the two ends.
        - **`DEFAULT_SORT` had to move with it.** Resolution is no longer a
          default but a function of the query, so a layer resolving from
          `DEFAULT_SORT` alone now disagrees with the branch that serves the
          request. That is #312's rule one level up, which is what makes the
          co-location load-bearing rather than tidy.
        - **The classification is `keyset_walk.walk_for_text`**, and it
          *replaces* the branch's own call rather than joining it: the
          branch predicate lost its `or walk_for_text(...)` arm, because
          `effective_sort` was already resolved from that same string. So
          the count is unchanged — `sort_axes` and the cursor stamp — and
          the property is stronger than "all three agree": the branch can no
          longer disagree with the resolution that predicts it, because it
          tests that resolution. One reading, not two. (An earlier wording
          here said "gaining a third caller beside the branch and the cursor
          stamp… all three ask the same question", which counted the call
          this same change removed; `grep -rn "walk_for_text(" src/` finds
          four sites — `sort_axes` twice, `keyset_walk_error`, and the
          stamp — and the branch is not among them.)
        - **`Searcher.search` resolves `sort` *after* `parse_query`, not
          before.** It reads the query now, so it cannot be resolved earlier;
          the rank+asc refusal moved with it. Safe because `apply_rewrite`
          leaves `free_text` untouched (it adds `rewritten_text` /
          `expansion_terms` so lexical exact-recall survives) and
          `_clamp_account_ids_to_acl` touches only `filters` — so the string
          resolved from *is* the one the branch sees. Both guards still
          precede every connection, which is what their tests assert.
        - **The membership check reads `sort` as *stated*, not as resolved.**
          A textless query resolves to `TEXTLESS_SORT` whatever arrived, so
          checking the resolved value would swallow `sort="Date"` on exactly
          the branch #333 found swallowing it. An unstated sort is a module
          constant and cannot be wrong, so the `is not None` guard costs no
          coverage. Pinned by
          `test_an_unknown_sort_is_refused_on_a_textless_query_too` — every
          pre-existing case in that file uses a query with free text and so
          reaches none of this.
        - **The inverse face was fixed with it, and had to be.** The rank+asc
          refusal was keyed on the stated-or-defaulted `sort`, so `{"query":
          "", "sort_order": "asc"}` was refused for naming a `rank` path the
          request would never take. It reads the *resolved* sort now, so that
          request is **honoured** — oldest-first over the whole archive or any
          filter, with an ascending cursor. Whatever page 1 decides a stated
          sort means for a textless query, this guard reasons from the same
          thing.
        - **`run_search` forwards the caller's *raw* axes, never `plan`'s
          resolution of them** (review follow-up). It shipped passing
          `plan.sort`/`plan.sort_order` on the fresh branch, and `plan.sort`
          is never `None` — so an *unstated* sort arrived at the Searcher
          looking stated, and on the divergent-parse class below (an open
          quote, until #367) a caller who omitted `sort` was refused with "pass sort='date' **or omit
          sort**", a remedy they had already followed. #324's own defect — a
          sort the caller never chose, reported as their statement —
          reintroduced by #324's fix, and it breaks both
          `sort_applicability_error`'s stated contract ("only a stated sort
          is judged") and this file's rule that the branch guard is the
          authority. The gate keeps its own resolution for its own early
          refusals; it just no longer speaks for the caller.
          - **Widening the fresh catch to `SortOrderNotApplicable` is part of
            that change, not tidying.** The divergence runs both ways: `'"'`
            is textless to the gate (whose rank+asc refusal therefore does
            not fire) and text once the ACL token composes in, so the
            Searcher resolves `rank`, meets a stated `asc`, and raises.
            Unreachable while the gate forwarded its own resolution. **Moot
            since #367**: the two read the same free text, so the catch is a
            backstop, but forwarding the raw axes is still what keeps the
            Searcher judging only what the caller stated.
          - **The known residual is closed by #367**: the gate's rank+asc
            refusal read `plan.sort` from the raw field's parse, so
            `sort_order="asc"` on that divergent class was a 400 naming a
            `rank` path the request would not take. The gate now parses the
            composed query, whose free text is the Searcher's, which is the
            "gate on the composed query" this bullet said was needed. It did
            not need the restructuring it predicted: composing filters first
            made the unscoped composition's free text identical to the
            scoped one's.
        - **`KEYSET_SORT` is `TEXTLESS_SORT`, aliased rather than respelled.**
          Two `"date"` literals held up two non-local properties with nothing
          checking either: page 1 accepts `sort=TEXTLESS_SORT` and mints a
          keyset cursor that `_reject_sort_mismatch` compares against
          `KEYSET_SORT` (a divergence is #324's own accepted-then-refused
          shape), and `run_search`'s keyset branch *used to* omit
          `SortNotApplicable` from its catch, which was safe only because
          `sort_applicability_error` returns `None` for `TEXTLESS_SORT` (a
          divergence was a 500 on every keyset continuation of a blank-query
          walk). **The second property no longer rests on the alias** —
          since #344 both branches catch the `SearchArgumentRefused` family
          rather than naming members, so that omission is not expressible;
          the first still does, which is why the alias stays. They are one
          fact seen from two ends — the walk a textless
          query resolves to *is* the walk that mints those cursors — so the
          alias makes drift impossible and `test_sort_axes.py` asserts the
          property so that un-aliasing fails there rather than silently later.
        - **`run_search`'s catch of `SortNotApplicable` was live from #324
          until #367, and is a backstop again.** The api gate parsed the raw
          request field and the Searcher the ACL-composed query, and
          `parse_query` is not compositional across an unbalanced quote
          *when the filters trail*: `from:"` left `'from:'` as free text
          alone and nothing once a trailing `account_id:` token joined it.
          #367 composes the filters first, so both read `from:` and agree.
          The catch stays, because without it a future divergence escapes
          as a 500 — `serve.app` handles `APIError` only.
        - **The GUI never states `rank` at all** (review follow-up).
          `search_paging.statedSort` returns `undefined` for it and `date`
          otherwise, reading only the cursor — **not** the query. It shipped
          reading the query (`sort === "rank" && query.trim() === ""`), and
          that was a regression: the server decides "textless" only *after*
          lifting operators out, so `from:alice` and `has:attachment` — the
          two shapes `SearchBar`'s own placeholder advertises — are textless
          there while non-blank here. Those searches stated `rank`, earned
          the new 400, and `submit()`'s catch cleared the results and showed
          an error banner, where before they returned date-ordered rows.
          The imprecision was documented as costing "one loud, actionable
          400"; what it actually cost was the placeholder's own examples.
        - **Dropping `rank` unconditionally is exactly equivalent, which is
          why it is the fix rather than a client-side `parse_query`.** An
          unstated sort resolves server-side to the branch that will serve
          the request — `rank` whenever ranking is possible at all — so
          omitting it matches stating it wherever stating it would have been
          honoured, and avoids the 400 wherever it would not. Three
          consequences: the query argument disappears (with it the
          transposition hole — `statedSort(cursor, sort, query)` had two
          adjacent `string` parameters and `cursor` is narrowed to `string`
          at the `loadMore` call site, so a 1↔3 swap type-checked); README's
          claim that both 400s are *unreachable* from the GUI becomes true
          rather than aspirational; and there is no second parser to keep in
          step with the first. `date` is still stated, or the sort selector
          goes inert.
        - **The store tests pin what reaches the wire, not the wiring.** The
          three call sites forwarding a query are gone, so the pins are
          behavioural: a filter-only search, an operator-only box (the
          regression above), an ordinary text query, `date` surviving, and
          both halves of the 409 recovery — which is a *fresh* request and
          so the second place a sort reaches the wire.
    - **The response says which ordering ran, and the selector renders that
      (#345).** `sort` is a request, and since #324 the server resolves it
      from the query — so the two differ for a textless one, and nothing on
      the wire said so. The GUI's only rendering of `sort` was a radio bound
      to the request, so a filter-only search showed **Relevance** checked
      over date-ordered rows and clicking it changed nothing: #148's inert
      control, with the label asserting an ordering not in effect.
      `SearchPage.sort_applied` carries the resolution, `run_search` puts it
      on the wire, and `gui/src/lib/sort_display.ts` turns it into what the
      selector shows.
      - **Stamped by the branch that produced the rows**, the same
        derive-don't-restate call `next_keyset` makes, so no layer above can
        report an ordering the walk did not use. **Defaultless**, for the
        reason `KeysetCursor.order` has none: a page that could claim `rank`
        by omission is #345 itself. It is declared ahead of `SearchPage`'s
        defaulted fields for that reason alone.
      - **#345 preferred inferring it client-side from the returned cursor's
        prefix, and that was measured and rejected.** Against the live
        129,009-message archive, `subject:zzzqqqnope` — textless, no
        matches — returns `next_cursor: None`, so an inference has **no
        signal at all** on exactly the narrow-filter case a user reaches
        deliberately; the empty-ACL short-circuit is the same. It would also
        put another copy of `_KEYSET_PREFIXES` in a language that cannot
        import it, on a token the docs call opaque — #330's shape. The
        #278/#295 objection to a new wire key is satisfied instead by
        landing it *with* its renderer, which is the test that objection
        actually sets.
      - **The empty-ACL short-circuit reports
        `resolve_sort(requested=plan.sort, free_text=…)`** (a `PoolPlan`'s
        `stated_sort` since #327), which is exact
        on the **keyset** mode (`KEYSET_SORT`, which `resolve_sort`
        returns for any query) and, **since #367**, on the **fresh** mode
        too. Until then fresh was the *gate's* resolution of the raw request
        field, where the Searcher parses the ACL-composed query, and they
        disagreed across an open quote: `from:"` resolved `rank` at the gate
        and `date` in the Searcher, `"` the reverse. The gate parses the
        composition now and the filters come first, so both read the same
        free text. On **pool** mode it describes a pool that branch never
        consults (a `PoolPlan` knows only what was stated, #327). That one is accepted only because
        **no rows come back** — nothing is mislabelled because nothing is
        labelled. The rowed paths never read it: `Searcher.search` stamps
        fresh and keyset, `continue_page` reads the pool's own metadata, and
        `_empty_grown_page` takes `meta.sort` rather than a default. An
        earlier wording here claimed "exact on the fresh and keyset modes";
        that was wrong for fresh when written and #367 made it true again.
      - **Relevance is disabled with a reason, not merely re-labelled** —
        the `action_flags` precedent, removing the inert control rather than
        quietening it. Disabled only on proof: `statedSort` never sends
        `rank`, so a rank preference answered `date` means the server found
        nothing to rank. A `date` *request* proves nothing either way, so an
        explicit Date selection on a textless query leaves Relevance enabled
        until clicked once, at which point the selector corrects itself and
        explains. **Deliberate imprecision** — judging it earlier means
        knowing the resolution before asking for it, i.e. the second parser
        `search_paging.ts` exists not to have.
        - **#353 superseded this as the primary rule, and kept it as the
          fallback.** `relevanceUnavailable` reads the server's own
          `rankable` whenever there is one; the inference above runs only
          when there is not, so the imprecision it documents is now scoped
          to a `serve` that cannot answer. Do not delete it as dead: it is
          what keeps this disable working against a daemon carrying #345 and
          not #353 — see the #353 entry below.
      - **`sortApplied` keeps describing the rows on screen**, and is not
        cleared when the query box is edited: clearing would flip the
        selector back to the request while date-ordered rows are still
        displayed, which is the mismatch this ends. The cost is that the
        disable is stale with respect to the *box* until the next submit, so
        `RELEVANCE_UNAVAILABLE_REASON` is worded after the rows ("these
        results have nothing to rank") rather than as an instruction about
        the box — the earlier "Add search text…" opening told a user who had
        just typed some to do the thing they had done.
      - **`asSortMode` is the one place the wire value becomes a
        `SortMode`.** The value crosses Rust as an open `Option<String>` and
        reaches JS through `invoke<SearchResponse>`, an **unchecked** type
        assertion — so without narrowing, an ordering this client does not
        know (a newer `serve`, a third mode) is laundered into a field typed
        `SortMode`, matches *neither* radio, and leaves the selector with
        nothing checked. It degrades to the same honest "unknown" the
        absent-key case already has. The Rust type stays open deliberately:
        a closed serde enum would fail the **whole** response on an unknown
        value, breaking search outright. It also collapses the three
        response-reading sites (`submit`, the `loadMore` append, and the
        409 recovery) onto one rule so they cannot drift.
      - **All four `sortApplied` write sites are pinned**, which two were
        not: the `loadMore` append and the 409 recovery. The continuation
        test seeded *both* pages with `date`, so `submit`'s own write
        satisfied it — vacuous. Page 1 now omits the key, so only the
        continuation's read can produce the value. The 409 path is the one
        that matters: it re-runs **without** a cursor, so it is the second
        place an ordering reaches the store, exactly as `search_paging.ts`'s
        sort rule is pinned on both halves of that path. The `loadMore` 400
        branch deliberately leaves the field alone (the rows stay on
        screen) and is pinned too.
      - **`mcp/server.py` had to learn it, not just `mcp/tools.py`.** The
        published agent-facing description lives on `server.py::search`;
        `tools.tool_search` is the transport-free wrapper no agent reads.
        That is #308's lesson exactly — its `sort="rank"` default was fixed
        in `run_search` and still had to be fixed here. Pinned by
        `test_search_tells_the_agent_the_response_names_the_ordering`, which
        reads the description off the **published** tool list.
      - **The mock pages were emitting `{}` on the wire, and every test was
        green.** `test_serve_search_route.py`'s fake page is a `MagicMock`,
        and `jsonable_encoder` renders an auto-attribute as `{}` rather than
        raising — so the route shipped `"sort_applied": {}` invisibly. The
        defaultless type stops a *real* construction omitting it; a mock
        bypasses that by definition, so the route assertion is what carries
        it. Mutation-checked (dropping the key fails it with a `KeyError`).
        - **Setting the field on each fake is discipline, not
          construction**, and the first sweep missed one:
          `test_serve_acl_routes.py`'s `_account_scoped_fake_searcher`
          reaches the real route and shipped garbage for it. That file
          already carried a comment about the identical trap for
          `next_keyset`, which is how thoroughly this hides. The guard is
          therefore **membership, not equality** —
          `_assert_wire_ordering_fields` (named `_assert_wire_sort_applied`
          until #353 gave it a second field) demands `in ("rank", "date")` on
          every 200 body, which an unset MagicMock attribute fails and a new
          fake cannot get past. An equality assertion on one test's expected
          value says nothing about the next fake somebody adds. (**Since
          #358 it is construction**: `search_response` refuses an unset
          attribute on every scalar field, so the helper is a backstop.)
      - **The "surviving" mutation survives only one direction.** Reverting
        the *Relevance* input's `checked` binding alone is masked in the
        `(requested=rank, applied=date)` state — radio-group exclusivity
        resolves the conflict in Date's favour, so the render is identical.
        Reversed, it renders **neither** radio checked, which `checked` sees
        directly. That state is real, not contrived: `onSortChange` calls
        `setSort` and *then* awaits `submit()`, so the component renders
        `requested="date"` over `applied="rank"` while the request is in
        flight. `displayedSort("date", "rank")` is the matching pure input,
        and was the sixth of six left uncovered. Both are pinned now, and
        the mutation is caught — do not restore the "recorded as surviving"
        note. The
        Rust struct has its own pin for the same class of reason: every
        frontend test mocks `runSearch`, so a field dropped from
        `SearchResponse` would be discarded at the Tauri hop with the whole
        vitest suite green (#278's shape).
    - **The ordering that ran cannot say whether ranking was possible, so
      the response says that too (#353), and the reason a control is
      disabled is rendered rather than hovered (#354).** Both are review
      follow-ups to #352 and both were filed as design calls rather than
      fixed there.
      - **`sort_applied` is exact only for a caller that states nothing.** A
        stated `date` is honoured for every query, so `sort_applied ==
        "date"` covers both "there was nothing to rank" and "rank was
        available and not chosen". `relevanceUnavailable` inferred the first
        from the second (`applied === "date" && requested === "rank"`),
        which was the best reading available while the server reported only
        the ordering — and stopped being sound the moment a click could
        change the request.
      - **#353 is what that cost.** The radios render what *ran* while
        `onSortChange`'s guard compared the stored *preference*, so in the
        state #345 introduces they disagree: Date is checked over a
        preference of `rank`. A radio already checked fires **no `change`
        event**, so clicking it recorded nothing, and the user's next text
        search came back rank-ordered under a control that had said Date.
        The #148 inert-control shape, relocated into a different cell of the
        matrix rather than removed.
      - **The issue offered four options; three of them are one fix.**
        Recording on `click` (option 1) is necessary — no guard change
        reaches a handler that is never invoked, which is why option 2 is
        not an alternative to it — and alone it re-enables Relevance on an
        unrankable query, because recording makes `requested` become
        `"date"` and flips the inference. `rankable` on the wire (option 3)
        removes that *and* the imprecision #345 documented, but fixes
        nothing by itself. The operator chose 1+3.
      - **`sort_axes.is_rankable` is the rule, and `resolve_sort` asks it**
        rather than repeating the `walk_for_text` test, so the two
        *derivations* cannot drift. The one-authority call
        `resolve_sort`/`sort_applicability_error` already make one function
        over.
        - **That is not by itself the wire guarantee, and reading it as one
          shipped the pair it forbids** (review of #355). `run_search`'s
          empty-ACL branch took `sort_applied` from `plan.sort` raw, and
          `resolve_cursor_plan`'s pool arm was `DEFAULT_SORT if
          requested_sort is None else requested_sort` — it never consulted
          `is_rankable` (since #327 it resolves no sort). So a **pool cursor with a textless query** answered
          `sort_applied="rank"` beside `rankable=False`: the one combination
          declared impossible, and the pair the GUI renders as a checked
          *and* disabled Relevance radio above a note saying there is
          nothing to rank. That branch resolves both fields through
          `resolve_sort`/`is_rankable` on one string now — idempotent on
          fresh (already its own resolution) and keyset (`KEYSET_SORT`,
          which `resolve_sort` returns for any query), so that pair is the
          only value it changes. Pinned by
          `test_the_empty_acl_branch_never_pairs_rank_with_unrankable`, with
          a rankable positive control beside it so a blanket clamp to `date`
          fails too.
        - **The pair is refused at construction now (#356, fixed).** It
          used to be held only by every emitter going through that pair on
          one string: the two `Searcher.search` stamps, the pool readers
          (`continue_page` and `get_pool_metadata`; `grow_pool` returns
          `continue_page`'s page since #426), and the empty-ACL branch —
          with `_empty_grown_page` copying both from a `PoolMetadata`. Now
          the pure `sort_axes.ordering_pair_error` is the one rule, and
          `SearchPage.__post_init__`, `PoolMetadata.__post_init__`,
          `PoolEntry.__post_init__` (#328, the cached pool) and
          `search_response` (the wire half, #358) each raise `ValueError`
          with its message, so the wording is shared. It tests
          `rankable is not True`, not truthiness, because the dataclasses
          check no types and a truthy `MagicMock` would otherwise pass.
          `tests/test_search_page_ordering_pair.py` asserts each holder's
          message *equals* the rule's (a `match=` substring survived a
          hand-written copy, by mutation) and pins the wording to one
          literal. Note a `__post_init__` would **not** have caught the
          defect above, the empty-ACL branch having built a raw `dict`
          rather than a `SearchPage` (it calls `search_response` since
          #358). Two more were filed from the same round: **#357**
          (the four sort rules take a bare `str` whose "already parsed"
          precondition lives only in prose, now that `run_search` holds both
          strings in one scope under a keyword name matching the wrong one)
          and **#358** (`run_search -> dict[str, Any]`, which is why two
          consecutive PRs added a wire field and hit the same MagicMock trap).
          **#358 is fixed**: see "The search response has one constructor"
          below.
      - **`SearchPage.rankable` is stamped, not derived — and one site
        proves why.** `api.search._empty_grown_page` builds
        `query=parse_query("")` as a stand-in for an exhausted pool, so a
        property computed from `page.query` would report that pool
        **unrankable** when a pool is rankable by construction. It reads
        `meta.rankable` instead. Defaultless for `sort_applied`'s reason.
      - **The three pool readers derive it; the pool *branch* cannot be
        pinned and that is not the same thing.** `continue_page`,
        `grow_pool` and `get_pool_metadata` read `entry.parsed`, and
        hardcoding `True` in each survived until pinned with a **textless
        pool put straight into the cache** — the technique
        `test_search_sort_applied.py` uses for `sort`, and for the reason
        `PoolMetadata.sort_order`'s comment gives: encoding "pool ⟹
        rankable" in a reader makes a future dispatch change silently wrong.
        The pool branch of `Searcher.search` is different: it sits under
        `if effective_sort == "date": return`, and `resolve_sort` returns
        `"rank"` only for a rankable query, so hardcoding it **there** is an
        **equivalent mutation** no input can separate. Recorded in the test
        file with its proof, because a reader who conflates the two cases
        deletes pins that are load-bearing.
      - **The empty-ACL short-circuit shared `sort_applied`'s caveat rather
        than being exempt from it** (until #367). It shipped claiming to be
        "exact on every mode, unlike `sort_applied`", on the grounds that
        rankability is a property of the query alone. True of the
        *function*, and it did not follow: the two layers fed it **different
        free text**. The gate parsed the raw request field, the rowed
        branches `build_query_string(...)`'s composed query, and with the
        filters trailing `parse_query` was not compositional across an
        unbalanced quote. Measured, both ways: `from:"` read rankable at the
        gate and textless in the Searcher, and `"` the reverse. #367 closed
        it for fresh and keyset; pool mode has its own caveat (the fields
        describe a pool the branch never consults, see `sort_applied`
        above). Since `resolve_sort` *is* `is_rankable` plus the caller's
        `requested`, this is the same divergence `sort_applied` carries, not
        a second one. Both are accepted for the reason that
        field already gives — **no rows come back**, so nothing is
        mislabelled because nothing is labelled.
      - **`click`, not `change`, and not both.** A radio fires no `change`
        when already checked — the #353 state — and fires `click` either
        way, for pointer and keyboard activation alike, so `click` is the
        strict superset. Binding **both** was tried first and double-fired
        every real change of mind: `shownSort` only moves when the response
        lands, so the second handler still saw a disagreement and submitted
        again. Measured, not reasoned; pinned by a test that fires both.
      - **`sortClick` splits one guard into the two questions it was
        answering with one field** — record iff the click disagrees with the
        preference, re-run iff it disagrees with the rows on screen. So
        affirming Date on a date-ordered page is recorded without a wasted
        round trip. It takes an **object**, not three positional
        `SortMode`s, for the reason `statedSort` shed its third parameter: a
        transposition would type-check.
      - **`asRankable` narrows the wire value, and truthiness would be wrong
        in both directions.** `invoke<SearchResponse>` is an unchecked
        assertion, so `"false"` (truthy) would read as rankable and `0`
        (falsy) would silently disable a working control. Unknown → `null`,
        which disables nothing — `asSortMode`'s degradation.
        - **"Unknown disables nothing" was right for a pre-#345 serve and
          wrong for the one in between** (review of #355). A daemon carrying
          `sort_applied` and not `rankable` is what a running `serve` *is*
          for the whole window between shipping a GUI build and restarting
          it — and reading `rankable === false` alone silently dropped
          #345's disable there. Measured on that fixture, both refs: `main`
          disabled Relevance and rendered the reason; the first cut of #353
          did neither, and the now-clickable radio then cost a wasted round
          trip and stuck **checked over date-ordered rows** — #345's own
          defect, restored by its successor. So `relevanceUnavailable` keeps
          the #345 inference as a **fallback**, used only when `rankable` is
          `null`.
          - The inference is still *proof* — `statedSort` never sends
            `rank`, so a rank preference answered `date` means the server
            found nothing to rank — which is what made it right in #345 and
            is unchanged. Its two faults are confined by construction to the
            window where the server cannot answer, and there a claim that
            can be withdrawn beats a protection silently lost.
          - **The DOM desync it exposes is pre-existing, not new**: Svelte's
            one-way `checked={shownSort === …}` is never re-asserted when
            the expression holds its value, so a click the browser applied
            natively stands. `main` merely keeps it unreachable by disabling
            the radio, which is what the fallback restores. Measured on
            `main` by force-enabling the radio: same desync, 0 requests.
      - **The Relevance radio had no behavioural test, and the mutation
        proved it** (review of #355). #353 rewires **two** radios from
        `onchange` to `onclick` and pinned one: every `fireEvent.click` on a
        radio in `SearchBar.test.ts` targeted **Date** — nine of them — so
        deleting `onclick` from Relevance outright left **479/479 green**,
        on the control both issues exist to fix. Non-equivalent, proven both
        ways: the added
        `records and re-runs a click on RELEVANCE from a date-ordered page`
        fails that deletion with `expected 'date' to be 'rank'` and passes
        clean. It is `sortClick({preference: "date", shown: "date", clicked:
        "rank"})` — the ordinary "switch back to Relevance", and the only
        reachable combination that had no component test.
      - **#354: the reason is markup, and the codebase already said so.**
        The issue posed `aria-describedby` versus visible text as an
        either/or; `AccountForm.svelte`'s `.hint` span and
        `DaemonPanel.svelte`'s `.note` paragraph both already render a
        *disabled control's* reason into the markup, so that is the
        precedent and the tooltip was the outlier. (Only `DaemonPanel`'s is
        gated on a **server** flag — `AccountForm`'s fires on the client-side
        `isEdit`. The precedent is the shape, not the source of the flag; an
        earlier wording here said "server-disabled" of both.) A **disabled input leaves
        the tab order**, so a `title` could not be reached by keyboard at
        all, and it is announced inconsistently and hover-only otherwise.
        Both are done: visible text plus `aria-describedby`.
        - **The issue's scope note asked whether other controls need the
          same sweep. They do not**, but the grep first cited for it —
          `gui/src/components/admin` — excluded the subject, `SearchBar`
          being nowhere near `admin/`. Re-measured over the real scope: 4
          hits under `gui/src/components`, 7 under `gui/src`, and every one
          is a *label* on an enabled control rather than a disable-reason
          (`AttachmentRow.svelte`, `MainView.svelte`). The conclusion holds;
          the evidence originally given for it did not.
      - **The MagicMock trap fired again, and there is no particular wrong
        value to look for.** An unset attribute *serialises* instead of
        failing, and what it serialises to is a property of the
        **serialisation path**, not of the field — measured, bare
        `jsonable_encoder` renders both `sort_applied` and `rankable` as
        `{}`, while the route's pre-#358 `-> dict[str, Any]` response model rendered
        both as `[]`. (An earlier wording here read the `{}`/`[]`
        difference as per-field; it is not, and the pre-existing comments in
        `test_serve_search_route.py` and `test_serve_acl_routes.py` said the
        same and are corrected with it.) The rule the guard draws is
        unchanged: assert on type, never on a value. `_assert_wire_ordering_fields` now checks
        `isinstance(body["rankable"], bool)` beside the membership test, and
        that is the half a new fake cannot get past — mutation-proven by
        deleting the fake's own assignment.
    - **Every argument the Searcher refuses is one family, caught as one
      (#344).** `Searcher.search` raises four sibling exceptions whose whole
      purpose is "map me to a 400", and they derived straight from
      `ValueError` with no shared base — so `api/search.py` enumerated them
      by name, in **two different tuples on two branches**, each carrying a
      per-member argument about which were unreachable there. A fifth guard
      added without widening a tuple is an operator-facing **500**
      (`serve.app` handles `APIError` only), and that is not hypothetical:
      #342 shipped with `SortNotApplicable` absent from the keyset tuple,
      safe only by the `KEYSET_SORT is TEXTLESS_SORT` aliasing decided in
      another module. The rule is
      [src/localmail/search/argument_errors.py](../../src/localmail/search/argument_errors.py)`::SearchArgumentRefused`;
      both boundaries catch **it**, and the per-member reachability
      arguments are retired with the enumeration.
      - **The named subclasses stay.** The point is not to collapse the
        diagnoses — each still tells the caller a different thing — but to
        let api/ catch precisely this family without also catching the
        `ValueError` psycopg, `datetime` and the embedding backends raise,
        which would relabel a real outage as a caller error. Pinned by a
        positive control asserting a bare `ValueError` still escapes as
        itself; a boundary widened to `ValueError` passes every other test
        in the file.
      - **The pins are two kinds, because either alone has a hole.**
        Structural: every exception class in `argument_errors` inherits the
        base, so a fifth guard *written in the right place* joins by
        construction. Behavioural: the family is enumerated from the
        **type** (`__subclasses__`, transitively) and every member is driven
        through *both* `run_search` branches — so a member added later is in
        scope without this test being edited, which a hand-written list
        cannot be. A `_family()` that silently returned `[]` would make the
        parametrised half vacuous, so that is its own negative control.
        `_family()` is restricted to classes defined in `argument_errors`,
        because `__subclasses__` is process-global while `@parametrize` is
        evaluated at import — unfiltered, the case set depends on collection
        order the day any file defines a local subclass as a control.
      - **Three pins were added in review, each closing a hole the others
        made invisible.** (1) The parametrised branch tests asserted only
        `pytest.raises(ValidationFailed)`, which `run_search` raises from at
        least three sites that never touch the searcher — mutating
        `elif plan.mode == "keyset"` to `elif False` (the pre-#327 dispatch;
        it is a `match` with `assert_never` now) left all four keyset
        cases green, control falling through to the pool branch where
        `decode_search_cursor` raises a *different* `ValidationFailed` over
        the same cursor. They assert `search.assert_called_once()` and the
        presence or absence of `keyset_cursor` now. (2) **Nothing observed
        the 400 at the transport**: every other `status_code == 400` in
        `test_serve_search_route.py` is paired with
        `search.assert_not_called()`, so the family's entire justification —
        an uncaught member is a 500, `serve.app` handling `APIError` only —
        was argued in four docstrings and never run. A parametrised route
        test drives all four members through a searcher that raises, with an
        unrelated `ValueError` beside it as the control; note that control
        does **not** catch a widening to bare `ValueError` (the widened
        handler then dies on `exc.wire_message()`, still a 500) — that mutation
        is caught one layer down, and the docstring says so rather than
        claiming the stronger property. (3) **`KeysetOrderMismatch`'s raise
        site was untested** — replacing its condition with `if False:` left
        the *whole suite* green (3180 passed), its wire-layer sibling being
        covered instead. It is pinned in `test_searcher_guard_precedence.py`,
        where it doubles as a precedence assertion: it is decided above
        `parse_query`, so it outranks both guards that file is about.
      - **What the family did not confer, all four closed by its review round
        (#347, #348, #349, #350).** Each is written up below; the pattern
        across them is that #344 established the family and left the rules
        *about* the family stated in prose rather than enforced, which is the
        same convention-not-construction shape one level up.
      - **#347 — the family is enforced against `src/`, not only against
        itself.** `_family()` filters on `__module__ == argument_errors`, so
        it asks only about classes *already* declared there — the
        `missing_seam_error` half `pool_constructor_calls` and
        `acceptance_coverage_error` both exist to complete. The rules are the
        pure [tests/_search_family_rules.py](../../tests/_search_family_rules.py),
        AST-walking for `_mentions_version_option`'s reason: every forbidden
        shape is named in prose in the rule module, the tests, the issue and
        the family docstring.
        - **The issue's title and body name different defects, and only one
          is #344.** Measured: a fifth member that *inherits the base* but
          lives in `searcher.py` is mapped to **400** by both boundaries
          exactly as intended, so "reproduces #344" is wrong. What it costs is
          the derived pins — probed directly, such a class is absent from
          `_family()`, so it joins neither the 400-mapping cases nor #349's
          pre-IO ones. The shape that *is* #344 is `class Foo(ValueError)`,
          and the acceptance #347 states (a location rule over classes
          inheriting the base) does not catch it. Hence **two** rules:
          `misplaced_member_error` for the first, `foreign_refusal_error` for
          the second.
        - **The raise rule judges spelling, never a decision.** #347 warns it
          must not become "a second authority on which `ValueError`s are
          deliberately outside the family". It is not: a raise spelled with a
          **bare builtin** (`ValueError`, `RuntimeError`) is out of scope by
          construction, and one spelled with a **named** class must be a
          member. #348's decision lives in `argument_errors`' docstring; the
          rule reads the spelling that decision produced.
        - **Scoped to `Searcher.search`, not the whole class**, because
          `continue_page`/`grow_pool` raise `CacheMissError` and
          `PageOutOfPoolError` on purpose — a 409 with its own mapping.
        - **Both rules report rather than pass when they would inspect
          nothing** — a missing `Searcher.search`, a missing family module, an
          empty family. That is the `_family()`-returning-`[]` trap one file
          over, and it is what stops a rename from silently retiring the rule.
        - **Two of the seven mutations found test defects, not code defects.**
          The out-of-scope fixture listed `search` first, so deleting
          `item.name == SEARCH_METHOD` left the file green — it lists
          `continue_page` first now. And the bare-re-raise guard was redundant
          with the unnameable-callee guard, so no mutation could tell them
          apart; they are collapsed into `_raised_name`, since an arm no test
          can reach is one to remove rather than document.
      - **#348 — a misspelled axis is refused at the boundary, not 500'd, and
        not answered 200.** `Searcher.search` membership-checks both axes and
        raises a plain `ValueError`; `serve/app.py` handles `APIError` only,
        so `run_search` passed it out as an unhandled 500. HTTP and MCP both
        declare `Literal`s (verified, not assumed), so neither can reach it —
        which made the property an obligation on every transport rather than
        one the boundary holds, and a third consumer (#305's CLI flags, a
        queue, a new route) inherits the 500 with nothing failing at review
        time.
        - **One half was wire-visible already.** The empty-ACL short-circuit
          returns *before* the Searcher ever validates, so `sort="Date"` from
          a grant-nothing caller was answered **200 with an empty page** —
          byte-identical to "you have reached the end of your results". Every
          other gate in `run_search` is placed ahead of that branch for
          exactly this reason; this axis was the one that was not.
        - The rule is the pure `sort_axes.sort_membership_error`, shared by
          both layers so one rule cannot be worded two ways — the
          `sort_applicability_error` / `keyset_walk_error` shape, a message or
          `None`, with the caller deciding what an error *is*.
        - **Ordered ahead of every other guard, at BOTH layers.** A value that
          is not a value cannot meaningfully contradict a cursor:
          `resolve_cursor_plan` and `KeysetOrderMismatch` both interpolated
          the offending string into a sentence asserting what the cursor
          continues ("pass `sort_order='asc'`"), sending a caller who made a
          typo to their paging logic — in wording that is a coincidence of
          which cursor was in hand. Hoisting the Searcher's check above its
          cursor block is what keeps the two layers answering one input the
          same way.
        - **The membership checks stay OUTSIDE the family** (operator
          decision, recorded in `argument_errors`' docstring as the issue
          asked). The type-vs-cross-argument line is unchanged by the fix;
          admitting them would give the family a member **no wire caller can
          reach**, and would put them under #349's pre-IO contract for no
          gain.
      - **#349 — "raised before any IO" is the contract the widened catch
        rests on, and it was already false.** Both boundaries wrap the entire
        `searcher.search(...)` call, so a member raised after retrieval began
        would relabel a backend outage as a caller 400. Nothing stated or
        pinned it, and the base's docstring invited the opposite. The suite's
        asymmetry was the giveaway: the 400-mapping pins derive their cases
        from the type, while the pre-IO ones were hand-written per member
        across four files and a fifth member joined none.
        - **Writing the pin found the contract broken.** #349 reports all five
          raise sites verified pre-IO; that verification used a
          `pool.connection` tripwire **alone**, and the rewriter is a second
          IO route. The #308 hybrid-branch guard sat *below* the smart
          rewrite — pre-pool, post-LLM — so on the smart path a caller paid a
          full round trip to be told their cursor was unusable. The guard is
          hoisted above the rewrite; the move is equivalent **in condition**
          and deliberately earlier in effect, since reaching the old site
          meant `effective_sort != "date"` (the date branch returns) and
          `effective_sort` is never reassigned after resolution. (It shipped
          claiming "**exactly** equivalent", which is more than that reason
          supports: an *uncaught* rewriter failure used to surface instead of
          this refusal and now does not — the intended direction, but a
          change.) Unlike the walk guard — whose identical-looking
          round-trip claim #344 refuted, it firing only on blank text — this
          one does save the call, firing on a non-empty query. No wire
          behaviour changes.
        - The pin
          ([tests/test_searcher_guards_precede_io.py](../../tests/test_searcher_guards_precede_io.py))
          provokes every raise site **for real** and asserts the pool, the
          embedding backend **and** the rewriter are all untouched — three
          tripwires, because a guard below the rewrite still leaves the pool
          clean, which is exactly how this went unnoticed. Keyed by raise
          **site** rather than by type, since `KeysetCursorUnusable` has two
          and the deeper one is the one that drifted.
        - **A provocation table is the listing #349 objects to, so
          `test_every_member_has_a_provocation` is what makes it safe**: a
          member with no recipe fails rather than being skipped. The
          400-mapping pins need no table because they *inject* the exception
          into a mock searcher and never reach a raise site; this property is
          about the raise sites, so each member must be provoked genuinely.
      - **#350 — the wire label's separator belongs to the type.** `label`
        names the subject (`"cursor"`, never the joined form), `_SEPARATOR` is
        owned by the base, and `wire_message()` does the join, so both
        boundaries read `raise ValidationFailed(exc.wire_message()) from exc`
        — the `APIError.to_problem` shape. A
        member with a blank message renders the **label alone**, decided here
        because it is unreachable today and that is when such things rot;
        tested on `.strip()`, not truthiness, since `"   "` is truthy and
        would sail through into the dangling form
        (`version_report.unreadable`'s lesson). **Two claims in the shipped
        wording were false and are corrected below**: that a fourth consumer
        could not re-decide the join (`api/search_cursor.py` did), and that
        the missing-space form was thereby unspellable (it was spellable two
        ways).
        - **The issue's premise is overstated, and the correction is recorded
          in place rather than propagated.** It says the missing-space form is
          caught by nothing. Measured against the pre-#350 tree, dropping the
          space from a *shipped* member fails **three** tests, one a literal
          `== "cursor: "`. The real exposure is a **new** member: spelled
          `"filter"` and spelled `"filter: "` it fails the *same two*
          enumeration tests, which fail for the member being new and say
          nothing about its spelling — so whoever updates them to admit it, as
          they must, gets no signal at all. That narrower claim is what the
          new test asserts.
        - `test_the_keyset_branch_keeps_naming_the_cursor` is **unchanged**,
          as #350 asks: its exact wording is the pin that nothing moved on the
          wire.
      - **The review of #351 closed six more, and one was a live regression
        the round itself introduced.** The pattern repeats one level down:
        each of #347–#350 stated a property in the prose of the thing that was
        supposed to enforce it.
        - **#348's hoist dropped the cursor's own direction, and its comment
          asserted that it could not.** Moving the membership check above the
          cursor block changed its *subject* from the **resolved**
          `effective_order` to the **stated** `sort_order` — and with a cursor
          in hand and `sort_order` unstated, the resolved value is
          `keyset_cursor.order`, a **third** source neither reading covers.
          A/B'd against `main`: `KeysetCursor(order="ASC")` was refused pre-IO
          before and reached `self._pool.connection()` after, `date_keyset`
          catching it in the same words one connection later — losing exactly
          the "wording **and the cost**" property
          `test_an_unknown_sort_order_is_refused_on_the_date_path` is named
          for, and #349's own pre-IO contract, in the PR that established it.
          Not wire-reachable (both transports decode through the import-checked
          prefix table), which is what made it latent; the comment justifying
          the move said the substitutions "cannot be wrong" because the
          direction is *decoded*, which holds for `decode_keyset_cursor` and
          not for `KeysetCursor`, a plain frozen dataclass any library caller
          builds by hand. The cursor block asks the same pure rule a second
          time now, **ahead of `KeysetOrderMismatch`** for the reason the
          stated reading is ahead of everything: paired with
          `sort_order='asc'` the mismatch guard fired first and answered
          "pass `sort_order='ASC'`" — quoting the invalid value back as the
          remedy. Both directions mutation-pinned.
        - **`label`'s form is enforced at class creation, not asserted over
          the four that exist.** `__init_subclass__` rejects a label that is
          not a bare noun and a subclass that declares its own `_SEPARATOR`.
          Both were spellable against a green suite: `label = "filter:"`
          renders `filter:: …` and passes both form assertions (`": " not in
          "filter:"`), and an override renders the exact pre-#350
          missing-space form while defeating the assertions that police it,
          since both read the **base's** value. One underscore is a
          convention, not ownership. `reject_malformed_label` is module-level
          for `reject_empty_diagnostic`'s reason, though here the indirection
          is belt-and-braces — unlike enum `__new__`, `__init_subclass__` is
          reachable from a test. The empty **default** stays: #350 argued that
          correctly, and the argument defends the default rather than the
          absence of a check on a value someone wrote.
        - **`wire_message()` never returns the empty string.** An *unlabelled*
          member with a blank message returned `""`, so `run_search` raised
          `ValidationFailed("")` and the wire carried problem+json with an
          empty `detail` — the failure this method exists to prevent, one
          branch over and worse, the dangling form at least naming a subject.
          It falls back to the class name. The labelled-blank case still
          renders the label alone; that decision is #350's and is untouched.
        - **`foreign_refusal_error` follows `Searcher.search` into its
          helpers.** Reading the method alone left the rule blind to the most
          natural refactor of a 300-line method — extract the guards — so a
          non-member raised from `Searcher._check_hybrid_cursor` was #344
          verbatim with the rule green. `_harness_lock.harness_lock_error`
          follows `main` into helpers for exactly this reason, having found a
          harness that already had the shape. Measured before landing: the six
          helpers reachable from `search` raise nothing named, so it reports
          nothing new. `_searcher_methods` also keeps the **last** binding, the
          `_local_functions` lesson this rule had shipped the bug of.
        - **The provocation table is cross-checked by *site*, which is the
          claim it already made.** `test_every_member_has_a_provocation`
          compares types, so a sixth raise site of an already-provoked member
          joined no case and nothing failed — `missing_seam_error`'s "asks
          only whether a name is present" half. `family_raise_sites` counts
          them off the source over the same reachable set, so a site added
          later is in scope without the test being edited.
        - **Three comments that argued a real gap away.** `_raised_name`
          claimed `raise err` on a local returns `None`; it returns `"err"`
          and is reported — left as it is (it fails closed, and judging
          otherwise means a second binding analysis) but now documented as the
          imprecision it is. `_Embeddings` in the pre-IO file claimed `search`
          "embeds before it opens a connection on some branches"; the only
          `embed_query` sits inside `_retrieve_pool`, whose two call sites are
          both under `with self._pool.connection()`, so that tripwire can
          never fire first — the **rewriter** is the real second route, and it
          gained the positive control the pool already had. And
          `argument_errors`' third reason for keeping the membership checks
          out of the family asserted that the `_family()`-derived pins "would
          start asserting 400-mapping for two exceptions no api boundary
          maps"; those pins inject into a `MagicMock` and pass `sort=None`, so
          they would pass, and #348's change *is* the boundary mapping them.
          The reason is now that membership would be **inert at both catch
          sites** — the audience claim it replaced was wrong in the other
          direction too, the Searcher being public API whose library callers
          `SortNotApplicable`'s own docstring names.
        - **Smaller pins that read stronger than they were.**
          `api/search_cursor.py`'s walk-error branch hand-wrote
          `f"cursor: {walk_error}"` for the one message whose two renderings
          must agree, so it renders through `KeysetCursorUnusable(...)
          .wire_message()` now (the file's seven other `cursor: ` literals are
          codec errors with no member behind them, and stay).
          `test_a_labelled_member_joins_its_label_to_its_message` read
          `_SEPARATOR` on both sides — a tautology that survived changing it
          to `" | "` — and asserts the literal wire form now.
          `sort_membership_error` had no unit test and was imported by no test
          file, so freezing its `get_args` derivation to a literal tuple
          survived the suite; `test_sort_axes.py` covers it, asserting against
          `get_args` so widening a `Literal` needs no edit. `family_names`'
          fixpoint was pinned only by a fixture whose declaration order a
          single pass also satisfies — it is declared innermost-first now. And
          row 0 of `test_membership_outranks_every_cursor_guard` reached no
          cursor guard at all (blank query resolves to `date`, archive walk,
          no stated order), so it pinned membership above
          `sort_applicability_error` under a name claiming otherwise.
      - **They moved out of `searcher.py` rather than gaining a base in
        place**, the `sort_axes.py`/`keyset_walk.py` call: the family is the
        contract *between* the Searcher and every boundary that maps it, and
        stating the rule a new guard must join needs somewhere to state it.
        `searcher.py` re-exports the four, so
        `from localmail.search.searcher import KeysetCursorUnusable` keeps
        resolving; the base is new and has no legacy path, so boundaries
        import it from `argument_errors`. **`SearchArgumentRefused` is also
        exported from `localmail.search`**, beside the `RewriteParseError`
        trio: the family's own docstring names library callers as its
        audience, and that audience had no supported path to the one class it
        is told to catch. `searcher.py` went **1439 → 1393** (`+44/-90`); the
        four classes were 73 removed lines, and the re-export plus the hoisted
        guard's rationale account for the rest. Read the number off
        `git diff --numstat`, not off an estimate — this line has now been
        wrong twice, first at 73 and then at 1391.
      - **The membership checks on `sort`/`sort_order` deliberately stay
        outside the family.** They raise a plain `ValueError` because HTTP
        and MCP both declare those as `Literal`s, so a bad value cannot
        arrive from the wire and there is no api/ mapping to be caught by.
        Admitting them would claim a wire audience they do not have.
      - **A cursor problem outranks the textless rule, now at both layers.**
        `test_api_search_rank_without_text.py` states that as a *rule* ("the
        more specific diagnosis … must not be displaced by the textless
        one") and it held only at the api boundary, where
        `resolve_cursor_plan` never consults the textless rule once a cursor
        is present. Inside the Searcher the order was inverted, so
        `search("", keyset_cursor=<text-walk>, sort="rank")` was answered
        differently over HTTP than from a library call — the
        two-layers-wording-one-rule-differently shape, untested in either
        direction there, which is how it survived the review that created
        it. The walk guard moved ahead of the two sort guards; both
        directions are pinned, plus positive controls for each guard so a
        hoist that *swallowed* the textless rule fails too.
        - **No wire behaviour changed** — the api boundary already reported
          the cursor, and the widened catches are unreachable on the branch
          that gained them (the fresh branch passes no cursor; the keyset
          branch passes `sort="date"`, for which
          `sort_applicability_error` is `None`). Only a direct
          `Searcher.search` caller sees a different message, and both
          messages recommend the same remedy.
        - **It buys no IO, and the first draft of this entry claimed it
          did.** The rewriter runs only under `parsed.free_text.strip()`
          and this guard fires only when that string is blank, so no smart
          rewrite was ever paid for on the path. Measured, not reasoned —
          the claim was written down and then refuted before it shipped.
      - **#331's points 1, 3 and 4 landed with it; #331 is closed and its
        point 2 is folded into #305.** Point 4 *is* #344 — the issue asked
        for a `SearchRequestError` base in the same words — so it was
        already being done. The other two live
        in the very docstrings and handler this change rewrites, and leaving
        a known-false claim in a file one is authoring is not a smaller
        change, it is a worse one.
        - **Point 1 — `SortOrderNotApplicable`'s audience.** Its docstring
          said the api/ catch "is a backstop for a future dispatch change
          rather than a live path". That was true when written and **#324
          falsified it**: the gate and the Searcher judged different strings,
          and `'"'` was textless to the gate and text once the ACL token was
          composed in, so the gate could clear a `sort_order="asc"` against a
          resolved `date` that the Searcher resolved to `rank`. Corrected in
          place — and **#367 made the original wording true again**: with the
          filters composed first the two read the same free text, so the
          catch is a backstop. The docstring now says only that; the history
          lives here.
        - **Point 3 — `cursor:` was the branch's word, not the cause's.**
          The keyset branch wrote the prefix into its own f-string, so it
          labelled everything it caught: a `sort_order` refusal on a request
          whose cursor was fine would have read `cursor: sort_order='asc' is
          not applicable…`. Unreachable, and **widening the catch to the
          whole family makes it more so** — the category error arriving via
          its own fix. `SearchArgumentRefused` carries it — as `label` since
          #350, with the base owning the separator and `wire_message()` doing
          the join — so it follows the cause: the same derive-don't-restate
          call as `version_report`'s severity word.
          - **The default is empty, not mandatory** — the opposite of
            `VersionSource`'s forced remedy, and deliberately so. A member
            that forgets a prefix loses a word of context; one that inherits
            a *wrong* prefix makes a false claim. The default fails in the
            harmless direction, and the mapping is pinned anyway so a new
            member has to decide.
          - **No reachable message changed**, which is the point: the only
            member reachable on the keyset branch is `KeysetCursorUnusable`,
            which sets `cursor: `. Pinned by a test asserting the shipped
            wording verbatim, beside the one asserting a sort refusal caught
            on that same branch is *not* labelled a cursor problem.
        - **Point 2 — `cli.py`'s search catches `RuntimeError` only**, so a
          `--sort-order` flag added there would traceback. Latent (no such
          flag exists), and **folded into #305** with the rest of the
          `cli.py` work rather than left as its own issue. Widen that catch
          to **`SearchArgumentRefused`**, never to bare `ValueError` — the
          family is the point, so a fifth guard must not need the catch
          edited. A sort flag makes **two** members reachable, not four:
          `KeysetOrderMismatch` and `KeysetCursorUnusable` both raise only
          under `keyset_cursor is not None`, and `cli.py` passes no cursor,
          so those need a *cursor* flag. (This entry and #305's own comment
          both said four; the table in that comment contradicted the sentence
          above it.)
          **Done (#305's search-catch half):** the catch is
          `(QueryParseError, SearchArgumentRefused)` → `click.UsageError`
          (exit 2), ahead of the `RuntimeError` branch. A family member is
          rendered through `wire_message()`, like the api boundaries, so the
          CLI does not re-decide the label join or the blank fallback
          (review of #448; pinned by `test_a_refusal_renders_through_wire_message`). `QueryParseError`
          joined because `parse_query` refuses `has:attachments`,
          `after:last-week` and a contradictory `has:` pair, each a
          traceback before. Pinned in `test_cli_search.py` through a real
          `Searcher` whose pool refuses every connection, plus a new family
          member (a stub) and a bare-`ValueError` control; widening to
          `ValueError` and dropping `SearchArgumentRefused` each fail one
          test. The other half of #305 (`--version` on a missing dependency)
          is closed by `cli_entry` — see the version-report notes.
    - **The keyset cursor carries its own direction, and the Searcher reads
      it (review of #322).** `KeysetCursor` was `(ts, id)` and nothing
      else, so `Searcher.search` paired a directionless cursor with a
      `sort_order` that defaults to `"desc"`: an ascending walk paged the
      documented way — state the order once, then send only the cursor
      back — **silently reversed**. Page 2 re-emitted a row the caller
      already held and then ran off the end (`[7, 8]` then `[7]`, 6 of 9
      rows lost), with no exception and no log line, so it reads as a data
      problem rather than a call-site one. HTTP and MCP were safe only
      because `run_search` happens to pass `plan.sort_order` on every hop
      — a property of one call site, not of the signature — and the repo's
      own paging idiom (`tests/test_searcher.py`) is exactly the losing
      shape.
      - The field is `KeysetCursor.order`, **no default**, stamped in
        `_date_keyset_search` from the walk that produced the rows. So
        `encode_keyset_cursor(ks)` lost its second argument and
        `_next_cursor` its `order=` parameter: the api layer can no longer
        supply a direction the walk did not use, rather than merely being
        careful not to. Minting beside matching, the `blob_temps.py` call.
      - `decode_keyset_cursor` returns the direction the prefix encodes, so
        the round trip carries position *and* sense. Nothing on the wire
        changed — the prefixes and payload encoding are untouched.
      - A **stated** `sort_order` contradicting the cursor raises
        `KeysetOrderMismatch`, mirroring the wire layer's
        `_reject_order_mismatch`. Both other answers are silent: honouring
        the argument walks the position in a direction it was not minted
        for, honouring the cursor ignores a parameter the caller wrote.
      - Only the *direction* is inherited from the cursor, **not `sort`**.
        Inferring the sort would silently retire `KeysetCursorUnusable`,
        which is the guard for a keyset cursor reaching the hybrid branch.
        Consequence: `search(q, keyset_cursor=asc_ks)` with no `sort` now
        raises `SortOrderNotApplicable` (rank+asc) where it used to
        reverse — loud, with the right remedy, and only reachable by
        library callers.
    - **Timestamp ties are pinned now, in both directions (review of
      #322).** The `id` tiebreaker in `ROW(expr, m.id) > ROW(%s, %s)` and
      in the descending `expr = ts AND m.id < %s` disjunct was exercised by
      **no fixture in the suite**: every one gave its dated rows distinct
      timestamps, so the tiebreaker-less `expr > %s` selected the same rows
      and dropping either left 150 and 174 focused tests green. The shipped
      SQL was correct; the *pin* was missing, and a tie group straddling a
      page boundary silently loses its remainder. Ties are ordinary here —
      bulk sends share `date_sent` to the second, and archive imports
      derive `internal_date` from an mbox `From_` line or a maildir mtime.
      `_seed(tied=)` in `tests/test_searcher_sort_order_walk.py` closes
      both, mutation-proven each way.
      - `tests/test_searcher_sort_order_plan.py::_seed` gained
        `_SEED_TIED_AT_CURSOR` rows **at the cursor's own timestamp**,
        because its fair-control assertion claimed in a comment to catch "a
        dropped tiebreaker" and could not: with every date distinct the row
        comparison and `expr > ts` select identical rows. The claim is true
        now (mutation-proven) rather than merely written down.
    - **`_date_sort_key` (and the `sort="date"` branch of `_build_results`
      it serves) is unreachable, and stays that way on purpose.** The
      hybrid pool branch — the only caller of `_build_results` with a
      `sort` other than the module default, and the only writer of a
      cached pool's own `sort` — is reached only as `rank` + non-blank
      text, because the date-keyset branch now claims `sort="date"` *and*
      every blank query. Kept rather than deleted, and pinned rather than
      assumed:
      `tests/test_searcher_pool_sort_unreachable.py::test_a_cached_pool_always_records_sort_rank`
      asserts every cached pool reports `sort="rank"`. The point of
      pinning dead code instead of deleting it is to stop a future reader
      adding `sort_order` handling to `_date_sort_key` "for symmetry" —
      code that would be tested against a branch that never runs (#278 is
      this codebase's precedent for a declared-but-unserved surface that
      four test files made look covered).
    - **Equally relevant rows are ordered newest first, and that is two
      stages agreeing, not one sort key.** `sort="date"` has always been
      strict (`date_keyset.DATE_ORDER_BY_SQL` emits `COALESCE(...) DESC
      NULLS LAST, m.id DESC`); the rank path had no tiebreak at all.
      `_build_results` sorted on the score alone and Python's sort is
      stable, so equal scores kept the order fusion produced — which is the
      sequence the four arms happened to be walked in, and carries no date
      information. Demonstrated: two messages at the same rank in different
      arms score identically, and passing the same arms the other way round
      reversed them.
      - **Ties are ordinary, not exotic.** An RRF score is a sum of
        `1 / (k + rank)`, so any two messages hit at the same rank in
        different arms score identically — and `reranker_enabled` defaults
        to **false**, so the RRF score *is* the final score on the default
        path.
      - The rule is the pure
        [src/localmail/search/relevance_order.py](../../src/localmail/search/relevance_order.py)`::relevance_key`
        — `(score, date_key(when), message_id)` under `reverse=True`. The
        score leads because the date is a **tiebreak, not the sort**: a key
        leading with the date turns every relevance search into a date
        search, which is the opposite failure and much harder to notice
        (pinned by its own positive control). `message_id` is last because
        the date tiebreak has ties of its own — a bulk send shares
        `date_sent` to the second — and without a total order the remainder
        is input order, i.e. the arbitrary thing this removes.
      - **Two stages carry it, and the cut is the easy one to miss.**
        `_cut_pool` (called by `_retrieve_pool`) **cuts** to
        `rerank_pool_size`, deciding which equally relevant rows are
        hydrated at all; `_build_results` assembles the page, and
        `continue_page` re-runs it over the whole cached pool for every
        later page. Fixing only the page orders exactly *what survived the
        cut* while the cut had already dropped a newer message for an
        equally relevant older one. Pinned end to end by
        `test_search_keeps_the_newer_row_when_the_pool_is_cut`.
      - **`rrf_fuse`'s own tiebreak is defence in depth, NOT a third
        stage** — the review of #359 corrected this, and the distinction is
        load-bearing. `relevance_key` is a **total** order (`rrf_fuse`
        emits one hit per `message_id`, so no two entries tie on all three
        components), and both stages above re-sort with it, so fused order
        **cannot reach a caller of `Searcher.search`**. Verified:
        `_build_results` returns the same page for a pool handed to it in
        either order. What the tiebreak buys is that `rrf_fuse` is well
        defined for its direct callers and its own tests. Presenting an
        unobservable belt as a load-bearing stage is what makes a reader
        distrust the two that are.
        - It breaks ties on `message_id` alone because fusion is pure, has
          no connection, and a fused hit is a bare `message_id`. That is
          **not** date-correct; `_cut_pool` applies real dates. `message_id`
          is *not* a recency proxy and must not be used as one — it is
          assigned at sync time, so an archive import gives 2005 mail
          today's ids.
        - **The winner-chunk `max()` in the same function is still decided
          by arm order on an exact tie, and that one IS observable** — it
          picks `best_chunk_id`/`best_chunk_table`, hence the snippet,
          `snippet_source`, `matched_chunk_table` and whether the filename
          lookup runs. Reproduced: the same message hit at the same rank in
          two arms yields chunk 101 or 202 depending on which arm list is
          passed first. Left alone deliberately (which chunk *should* win is
          a product call, and the obvious one-liner raises `TypeError`
          comparing a `None` `chunk_id`) — **#360**.
      - **The cut skips its query when nothing is dropped** (`len(fused) <=
        limit`); otherwise it is one `id = ANY(%s)` over at most
        `4 * candidates_per_arm` ids. It takes a `Sequence` and returns a
        fresh list on **both** paths: with `list` in and `.sort()` inside,
        the short-circuit handed back the argument untouched while the other
        branch reordered it, one signature with two aliasing contracts.
        - **The SQL is composed from `date_keyset.DATE_EXPR_SQL`, never
          restated.** `_fetch_sort_dates` hand-wrote its own
          `COALESCE(internal_date, date_sent)` and shipped that way; because
          the query is keyed on the PK a swapped argument order costs **no
          plan**, so it would silently order the rank path by the
          sender-supplied `Date:` header while `sort=date`,
          `messages_recent_idx`, `/v1/messages` and the wire `date` field
          all kept the delivery time — the displayed-order-disagrees-with-
          displayed-date defect this file already pins for the wire field,
          reopened one path over. Python's counterpart is the one
          `searcher._msg_date`, shared by `_date_sort_key` and
          `_build_results`' rank branch, so the `or` chain is spelled once
          too. **Both swaps survived the entire suite** when found (3388
          passed, byte-identical to baseline): every fixture populated
          exactly one date column, so the two spellings returned the same
          value. `_row(..., internal=)` and `_seed_dated(..., sent=)` now
          cross the columns, and each swap fails one test.
        - **`_fetch_sort_dates`' result is total over its input**
          (`dict.fromkeys`, then `update`), so `_cut_pool` subscripts rather
          than defaulting. An id absent from `messages` — reachable when a
          message is deleted between the arms and the cut, two statements
          under READ COMMITTED — is *undated*, not dropped: it was in the
          pool, so discarding it is a silent second cut, and a partial map
          would crash on a row the caller legitimately holds. Deciding it in
          the function whose docstring argues for it makes it one decision
          rather than a `.get()` default at a call site. Note this makes
          `[h for h in fused if h.message_id in dates]` an **equivalent
          mutant** — the predicate is vacuously true — which is the totality
          working, not a coverage gap.
          **Hydration then drops it (#372)**: `_hydrate` skips a hit whose
          message is gone, so it is never served as a row of defaults
          (`account_id=0`, null subject) or cached for later pages. The cut
          keeps it only so that it, not a live row, is what goes missing.
        - **Measured, not assumed**, on a 130,000-row table: `Index Scan
          using messages_pkey`, **0.36 ms** at the default 200 fused ids,
          1.27 ms at 800, **5.07 ms** at the 3200 the
          `candidates_per_arm_max=800` ceiling allows (8339 buffer hits).
          The cut *can* fire at defaults — `rerank_pool_size` is 100 against
          up to 200 fused (250 since #475's fifth arm) — whenever the arms surface more than 100
          **distinct** messages; a narrow query on which the arms agree
          fuses to far fewer and never cuts.
        - **A boundary-tie fast path was considered and rejected.** The cut
          only needs the right *set* (`_build_results` re-orders the page),
          so in principle only a tie straddling the boundary matters and the
          query could be skipped otherwise. It would rest on exact float
          equality of RRF sums — `entry["score"] += contrib` accumulates in
          arm order, and IEEE754 addition is commutative but not associative
          past two terms — to decide whether to look at all. 0.36 ms on the
          default path does not buy that reasoning. #5 is this codebase's
          precedent for closing an optimisation on a measurement rather than
          shipping it on an intuition.
      - **`_date_sort_key` delegates to `_msg_date` + `date_key`.** The
        *function* stays dead (see above), but neither rule it is built from
        is, and both are shared rather than restated, so the dead branch
        cannot drift from the live one. The duplicate
        `_DATE_SORT_NULL_SENTINEL` is gone. **It does not follow that the
        date walk and the rank tiebreak "cannot disagree"** — the shipped
        wording claimed that and it was wrong. The live walk states
        NULLS-LAST independently, in SQL; `date_key` is the *Python*
        statement of the same rule, and the two are bound by a differential
        test in `tests/test_relevance_order.py`, the `ALLOWLISTED_WHERE_SQL`
        arrangement, not by sharing an implementation.
      - **`NULL_DATE_SENTINEL` is padding and is private.** Its comment
        claimed it "sorts below every real timestamp… rather than merely
        being a convenient filler", which is exactly backwards: `DateKey` is
        `(has_date, when)` and the flag decides the placement, so the
        sentinel's value is never compared — `datetime.min`, `datetime.max`
        and a naive value all sort identically, and a subclass raising on
        every comparison never fires. It was also public with **zero**
        readers, where the `_DATE_SORT_NULL_SENTINEL` it replaced was
        private; `searcher.py`'s own note on the retired `_DATE_EXPR_SQL`
        alias makes the same call. Exporting it invites `when ==
        SENTINEL` to mean "undated", which is wrong for a real message dated
        year 1 — the thing the flag exists to prevent.
        - The flag's other claimed guarantee was narrowed too: it stops the
          *sentinel* meeting a real timestamp, and nothing more. Two **real**
          timestamps both carry `1` and still meet in slot 1, so a
          naive/aware pair still raises. What rules that out is the schema
          (both columns are `TIMESTAMPTZ`), not the construction.
      - **The fixtures seed the newer message FIRST, and that is
        load-bearing.** Ids ascend with insertion, so a fixture seeded
        oldest-first makes date order and id order agree — and every
        assertion then also passes for a tiebreak that reads only
        `message_id` and never looks up a date. Found by mutation:
        `dates = {}` in `_cut_pool` survived the agreeing fixture and is
        caught by the contradicting one.
        - **The same trap had already disarmed `test_rrf.py`**, and the
          fusion tiebreak is what sprang it. `test_rrf_two_arms_sum_contributions`
          is the only proof anywhere that RRF **sums** per-arm contributions
          rather than taking a max — and its winner also held the higher id,
          so `(rrf_score, message_id)` descending produced the expected
          order whether or not anything was summed. Mutating `+=` to `max()`
          passed all 3388 tests after #359 and failed that test before it.
          The winner carries the **lower** id now. A tiebreak added to a
          function can silently retire an existing pin that ranked on the
          same axis; check the file it lives in.
    - **A non-finite rerank score is kept out of the sort key, per row
      (#361).** `relevance_key`'s first slot is a `float` straight from the
      cross-encoder, and a NaN there makes the comparator **inconsistent** —
      every comparison against NaN is `False`, so neither of a pair is "less
      than" the other and Timsort's output depends on the order the pool
      arrived in. **The damage is not confined to the NaN row**: measured
      over the shipped key with `A=NaN, B=1.0, C=3.0, D=2.0`, **9 of the 24**
      permutations mis-order the three *finite* rows, and `B (1.0)` outranks
      `D (2.0)` in some of them. Pre-existing rather than introduced by #359
      — verified, not assumed: the pre-#359 `key=lambda x: x[1]` mis-orders
      **the same 9 of 24**.
      - The rule is the pure
        [src/localmail/search/relevance_order.py](../../src/localmail/search/relevance_order.py)`::finite_scores`,
        and it lives **there** rather than beside its caller because it is
        the slot-0 counterpart of what `date_key` does for slot 1: keep a
        value that has no place in a total order out of one. A total order
        is only as total as its slots, so the module owns both.
      - **Per row, not per batch**, which is why it is a second guard rather
        than a widening of the first. A *raise* says the reranker is
        unusable and the whole batch degrades to fused RRF; one bad *value*
        says one score is unusable, and discarding the scores the model got
        right would be a worse answer than the one bad number.
      - **The substitute comes from the batch's own scores, NEVER from that
        row's fused RRF score — the two are not on one scale.** This
        shipped as the fused score and was caught in review. RRF is a sum of
        `1 / (k + rank)` terms: positive, and never above `1/61` at the
        default `rrf_k = 60`. A cross-encoder returns raw **logits**,
        routinely negative — fastembed applies no sigmoid
        (`relevant_output[:, 0]`) and its own docstring example is
        `[-1.24, -10.6]`. Splicing an RRF value into a list of logits places
        the row at the sign boundary of a distribution it was never measured
        against, so on a query the model rates poorly **the one row it
        failed to score wins the page**. Reproduced through the real
        `_build_results`: `[nan, -3.5, -6.0, -9.1]` with fused
        `[0.0164, …]` returns the unscored row at rank 1 of 4, above three
        rows the model actively judged. The rule is now
        `nextafter(min(usable), -inf)` — strictly below every row the model
        *could* score, which is the honest reading of "relevance unknown"
        and the one that matches the page's stated ordering (score leads,
        recency breaks ties among equally relevant rows).
        - **Not a regression, which is why it was easy to miss**: pre-fix
          the NaN row's position was arbitrary anyway. What the scale error
          did was turn a non-deterministic mis-ordering into a
          *deterministic* promotion, and describe it in the README as
          "fused-RRF quality".
        - **`nextafter`, not `min(usable) - 1.0`**: at a large-magnitude
          score the subtraction is absorbed and the unscored row *ties* the
          worst scored one, which the date tiebreak can then resolve upward
          — the promotion the rule exists to prevent, at the inputs where
          arithmetic cannot express "just below". Pinned, with an assertion
          that the fixture still exercises absorption (`big - 1.0 == big`),
          so a "tidier" constant cannot silently retire it.
        - **The substitute is then re-checked for finiteness, and that is
          not ceremony**: `nextafter(-MAX_FLOAT, -inf)` is `-inf`, so at the
          float floor the demotion puts a **non-finite value straight back
          into the sort key** — this rule's own defect, produced by its own
          fix, and on HTTP the same 500 from the response renderer. Found by
          writing the edge-case test, and note the first version of that
          test **passed against the bug**: it asserted `< floor`, and
          `-inf < floor` is perfectly true. Assert `isfinite`, never an
          ordering, when finiteness is the property. One `isfinite` test
          covers both escapes because they mean the same thing — *this batch
          cannot be ordered relative to itself* — and both degrade to the
          fused order.
        - **`fallback` is read only when NO score is usable.** There is no
          batch-relative position to demote to, and the fused order is the
          self-consistent answer — the same one the raise branch gives, for
          the same event. The two cases are **worded apart in the log**
          ("ranking those rows below every row it did score" is meaningless
          when there is no scored row), and that branch is nested under
          `if checked.replaced` so an empty pool, where the two counts are
          equally zero, says nothing at all.
      - **`math.isfinite`, so ±inf goes the same way as NaN.** An infinity
        orders consistently and corrupts nothing, but it pins its row to one
        end of every page it appears on, which no model can have meant, and
        the remedy is identical. "NaN is bad, inf is tolerable" would be two
        predicates for one question — the drift this file keeps recording.
      - **`FiniteScores` is a frozen dataclass, NOT a `NamedTuple`** — but
        this is a *legibility* call, not a silent-failure one, and it
        shipped claiming otherwise ("Loud beats lucky", in five places).
        **Measured: both shapes raise.** A two-field `NamedTuple` does get
        past `_build_results`' `zip(hydrated, scores, strict=True)` on a
        two-row pool, but the very next expression — the `sorted` on
        `relevance_key` — compares a list against an int and raises
        `TypeError` anyway; and mypy rejects the slip statically,
        `_safe_rerank` being annotated `-> list[float]`. What the dataclass
        buys is *where* it lands: at the zip, naming the type, rather than
        inside the sort naming neither the field nor the function. The one
        branch where a `NamedTuple` would be genuinely silent is
        `_build_results`' `sort="date"`, whose key never reads the score —
        and that branch is pinned unreachable, which is what keeps this a
        readability argument. Do not restore the stronger claim.
      - **The guard sits outside `_safe_rerank`'s `try`.** It has **two**
        raises, not one — the shipped wording said "its only raise is a
        length mismatch" and `math.isfinite` also rejects a non-numeric
        score (`TypeError: must be real number, not NoneType`). Both were
        already hard failures downstream in `_build_results`, at the strict
        `zip` and at the `sorted` respectively, so neither is newly fatal;
        catching them here would quietly convert an existing loud failure
        into a degrade. A malformed *shape* still surfaces; only a
        well-formed list of unusable numbers degrades.
      - **`_cut_pool` needs no equivalent**: it keys on `fused.rrf_score`,
        which is finite by construction — `k` and `rank` are both `int`, so
        every `1 / (k + rank)` term is bounded by 1 and a finite sum of them
        is finite, while a `k` making `k + rank` zero raises
        `ZeroDivisionError` rather than yielding a non-finite value.
        Checked, not assumed. (Do **not** write "a sum of positives": that
        is false for a negative `rrf_k`, which is unconstrained in config,
        and the bound is what the conclusion actually rests on.)
      - **The wiring is pinned now, structurally and behaviourally, and was
        not.** The whole correctness argument is that one helper covers both
        call sites "by construction" — and replacing `Searcher.search`'s
        call with a direct `reranker.rerank(...)`, discarding *both* guards
        from the primary search path, left the entire suite green (3422
        passed). Every test of `_safe_rerank` calls it directly, so the
        helper was covered and its **use** was not: #278's shape. The rules
        are the pure
        [tests/_rerank_wiring_rules.py](../../tests/_rerank_wiring_rules.py)`::rerank_wiring_error`
        — an AST walk of `src/` reporting any `.rerank(` outside the guard,
        the `_pool_leaks.pool_constructor_calls` arrangement — plus
        `tests/test_rerank_end_to_end.py`, which drives a NaN-emitting
        reranker through a real seeded `Searcher.search`. Both, because
        either alone has a hole: the rule reads spelling and cannot see a
        bypass by other means; the end-to-end test drives one call site and
        cannot see the other. Both fail against the mutation, and the rule
        names the offending line. Two exemptions, each conditional:
        `search/reranker.py` *implements* the call, and `cli.py` warms the
        model and **discards the result** — a warmup that ever fed a page
        would need the guard like any other caller.
      - **The degradation is legible to an operator and to nobody else —
        #363, filed not fixed.** Both branches emit one WARNING and nothing
        reaches the wire, so `score` carries a substitute indistinguishably
        from a cross-encoder output — and since the substitute is now
        deliberately on a *different scale*, a consumer thresholding on
        `score` cannot tell them apart. Worse per-page than it looks: the
        sanitised scores are cached, so `continue_page` replays them without
        re-entering `_safe_rerank` and five pages come off one log line. The
        rewriter (`rewrite_status` / `rewrite_note_code`) is the structural
        precedent for making such a thing machine-legible; the reason it was
        not done here is #278's rule that a new wire key lands **with** its
        renderer, which is its own slice of work.
      - **Reachability is narrow and the consequence differed by
        transport.** It needs `reranker_enabled = true` — not the default —
        plus a model emitting NaN. `_safe_rerank` guarded the *raise* and
        `FastEmbedReranker` the *length*; neither looked at the values. On
        the Searcher, CLI and MCP paths the corruption is silent. On
        **HTTP it is a 500 from the response renderer**: Starlette's
        `JSONResponse` renders with `allow_nan=False`, so a surviving NaN in
        the wire `score` field (`api/search.py`) raises `ValueError: Out of
        range float values are not JSON compliant` *after* the search
        succeeded, with nothing naming the reranker. Measured — the earlier
        guess that it emitted a bare `NaN` token was wrong, though that
        token would indeed be rejected by `JSON.parse` and every strict
        parser.
      - **The headline pin is a permutation sweep, not one input**
        (`tests/test_rerank_nonfinite_scores.py`). The two orderings a
        single hand-picked input happens to produce are as likely to be the
        correct one as not, which is precisely why the defect reads as a
        data problem. It asserts the **full** page order, not just the
        finite rows: substituting some *other* constant keeps `C, D, B`
        intact and moves only the NaN row, so the filtered assertion alone
        passes for it (mutation-proven with `99.0`).
- **Kastellan's search asks (#426): paging, attachment names, sender time.**
  All five shipped (items 1–3 at `api_minor` 5, items 4–5 at **6**).
  - **A grown pool serves the requested page, not page 1.** `grow_pool`
    used to re-run retrieval and return the grown pool's page 1 under a new
    token, which re-ranked to mostly the same top hits: page 3 of a search
    repeated page 1 (measured on the DGX, 119 distinct of 300). It now takes
    `page=`, leaves every row the earlier pages served out of the grown pool
    *before* the cut (`_retrieve_pool(exclude=)`, so the pool holds up to
    `rerank_pool_size` unseen rows), and re-puts the entry under the same
    token with `first_page`/`excluded_ids`. `continue_page` pages relative to
    `first_page`; a page below it is a `CacheMissError` (409), since those
    rows are no longer in the pool. Served order is `_ordered_pool`, shared
    with `_build_results`, so the rows `grow_pool` treats as served are
    exactly the rows `_build_results` served. Pinned end to end through
    `run_search` (`test_paging_past_a_grow_serves_each_message_once`: 88
    hits for 30 messages on the old code).
    - **Both keys have no default** (review): the first `search()` put
      writes `first_page=1` and an empty `excluded_ids`, so a put path that
      forgets them fails rather than a pool silently reading as ungrown —
      #426 again, with tests green. The `entry["sort"]` rule; since #328 a
      `TypeError` at the put, not a `KeyError` at the read. `grow_pool`'s
      `page` is keyword-only with **no default** for the same reason
      (#234's shape).
    - **A grow that finds nothing unseen is grown again** in
      `_continue_or_grow`, up to the cap, inside the same request: served
      as is it was an empty page still carrying a `next_cursor`, each one a
      full retrieval. A `CacheMissError` from the grow itself (evicted after
      the metadata probe) maps to the 409 like any other.
    - **Deep paging reaches `hnsw.ef_search`'s ceiling.** Arm 4 asks for
      `limit × arm4_chunk_prefetch_multiplier`, so the default config's grow
      to 400 asked pgvector for 1200 against its hard limit of 1000 — a 500
      on page ~10 of any big result set. Pre-existing, but this fix is what
      makes paging that deep worth doing. Both vector arms clamp at
      `arms.HNSW_EF_SEARCH_MAX`; the end-to-end test runs at the default
      `candidates_per_arm_max` to pin it.
  - **File names match the lexical query, through their own index.** The
    rule is [src/localmail/search/attachment_names.py](../../src/localmail/search/attachment_names.py),
    an expression index (migration `0037`, replaced by `0038` in #429)
    rather than a change to the generated `fts_v2` (a rewrite of every row, raw bytes included) or an
    index over `fts_v2 || names` (a second 688 MB GIN). Each name is indexed
    as written and split on punctuation, because `simple` reads
    `230712.pdf` as one token (type `host`). Arm 1 and the date walk match
    `fts_v2 @@ q OR names @@ q`, so lexically a query's required words split
    between a name and the body match neither half — the price of keeping
    both indexes. Arm 1 ranks the two apart and sums them (names at weight
    A), computed per matched row: ~1.5 µs a row, measured unindexed over the
    live archive. The migration text is pinned to the expression, since the
    planner matches only an identical tree.
    - **Never `fts_v2 || names`** (review; it shipped that way). `||`
      re-checks the 1 MiB tsvector cap, which counts lexemes *and*
      positions, so two halves that each fit raise `string is too long for
      tsvector` together — on every rank search matching that message, after
      it synced fine. One crafted ~1.3 MB mail disabled search for any word
      in it. Pinned by a fixture that overflows `||` (the precondition is
      asserted as the raise; note `SELECT 1 FROM (SELECT expr) x` plans the
      expression away and proves nothing).
    - **The name text is cut at `NAMES_MAX_CHARS` (50000)**, in the helper
      and in 0037 alike, because the index expression runs on every INSERT:
      uncut, ~1.2 MB of names raised there, failing the message on every
      sync and retry and stopping 0037 on an archive holding one. **0037 was
      edited before it was applied anywhere** but test databases (the Mac
      archive stopped at 0036). 0038 now drops that index, which supersedes
      the old manual fix for a test DB carrying the uncut one; **do not**
      delete 0037's `schema_migrations` row, or `init-db` re-runs 0037 and
      rebuilds a lax index that nothing drops again.
    - **The names are read with a strict jsonpath (#429, migration
      `0038`).** `attachment_names.NAMES_JSONPATH` is shared by
      `NAMES_TSV_SQL` and `NAME_CONTAINS_SQL`: each object entry's string
      `filename`, `silent` so a non-array yields nothing. Lax mode wrapped a
      top-level object and unwrapped a nested array, and an array-valued name
      still reached both rules, so those malformed columns matched a name
      search, and the object one contradicted `HAS_ATTACHMENT_SQL` (`has:no-attachment
      attachment_name:fee` returned a row flagged `has_attachments: false`).
      Now both rules read the names `message_attachments` reports. 0038
      drops 0037's index and builds `messages_attachment_names_strict_idx`
      under a **new name** (0035's lesson); 0037 was already applied on the
      DGX, so it could not be edited. Pinned by
      `tests/test_attachment_names_malformed.py`.
    - **The names half is off for a query the empty document satisfies**
      (`names_match_sql`'s `AND NOT ''::tsvector @@ q`). `-acme OR -beta`
      leaves no message-level exclusion (an exclusion beside an `OR` is
      deliberately not one, #419), and an attachment-less message's empty
      names vector satisfies it, so the walk admitted messages whose body
      the query rejects. The guard is a constant per query; the price is
      that `invoice OR -beta` finds `invoice.pdf` only through the body.
    - **File names exclude too**: `_message_where` applies `-word` to the
      names as well as `fts_v2`, since a name now matches a positive word.
      Only an attachment's extracted text still does not exclude.
  - **`fields` gains `attachment_filename` and `attachments`**, opt-in like
    `snippet` (`OPT_IN_FIELDS`), so the default hit is unchanged.
    `attachments` is `Searcher.message_attachments`, one query per page run
    only when named, in the message-detail entry shape, in stored order. It
    applies no ACL (the ids are a page of already-scoped hits — a caller
    precondition). A malformed entry keeps its slot as all-`None`, and a
    non-string name or hash reads as `None`, so entry *i* stays attachment
    index *i* (review: it used to drop them). HTTP only (#368).
  - **`filters.attachment_name` / DSL `attachment_name:`** (item 4) keeps
    messages where some file name contains the value: `strpos(lower(…),
    lower(%s))`, so `_`/`%` are literal (the `ILIKE` substring
    filters beside it escape them since #498). The rule is `attachment_names.NAME_CONTAINS_SQL`,
    composed by `_filter_sql`, so every arm and the date walk apply it.
    Unindexed — measured on the 132k Mac archive, a name matching nothing
    walks the whole archive in ~0.2 s warm. MCP has the parameter too.
  - **`date_local`** (item 5, opt-in `fields`) is the `Date:` header's
    instant on the sender's clock, read from the raw header block
    (`search/hit_dates.py`, the `?headers=list` read, re-reading in full
    past the ceiling). `date_header.parse_date_header` is shared with
    `parser._date_sent`, so `date_local` and `date_sent` name one instant.
    `None` for no parseable header and for `-0000`; an overflowing year is
    unparseable too (the stdlib raises `OverflowError`, out of
    `msg.get("Date")` itself; since #430 sync reads `Date` through
    `parser._header_text`, so such mail is stored with `date_sent` NULL
    instead of poison-pilled). ~3 ms warm per 50 hits, which partly answers
    #384: 50 bounded `raw_bytes` prefix reads are cheap warm. A malformed
    `attachments` column no longer matches `attachment_name` (#429, see the
    strict-jsonpath bullet above). A `-0000` `date_sent` is stored as UTC
    since #431 (see the `date_sent` bullet under Schema essentials).
- **Attachment text is searched by keyword, per document (#475).** It
  could only be found by meaning: `attachment_chunks` had an embedding and
  no `tsvector`, so a booking code or a name inside a PDF was not found.
  Design, with every measurement:
  [docs/superpowers/specs/2026-12-26-attachment-keyword-search-design.md](../../docs/superpowers/specs/2026-12-26-attachment-keyword-search-design.md);
  plan:
  [docs/superpowers/plans/2026-12-26-attachment-keyword-search.md](../../docs/superpowers/plans/2026-12-26-attachment-keyword-search.md).
  `api_minor` is **7**.
  - **Migration `0040`** adds `attachment_chunks.fts` (stored, generated)
    and a GIN index. A whole-document tsvector cannot pass 1 MiB, so chunks
    stay the stored unit and the match is combined per document at query
    time, with no size limit. The `ADD COLUMN` rewrites the table and
    rebuilds its HNSW index under `ACCESS EXCLUSIVE`: **stop the daemon
    before `init-db`** (7 s on the DGX copy, 28 s with the table tripled).
    It sets `maintenance_work_mem` to 1 GB and builds serially: at the
    default 64 MB pgvector falls back to a slow on-disk build, and a
    parallel build asks for that memory as a shared segment, which the
    DGX container's 64 MB `/dev/shm` refuses.
  - **The rule is the pure
    [src/localmail/search/attachment_text_match.py](../../src/localmail/search/attachment_text_match.py)**,
    composed by the date walk, the `-word` exclusion, arm 1 and the walk's
    snippet lookup. `query.term_groups` gives the free text's AND / OR / NOT
    structure the way Postgres reads it; Postgres still parses each term
    (`websearch_to_tsquery` per typed term, `plainto_tsquery` per `--smart`
    synonym). Bound to Postgres by a differential test over a table of
    query shapes (`tests/test_attachment_text_match.py`).
    - **Per document, by operator ruling.** The required words must all be
      in one document (anywhere in it), or all in the message, or all in the
      file names. Split between the body and an attachment, or between two
      attachments, they match lexically nothing.
    - **A chain of lookups, longest word first** (`_group_documents`): the
      first term is looked up archive-wide and each later one only among
      the documents holding every term before it; an excluded term is a
      `NOT EXISTS` on what is left; alternatives are `UNION`-ed. Two
      earlier shapes were measured and dropped. One scan of every chunk
      holding any term with `GROUP BY … HAVING bool_or(…)` re-read each
      chunk per term (arm 1: 226 ms for `invoice total` on the DGX copy).
      One archive-wide scan per term, intersected, cost the sum of the
      posting lists (review of #477: 411 ms for a ten-word question, 34 ms
      now). Longest first because short words are the common ones and
      nothing here knows a word's frequency. A term with no lexeme (`²`)
      is ignored, as Postgres ignores it, and a group of nothing but such
      terms matches no document.
    - **The statement's nesting does not grow with the query (final review
      of #477).** One nested subquery per required term made Postgres'
      parser refuse a query of about 720 words (`memory exhausted`): an
      unhandled 500 on both sorts, for a pasted page `main` answers. Only
      the `_MAX_CHAIN_TERMS` (32) longest terms are chained; the rest are
      one `bool_or` each over the chunks of the documents the chain leaves
      (the dropped aggregate shape, now over a handful of documents). A
      group's excluded terms are **one** `NOT EXISTS`: nested per term,
      planning took 15 s for 1,500 of them on an empty database. A term
      repeated in a group is looked up once.
      - **Past `MAX_QUERY_TERMS` (2,000) attachment text is not searched**:
        the `||` and `UNION` lists are refused too (`stack depth limit
        exceeded`, between 3,000 and 8,000 terms). An **exclusion** of that
        many terms is still applied, as `fts @@ !!websearch_to_tsquery(…)`
        (one parameter, no index); it parses as far as the message's own
        exclusion does (8,000 terms, not 20,000).
      - Old against new on a scratch copy of the DGX chunks: identical
        documents at every length, and as fast or faster (600 pasted
        words: 194 ms and 35 ms). The spec has the table.
      - Pinned in `tests/test_attachment_text_match.py` (nesting equal at
        64 and at 2,000 terms; Postgres runs the 2,000-term statements; a
        document lacking one unchained word is refused) and end to end in
        `tests/test_attachment_keyword_search.py`. Nine mutations each
        fail a test.
      - **The two index-eligibility plan tests turn index scans off as
        well as sequential ones.** With only `enable_seqscan = off` the
        planner could walk `attachment_chunks_blob_idx` for the `DISTINCT`
        and filter on `fts`, depending on statistics: one failed on the
        shared test database right after autoanalyze visited the table.
    - **Messages are matched as `m.id = ANY(ARRAY(SELECT …))`**, never
      `EXISTS` or `IN`: the array is computed once, so the planner can still
      take the primary key for a rare word and the date index for a common
      one. Pinned by `tests/test_attachment_keyword_plan.py`.
    - **Documents drive the join to their messages**
      (`carrying_messages_sql`: `CROSS JOIN LATERAL (… OFFSET 0)`). As a
      plain `JOIN … ON attachments @> …` the planner, having estimated 13
      documents for 538, scanned `messages` and tested every message
      against every document: arm 1 took 3.1 s for `qantas`. Pinned with
      bitmap scans off, where a plain join has to show its join filter.
      Arm 4's own join (older code) was left as it is.
    - **The exclusion is a positive question** (chunks holding any
      excluded term). `fts @@ !!websearch_to_tsquery(excluded_text)` means
      the same and cannot use the index: 105 ms against 5 ms for `-qantas`.
      It is computed once per arm, so five times in a ranked search.
  - **Two lexical votes.** Arm 1 (`arm_bm25_messages`) adds an attachment
    half: the best matching document a message carries, scored by its best
    chunk's `ts_rank_cd` at the body's weight, summed with the message half.
    An attachment-only hit reports that chunk, so its snippet shows the
    attachment. Arm 5 (`arm_attachment_text.arm_bm25_attachment_chunks`)
    ranks chunks that hold the whole query, **one hit per message** (fifty
    matching chunks of one long document would otherwise cast fifty votes),
    with the message filters applied before its limit and at most
    `arm4_fanout_cap` messages per document. `rrf_fuse` takes five arms.
    Words in different chunks of one document get arm 1's vote only.
  - **A date-sorted hit found only through an attachment carries a
    snippet** (`search/attachment_hits.py`): `snippet_source` is
    `attachment` and `attachment_filename` names the file. One statement
    per text-walk page finds the candidates, and a second runs only when
    there is one. A hit whose subject,
    body or file names matched still has no snippet there.
  - **No chunking limit.** `search.extractor_max_extracted_chars` defaults
    to unset; a document used to be cut at 1,000,000 characters. `0040`
    deletes the chunks of the documents that were cut (they end in
    `chunking.TRUNCATION_MARKER`), and the lazy chunker re-chunks them
    whole. `search-status` reports `attachment_texts_unchunked`, composed
    from `embed_worker.UNCHUNKED_TEXT_FROM_SQL`, the chunker's own claim.
  - **How retrieval is planned is its own rule,
    [src/localmail/search/retrieval_plan.py](../../src/localmail/search/retrieval_plan.py),
    and both halves came from measuring, not from a test.**
    - **No retrieval statement is prepared** (`prepare=False` on all five
      arms, the walk and the snippet lookup). psycopg prepares a statement
      after its fifth run on a connection and Postgres then moves to a
      generic plan, which cannot know how common a word is: the date page
      for `invoice total` took 150 ms for ten runs and **7 s from the
      eleventh**. Pinned by reading `pg_prepared_statements` after twelve
      runs on one connection (`tests/test_search_statements_unprepared.py`),
      each of the eight sites mutation-checked. This also covers arms 2–4,
      whose SQL did not change.
    - **`SET LOCAL jit = off`** at the start of the walk and of
      `_retrieve_pool`. The planner expects 403 messages per document (1.4
      is real), so the lateral join is costed past `jit_above_cost`: 158 ms
      of compilation ahead of 22 ms of work. A direct caller of an arm
      function does not get it.
  - **Measured on a copy of the DGX archive** (40k messages, 33k chunks),
    medians, against `main`: date page 38 ms for `invoice` (11), 17–28 ms
    for two common words (3), 141 ms for `the invoice` (12); arm 1 50 ms
    (25), 34–46 ms (6–7), 186 ms (26); arm 5 1–24 ms (before the review
    round's chain; the spec has both tables). A word in most documents
    (`the`) costs 174 ms on the date page and 441 ms in arm 1, and fifty
    such words in one query 1 s and 3.6 s.
    **A whole ranked search on the live DGX archive** (query embedding
    included, no reranker; medians of 7): 268–370 ms for `invoice`, `invoice
    total`, `the invoice` and `qantas`; the date page 47–113 ms.
    **Not measured:** the Mac (about three times the archive).
  - **Checked on the live DGX archive:** ten codes that occur in one
    attachment and in no message were all found; the date page returned exactly
    the carrying messages, the ranked page had one at 1 (six times), 2 (three
    times) and 5 (once). What ranked above it was not looked at.
  - **A code joined to other text by `/`, `.`, `:` or `@` is not found.**
    `simple` reads `invoices/AB1234`, `AB1234.5` or `AB1234@…` as one path,
    host or number token, so 71 of 849 sampled code occurrences (8%) do not match their own
    chunk. `attachment_names` indexes file names twice for this reason (as
    written, and split on punctuation); attachment text and message bodies
    (`fts_v2`) do not. Doing it here means another generated column and
    another table rewrite.
  - **The eval gained Gate C** (`run_attachment_eval.py`): a code that
    occurs only inside one attachment ranks its message first and is the
    only hit under `sort=date`. The corpus's scanned fixture is drawn at
    24 px now: rapidocr could not read Pillow's 10 px default font, so Gate
    A had been failing on Linux. **docling-parse 7.24.1 raises
    `AttributeError: take_load_error`** while reporting a PDF it cannot
    load (encrypted, corrupt); the blob is still a `'docling'` poison pill,
    only the recorded message is misleading.
- **The search response has one constructor, and it refuses a fake page (#358).**
  `run_search` returned `dict[str, Any]` from two hand-written literals (the
  rowed path and the empty-ACL branch), so a wire field was a bare string key
  and a `MagicMock` page with an attribute unset *serialised* (as `{}` or
  `[]`) instead of raising — #345 and #353 both shipped that with the suite
  green. Now [src/localmail/api/search_response.py](../../src/localmail/api/search_response.py)
  holds the `SearchResponse` TypedDict and `search_response(...)`, the only
  way the response is built (pinned by an AST test over every `return` in
  `run_search`). It derives `total_estimate` (always `None`, #175) and
  `rewrite_skipped` (from the status, #176) once, and raises `TypeError` for
  every scalar field a fake could launder: a `sort_applied`, `rewrite_status`
  or `rewrite_note_code` outside its `Literal` (`SortMode`, `RewriteStatus`,
  `RewriteNoteCode`), a `rankable` that is not exactly a `bool`, a
  non-numeric `took_ms`, a `next_cursor` or `rewrite_note` that is neither a
  `str` nor `None`; `ValueError` for `rank` beside `rankable=False`. That pair
  check is #356's **wire** half (it covers the empty-ACL dict, which a
  `SearchPage.__post_init__` would not); since #356 `SearchPage` (which
  library and CLI callers see directly) and `PoolMetadata` (which library
  callers and api/ read through `get_pool_metadata`) refuse it too, through
  the same `sort_axes.ordering_pair_error`. `results` is not checked: hits are dicts from `_to_api_result`,
  and a fake *hit* is `_assert_wire_hit_fields`' job.
  - **The first cut checked only the three ordering fields, and review found
    a live fake behind the other four**: `test_serve_acl_routes.py`'s
    `_account_scoped_fake_searcher` shipped `rewrite_status`/`rewrite_note`/
    `rewrite_note_code` as `{}`. It surfaced only because removing
    `response_model=None` let FastAPI's model refuse it. Checking those fields
    then caught four more fakes doing the same, in `test_api_search.py`,
    `test_api_search_cursor_mode.py` and `test_api_search_pagination.py`
    (five tests), which no assertion had looked at. Before that, adding
    `rankable` to one `_page` fake in each of three files fixed 26 tests that
    shared them.
  - **The MCP `search` tool's `outputSchema` is typed now.** `main` already
    published one, `{"type": "object", "additionalProperties": true}`, and
    the SDK already validated against it, which checked nothing. Annotating
    `server.search` with `SearchResponse` makes all ten keys required and
    types them (enums for the `Literal`s, `null` for `total_estimate`), so an
    MCP fake returning a partial dict is refused; return a real
    `search_response(...)` (`tests/_search_response_fakes.py`). Pinned
    against the published schema, key set and types.
  - **The HTTP route is annotated `SearchResponse` with
    `response_model=None`.** On `main` the `dict[str, Any]` annotation made
    FastAPI validate and serialize through pydantic; now it is
    `jsonable_encoder`. Output is byte-identical for every value a real page
    carries, but two things moved: `/openapi.json` publishes `{}` for the 200
    schema (was a generic object), and a non-finite `score` would now be a
    500 where it was `null` (#361 keeps real scores finite). Tool results
    are unchanged on MCP; only the published schema changed.
- **Search filters are honoured or refused, never dropped (#364).** Design:
  [docs/superpowers/specs/2026-09-14-search-request-honesty-design.md](../../docs/superpowers/specs/2026-09-14-search-request-honesty-design.md);
  plan: [docs/superpowers/plans/2026-09-14-search-request-honesty.md](../../docs/superpowers/plans/2026-09-14-search-request-honesty.md).
  #364 reported `has_attachment` as ignored. **The filter worked; the hit flag
  did not**: `has_attachments` was `attachment_filename is not None`, i.e.
  "the matched chunk was an attachment's".
  - **The rule:** `search/attachment_presence.py::HAS_ATTACHMENT_SQL` is the
    one rule. It is composed by `_filter_sql` (`NOT` of it for `false`), by
    `_hydrate`'s SELECT and by `date_keyset.ROW_SQL_TEMPLATE`, so the filter
    and the flag cannot disagree. A `CASE` guards `jsonb_array_elements`, which
    raises on a non-array, and the column has no CHECK. The price is that a
    malformed row reads as "no attachments", so `has_attachment=false` admits
    it (#280's guard makes the same call).
  - **An image embedded in the HTML body is not an attachment (#365,
    `api_minor` 8).** A part is *embedded* iff it is an image, the body shows
    it through `<img src="cid:…">`, and it is at most 1 MB: 2,506 of the 7,686
    DGX messages with stored parts hold nothing else (3,356 of 16,819 on the
    Mac by the issue's count, which knew no size limit).
    - **Only stored parts reach the rule, and since #484 the nested ones are
      stored** (see "Parts beside the HTML body" below). Until then
      `iter_attachments()`, which walks the top-level part's direct children,
      was all the parser read, so an image in a `related` nested in
      `alternative` or `mixed` was not stored, listed or shown at all.
    - **Neither a `Content-ID` nor `Content-Disposition` decides it.** 2,033 of
      9,228 PDFs on the Mac carry an unreferenced Content-ID, and clients send
      shown images as `attachment` or with no disposition.
    - **"Is an image" is checked** (review of #483): a MIME type `image/…`, or
      an image's file name, since 43 of 9,150 shown images on the DGX came as
      `octet-stream` or `text/plain`. Without it a sender could hide a PDF by
      naming it in an `<img>`. Every writer of the mark reads the part's own
      type, never the blob row's (first writer wins): the embedded backfill
      did read the row's until #487, see below.
    - **One reading of a reference.** `sanitize.embedded_image_cids` uses the
      sanitizer's parser, allowlists and `cid_reference`, and `cid_map` says
      which part an id leads to for the reading pane and the rule alike (of
      several sharing one, the last). Unrecognised references (CSS `url()`,
      `background=`, a percent-encoded id, an image inside a `<form>`) leave
      it counted: over-counting never hides a file.
    - **Decided in Python at write time, read as a flag in SQL.**
      `write_attachments` stores `"embedded": true`; `HAS_ATTACHMENT_SQL` asks
      for an entry without it. Only a JSON `true` counts, on both sides. The
      expansion costs a 40k full scan 12 ms (3 before) and a date page 0.5 ms,
      so there is no column and no migration.
    - **What a sender can make this parse cost is bounded, because it runs
      when mail arrives.** A failed allocation in nh3 aborts the process: no
      `except` sees it, nothing reaches `failed_messages`, and the restarted
      daemon fetches the same mail again.
      - `_BLANKED_TAGS_RE` blanks formatting tags first. An HTML parser
        re-opens unclosed ones in every later block, so an 89 KB body took
        8.7 GB. The length and tag caps alone did not stop it.
      - `MAX_EMBED_SCAN_CHARS`, `_TAGS`, `_TOKENS` and `_CHARS_X_TOKENS` bound
        what is left: time
        is quadratic in nesting depth, and grows with body length times the
        distinct attributes on one tag. Past a cap nothing is embedded; the
        backfill reports how many messages that is.
      - **The length cap is 1,000,000** (500,000 until 2026-12-29). Nine DGX
        newsletters of 506,575 to 787,448 characters were past the old one:
        the 4 counted at #483, and 5 whose only parts came with #486's
        backfill. All their parts are images the body shows; each scan takes
        10-20 ms. One body with stored parts is still past the caps.
      - **The worst shape found costs about 8 s at the caps, not the "about
        1 s" recorded at #483**: one tag with thousands of distinct
        attributes, then repeats of the last, each compared with all of them.
        67 MB, and nh3 releases the GIL, so only the thread storing that mail
        waits.
      - **`MAX_EMBED_SCAN_CHARS_X_TOKENS` (10^10) is what kept that at the old
        cap's cost** when the length cap doubled; without it the same shape
        took 10-15 s. The closest DGX body inside the other caps is at
        8.6 x 10^9 (709,641 characters, 12,064 tokens).
      - The two older hostile bodies are refused or short, so they never
        tested the length cap; a third fills it.
      - Pinned by running hostile bodies in a child process with a 2 GB limit.
      - `sanitize_html` itself is **not** bounded: opening such a mail in
        `serve` still has the full cost (older than #365).
    - **An exception in nh3's `attribute_filter` is re-raised by `_clean`.**
      nh3 only prints it and keeps the attribute unfiltered, which also
      swallowed most Ctrl-Cs that landed in a parse.
    - **A shown image over `MAX_EMBEDDED_IMAGE_BYTES` (1 MB) is an attachment**
      (operator decision): it is usually a photo a mail app put in the body.
      Of the 20 shown images over 2 MB on the DGX, 16 were JPEGs and 11 had a
      camera's file name; between 300 KB and 1 MB almost none did. A photo
      shrunk below the limit is still taken for decoration. An unknown size
      counts. The limit is applied when the mark is stored, so changing it
      needs a backfill run.
    - **Old rows need `localmail backfill-embedded-attachments` once** (about
      10 s for 40k messages; restart the daemon first, or an old one keeps
      storing unmarked rows). Until then they count as before.
    - **The backfill judges a part by its own MIME type too (#487).** It read
      the `attachment_blobs` row's, which is the type of whichever mail
      brought those bytes first. Run after the nested backfill on the DGX it
      would have taken the mark off 23 nameless nested images first stored as
      `text/plain`, and 15 messages would have started counting as having
      attachments; the reverse (a document first stored as `image/…`, marked
      by the backfill and not by the writer) was reproduced in a test.
      Deployed on the DGX on 2026-12-28 (`8aa6b5e`): the dry run reports
      `0 of 8498` in 9.9 s.
      - **Only a message whose mark rests on a type is re-read.** The pure
        `embedded_images.parts_resting_on_type` names the parts the body
        shows that are small enough and whose file name does not say they
        are images. For a message with any, the backfill re-parses
        `raw_bytes`
        (`parser.parse_attachments`); for the rest no type can change the
        answer. On the DGX that is 369 of 8,498 messages with stored parts
        (2.3 s), where re-reading all of them is what costs the nested
        backfill 2½ minutes. Both directions are pinned in
        `tests/test_embedded_image_types.py`: where the gate says no, no
        type changes the mark; where it says yes, some type does.
      - **`mark_embedded` is two steps now**, `shown_parts` (the HTML scan)
        and `mark_shown`, so the backfill scans each body once for the gate
        and the mark.
      - **`attachments.part_blobs` is the one map of a mail's parts by their
        own size and type**, handed to the rule by the writer and both
        backfills. Of several parts with the same bytes, the last, as the
        writer always did.
      - **A part with no blob row stays unmeasured even when its mail is
        re-read** (`embedded_backfill.with_own_types`), so whether a sibling
        part triggered the re-read cannot change its answer.
      - **Where the mail cannot say, the message is left as stored**,
        logged and counted (`undecided`): a mail that no longer parses, and
        (review of #489) a part the re-parse does not reproduce. The first
        cut judged that second case by the blob row, which is #487's own
        mistake for the one entry that has no other source. So a row's
        *type* never decides a mark now; only its size is read.
      - **`unparsable`/`undecided` count only messages that needed the
        re-read.** A mail that no longer parses but whose marks rest on no
        type is handled from the database like any other.
      - **A message deleted under a dry run is passed over** (review of
        #489). A dry run holds no row, and the new raw read asserted the row
        was there. `nested_backfill` had the same assertion; both go through
        `embedded_backfill.raw_mail` now.
      - **The same bytes twice in one mail under two types are judged by
        the last part's type**, by all three writers alike
        (`part_blobs`). Pinned at the writer as well as at the map.
      - **Checked on the live DGX archive** with a read-only dry run: 0 of
        8,498 messages to change (15 before the fix), 3,296 with nothing but
        embedded images, which leaves the 5,202 with attachments that
        session 109 counted.
    - **The GUI keeps embedded images behind a toggle** (#486; it used to
      ignore `embedded`, its Rust struct dropping the field). The pure
      `gui/src/lib/attachment_groups.ts::groupAttachments` splits the list
      (only a literal `true` is embedded, so an older `serve` lists
      everything, as before), and `AttachmentsStrip` shows the files plus a
      "Show N embedded images" button, collapsed again for each message.
      - **Rows are keyed on the entry's position, not its `sha256`.** A mail
        that uses one image twice has two entries with one hash, and Svelte
        refuses a duplicate key; #484 makes that shape common.
      - **The Rust field is `#[serde(default)]` and is serialised**, pinned
        in `commands/messages.rs`: every frontend test mocks the Tauri
        command, so a dropped field passes vitest (#278's shape).
  - **Parts beside the HTML body in a nested `multipart/related` are stored
    (#484).** The pure
    [src/localmail/related_parts.py](../../src/localmail/related_parts.py)`::nested_related_parts`
    returns, for every `related` between the top level and the HTML body, each
    part but its root (the stdlib's `iter_attachments()` on that container,
    so `start` is honoured). By a dry run on the DGX, 2,122 of 40,278
    messages gain 7,122 parts: 649 new blobs, 88 MB.
    - **Nested parts come last, and nothing else about the message changes.**
      Entries are addressed by position (slice D), and the backfill for old
      mail can only append, so the parser appends too. For the same reason
      the `{attachments only}` placeholder still reads the top-level parts
      alone: a new message and a backfilled one must be stored alike. Pinned
      by `test_an_old_message_ends_up_stored_exactly_as_a_new_one`.
    - **Only a `related` on the way to the body, and only its leaves.** A
      part in a nested `mixed` is not this rule's (see #485), an attached
      mail is never entered, and the top level is skipped because the stdlib
      already yields it.
    - **A part whose file name the stdlib cannot read is stored nameless**
      (`parser._filename`, review of #486). `Content-Disposition: inline;
      filename*` raises `IndexError` out of `get_filename()` on 3.13. Nothing
      read a nested part's headers before, so unguarded such a mail would
      fail if it arrived after the upgrade and stay stored if it arrived
      before. Pinned at the seam, like #314's guard. The walk is iterative: it enters branches the
      stdlib's body search does not.
    - **Measured against the 5,287 DGX messages whose body shows a `cid:`
      image:** 2,761 missed at least one before, 753 after. Of those, 726
      name an image that is in no part of the mail (replies quoting a
      stripped image), and 27 are #485's.
    - **`localmail backfill-nested-attachments [--dry-run]`**
      ([src/localmail/nested_backfill.py](../../src/localmail/nested_backfill.py))
      re-reads every message's `raw_bytes` (about 2½ min on the DGX, one
      mail at a time in binary), stores the missing parts through the
      writer's own `entry_for`/`store_blob`, appends them and recomputes the
      `embedded` mark on that message. A mail the parser now raises on is
      logged, counted and left alone.
    - **`entries_to_append` counts, and takes the top-level parts off
      first.** Entries are compared on `(filename, sha256, content_id)` as a
      multiset, which makes a re-run a no-op. A stored entry is matched to a
      top-level part before it can stand for a nested one, so a nested part
      with an identical twin at the top level is still appended (review; the
      first cut took the twin as "stored already").
    - **Every part of the mail is judged by its own MIME type, not the blob
      row's**, exactly the map `write_attachments` hands `mark_embedded`. The
      row keeps the type of whichever mail brought the bytes first; 15 DGX
      messages carry a nameless nested PNG first stored as `text/plain`, and
      by the row they would have started counting as attachments (found by
      the live dry run, not by a test). The first fix covered nested parts
      only, so an existing top-level entry could still lose the mark the
      writer gave it (review).
    - **Both backfills lock the rows they rewrite** (`embedded_backfill.
      LOCK_ROWS_SQL`, `FOR NO KEY UPDATE` on the batch read; not in a dry
      run). Each reads `attachments` and writes the whole column back, so
      run together either could undo the other. Pinned from a second
      connection with `NOWAIT`.
    - **22 DGX messages newly count as having attachments**: 12 through a
      shown image over 1 MB, 6 through an image the body does not show, 4
      through a PNG sent as `application/octet-stream` with no file name
      (the #365 rule reads type and name, never the bytes).
    - **The real run on the DGX matched the dry run**: 7,122 parts on 2,122
      messages, 649 blobs, 87,769,429 bytes, 22 newly counting; a second run
      stored 0. Blob rows, entry counts and the files on disk were checked
      against those numbers afterwards.
    - **`backfill-embedded-attachments` can be re-run after it since #487**
      (see the #365 entry above). Before that fix it read the blob row's
      type and would have dropped the mark from the 23 nameless nested
      images (15 messages) the bullet above describes. Found by its dry run
      on the DGX after the nested backfill.
    - **A nameless part is stored as `attachment`** (the top-level rule,
      unchanged), so 313 more DGX messages match the one-word query
      `attachment` through the file-name index (184 did before).
  - **`false`:** `has_attachment: false` compiles to the DSL
    `has:no-attachment`. Any other `has:` value, and the contradictory pair,
    raise `QueryParseError`. An unknown value used to vanish from the query,
    not even kept as free text. **There is no literal form** — `has:pdf` in
    ordinary text is a 400, by design (loud beats a vanished token).
  - **`run_search` parses one string** since #367 (`_gate_query`): the
    query composed from the caller's unscoped filters, ahead of the
    empty-ACL short-circuit. It is the composition rather than the raw field
    because a `has:` in `query` contradicting the structured filter exists
    only in a composed string; left to the Searcher it would arrive as a bare
    `QueryParseError` past `except SearchArgumentRefused`, a 500. Its free
    text feeds cursor planning and the empty-ACL `sort_applied`/`rankable`.
    - **#366 shipped three parses and a refusal naming the open quote**,
      because filter tokens then *trailed* the free text: `query='has:"'`
      passed both early gates and swallowed `account_id:1` into the `has:`
      value inside the Searcher (a 500), so each rowed branch re-parsed its
      ACL-scoped composition, and the message named the quote instead of
      quoting `account_id:3 account_id:7` back at the caller. All of it is
      retired: see #367 below.
  - **Filter tokens are composed ahead of the free text (#367).** With the
    free text first, an apostrophe (`O'Brien`, `don't`) or any unclosed quote
    ran to the end of the string and swallowed every filter token and the
    ACL's `account_id:` tokens into free text. When that still parsed, the
    request was a 200 with its filters gone: a folder chosen in the GUI tree
    was ignored, and the swallowed tokens became FTS terms and polluted the
    embedding.
    - **Why first is safe:** every filter token is self-contained. Ids are
      ASCII digits, dates one ASCII token, `has:` a constant, `lang`
      refused if it carries whitespace or a quote, quoted values stripped of
      `"` and non-empty (those two refusals were #366's prerequisites). So
      the free text starts with the tokenizer in its initial state, and
      `parse(composed).free_text == parse(free_text).free_text` holds for
      every input the composition parses, unbalanced quotes included,
      exactly and without a `.strip()`. Pinned by
      `test_api_search.py::test_build_query_string_is_free_text_neutral` and
      `test_api_search_filters_before_free_text.py`, which also asserts that
      no quote in the free text can reach a filter token. That is a claim
      about tokenization only: the free text's *operators* still reach the
      filters (precedence, below).
      - **A date's shape is checked, not left to `strptime`**
        (`api.search._DATE_SHAPE`, review of #376). `strptime`'s `%d` takes
        a space, so `2020-01- 1` validated and then split into
        `after:2020-01-` plus a stray `1`: a 400 naming the wrong key with a
        truncated value. It also admits non-ASCII digits. The shape is one
        ASCII token, `\d{4}-\d{1,2}-\d{1,2}` — **unpadded month and day
        stay accepted on purpose**. A first cut required `\d{2}` and a
        second review caught it: the query parser accepts `after:2020-1-1`,
        and the GUI moves a typed date into a structured filter, so a
        stricter structured rule 400'd a search the query had accepted, on
        Enter. The client absorbs only a typed date of the same shape.
      - **The rowed branches still map a `QueryParseError` from the
        Searcher to a 400**, as a backstop beside the family catch. No input
        reaches it — the ACL-scoped composition differs from the gate's only
        by digit tokens — but #366's per-branch re-parse had been that
        backstop, and removing it left the next divergence a silent 500.
        The class is named, so no other `ValueError` is relabelled.
      - **The end-to-end pin runs against a real archive**
        (`test_a_folder_filter_restricts_the_rows_of_an_apostrophe_query`,
        through `run_search` and the MCP wrapper). It asserts equality with
        a non-empty set because before the fix the swallowed id tokens
        became FTS terms and matched *nothing*, so an absence assertion
        passes against the bug; and since #373 it seeds `O'Brien` (see the
        #373 bullet below).
    - **What it retired:** the gate-vs-Searcher divergence #324's review
      documented as live (the `from:"`/`"` class; see the #324, #326, #345
      and #353 notes, annotated in place), #366's per-branch re-parse and
      its open-quote message, and `query.unclosed_quote`. The two
      `SearchArgumentRefused` catches in `run_search` are backstops again,
      kept because a future divergence would otherwise be a 500.
    - **Deliberate consequence — precedence flipped.** `parse_query` keeps
      the last value of a scalar operator, so a query operator
      (`from:bob`, `after:2020-01-01`) now out-votes a conflicting
      structured filter; the filter used to win. Both are the silent
      last-token-wins **#369** tracks, and the operator chose not to add
      machinery preserving one silent winner over the other. Conflicts
      between two structured filters are unchanged (`date_from` still beats
      `after`), `has:` still refuses, and list filters are still unioned.
      Pinned by `test_a_query_operator_now_outvotes_a_conflicting_structured_filter`.
      - **The agent-facing descriptions say so.** `from_addr`/`to`/
        `subject` said "must contain" and `date_from` "Lower bound", and
        README's "don't send both" is not something an agent reads, so
        each description names its overriding operator. Pinned against the
        *published* schema (`test_mcp_server_build.py`), for #308's reason.
      - **The GUI sends both, so its chips had to learn it** (review of
        #376). `SearchBar` submits the typed query with the stored filters,
        and the chips render the stored filters only, so `from:bob` typed
        over a "From: alice" chip searched for bob under a chip saying
        alice — #345's control asserting a state not in effect. `submit()`
        now runs `filter_parse.absorbConflictingOperators`: a typed
        `from:`/`to:`/`subject:`/`after:`/`before:` that *contradicts* a
        chip replaces the chip's value and leaves the query. It becomes a
        structured filter, so no quote elsewhere in the text can swallow it
        and the chip is what is applied. A typed operator with no chip, or
        matching its chip, is left in the box, so nothing changes for a
        search that has no conflict. `has:` (refused on conflict) and
        `lang:` (unioned with the structured filter) are not
        touched, and a typed date is absorbed only when it is shaped like
        one (`after:last-week` stays in the query for the server to refuse).
        The popover seeds scalars typed-first to match.
        - **The rebuilt query goes through `filter_parse.joinTokens`, and a
          whitespace-only re-quote was the first cut's defect.** The client
          tokenizer drops `"` and reads `'` literally; the server's opened a
          quote at `'` until #373. So a kept one-word `"don't"` re-joined
          bare swallowed every later token server-side — a
          `has:`/`lang:`/`to:` the user
          never touched, dropped to fix a chip. `joinTokens` wraps any token
          holding whitespace **or** `'` in `"`, inside which both tokenizers
          read `'` literally; tokens never contain `"`, so the wrapping stays
          balanced. Verified across languages on 20,000 random queries: 0
          server-token mismatches, against 9,779 for a bare join and 8,750
          for whitespace-only quoting. Splicing the absorbed spans out of the
          raw string was rejected: removing a token that holds an apostrophe
          changes the server's quote pairing (`it's from:o'brien
          has:attachment` then loses `has:`). `extractDslFilters().freeText`
          uses the same join, which fixes the popover's Apply too — it had
          the bare join on `main`.
          (#421 later made a token *typed* with quotes come back verbatim,
          so `to:"bob smith"` stays `to:"bob smith"` rather than becoming
          `"to:bob smith"`; the wrapping above now applies to unquoted
          tokens and to the apostrophe-outside-quotes fallback. The 20,000
          figure measured the old join; the new one was re-measured in
          #421's review, 3 seeds × 30,000 queries over `a b O R x - " '`
          and space, rebuilt by the real `joinTokens` and read by the real
          `_tokenize`: 0 queries where the server's tokens differ from the
          client's, against 51 with the apostrophe guard removed.)
        - **One imprecision, from reading with the client tokenizer.** An
          unclosed `"` runs to the end of the string on the server but is
          re-split here, so an operator after it is absorbed where the server
          would have kept the chip (`"foo from:bob`), and an unclosed value is
          cut at its first space (`from:"bob smith` absorbs `bob`). Before
          #373 the server also opened a quote at `'`, which added two more
          (`'from:bob'` extracted there and not here; `don't from:bob` hiding
          the operator there and not here).
        - **Removing an After/Before chip clears its `dateFrom`/`dateTo`
          twin.** The popover writes both and seeds from the twin, so a
          removed date came back on the next Apply, and the leftover twin
          kept `hasNoScope()` false so the last chip's × never reset.
    - **#373 closed the other half: `'` is literal text, `"` the only
      quote.** The tokenizer used to open a quote at `'` and drop it, so
      `O'Brien` reached the arms as `OBrien`, which no tsvector holds (`'o'
      'brien'`); `websearch_to_tsquery` reads `O'Brien` as `'o' <-> 'brien'`,
      which matches. The issue's other option (`'` opens a quote only at a
      token's start) was not taken: it keeps a second quote syntax nobody
      documented, and the GUI's tokenizer already reads `'` literally, so
      the two now agree. Cost: an undocumented `from:'Anna Schmidt'` splits
      (write `"`), and `has:'attachment` is now an unknown `has:` value (a
      400). The GUI's `joinTokens` still wraps `'` tokens in `"`: harmless
      here, and still needed against a pre-#373 server. Pinned in
      `test_query_parser.py` and end to end by
      `test_a_folder_filter_restricts_the_rows_of_an_apostrophe_query`, whose
      seed is spelled `O'Brien` now (it was `OBrien` to dodge this).
    - **The CLI's `localmail search` composes flags first too (#374).** It
      had its own composer, free text first and flag values unsanitized, so
      an unclosed `"` swallowed every flag and the command exited 0
      unfiltered. The rule is the pure
      [src/localmail/cli_search_query.py](../../src/localmail/cli_search_query.py)`::compose_cli_query`;
      every string flag value (`--account`, `--folder` and `--label`
      included, which were emitted unquoted or unstripped) goes through
      `search/query.py::quoted_filter_value`, the stripping rule
      `api.filter_values.quote_value` now delegates to, so the two composers
      cannot quote differently. A value of only quotes is a `UsageError`.
      Same precedence flip as #367: a query operator now out-votes its flag
      (#369). Pinned by `tests/test_cli_search_query.py` (#367's two
      properties over hostile free text, plus injection through a flag
      value) and two `CliRunner` tests in `test_cli_search.py`, both RED
      against the old `cli.py`. Since #305's search-catch half, a
      `QueryParseError` from the query text is a usage error (exit 2), not a
      traceback.
  - **An empty or unparsable fixed-shape operator is refused (#378).**
    `after:`, `before:`, `has:`, `account_id:` and `folder_id:` with no value,
    and an id that is not ASCII digits (the wire's `parse_int_id` rule:
    `+7`, `-1`, `1_0` and `٣` included), raise `QueryParseError` (a 400 at `_gate_query`, a
    usage error in the CLI). They used to fall back to free text, so `has:"`
    searched for the word "has" and flipped the query to rankable. The set is
    `query._FIXED_SHAPE_OPERATORS`. **The text operators are left out on
    purpose**, per the issue's own caution: an empty `subject:`/`to:`/`from:`/`label:`/
    `account:`/`folder:`/`attachment_name:` stays free text (not with a dash
    in front, see #498 below), because
    `subject: meeting` and `reply to: bob` are ordinary queries. Pinned by
    `tests/test_query_operator_values.py`.
  - **A fixed-shape operator with a leading dash is refused (#496).**
    `-from_me:true`, `-has:attachment`, `-after:…`, `-before:…`,
    `-account_id:…` and `-folder_id:…` raise `QueryParseError` naming the
    operator (`query._parse_negated`). Each used to be free text,
    and not the harmless kind the issue describes ("an excluded word no
    message holds"): `websearch_to_tsquery('simple', …)` splits at the colon,
    so `invoice -has:attachment` is `'invoice' & !'has' & 'attachment'` (mail
    holding "has" left out, the word "attachment" required) and
    `-from_me:true` is `!('from' <-> 'me') & 'true'`. A 200 either way.
    Read off the DGX's Postgres. For `has:` and `from_me:` the message ends
    with the form to write (`from_me:false`, `has:no-attachment`; both forms
    when the value is unknown or empty).
    - **Refused (the issue's option 1), not read as the opposite value**
      (its option 2). A 400 can later become an answer without breaking a
      caller; an answer cannot become a 400.
    - **Judged on the raw token, so `"-from_me:true"` in quotes stays a
      phrase**: inside quotes a dash is not a negation in the free-text
      reading either (#419), and it is the way left to search for the text.
      `-"from_me:true"` and `-from_me:"true"` are refused: quotes never hid
      an operator. Any number of dashes counts, since `--from_me:true`
      (websearch's "require this word") filtered nothing either.
    - **The text operators exclude instead** (#498, the next entry).
    - **No `api_minor` bump**: nothing was added, like #364 and #378.
    - Pinned by `tests/test_query_negated_operator.py`, whose first test
      fails when `_FIXED_SHAPE_OPERATORS` gains a member the refusal test
      does not cover, plus two rows in `test_api_search_malformed_query.py`
      (HTTP and MCP share that gate) and one in `test_cli_search.py`.
  - **A negated text operator leaves mail out (#498, `api_minor` 10).**
    `-from:`, `-to:`, `-subject:`, `-label:`, `-account:`, `-folder:`,
    `-attachment_name:` and `-lang:` in the query; `filters.not_from`,
    `not_to`, `not_subject`, `not_attachment_name`, `not_lang` (a string or a
    list) over HTTP and MCP. Operator ruling: a real filter, not a refusal.
    Before, `-from:alice` was `!'from' & 'alice'` and required the word.
    - **The predicates are one table**,
      [src/localmail/search/text_filters.py](../../src/localmail/search/text_filters.py),
      read by the filter and by its exclusion, so an exclusion is the exact
      complement. `SearchFilters.excluded` holds `Exclusion(op, value)` pairs
      and `_filter_sql` appends one clause each, so every arm, the date walk
      and a grown pool have them.
    - **`IS NOT TRUE`, never `NOT`.** `from_addr ILIKE x OR from_name ILIKE x`
      is NULL for a message with no display name, and so is its `NOT`. On the
      DGX archive (40,315 messages) a plain `NOT` lost 2,078 messages from a
      `-from:` search and 54 from a `-subject:` one, silently. Filter plus
      exclusion add up to the archive for all eight operators there.
    - **So unknown is kept**: `-lang:de` keeps mail with no detected
      language, where `lang:de` leaves it out.
    - **They only narrow**, so the ACL clamp needs no change. `-account:`
      compares names in SQL and needs no resolved ids.
    - **A name nothing has excludes nothing, and is logged, not refused**
      (`text_filters.UNKNOWN_NAMES_SQL`: account, folder, label): a refusal
      would tell an API user which names exist. The positive filter shows the
      mistake as 0 hits; the exclusion returns a normal page that still holds
      the trash, so `-folder:Trash` (Gmail's is `[Gmail]/Trash`) is not used
      as an example anywhere.
    - **A language that is no two-letter code is refused** (`-lang:german`,
      `not_lang: "en-US"`), for the same reason. There it leaks nothing.
      `lang:german` still finds nothing.
    - **`%`, `_` and `\` are literal in `from`, `to`, `subject` and `label`,
      filter and exclusion alike** (`text_filters._literal`). They were LIKE
      wildcards: `-from:john_doe` hid `johnXdoe` as well, unseen, and
      `label:INBO\` was an unhandled 500 (`InvalidEscapeSequence`), on `main`
      too, but only in an archive with a folder name that reaches the
      backslash. The documentation always said "substring". This narrows the
      positive filters: `label:%Trash%` used to work, undocumented.
    - **An exclusion next to an `OR` is refused.** It holds for the whole
      query, so it cannot be one alternative, and lifting it out left the
      `OR` behind as a required word. One cost: a structured exclusion with a
      query that starts with a bare `or` is refused as well, because the
      composer puts filters first; the message says to quote the word. The
      positive operators still leave the `OR` behind (#500, open).
    - **`MAX_EXCLUSIONS` (100) per query**, refused past it: each is a clause
      with its own parameters, and Postgres takes 65,535 of those.
    - **Two dashes are refused**, since websearch reads `--word` as requiring
      it. An empty value is refused too, unlike `subject: meeting` (#378):
      `-from: alice` as text requires "alice", the opposite of the request.
    - **No structured form for label, account or folder names**, as for the
      positive filters, and none for `folder_ids`.
    - **An operator must be excludable or fixed-shape**: a test fails when a
      new one is neither, or its negation would be free text again.
    - The structured half lives in
      [src/localmail/api/filter_values.py](../../src/localmail/api/filter_values.py)
      with the quoting rules it shares (`quote_value`, `language_code`).
    - **Measured on the DGX**, read-only: the date page takes 1 to 16 ms with
      one exclusion (5 ms without), 65 ms when nearly everything is excluded.
      A ranked search is unchanged at about 1.3 s, 1.6 s with 100.
    - Pinned by `tests/test_query_exclusions.py`,
      `tests/test_search_exclusions.py` (the complement, on both retrieval
      paths) and `tests/test_exclusions_wire.py`.
  - **Unknown keys:** unknown filter keys (`filter_key_error`, inside
    `build_query_string`) and unknown top-level fields (the route, via
    `extra: "allow"` + `model_extra`) are a 400 problem+json naming the key.
    `forbid` was not used: FastAPI answered it with a 422 whose `detail` is
    an array, not problem+json.
  - **Every schema error on `/v1/search` is a problem+json 400 (#370, #389).**
    The search router's `route_class` is
    [src/localmail/serve/request_validation.py](../../src/localmail/serve/request_validation.py)`::ProblemJsonValidationRoute`,
    which re-raises FastAPI's `RequestValidationError` as `ValidationFailed`,
    so the existing `APIError` handler renders it. `detail` is the pure
    `validation_detail`: one `loc: msg` per error, `body.` dropped,
    `"; "`-joined. Before it a client rendering `detail` (kastellan) got a
    string for one mistake and an array for the one beside it.
    - **A body that does not parse is two more shapes, both mapped.**
      Malformed JSON's `loc` is `("body", <char offset>)`, so dropping `body`
      rendered `1: JSON decode error`, which reads as a list index; it is
      `body: JSON decode error at position N: <reason>` now. A body that is
      not UTF-8 never becomes a `RequestValidationError` at all — FastAPI
      raises a bare `HTTPException(400)` — so the route class maps that too,
      as `body: There was an error parsing the body`. Both found in review.
    - **Scoped to the search router, not app-wide** (#370's option 1).
      Option 2 changes every route's 422 and needs the GUI's and kastellan's
      error handling checked first; `test_other_routes_keep_fastapis_422`
      pins the scope.
    - **#389 is closed by it rather than by typing `fields` as `Any`.**
      Retyping covered 2 of #370's ~9 shapes, blanks the OpenAPI type, and
      adds a second type check beside pydantic's. `snippet_chars` stays `Any`
      for a different reason: lax coercion is a silent **200**, and a
      handler only sees failures. `fields_error`'s type branches stay, for
      library callers.
    - **The GUI is unaffected in practice** — its body is built from typed
      Rust structs — but note `search_paging.isCursorRejected` stops the
      scroll on any 400, which is the right reading of a schema error too.
    - **An unknown MCP tool argument is still dropped (#368).** FastMCP's
      `ArgModelBase` sets no `extra`, and there is no supported per-tool
      hook, so "refused" is an HTTP property today. (**Fixed since**: refused
      over MCP too, see `docs/dev/mcp.md`.)
    - **`tests/test_serve_search_request_keys.py` reads the GUI's Rust wire
      structs** and requires every field to be a supported key. With
      refusal, a Rust field the server lacks turns every GUI search into a
      400, and `gui-ci` mocks the server. The reader refuses `rename_all`
      rather than guessing. **It also reads the TS wire interfaces in
      `gui/src/lib/api/search.ts` and requires every key there to be a Rust
      field (#371).** serde drops unknown fields, so `lang`, `date_from` and
      `date_to` were set by the frontend and silently discarded at `invoke`,
      so the `lang` chip and the `defaultLanguage` setting never applied.
      Both suites see only their own half, which is why the pin reads both
      files. Two consequences of the setting going live: it is stored only
      when shaped like an ISO 639-1 code (`en us` would make every search a
      400, `english` would match nothing), and it renders as a read-only
      `Language: xx (default)` chip, since it filters out every message
      whose `body_lang` is NULL.
    - **`lang` takes a list on both transports** (`str | list[str]`, the
      rest of #370). `_filter_tokens` always unioned a list, so the wire was
      the only thing refusing it. Each member gets the single string's
      refusals, and a bad member refuses the whole request rather than being
      dropped beside its siblings. An empty list is refused like `""`: the
      old `lang_v != []` guard composed no token, so once the wire admitted
      lists `[]` was a silent 200 over every language (review of #417).
      A non-string member is pydantic's 400:
      v2 does not coerce an int to `str`. It is the model's first real
      union, so its schema errors carry pydantic's branch tag
      (`filters.lang.str: …; filters.lang.list[str].1: …`); left as is, since
      it still names the field. Pinned through both transports in
      `tests/test_search_lang_list.py`, including the published MCP schema.
  - **Validation order:** filter values are validated **before** the empty-ACL
    short-circuit, since `run_search` composes and parses the query once,
    early (`_gate_query`), keeping only its free text. A malformed `date_from` from a grant-nothing
    caller used to be a 200 empty page.
    - **Two re-tokenizing values are refused too** (#366's review):
      - A `lang` containing whitespace or a quote. It is emitted unquoted,
        so `en has:no-attachment` injected a filter and `en'` swallowed
        every token after it.
      - A `from`/`to`/`subject` value that is empty once `quote_value`
        strips its quotes. `subject:""` parses as the free-text token
        `subject:`.
      - An empty string is still an absent filter.
  - **A NUL (U+0000) or a lone surrogate anywhere in the query is refused
    (#377)**, by `search/query.py::_reject_unstorable`, called per token
    inside `parse_query`. Postgres `TEXT` cannot hold a NUL (psycopg raises
    `DataError`), and a lone surrogate — JSON `"\ud800"` decodes to one and
    pydantic's `str` accepts it — cannot be encoded as UTF-8 (psycopg raises
    `UnicodeEncodeError`). Both were an unhandled 500 on HTTP and, on MCP,
    FastMCP's generic `ToolError` carrying psycopg's raw text. The surrogate
    half was found in review; #377 named only the NUL.
    The rule sits in the **parser**, not in `build_query_string`, because
    every path parses before any IO: `_gate_query` (ahead of the empty-ACL
    short-circuit, mapped to a 400), `Searcher.search` (a library caller gets
    a named `QueryParseError` before any connection opens), and the
    structured filters arrive composed into that same string. **The CLI is
    not covered by that**: since #305's search-catch half `cli.py` maps a
    `QueryParseError` to a usage error (exit 2) — moot for a NUL, which argv
    cannot carry. Every character lands in some
    token (the tokenizer drops only whitespace and quote characters), and the
    refusal names the operator that token belongs to, else `query`.
    **Refused, not stripped** with `pgtext.strip_nuls`: that rule is for
    *stored* text, and stripping a query answers a different question with a
    200. Pinned per field and per character across parser, a real `Searcher`,
    `run_search` (both ACL shapes), the HTTP route and MCP `call_tool` in
    `tests/test_search_nul.py`. The refusal's phrase is asserted, not just
    its `field: ` prefix, because `has:` and `after:` have refusals of their
    own sharing it. Mutation-checked: deleting the call fails 83 of 84 (the
    positive control survives), and disabling only the surrogate branch fails
    exactly the 41 surrogate cases.
  - **`query`:** optional **and nullable** on HTTP and MCP (`str | None`,
    normalised to `""` at the transport). Only an *omitted* query worked at
    first, and `null` was FastAPI's 422, which is what a client modelling
    the field as `Option<String>` sends.
    - **The MCP half is pinned through `server.call_tool`**, not the raw
      function: the SDK's argument model is what rejected `null`.
- **Hard ACL clamp inside the Searcher**: the ACL is enforced in **two**
  places, and both are load-bearing. `api/search.py::_scope_filters_by_acl`
  intersects the caller's *structured* `account_ids` filter and
  short-circuits an empty intersection to an empty page; but the ACL then
  travels to the Searcher as `account_id:` **DSL tokens in the query
  string**, and `parse_query` unions every `account_id:` token regardless of
  origin — so a token smuggled through the untrusted free text OR-widened
  `m.account_id = ANY(...)` past the grant. `Searcher.search` therefore takes
  `allowed_account_ids: list[int] | None` and pipes `parsed` through
  `_clamp_account_ids_to_acl` **after any smart rewrite and before every
  retrieval branch** (hybrid pool, `sort=date` lexical keyset, empty-query
  fallback), so the cached pool inherits the clamped filter and
  `continue_page` / `grow_pool` stay scoped without re-clamping. `None` means
  "no ACL" (CLI / local callers keep full DSL power); an **empty list** is a
  real grant-nothing ACL. The parameter is **keyword-only with no default**
  (#234) — `None` has to be written at the call site. It shipped defaulted in
  #229 and that was the residual hole: forgetting the kwarg produced a silent
  full-archive search, no `TypeError`, no failing test — the same footgun shape
  #67 removed from `open_attachment_bytes`. Pinned by
  `test_search_acl_clamp.py::test_search_requires_an_explicit_allowed_account_ids`.
  Two traps to preserve:
  - **An empty id set collapses to `_NO_ACCOUNT_SENTINEL = -1`, never `[]`.**
    `_filter_sql` treats an empty list as falsy and drops the clause
    entirely — i.e. *all accounts*, the exact inverse of the intent. The same
    trap bit `_resolve_account_names` (all `account:NAME` values unknown →
    `accounts=[]` → matched everything while logging "matching no rows"); it
    uses the same sentinel now.
  - **Only `account_ids` is clamped, deliberately.** `account:NAME` resolves
    into the separate `filters.accounts` field, which `_filter_sql` emits as
    its own `AND` clause — it can only intersect, never widen. Same for
    `folder_id:`, whose union is bounded by the account clause. Tests in
    `tests/test_search_acl_clamp.py`.
- **Server-side subscription cursors on `/v1/changes`**: migration
  `0032_channel_subscriptions.sql` adds `channel_subscriptions`
  (one row per `(user_id, name)`, `cursor BIGINT`, FK to
  `api_users` `ON DELETE CASCADE`). `GET /v1/changes?subscription=<name>`
  reads the stored cursor instead of a client-supplied `since` (the two
  are **mutually exclusive**, 400 if both are given);
  `POST /v1/changes/ack {"subscription","cursor"}` → 204 advances it.
  Lets a polling client be stateless — poll, process, ack — instead of
  re-reading the 200-message tail after every restart. Invariants, each
  with a test in `tests/test_serve_changes_route.py`:
  - **A fresh subscription primes at the current tip, not the backlog**,
    so a first-time subscriber never replays old mail as new work.
    The tip is `_current_tip` — `MAX(id)` **with the same
    `changes_safe_horizon_s` filter the `since` branch applies**. Using a
    raw `MAX(id)` here would be a silent permanent-loss bug: a tx that
    allocated a lower id can commit after one that allocated a higher id,
    so the cursor could start past a not-yet-visible message that no later
    poll would ever return. Note the horizon **bounds** this window rather
    than closing it — `date_received` defaults to the *transaction*
    timestamp and `sync_mailbox` commits per 50-message batch, so a batch
    slower than the horizon still races (pre-existing, applies equally to
    `since`).
  - **Acks are monotonic** (`GREATEST` in the upsert), so a stale or
    replayed ack cannot resurface processed messages.
  - **Creation is atomic.** `_claim_subscription` uses `ON CONFLICT
    (user_id, name) DO NOTHING RETURNING cursor` and the loser of a race
    re-reads the winner's cursor. A bare INSERT here raised
    `UniqueViolation` on two simultaneous first polls, which escaped as a
    **500** (only `APIError` subclasses reach the problem+json handler).
  - **An ack past the archive's highest `messages.id` is rejected (400).**
    Because acks are monotonic there is no API path back, so an
    out-of-range value (a timestamp, an overflowing BIGINT → a raw
    `NumericValueOutOfRange` 500) would silence the subscription for good.
    The bound comes from `_max_message_id`, which is deliberately
    **global — no ACL, no horizon** — because Postgres rewrites `MAX(id)`
    on the PK into a one-row `Index Only Scan Backward`. Do not "tighten"
    it to reuse `_current_tip`: that plan is an index scan over all of the
    caller's rows, acceptable once per subscription but not on every ack.
  - **Row growth is capped** at `serve.max_subscriptions_per_user`
    (default 32) on both the GET and the ack create paths, since a client
    deriving the name from a UUID would otherwise grow the table without
    bound. Advisory only — concurrent creates at the cap can overshoot by
    one; it is a resource guard, not a security boundary.

  Known gaps, filed not fixed: the SQL lives in `serve/routes/changes.py`
  rather than `api/`, so **MCP tools cannot use subscriptions** (#224); there
  is no reset/delete endpoint and the first `GET` has a write side effect
  (#225); and the safe-horizon precondition above is undocumented on the
  `since` path too (#227).

- **Mail the user sent is marked, and a search can filter on it (#493,
  `api_minor` 9).** Every search hit, `/v1/messages` and `/v1/changes` row and
  message detail carry `from_me`; `filters.from_me` and the DSL operator
  `from_me:true|false` keep one side. Asked for by kastellan, whose model
  listed invoices the user had sent as received ones.
  - **The rule is the pure
    [src/localmail/search/sender_identity.py](../../src/localmail/search/sender_identity.py):**
    the sender's address equals the address of one of the caller's accounts,
    case and surrounding white space ignored. A message with no sender is
    `false`. It repeats the `From:` header and proves nothing; README, the
    MCP guide and the published tool description say so.
  - **"The caller's accounts" are the accounts the calling localmail user is
    granted** (operator ruling: "all accounts belonging to the same localmail
    user"), decided in one function, `fetch_my_addresses(conn, *,
    allowed_account_ids)`. So a restricted key learns nothing about accounts
    it cannot see, and another user's account is not "me". `None` (the CLI,
    which has no user) means every account; an empty list is a real list and
    yields nothing. The parameter has no default (#234's shape). The listing
    passes its access list, **not** the `account_ids` filter: narrowing a
    listing does not make the caller's other accounts somebody else's.
  - **Both sides are normalised by Postgres with one expression**
    (`address_key_sql`: `lower(btrim(x, E' \t\n\r'))`, then the Gmail
    reduction below), then compared for plain equality. The filter does that in SQL (`FROM_ME_SQL`, one
    parameter, never NULL so `NOT` is the complement). The field does it in
    Python (`is_from_me`) over the key each row's SELECT returns
    (`SENDER_KEY_SQL`). Python never trims or lower-cases an address, so the
    two cannot differ on `lower()` for a non-ASCII address; a differential
    test binds them.
    - **The field is not `FROM_ME_SQL` in the SELECT list**, because that
      fragment has a parameter, and a SELECT-list parameter moves ahead of
      every WHERE parameter in `compose_browse_sql` and
      `compose_date_keyset_sql`, whose callers (plan tests, the EXPLAIN
      harness) supply their own parameter lists.
  - **A Gmail address is reduced to the mailbox it names**: no dots in the
    local part, no `+suffix`, `googlemail.com` read as `gmail.com`. For
    those two domains only: a Workspace domain, like any other, may give
    `a.b` and `ab` to two people.
    - **Found on the live DGX archive, after the first cut shipped to the
      PR.** The account is stored as `horst.herb@gmail.com`; Gmail writes
      the same mailbox's sent mail as `horstherb@gmail.com`. Exact
      comparison marked 39 of 40,314 messages, and the first handoff
      recorded that count as "not looked into". With the reduction: 3,508,
      among them all 3,380 in `[Gmail]/Sent Mail`.
    - **The check that would have caught it** is one query: messages in a
      `\Sent`-flagged mailbox (`mailboxes.flags`) that the rule does not
      mark, per account. 0 on the DGX now. Run it after a deploy on any
      host; a non-zero count means an account sends under an address that is
      not listed on it.
    - **An account lists its other addresses in `accounts.other_addresses`**
      (migration 0041, `api_minor` 11). The Mac's first check found 8,553
      sent messages unmarked, nearly all from one alias. `email_address`
      could not be changed to match: it is the IMAP login
      (`imap_client.open_connection`). `fetch_my_addresses` is the only
      reader, so the filter, the flag and the access rule needed no change.
      The field is in the web form and the admin API, not in the TOML seed or
      the desktop client, whose partial PATCH leaves it alone.
    - The local part is everything before the **last** `@`, so a quoted
      local part holding one stays whole. The domain pattern uses `[.]`
      and is anchored; `gmailxcom` and `gmail.com.au` are not Gmail. Both
      pinned.
  - **The Searcher resolves the addresses onto the query**
    (`SearchFilters.my_addresses`, like `accounts` from `account_names`), for
    every search, since every hit reads them. The pool caches that query, so
    continuation pages and a grown pool keep page 1's answer.
    - `_filter_sql` **raises** when the filter is set and the addresses are
      unresolved, and `searcher._my_addresses` raises instead of reading
      `None` as "nobody": a skipped filter is an unfiltered 200 (#364), and
      an empty set would mark every hit `false`.
    - A test that puts a `PoolEntry` in the cache by hand and then grows it
      must hand it `tests/_resolved_query.resolved(parse_query(…))`.
      `PoolEntry` itself does not check this: `continue_page` needs no
      addresses (the hydrated rows carry the flag), and 14 hand-built
      entries would have had to change for a property only `grow_pool` reads.
  - **`from_me:` is a fixed-shape operator** like `has:`: an empty or unknown
    value and a `true`/`false` pair are refused (`query._parse_flag`, which
    `has:` now shares). A structured `from_me` contradicting the query's
    operator is therefore a 400 at `_gate_query`, ahead of the empty-ACL
    short-circuit.
  - **The wire field is `StrictBool`**, unlike `has_attachment`: lax `bool`
    reads `"yes"` and `1` as true. `_filter_tokens` tests identity too, for
    library callers. **The MCP tool's parameter is `StrictBool` as well**
    (review of #494): the SDK's argument model is lax by default, and
    through `call_tool` `"yes"` and `1` were accepted as true. Pinned through
    `call_tool`. Its `has_attachment` is still lax, as before.
  - **`from_me` is a default hit key**, the first since slice E, so "the
    default response stays byte-identical" in that entry now means "apart
    from keys a later `api_minor` adds". It sits after `has_attachments`.
  - **`/v1/changes` rows carry it too**, which #493 did not ask for: one row
    shape for both listings under one `api_minor`.
  - **Each listing page and each detail costs one more small query** (the
    accounts' addresses). `tests/test_api_browse.py`'s query counts say so
    with `_ME_LOOKUPS`.
  - **Measured on the live DGX archive, read-only** (40,314 messages, 3,508
    from the user): the date page takes 0.6 ms unfiltered, 1.3 ms with
    `from_me:false` and 3.5 ms with `from_me:true`. With addresses that
    match nothing, `from_me:true` walks the whole archive: 55 ms. No index;
    `SENDER_KEY_SQL` would be the expression to index (next free
    migration).
  - **Not done:** a `localmail search` flag (the operator works in the query
    text); further addresses per account (aliases); a Sent-folder check
    (**corrected in review:** #493 says localmail stores no folder role, and
    the first cut of the docs repeated it; `mailboxes.flags` holds the IMAP
    LIST flags, `\Sent` included where the server reports it, so such a
    check is possible, just not built). The `--smart` rewriter never sets it.
  - **"White space" is space, tab, CR and LF** (`_TRIM_CHARS_SQL`). An
    address wrapped in U+00A0 or a form feed does not match; the filter and
    the flag still agree, since both use the one expression.
  - **`localmail search --format json` now prints `my_addresses`** (every
    account's address, the CLI having no user) and `from_me` under
    `query.filters`: it prints the parsed query as a whole. Operator-only.
  - **`-from_me:true` is refused, not read as `from_me:false`** (#496; see
    the entry after #378's above). Before that it was free text, like
    `-has:attachment`.
  - **39 mutations, each caught** (three needed a new test: unresolved
    addresses read as nobody, the MCP tool's lax boolean, and the regex's
    dot). **A mutation run whose database is gone reports every mutation as
    surviving or, worse, as caught by nothing**: the database tests skip.
    The harness now refuses a run that skipped anything.
