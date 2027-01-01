# CLAUDE.md

Guidance for Claude Code sessions working in this repo. See [README.md](README.md)
for the end-user view.

## What this is

`localmail` mirrors one or more IMAP accounts (password or Gmail OAuth2) into a
PostgreSQL database. **Read-only with respect to upstream**: localmail never
deletes, modifies, or sends mail. Downstream agents consume the DB and the
attachment tree without touching IMAP.

Around that core: a sync daemon (`localmail run`: IDLE + poll per account, hot
account reload), hybrid lexical + vector search over bodies and attachment
text, an HTTPS server (`localmail serve`) carrying the `/v1` JSON API, the
`/admin` operator UI and the `/mcp` MCP server (optionally its own OAuth 2.1
authorization server), API keys for machine consumers, and a Tauri 2 +
Svelte 5 desktop client under `gui/`. End-user docs are the HTML manual in
`docs/manual/users/`; README.md is the operator reference; this file holds the
rules every task needs, and the developer narrative, organised by subsystem,
is in `docs/dev/` (see the table below).

## Stack (locked in)

- Python ≥ 3.12, managed by `uv` (`uv sync`, `uv run …`).
- Postgres access: `psycopg` v3 + raw SQL + numbered `.sql` files in
  `migrations/`. **No ORM.** Migrations are tracked in `schema_migrations`.
- IMAP: `imapclient` (sync, blocking). Gmail OAuth2 uses XOAUTH2 via
  `google-auth` + `google-auth-oauthlib`.
