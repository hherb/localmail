# Desktop GUI admin mode

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

## Desktop GUI admin mode (`gui/`, phases 2+3+4 shipped)

The Tauri 2 + Svelte 5 client gained an operator/admin mode gated on
`is_admin`. Design:
[docs/superpowers/specs/2026-07-23-admin-mode-tauri-gui-design.md](../../docs/superpowers/specs/2026-07-23-admin-mode-tauri-gui-design.md);
phase 1 (backend bearer auth) shipped in PR #203, phases 2+3 (frontend shell
+ Accounts panel) in the plan
[docs/superpowers/plans/2026-07-24-admin-mode-gui-phase2-3.md](../../docs/superpowers/plans/2026-07-24-admin-mode-gui-phase2-3.md),
phase 4 (Daemon panel) as a follow-up slice. **No Python changed** for phases
2+3+4 — the whole surface rides the existing `/v1/admin/accounts*` and
`/v1/admin/daemon*` JSON APIs (all bearer-capable via `require_admin()`; CSRF
is skipped for bearer, see `serve/admin/csrf.py::check_csrf`).

- **`is_admin` on the wire.** Rust `WhoamiResponse` carries it with
  `#[serde(default)]`, so a `serve` predating #203 still logs in (falls back
  to `false`) instead of failing to decode. The auth store's `logged_in`
  snapshot exposes `isAdmin`; MainView renders the Admin button from it.
  `screens/AdminView.svelte` is the tabbed overlay (Accounts / Daemon /
  Users / Imports); Accounts and Daemon are implemented, Users and Imports
  are placeholders.
- **Daemon panel (phase 4).** `components/admin/DaemonPanel.svelte` fetches the
  fused `GET /v1/admin/daemon` view (process state + `daemon_heartbeats` +
  recent log) and self-refreshes every `POLL_INTERVAL_MS = 2000` (mirrors the
  web panel's `DAEMON_PANEL_POLL_SECONDS = 2`); the interval is cleared in
  `onDestroy`. Rust proxies live in
  [gui/src-tauri/src/commands/admin/daemon.rs](../../gui/src-tauri/src/commands/admin/daemon.rs)
  (`daemon_tests.rs` split out) — `get_admin_daemon` (GET), `lifecycle_admin_daemon`
  (POST `/daemon/{start,stop,restart}`, decodes the **202** transitional status),
  `reload_admin_daemon` + `restart_account_sync` (POST, decode `{command_id}`).
  TS wrapper [gui/src/lib/api/admin_daemon.ts](../../gui/src/lib/api/admin_daemon.ts).
  **Staleness is the server's per-heartbeat `stale` flag alone — never a client
  clock** (matches the web panel + #148); stale rows render red. **Lifecycle
  (start/stop/restart) buttons are disabled when
  `supervise_daemon_externally`** (the launchd deployment), while reload +
  per-account restart-sync stay enabled — those are DB-mediated (Plane A) and
  work regardless of who owns the process. A rejected control (busy-guard /
  external-stub **409**, mapped by `isConflict`) surfaces as a visible
  `daemon-action-message`, never an inert button. **Only the success message
  auto-dismisses (#208)**, after `ACCEPTED_DISMISS_MS` (5 s); a rejection stays
  until the next action, since dismissing it would bring #148's silent control
  back. The timer is cleared on every new action (so an earlier deadline cannot
  cut a later message short), in `onDestroy`, and never scheduled once the
  `destroyed` flag is set; each of the three is mutation-pinned, the leak tests
  by `vi.getTimerCount() === 0` after unmount. The per-account restart-sync
  dedup (idle+poll workers → one button) is the pure, unit-tested
  [gui/src/lib/daemon_view.ts](../../gui/src/lib/daemon_view.ts)`::restartSyncAccountIds`.
  **CI-trap note:** any admin panel that fetches on mount MUST be stubbed in
  `AdminView.test.ts` **and** `MainView.test.ts` (both mount the overlay) or an
  unhandled promise rejection leaks while vitest still reports "passed" (the
  bug PR #205 caught post-push).
- **Rust proxies** live in
  [gui/src-tauri/src/commands/admin/accounts.rs](../../gui/src-tauri/src/commands/admin/accounts.rs)
  (tests split into `accounts_tests.rs` via `#[cfg(test)] #[path = …]` to keep
  the module under the size guideline). Each endpoint has a mockito-testable
  `fetch_*`/`post_*` helper + a keyring wrapper + a thin `#[tauri::command]`,
  mirroring `commands::auth_change_password`. `http/client.rs` gained
  `http_patch_json` + `http_delete`.
- **The PATCH body MUST omit unset fields.** `AdminAccountPatch` marks every
  field `#[serde(skip_serializing_if = "Option::is_none")]`. This is
  load-bearing, not style: `api.admin.accounts.update_account` writes *every
  key present* in `fields`, so a serialized `"imap_host": null` **blanks the
  column**. Pinned by
  `patch_update_omits_unset_fields_entirely`. `AccountForm` mirrors this on
  the TS side — it diffs against the loaded row and sends only changed keys,
  which is why a cleared IMAP port cannot be sent. For the same reason
  **`auth_method` is locked on edit** (the selector is `disabled`): every
  transition dead-ends under omit-unset — `→ oauth2` needs an `oauth_provider`
  the web consent flow supplies, and `→ archive` needs `imap_host`/`imap_port`
  nulled, which omit-unset can't express. Changing an account's auth method
  means recreating it. A non-numeric port is rejected inline (not silently
  dropped). Folder-filter editing is not yet in the form (issue #206).
- **Pure modules** (project convention — logic out of components):
  `lib/admin_error.ts` (`httpStatusOf`/`isConflict`/`isForbidden`, a
  depth-bounded walk of the nested `{kind, detail}` Rust error shape, so the
  UI can *act* on a status instead of string-matching `formatError`) and
  `lib/admin_auth_method.ts` (`hasImapEndpoint`/`usesStoredPassword`).
  Routing the auth-method comparisons through functions also stops TS from
  narrowing a local `$state` to its initialiser's literal type, which made
  `authMethod !== "archive"` look unreachable to `svelte-check`.
  `lib/search_paging.ts` (`statedSort`/`isCursorRejected`) is the third, and
  `admin_error.httpStatusOf` gained its first non-admin consumer through it —
  see the #311 bullets under **Browse & search pagination**.
  `lib/sort_display.ts`
  (`displayedSort`/`relevanceUnavailable`/`sortClick` + the two narrowers
  `asSortMode`/`asRankable`) is the fourth: what the sort selector shows,
  what it offers, and what a click on it means — all read off the server's
  own `sort_applied` and `rankable` rather than the request (#345, #353).
  Like `search_paging.ts`, **no rule there inspects the query** — the server
  decides "textless" only after lifting filter operators out, so reproducing
  `parse_query` in the client is the thing both files exist to avoid.
  `lib/attachment_groups.ts` (`groupAttachments`/`embeddedToggleLabel`) is
  the fifth: which attachment entries are files and which are images the
  body shows (#365, #486).
- **The snippet is rendered as text; there is no `{@html}` sink on it
  (#391).** `MessageListRow` used to render `{@html sanitizeSnippet(snippet)}`
  — an allowlist restoring bare `<mark>`/`</mark>` through an otherwise-total
  escape, whose docstring called it *"defense in depth against a sanitizer
  bypass on the server side"*. **There is no server-side sanitizer to
  bypass**: `make_snippet` only slices the chunk text and may add an ellipsis,
  `grep -rn "mark>" src/` is empty and `git log -S "<mark>" -- src/` returns
  nothing, so the allowlist could only ever restore tags that came from the
  **message body** — rendering a quoted HTML mail, a code snippet or a bug
  report as a highlight instead of as what it says.
  - **It was never an XSS, and should not be read as one.** The escape
    covered `&`, `<`, `>`, `"` and `'`, the two regexes were exact-match, no
    attribute-bearing form survived, and a per-call nonce blocked placeholder
    smuggling. `<mark>` carries no attributes and no script. The cost was
    fidelity, and the fix is that the field now means what it says.
  - **Option 1 of the issue, deliberately**: `{snippet}`, and
    `snippet_sanitize.ts` deleted with its tests — not "keep it and correct
    the docstring". Reserving the capability would keep the sink and the
    fidelity bug for a server-side highlighter nobody has planned; if one is
    ever written, `snippet_html` would need escaping done server-side and the
    field name would finally mean something.
  - **The deletion is pinned, not merely done.** `MessageListRow.test.ts`
    requires a body containing the characters `<mark>` to reach the DOM as
    text and `querySelector("mark")` to be null, so restoring the sink fails.
    Note `MessageList.test.ts`' fixture **asserted the `<mark>` element** — a
    test asserting a server behaviour that does not exist. Its fixture is a
    real snippet now. It was the only other occurrence **under `gui/src`**,
    which is not the same as the only one in the tree: `gui/README.md`'s
    manual-QA script told a tester to confirm that "snippets highlight
    matches with yellow `<mark>` background", and the shipped wording here
    claimed the wider scope and so discouraged looking. That step is
    corrected; the plan, spec and handoff documents keep their `<mark>`
    references, being frozen records of what was believed at the time.
  - **A new `{@html}` sink anywhere in `gui/src` fails pytest (#395).**
    #391 left the property held by one component test on one field —
    `{@html subject}` on another component passed `svelte-check` and every
    test. [tests/_html_sink_rules.py](../../tests/_html_sink_rules.py)`::html_sink_error`
    reads every `.svelte` file and reports each sink as `path:line`, with an
    `ALLOWED_SINKS` allowlist that is empty (a new HTML surface should follow
    the reading pane's sandboxed iframe `srcdoc` instead).
    - **Text, not a parse tree**, unlike the Python rules: parsing Svelte from
      Python needs a second parser, and the text match only fails closed (a
      `{@html` in a markup comment is reported).
    - **The pattern is `\{\s*@html\b`**, because Svelte's parser allows
      whitespace after the brace (`allow_whitespace()` in its `tag.js`), so
      `{ @html x}` is the same sink. Mutation-pinned, as is a sink planted in
      `MessageListRow.svelte`.
    - **`bind:innerHTML`/`bind:outerHTML` are sinks too** (review of #411):
      on a `contenteditable` element they render the bound string as markup.
      `bind:textContent` is not. **Not covered:** a `.ts` action or helper
      assigning `element.innerHTML` — a DOM call, not Svelte syntax; there is
      none in `gui/src`.
    - **It runs in `python-ci`, not `gui-ci`**: it is a pure rule module in
      the house shape, and `python-ci`'s checkout includes `gui/`.
- **Deliberately absent — do not "finish" without backend work first:**
  Gmail **Connect**. `POST /v1/admin/accounts/{id}/oauth/start` lives in
  `oauth_router.py`, which #203 did *not* swap to `require_admin()`, so it is
  still cookie-only and a bearer client cannot start the flow. The design's
  completion check ("poll secret status until the refresh token appears")
  also has no backing field — `_account_dict` exposes no secret status and no
  `/v1/admin` endpoint reports one. Both are backend gaps. `clear_secret`
  likewise has a service function but no JSON route.
- **Download bodies are read under the cap, not checked after (#218).**
  `get_message_raw`, `download_attachment` and `fetch_attachment_bytes` used
  `resp.bytes().await` and then compared the length, so a chunked response
  with no `Content-Length` buffered without bound first. All three go through
  [gui/src-tauri/src/http/body.rs](../../gui/src-tauri/src/http/body.rs)`::read_capped`,
  which refuses an over-cap `Content-Length` up front, then reads
  `resp.chunk()` and refuses once the running total passes the ceiling.
  `TooLarge.size` is the declared length when there is one; without one it
  is the bytes received when the read stopped, a lower bound. It still
  buffers (bounded), it does not stream to disk.
  - **Pinned at the helper and at each caller.** The helper's tests include a
    mockito body that never ends, under a timeout. Those alone left the wiring
    unpinned: reverting any caller to `resp.bytes()` passed every test (review
    of #463). Each command now has a server-driven test with a *finite*
    chunked body just past its cap (`body::test_support::write_past`),
    asserting the reported size is near the cap. Only a bounded read reports
    that, and a finite body keeps a regression from buffering until the
    client timeout. Pinned clients speak plain HTTP to mockito, so no TLS is
    needed. All six mutations (each caller, fast-fail removed, `>=` there, a
    read error reported as `TooLarge`) fail their own test.
  - **The JSON helpers in `http/client.rs` are capped too.** A success body
    goes through `decode_json` (`read_capped` at `MAX_JSON_BYTES`, 100 MiB,
    then `serde_json::from_slice`), and an over-cap one is the new
    `HttpError::TooLarge { size, max }`. 100 MiB matches the raw-message cap
    as a policy, not a bound: a JSON detail (sanitized HTML, escaping,
    headers) can be larger than its raw message. Every error body, in all
    six helpers, goes through `status_error` at `MAX_ERROR_BODY_BYTES`
    (64 KiB): the status is kept and an over-cap, timed-out or unreadable
    body is named in `body` (`<error body over 65536 bytes>`, `<error body
    timed out>`, `<error body unreadable: …>`), where `unwrap_or_default()`
    used to give `""`. `http/client_caps_tests.rs` drives every helper with
    `write_past`; reverting any one to `.json()` or `.text()`, or lifting
    either cap, fails a test naming that helper. The `Timeout`/`Read` arms
    of both mappers are pinned by calling them on a stalled or broken body
    (review of #473); each arm's mutation fails its own test.
  - **A timeout says so, and every other failure names its cause (#464).**
    reqwest's `Display` stops at its kind: "error sending request for url (…)"
    for `send()`, "error decoding response body" for a body read, so a timeout,
    a reset and a truncated body read alike within each. `BodyError` gained
    `Timeout` (from `e.is_timeout()`, which walks the source chain), both
    download enums gained `Timeout { seconds }` (the download budget,
    `DOWNLOAD_TIMEOUT_SECS` since the bullet below; body included), and the rest
    go through `body::error_chain`, which appends each `source()` not already in
    the text. `send()` failures use the same rule via each enum's `send_failed`;
    a refused connection now reads
    `…): client error (Connect): tcp connect error: Connection refused (os error 61)`
    (the errno is the OS's: 111 on Linux). Pinned per call site by a
    refused-port test (reverting any one to `Network(e.to_string())` fails it),
    plus a stalled-body timeout test against mockito and a bound `TcpListener`
    nobody accepts from for `send()`. **Not pinned:** a call site's timeout
    branch — those tests call `send_failed` directly, since driving a command to
    its budget costs that budget per test. A pin mismatch on these three
    commands still reads as `Network`, not `HttpError`'s `CertMismatch`:
    `send_failed` does not reuse `HttpError::from_reqwest` (pre-existing, now at
    least carrying its cause).
    - **Downloads have their own 300 s budget** (`body::DOWNLOAD_TIMEOUT_SECS`,
      set per request by `body::download_request`, which overrides the
      client's 15 s `REQUEST_TIMEOUT_SECS`). At 15 s a 100 MiB body needed
      ~56 Mbit/s, so it timed out on any slower link (e.g. over WireGuard);
      300 s needs at least ~2.8 Mbit/s. All three commands report a timeout
      as that number. Every other GUI request keeps 15 s. Pinned by the
      builder's own `timeout()`, the literal 300 (every other assertion
      compares the constant with itself, so a budget put back to 15 s left
      them green), and, per command module, source counts: exactly N
      `download_request(` and N `.send()`, and no `.timeout(` (a bare
      `client.get` would silently fall back to 15 s with every behavioural
      test green; driving it for real would cost 300 s a test).
    - **Only reqwest's own timeout is the budget (`body::is_budget_timeout`,
      review of #469).** `reqwest::Error::is_timeout()` is also true for an
      `io::Error` of kind `TimedOut` anywhere in the chain, which reqwest
      never builds: it is the kernel's ETIMEDOUT. With 300 s two of those
      fire first: keepalive (reqwest's default, 15 s + 3 × 15 s) giving up on
      a server gone mid-body at ~60 s, and an unanswered connect at ~75 s on
      macOS (~127 s on Linux). Both were reported as `Timeout {seconds: 300}`
      and lost the `os error 60` cause; they are `Network`/`Read` with their
      chain now. All three sites (`transport_error` and both `send_failed`)
      are pinned by a source count, since no test can raise a kernel
      ETIMEDOUT; the rule itself by a fabricated chain. Not reproduced end to
      end. Each of seven mutations fails its own test: `.timeout` removed, a
      bare get in either module, a re-chained `.timeout`, the old number in
      `RawMessageError::send_failed`, the constant at 15, and a site back on
      `is_timeout()`. **Known cost:** a dead host now takes the OS connect
      timeout (~75 s) to fail where it took 15 s; a client `connect_timeout`
      would bring that back but would be reported as the 300 s budget, so it
      was not added.
    - **None of it reached the screen until the review of #468.**
      `AttachmentRow`, `AttachmentPreviewModal` and `RawBodyView` rendered
      the rejection with `String(e)`, and Tauri rejects with the `{kind,
      detail}` object, so every download, preview and raw-message failure
      showed `[object Object]`. All three use `formatError` now, which also
      learned to render a JS `Error` by its message (`JSON.stringify` of one
      is `"{}"`). `RawBodyView`'s only rejection test mocked `new Error`, a
      shape the command never produces; each component is pinned with a
      real `{kind: "Timeout"}` rejection now (`AttachmentRow.test.ts` is
      new).
  - **A save never leaves a truncated file (#465).** `download_attachment`
    called `fs::write`, which truncates first. It now calls
    [gui/src-tauri/src/save_file.rs](../../gui/src-tauri/src/save_file.rs)`::write_replacing`
    on `spawn_blocking`: a `create_new` hidden temp beside `dest`, `write_all`
    + `sync_all`, the file closed, `rename` over `dest`, the temp removed on
    any failure. The partial-write case is pinned through `replace_with`, a
    seam taking the write as a closure, because no fixture provokes a full
    disk portably; a truncate-then-write mutation fails it.
    - **The temp name is `.localmail-<pid>-<nanos>.part`, never derived from
      `dest`'s** (review of #468). It first embedded the user's name, ~32
      bytes longer, so a name over ~220 bytes passed the 255-byte limit and a
      save `fs::write` would have made failed with "File name too long".
      Pinned with a 250-byte name.
    - **A temp that cannot be created says so.** The caller reports `dest`,
      so a read-only folder holding a writable file (which `fs::write` could
      replace and this cannot) used to read as "permission denied" on a file
      the user can write. Still refused, now naming the temp.
    - **A failed save fails the command**, pinned by a directory at `dest`:
      dropping the `?` on the `Write` mapping used to leave every test green
      while reporting `bytes_written` for a file never written.
    - **Not pinned:** the command calling `write_replacing` rather than
      `fs::write` (the two agree on success). Known limits, marked
      `shortcut:` there: the rename does not carry an overwritten file's
      permissions over, and replaces a symlink rather than following it.
      Also unmarked: a SIGKILL or a panic mid-write strands the hidden temp,
      a failed temp removal is swallowed (the original error wins), and the
      directory is not fsynced after the rename (a power cut can leave the
      old file, never a prefix). The tests moved to `attachments_tests.rs`.
- **`--all-targets` clippy is clean now, and CI still doesn't run it.** The
  long-standing `approx_constant` failure in
  `gui/src-tauri/src/commands/search.rs` (a `3.14` dummy `took_ms`) is fixed.
  Note the underlying gap remains: CI gates clippy (`gui-ci.yml` runs `cargo
  clippy --locked -- -D warnings`) **without `--all-targets`**, so
  `#[cfg(test)]` modules are never linted and a lint regression inside a test
  module will not turn `main` red. Run `cargo clippy --all-targets -- -D
  warnings` locally when touching Rust tests.