- Secrets: two interchangeable backends behind `secrets.py`'s seven functions,
  keyed identically (service `"localmail"`, username = `<account.name>` for
  passwords, `<account.name>:refresh` for OAuth refresh tokens). `[secrets]
  backend` selects: **`keyring`** (default — macOS Keychain on darwin, Secret
  Service on Linux) or **`file`** (a 0600 JSON file at `[secrets] file_path`).
  The **file backend is mandatory for headless hosts**: a lingering systemd
  *user* service starts at boot with no PAM session, so the gnome-keyring
  `login` collection is locked and nothing can unlock it — the daemon then
  crash-loops on `KeyringLocked` forever. That is not a keyring
  misconfiguration; it is what a login keyring is. See
  [docs/superpowers/specs/2026-08-02-headless-secrets-design.md](docs/superpowers/specs/2026-08-02-headless-secrets-design.md).
  - Modules: pure [src/localmail/secrets_store.py](src/localmail/secrets_store.py)
    (username scheme, JSON encoding, `mode_is_private`, `directory_exposure`), IO
    [src/localmail/secrets_file.py](src/localmail/secrets_file.py)
    (`FileSecretStore`), dispatcher `secrets.py`, pure planner
    [src/localmail/secrets_migrate.py](src/localmail/secrets_migrate.py).
  - **`config.load_config()` calls `secrets.configure()`** — a deliberate side
    effect. `load_config` is the only place that sees the resolved config
    (including `--config PATH`), and every process that touches a secret loads
    config first; the alternative was threading a store through
    `open_connection` → `sync` → `idle`/`poller` → `Daemon` and the whole admin
    layer. An autouse conftest fixture calls `secrets.reset_to_default()` after
    every test so a config-loading test cannot leak its backend.
  - **An install from an operator-named config is pinned**
    (`configure(..., named_config=True)`); a later load of the *default* config
    leaves it alone. Without the pin, an incidental default-path read could swap
    a headless host's `file` backend back to `keyring` mid-command and silently
    reintroduce the boot-time `KeyringLocked` failure the backend exists to
    remove. **#245 — the nine CLI commands that ignored `--config` — is fixed**
    (see `_dsn(ctx)` under Commands), and the pin is **kept anyway**:
    `search.create_searcher(cfg=None)` still falls back to a no-path
    `load_config()` for library callers, so the pin is what makes the invariant
    hold by construction rather than by everyone remembering.
  - **File permissions are the only protection, and are enforced on read**: any
    group/other bit raises `InsecureSecretsFile` naming the `chmod` to run.
    Refusing (rather than warning, or self-healing with a `chmod`) is the
    deliberate call — the daemon stops until an operator acts, which is correct
    for a leaked-credential file and is one command to clear.
  - **The parent directory is graded separately (#246)** by the pure
    `secrets_store.directory_exposure(mode) -> DirectoryExposure`, a **sibling**
    of `mode_is_private`, not a reuse — the two read different bits and carry
    different costs, and merging them is how one rule ends up applied to the
    wrong thing. Directory *write* access permits `unlink`/`rename` of entries
    **regardless of their own modes**, so a writable parent can swap the 0600
    file for an attacker-written 0600 file and every file-mode check still
    passes. `WORLD_WRITABLE` → `InsecureSecretsDirectory` (refuse, naming
    `chmod o-w`); `GROUP_WRITABLE` → **one WARNING per process** and proceed;
    read/execute bits ignored. Group-write only warns because the umask-002 +
    per-user-private-group default of the Debian/Ubuntu and RHEL families puts a
    user-created directory at 0775 with that user's own group — refusing would
    wedge a stock install over a distro default (the DGX's own
    `~/.config/localmail` is 0775). The warning is deduped on a
    `FileSecretStore` instance flag because every `get` re-reads the file and
    the daemon reads a secret per reconnect; `configure()` installs one store
    per process, so instance state is process state. The check runs **before**
    the file check and **even when no file exists** — the substitution works
    just as well by planting a file where none was.
  - Writes go through an `O_EXCL` temp in the same directory + `os.replace`, so
    no reader sees a partial file and the secret is never briefly at a wider
    mode, then `fsync` the file **and** its directory — `os.replace` orders the
    rename against readers but is not durable, and a store that exists to
    survive reboots cannot lose a write to an unclean shutdown. An **existing**
    directory is left at whatever mode it has (the default path is the
    operator's config dir): the 0600 file is the protection.
  - `O_EXCL` on a fixed temp name means one write killed where no handler runs
    (SIGKILL, power loss) wedges every later one. That raises
    `StaleSecretsTempFile` naming the `rm` to run, rather than a bare
    `FileExistsError` for a dotfile the operator has never seen. The stray temp
    is never clobbered — it may hold the secret from the interrupted write.
  - `localmail migrate-secrets [--dry-run]` copies keyring → file for every DB
    account. It always reads the *keyring* and writes the *file*, ignoring the
    configured backend, because the realistic order of operations is flip the
    config → watch it fail → migrate. It never deletes from the keyring, so it
    is re-runnable and the switch is reversible.
- **That username scheme is why account names may not contain `:` (#217)** — a password account named
  `gmail:refresh` would otherwise `store_password` straight over the `gmail`
  account's OAuth refresh token, and `gmail`'s next token refresh would fail.
  The rule is the pure
  [src/localmail/account_names.py](src/localmail/account_names.py)`::account_name_error`
  (blank / length / separator), applied at **both** create boundaries —
  `api.admin.accounts._validate_create_fields` (admin UI, JSON API, CLI) and
  `config.Config._reject_unusable_account_names` (the `init-db` TOML seed,
  which reaches `create_account`). Names are not editable after creation
  (`_UPDATABLE` has no `name`), so create is the whole surface. Rejecting the
  one separator character was chosen over a conservative allowlist because an
  allowlist would retroactively break existing configs on a re-seed.
  **The TOML half sits on `Config`, not on the `AccountConfig` field**, because
  `AccountConfig` doubles as the DB-row adapter
  (`daemon_accounts.account_config_from_row`,
  `api.admin.accounts._open_imap_connection`). A pre-#217 release could seed a
  colon-carrying name — `create_account` only checked blank/length — and a
  field validator would gate that existing row on *read*, turning a latent
  keyring collision into a `ValidationError` that stops every account's sync
  thread (`Daemon._spawn_account` is unguarded) and 500s `probe_connection`,
  with no remedy since `name` is not updatable. Pinned by
  `test_daemon_accounts.py::test_legacy_name_from_the_db_maps_without_raising`.
- Config: TOML, validated by `pydantic` v2.
- CLI: `click`.
- Tests: `pytest` (in-memory `keyring` backend; real Postgres at
  `LOCALMAIL_TEST_DSN`, defaults to a separate `localmail_test` database so
  tests can't clobber the live archive).

## Commands

```bash
uv sync                          # install deps
uv run pytest                    # full test suite (skips DB tests if PG unreachable)
uv run localmail --version       # installed version; reads no config, no DB (#279)
                                 #   stdout = the version line; stderr names the
                                 #   remedy when it cannot be read (#291), the
                                 #   exception that stopped it (#296) and the chain
                                 #   it was raised from (#303), and a dependency that
                                 #   will not import (#305). EVERY command logs
                                 #   that line at startup (#295, #304); `run`/`serve`
                                 #   do it themselves, the group callback does it for
                                 #   the other 44 (cli.SELF_REPORTING_COMMANDS), and
                                 #   cli_entry when the CLI cannot import.
uv run localmail init-db         # apply pending migrations
uv run localmail list-accounts   # show config'd accounts and whether a secret is stored
uv run localmail add-account N   # store password for account N (must exist in config.toml)
uv run localmail remove-account N  # drop stored secrets for account N
uv run localmail migrate-secrets [--dry-run]   # copy keyring → file backend (headless hosts)
uv run localmail enable-account N    # resume syncing account N (sync_enabled = TRUE)
uv run localmail disable-account N   # pause syncing account N (sync_enabled = FALSE)
uv run localmail oauth-login N   # Gmail desktop OAuth flow → refresh token in the secret store
uv run localmail sync [--account N] [--limit-per-folder K]   # one-shot incremental sync
uv run localmail run             # foreground daemon (IDLE on INBOX + periodic poll)
uv run localmail list-failed [--account N] [--limit K]   # show messages sync skipped
uv run localmail retry-failed [--account N]    # re-attempt every failed message
uv run localmail extract-backfill              # one-shot extraction backfill for all blobs
uv run localmail lang-backfill [--retry-declined] [--relabel [--yes]]  # one-shot body_lang detection
uv run localmail backfill-internal-date [--account N] [--refetch]  # IMAP INTERNALDATE: NULL rows, or all (#415 repair)
uv run localmail repair-message-ids [--dry-run]  # strip white space around stored Message-Ids, merge identical copies (#504)
uv run localmail recover-dropped-messages [--account N] [--dry-run]  # fetch mail dropped for sharing a Message-Id (#503)
uv run localmail backfill-embedded-attachments [--dry-run]  # mark images shown in the HTML body on old rows (#365)
uv run localmail backfill-nested-attachments [--dry-run]  # store images nested beside the HTML body on old rows (#484)
uv run localmail list-failed-extractions [--limit K]   # show blobs extraction skipped
uv run localmail retry-failed-extractions      # re-attempt every failed extraction
uv run localmail list-failed-fetches [--account N] [--limit K]   # UIDs whose BODY[] sync gave up on
uv run localmail retry-failed-fetches [--account N] [--forget] [--older-than-days D] [--dry-run]  # rewind uidnext to re-fetch them
uv run localmail sweep-blob-temps [--dry-run] [--max-age-seconds S]  # collect stranded blob temps
uv run localmail estimate-upgrade [--format text|json]   # pre-flight size/duration for lock-heavy migrations
# see docs/operations/upgrade-runbook.md
uv run localmail embed-backfill [--no-progress]          # chunk + embed everything, then drain body_lang
uv run localmail search-status [--format text|json]      # queue depths (see below)
uv run localmail list-failed-embeddings [--limit K] [--format text|json]
uv run localmail retry-failed-embeddings [--chunk-table …]
uv run localmail search QUERY… [--account N]… [--folder F]… [--after D] [--before D] \
    [--from S] [--to S] [--subject S] [--has-attachment] [--label L] [--smart] \
    [--format text|json]   # flags compose AHEAD of the free text (#374)
uv run localmail import PATH --account ARCHIVE_ACCOUNT --kind mbox|maildir   # sync, same runner as /admin/imports
uv run localmail daemon status|reload|restart-account N   # Plane A (DB), works when externally supervised
uv run localmail daemon start|stop|restart [--no-wait]    # Plane B, over serve's control socket
# search-status reports Phase 2 attachment_text/attachment_chunks counts
# (attachment_texts_unchunked: extracted, not yet searchable, #475) and
# body_lang_populated / body_lang_pending / body_lang_declined; its four
# blobs_{extracted,no_text,gave_up,pending} partition blobs_eligible, and
# blobs_claimable is the worker's real queue depth (allowlist-blind) (#277).
# Sub-second on a 127k-message archive since #280 decorrelated the eligibility
# lookup — it used to take 13½ minutes.
```

GUI server (Phase: gui-server):

```bash
uv run localmail add-api-user USERNAME       # create an API user (no grants by default)
uv run localmail list-api-users [--with-grants]
uv run localmail remove-api-user USERNAME
uv run localmail add-api-key NAME [--grant ACCOUNT]…  # mint a never-expiring key (stdout = the key)
uv run localmail list-api-keys                        # keys, grants, last-used
uv run localmail revoke-api-key NAME                   # kill the credential, keep the bot + grants
uv run localmail remove-api-key NAME                   # delete the bot entirely
uv run localmail grant-account USERNAME ACCOUNT_NAME   # per-user ACL (migration 0016)
uv run localmail revoke-account USERNAME ACCOUNT_NAME
uv run localmail add-api-user --admin USERNAME          # an admin (the /admin UI needs one)
uv run localmail grant-admin USERNAME / revoke-admin USERNAME   # flip is_admin (service rows refused)
uv run localmail revoke-admin-sessions USERNAME         # cut off every credential issued before now
uv run localmail rotate-tls --cert PATH --key PATH
uv run localmail serve [--bind 127.0.0.1] [--port 8443] \
                       [--tls-cert PATH] [--tls-key PATH] [--no-tls]
```

Why each command behaves as it does, issue by issue: [docs/dev/commands.md](docs/dev/commands.md).

## Tests: what every task needs

- Tests run against the `localmail_test` database (`LOCALMAIL_TEST_DSN`), never the live `localmail` one.
- One pytest session at a time per test database: check `pgrep -fl pytest` first. A second session
  waits, then exits by name.
- Prefix every `uv` command with `unset VIRTUAL_ENV &&`. On the DGX, work in a worktree with its own
  venv: `~/src/localmail` there is the deployment tree.
- Everything else about tests: [docs/dev/testing.md](docs/dev/testing.md).

## Subsystem notes: read the one you are about to change

The rest of the developer narrative is under [docs/dev/](docs/dev/), one file per subsystem. Each
entry there records *why* alongside what, with issue numbers. Read the file before changing its
subsystem; search it (`grep -n '#<issue>' docs/dev/*.md`) for one issue's history. A new note goes
in the subsystem's file, not here.

| Before you touch | Read |
| --- | --- |
| a CLI command, `--config`, `--version` or the version report | [docs/dev/commands.md](docs/dev/commands.md) |
| where a module or a test file lives, or adding one | [docs/dev/layout.md](docs/dev/layout.md) |
| tables, columns or a migration | [docs/dev/schema.md](docs/dev/schema.md) |
| the sync daemon: IDLE, the poll, UIDs, failed messages | [docs/dev/sync.md](docs/dev/sync.md) |
| search: chunks, embeddings, attachment text, ranking | [docs/dev/search.md](docs/dev/search.md) |
| `localmail serve`: the `/v1` API, `/admin`, logins, API keys | [docs/dev/gui-server.md](docs/dev/gui-server.md) |
| the `/mcp` server and its tools | [docs/dev/mcp.md](docs/dev/mcp.md) |
| the desktop client under `gui/` (Tauri and Svelte) | [docs/dev/desktop-gui.md](docs/dev/desktop-gui.md) |
| running, writing or debugging a test | [docs/dev/testing.md](docs/dev/testing.md) |

## Conventions

- **Branch before the first commit; land through a PR. Never push a substantive
  change straight to `main`.** Branch names follow the change:
  `fix/…`, `docs/…`, `gui-client-N`. Every substantive change has gone this way
  (#250, #247, #244, #243, #242, #240, #238, #233).

  CI is *not* the reason — `python-ci` triggers on `push: branches: [main]` as
  well as `pull_request`, so a direct push still gets the full Linux test signal.
  The PR is the **review gate**: the chance to read a multi-part behavioural
  change as one diff before it is on `main`. That is also why it cannot be
  recovered afterwards — a PR opened once the commits have landed has an empty
  diff, and the only way back is reverting and re-landing.

  **"Push it" is not approval of the shape.** Approval to push is approval to
  push whatever was already set up, so get the branch right first. (Session 14
  pushed four commits directly to `main`; CI passed and the work stood, but the
  review gate was gone and could not be restored.)

  **Base every branch on `main`, never on another in-flight branch — and put a
  session's code and its handoff in ONE PR.** Session 25 based its handoff PR
  (#298) on the *fix* branch (`fix/295-296-version-diagnostic-reach`) rather
  than on `main`. The operator merged the fix PR (#297) to `main` at 10:18:30
  and #298 merged into the already-merged fix branch 13 seconds later, so
  everything in #298 — **the entire review round: four closed gaps, 14 tests,
  the README and CLAUDE.md updates, the handoff** — landed on a branch nothing
  would ever merge again. `main` kept the pre-review fix and lost the rest, with
  no failing check and no open PR to notice. Session 26 recovered it by
  cherry-picking onto `main` (see the `version_report` §296 notes, all of which
  arrived that way).

  The failure is silent by construction, so the rule has to be structural: a
  second PR stacked on an in-flight branch is stranded the instant the first one
  merges, and *nothing* reports it — `gh pr list` is empty, CI is green, the
  branch is "merged". **`git log --oneline main..origin/<branch>` after a merge
  is the check**; a non-empty result on a branch whose PR is already merged is
  exactly this bug. One PR per session removes the window entirely, which is why
  that is the convention rather than merely the advice.
- **Never write "fixed" or "closed" right before an issue number you did not
  fix.** GitHub reads `Filed, not fixed: #479, #480` in a commit message as a
  closing keyword; merging #478 closed both, and they had to be reopened.
  Write `#479 and #480 stay open`. After a merge, check `gh issue list`.
- **No comments unless the WHY is non-obvious.** Don't restate the SQL or the
  Python.
- **Don't write `.eml` fixtures to disk** — `tests/_eml.py` builds messages
  programmatically with `email.message.EmailMessage`. Same goes for any future
  test fixture: generate, don't check in.
- **DB tests** TRUNCATE before each test (see the `db_conn` / `pool` fixtures).
  Tests must work against the live test DB; never `DROP TABLE`.
- **No `cur.fetchone()[0]` without `assert row is not None` first** — mypy is
  enabled (`[tool.mypy]` in `pyproject.toml`) and will flag it. Note that mypy
  only catches this when the `conn` parameter is annotated
  (`conn: psycopg.Connection`); on an unannotated `conn` the cursor is `Any`
  and the violation passes silently, so annotate every new DB helper.
- New SQL goes in a new numbered migration file. **Never edit a migration
  that has been applied anywhere** — add the next-numbered file instead.
  Latest is `0042_messages_same_id_kept_apart.sql`; next free slot `0043_*.sql`.
  (2B.4 and 2B.5 added no migration — the supervisor, routes, CLI, and admin
  panel are stateless and reuse `0023_daemon_heartbeats.sql` +
  `0024_daemon_commands.sql`.)

## Known gaps / non-goals (deliberate)

- No write path to IMAP (no sending, no flag changes, no deletion).
- No mail-reading web UI. The surfaces are the CLI, the `/admin` operator UI
  (accounts, users, API keys, imports, daemon — no message reading), the
  `/v1` HTTPS API, the `/mcp` server, and the desktop GUI (`gui/`), which is
  where mail is read. Downstream agents may still read Postgres directly.
- No server-side message writes through `/v1` or MCP: both are read-only over
  the archive (admin routes manage configuration, not mail).
- No multi-host clustering — single-host daemon.
- Gmail "In production" OAuth verification is not pursued; the project stays in
  "Testing" mode with the user as an explicit Test User.
