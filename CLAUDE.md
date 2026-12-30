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
`docs/manual/users/`; README.md is the operator reference; this file is the
developer narrative, organised by subsystem, and each entry records *why*
alongside what (issue numbers in parentheses).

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
                                 #   the other 41 (cli.SELF_REPORTING_COMMANDS), and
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

**`--config` reaches every command via `ctx.obj["config_path"]` (#245).** The
shared `cli._dsn(ctx)` takes the click context; it used to be zero-argument and
call `load_config()` with no path, so **nine** commands (`extract-backfill`,
`embed-backfill`, `lang-backfill`, `search-status`, `estimate-upgrade`,
`list-failed-embeddings`, `retry-failed-embeddings`, `list-failed-extractions`,
`retry-failed-extractions` — the issue named five, the four `_dsn`-only ones
were equally affected) silently ran against `~/.config/localmail/config.toml`:
a different database, a different attachment root. Making the context a
parameter means a new command cannot omit it without a `TypeError`. Pinned for
every command by `tests/test_cli_config_path.py`, which probes the DSN that
reaches `open_pool`/`psycopg.connect`. `search.create_searcher(cfg=None)` still
falls back to a no-path `load_config()` — that is the library default, where no
click context exists, and is why `secrets.configure`'s pin is kept.

**`--version` is the second reader of `localmail.__version__`, after
`/v1/version` (#279).** The manual's *install-verification* step tells users to
run it, and it printed a usage error — failing at the one point where a user
cannot tell a broken install from a missing flag. It also closes a real
diagnostic gap: it is the only `localmail` command that reports the version, so
on a host running just the sync daemon reading it meant starting `serve` for
`/v1/version`. (`uv pip show localmail` still works — the claim is about the
CLI's own surface, not about the value being unobtainable.) **The version is
never detected by click**: a bare `@click.version_option()` makes click read
the distribution metadata a *second* time, independently of `__version__`, and
the two disagree exactly where the resolution guards earn their keep — on a
tree that was never installed click raises `RuntimeError` where every other
reader degrades to `UNKNOWN_VERSION`.

**#291 replaced the decorator outright**, so `@click.version_option` is now
forbidden in `cli.py` **in every spelling**, not merely required to carry
`__version__`. Two independent reasons, and the first is the new one: click's
own callback prints and exits without ever consulting *why* the version is what
it is, so even the compliant `@click.version_option(__version__)` printed
`0.0.0+unknown` and said nothing. See the `version_report` section below.

**Three pins, each of which was weaker than it read** (review of #289 — every
one was proven by mutation, so do not relax them back):

- The value assertions anchor the *tail* of the output (`_printed_version`),
  because `__version__ in output` is also satisfied by `0.3.0-dev` and
  `0.3.0+local` on a `0.3.0` install — the wrong answers the flag exists to
  rule out.
- The derivation pin was a source regex ending `[,)]`, not `\b` — `\b` stops at
  the identifier and ignores a trailing ` + "-dev"`. **#291 retired the regex
  for a behavioural pin**: it rebinds `localmail.cli.__version__` and asserts
  the flag prints the rebound value. That is why `_print_version` reads the
  module attribute at call time; the decorator froze it at *decoration* time,
  which made it a literal from the callback's point of view (the mutation
  proves it — the pin fails against the old decorator with
  `assert '<installed version>' == '9.9.9+sentinel'`). It catches an
  f-string-assembled version too, which no regex reliably does.
- The config-free pin's `list-accounts` negative control asserts the
  `FileNotFoundError`'s **filename**, not just its class. `list-accounts` raises
  that from the *default* path too, so on any host without
  `~/.config/localmail/config.toml` — i.e. CI — the class check passed whether
  or not `$LOCALMAIL_CONFIG` was read at all. The DB half is asserted
  structurally by the `forbid_db` fixture; `exit_code == 0` tested nothing while
  Postgres was reachable, which it is on CI and both deployments.

**An unresolvable version is reported, not passed off as an answer (#291).**
`localmail --version` printed `0.0.0+unknown` with exit 0 and nothing on
stderr — "the version could not be determined", in a format indistinguishable
from success, at the one moment an operator is diagnosing a broken install. The
sentinel existed in `__init__.py` and was surfaced nowhere.

- The rule is [src/localmail/version_report.py](src/localmail/version_report.py):
  `UNKNOWN_VERSION` (named, not repeated — it had been written out twice and
  quoted in a comment), `VersionSource`, `resolve_version`, and the pure
  `unknown_version_diagnostic`. `__init__.py` resolves **once** and exports the
  three projections of that resolution (`__version__` / `__version_source__` /
  `__version_diagnostic__` — see the bullet below); re-deriving any of them per
  reader is the footgun the bare decorator carries. Everything else
  `version_report` exports is aliased private there and `_resolved` is `del`'d,
  so `localmail` gains no public second way to ask the same question.
- **The three failure causes are kept apart because the remedies differ**, which
  is the only reason to read the line: `NOT_INSTALLED` (no dist-info) wants an
  install, `METADATA_INCOMPLETE` (dist-info present, no `Version:`) wants a
  reinstall *over* it, `METADATA_UNREADABLE` (#296 — the read itself raised)
  wants the cause line read **first**, since the catch behind it is broader than
  any single remedy can speak to. `uv sync` does not repair the second. They
  used to collapse to one string.
- **The unreadable remedy defers to the cause line, deliberately.** `MemoryError`,
  `RecursionError` and anything a third-party `sys.meta_path` finder raises are
  all `Exception` subclasses reaching that branch, and none of them is a corrupt
  METADATA. The wording asserted a faulty filesystem for every one of them, which
  would send an OOMing host to `fsck` a healthy volume — the "causes are kept
  apart because remedies differ" principle inverted at the point #296 added a
  cause. Do not restore an unconditional filesystem claim here; the honest move
  when the catch is broad is to name the observation and let `cause:` diagnose.
- **`NOT_INSTALLED` is not reached by `python -m localmail` from a checkout** —
  the src layout makes that a `ModuleNotFoundError` first, and the 2B.4
  supervisor runs `sys.executable -m localmail` against an interpreter where the
  package is installed. The reachable shapes are the sources imported without
  their metadata (`PYTHONPATH=src`, a vendored copy) and a dist-info removed by
  a partial sync. The earlier claim that the supervisor path exercised this was
  wrong in three places and is corrected; do not reinstate it.
- **The remedy lives on the `VersionSource` member, not in a dict beside it.**
  A `dict[VersionSource, str]` read with `.get()` returns `None` for an unmapped
  member, and `None` is also how the module says "healthy, stay quiet" — a cause
  added without a message would report a broken install as fine, i.e. #291 one
  level up. Declared as a member payload, omitting it raises `TypeError` at
  **class creation**, so the common slip cannot reach CI at all. Same
  by-construction call as `ExtractedText.__post_init__` (#249/#266) and
  `_HttpJsonRewriter.base_url_setting` (#235).
  `test_every_unknown_source_has_a_diagnostic` remains as the backstop for the
  one thing construction cannot catch: a member written `("x", None)` on purpose.
  The member *values* are debugging aids, **not** a wire contract — nothing
  serialises or parses them (contrast `rewrite_note_code`).
- **The version line stays on stdout; the diagnostic goes to stderr.** That is
  why the fix is not `version_option(message=…)`, whose message is echoed to
  stdout: `--version` is scripted (it is the manual's install-verification
  step), and a warning on stdout breaks every naive parser of it. Pinned by
  `test_cli_version_flag_keeps_the_diagnostic_off_stdout`.
- **Exit stays 0 on the unknown path** — an explicit decision. A non-zero status
  would break every script using `--version` as a liveness check, and it argues
  against the deliberate choice to degrade gracefully rather than raise the way
  click's own lookup does. The stderr line carries the diagnosis.
- **stdout's `%(prog)s, version %(version)s` shape is pinned separately** by
  `test_cli_version_line_keeps_click_s_documented_format`, and that separation
  is load-bearing: `_printed_version` uses `rpartition`, which returns the whole
  string when the separator is absent, so a bare `0.3.0`, the real line, and
  `nonsense, version 0.3.0` all reduce to the same token. Every value assertion
  in the module survives deleting the documented prefix; only that one test does
  not.
- **The `resilient_parsing` early return is pinned** by
  `test_cli_version_flag_stays_silent_during_completion`. click sets that flag
  while resolving shell completions; without the guard the version line is
  echoed into the completion protocol stream, so `localmail --version <TAB>`
  offers it as a candidate. Deleting the clause otherwise leaves the suite green.
- **`_mentions_version_option` walks the AST, not the text.** The rationale for
  banning that decorator necessarily quotes its spelling — in a comment beside
  the replacement option *and* in `_print_version`'s docstring — and #279's
  regex-over-stripped-comments approach handled the comment but not the
  docstring, so writing the reason down broke the pin that enforces it (it did,
  once, during #291). Prose is not code, and the AST is where that distinction
  already lives. It covers `daemon_cli.py` as well as `cli.py`: that module
  defines a second click group mounted by `main.add_command(daemon_group)`, so a
  `version_option` there would attach to the same CLI from outside the pin.
- **Test helpers take `result.stdout`, never `result.output`.** Since click
  **8.2** `output` interleaves stdout and stderr in write order, so
  `_printed_version`'s tail anchor started reading from whichever stream spoke
  last — and the diagnostic contains the word "version". 8.2 is also why
  `pyproject.toml` floors `click>=8.2`: `CliRunner` gained separately-captured
  stderr there, and on 8.1 the four stderr assertions raise `ValueError: stderr
  not separately captured` instead of failing honestly. The runtime is fine on
  8.1 — this floor is the *tests'*.
- **`import must not fail` is enforced against every exception, not one (#296).**
  `importlib.metadata.version` reads `METADATA` as UTF-8 through a
  `suppress(...)` list covering neither `UnicodeDecodeError` nor a generic
  `OSError`, so a file in another encoding — or an EIO on a network-mounted
  `site-packages` — propagated out of `import localmail` and killed **every**
  entry point with a bare traceback: CLI, `serve`, daemon, MCP, and `--version`
  itself, the one command whose purpose is diagnosing a broken install.
  Reproduced end-to-end with a latin-1 byte in a
  `localmail-9.9.9.dist-info/METADATA` placed ahead on `sys.path`. The shipped
  `METADATA` is pure ASCII today (`[project]` declares no `readme`), so the
  truncation variant was latent; the encoding and `OSError` variants were live.
  - **The broad `except Exception` is defensible only because it reports what it
    caught.** `ResolvedVersion.unreadable(exc)` renders it onto `.detail` and the
    line carries it as `cause:`. The rendering is `traceback.format_exception_only`,
    **not** `type(exc).__name__`: a bare `OSError` cannot separate EIO (hardware)
    from ESTALE (remount) from EACCES (`chmod`) — three different remedies, i.e.
    exactly the distinction this module exists to preserve — and the type name
    also loses the filename and the decode offset that #296's own reproduction
    turns on. It retains **no frame references**, which matters because `detail`
    becomes a module global at import; a traceback would pin frames for the
    process's life. The type name still leads, which is `failure_pacing.py`'s
    point (`str(exc)` alone is empty for much of what fails here). A discarded
    exception would be a silent catch, i.e. #291 wearing a third hat.
  - **The rendering rule lives on `ResolvedVersion.unreadable`, not at the catch
    site**, so a second catch cannot re-decide it — the one-authority argument
    `pgtext.strip_nuls` and `text_empty.is_blank` already make.
  - **It renders the whole `__cause__`/`__context__` chain, not the outermost
    exception (#303).** `format_exception_only` formats one exception, so
    `raise RuntimeError("finder failed") from OSError(5, …, "/nfs/…/METADATA")`
    rendered as `cause: RuntimeError: finder failed` — the errno and filename
    gone, i.e. the rendering discarding exactly what it was chosen over a type
    name to keep, under a remedy that says "read the cause below first". A
    wrapper is the normal shape for the third-party `sys.meta_path` finder the
    docstring names as reachable. The rule is the pure
    `version_report.render_exception_chain`, outermost first, joined by
    `_CHAIN_SEPARATOR`.
    - **Three bounds, because this runs on the import path inside a handler that
      may not fail**: `_MAX_CHAIN_LINKS` (5) ends a pathological wrapper stack,
      an identity set ends a `__context__` cycle (reachable — an exception
      re-raised while its own cause is handled), and `_MAX_DETAIL_CHARS` still
      applies **to the joined result**, so the ceiling is not silently five
      times looser. All four are mutation-pinned. The bound test asserts against
      `_MAX_DETAIL_CHARS + len(_TRUNCATION_MARKER)`, **not** a round number: at
      the shipped values a per-link ceiling renders 1014 characters, so the
      literal `1_000` it used to carry caught that regression by 14 characters —
      a margin shortening `_CHAIN_SEPARATOR` would silently spend.
    - **A walk cut short by either of the first two ends in
      `_TRUNCATION_MARKER`** (review follow-up to #303). The end it drops is the
      *innermost*, which is where the errno and the filename are, so an unmarked
      truncation hands over a degraded cause in a shape indistinguishable from a
      complete one — under a remedy line that says to read it first, i.e. #291's
      defect one layer down. The marker is **named once** and shared with the
      character ceiling: one that appeared for one truncation and not the other
      would teach the reader that an unmarked line is complete. A chain ending
      naturally gains nothing, which keeps the common unwrapped rendering
      byte-identical.
    - **`__suppress_context__` is honoured**, so `raise X from None` prints no
      chain: the author detached it deliberately and `traceback` agrees. The
      walk follows `__cause__` first, then `__context__` unless suppressed —
      following only `__cause__` would miss most real wrappers, since a bare
      `raise` inside an `except` sets the context, not the cause.
    - **The link test is `is not None`, never `or`** (review follow-up to #303).
      An exception whose class defines `__bool__`/`__len__` is falsy while being
      perfectly present, and `or` skipped it — this rendering dropping the
      exception that names the fault, which is the whole of #303, reintroduced
      by the walk added to fix it. The fallback cannot cover for it either:
      assigning `__cause__` sets `__suppress_context__`, so a skipped cause is
      lost rather than replaced by the context. Read lazily, so a hostile
      `__context__` is not touched once a cause has answered.
    - **Each link is rendered in its own `try`** (`render_one_exception`), so one
      hostile link costs its own detail rather than the whole chain's; the outer
      guard in `unreadable` remains, because reading `__cause__` off a hostile
      object can raise too. An unwrapped exception gains **no** separator and no
      empty link — pinned, since both shapes #296 reproduced are unwrapped and a
      chain walk must not change every real rendering to buy an unseen case.
  - **`Exception`, never `BaseException`**, and `PackageNotFoundError` must stay
    **ahead** of it: it is a `ModuleNotFoundError` subclass, so reordering the
    two silently reclassifies every uninstalled tree as a corrupt one and sends
    the operator to `fsck` instead of `uv sync`. Both pinned.
  - **This site carries no `# noqa: BLE001`, and neither do most of its
    siblings.** Of the 79 `except Exception` sites in `src/`, **14 carry the
    directive and 65 do not** — so there is no convention here in either
    direction, and this site is with the majority rather than diverging from
    anything. (An earlier wording said "fourteen sibling broad catches do,
    that is a divergence", which counted correctly and framed it backwards.)
    Nor is the directive inert on principle: BLE001 is **not** in ruff 0.11's
    default set but **is** from 0.16, and this tree has been run with both
    (`.ruff_cache/` holds each) — so "inert under the pinned ruff but live under
    newer ones" was self-refuting, since being live under newer ones *is* it
    entering the default set. **Nothing pins a ruff version**: there is no ruff
    in `pyproject.toml`, none in `uv.lock`, no `[tool.ruff]` section, and no
    lint step in either CI workflow. #285 (open) decides whether ruff gates CI
    at all; revisit this bullet with it.
    The earlier claim that writing `# noqa` inside this comment would itself
    create a directive is **wrong as applied**: a directive binds to its own
    line, and this comment is not on the `except` line. A *trailing* comment on
    that line would suppress.
  - **The reporting step is guarded too, and that is not decoration.**
    `traceback.format_exception_only` is not total — it calls `.rstrip()` on
    `SyntaxError.text` unconditionally, so an exception carrying a non-`str`
    there makes the renderer raise — and it allocates (a `TracebackException`,
    a `StackSummary` per chain link, `linecache` reads), which is what fails
    again under the very `MemoryError` the remedy text names. Running unguarded
    *inside* the handler, it propagated straight back out and killed `import
    localmail`: #296's defect restored by #296's own fix, and violently — the
    unguarded form takes the interpreter down with "lost sys.stderr", and takes
    pytest itself down with an `INTERNALERROR`. `unreadable` therefore renders
    in a `try`, falling back to the bounded pre-#296 `type(exc).__name__`, so
    the cause degrades rather than being lost. The rendering is also **capped**
    (`_MAX_DETAIL_CHARS`, 500): `detail` becomes a module global for the life of
    the process and is logged in full at every startup, while
    `format_exception_only` embeds the whole of `str(exc)` plus every PEP 678
    note — both chosen by whatever raised.
  - **`ResolvedVersion.__post_init__` enforces three pairings, not one.** The
    `detail` ⟺ `METADATA_UNREADABLE` biconditional is the one #301 shipped; the
    other two are rules the field's own comment already claimed and nothing
    checked. A **blank** detail is rejected (`is not None` admitted `""`, which
    rendered a bare `cause:` line — verbatim the "reads as if a detail were
    withheld" outcome the guard exists to prevent). And a **failed source must
    carry the sentinel**: `unresolvable(INSTALLED)` otherwise yielded
    `__version__ = "0.0.0+unknown"` with `__version_diagnostic__ = None`, which
    is #291's shape exactly, in the module written to end it. That rule is
    **one-directional on purpose** — the converse would fail `import localmail`
    for a pyproject that ever declared `0.0.0+unknown`, over a cosmetic
    collision, and import not failing is this module's first rule.
    - **Because that blank check *raises*, `unreadable`'s fallback tests
      `rendered.strip()`, not truthiness** (review follow-up to #303). A bare
      `or` catches only `""`; `"   "` is truthy and sails through to the raise —
      `import localmail` dying inside the handler written to stop `import
      localmail` dying. Unreachable through the real renderer today, and pinned
      anyway, because what makes it unreachable is that `_CHAIN_SEPARATOR`
      happens to contain letters: the guard's correctness rested on a constant it
      does not own. Mutation-pinned (restoring the `or` raises `ValueError`).
  - **An empty remedy on a `VersionSource` member is rejected at class
    creation** by the module-level `reject_empty_diagnostic`, which
    `VersionSource.__new__` is the only caller of. A member written
    `("new-cause", "")` supplies both payload elements, so the signature is
    satisfied and no `TypeError` fires — and `log_version_diagnostic`'s falsy
    guard then discards it, reporting a broken install as healthy. That is #291
    one level up, i.e. precisely what declaring the remedy on the member is
    supposed to make impossible. It is a **module-level function rather than an
    inline check** because enum machinery replaces `__new__` after class
    creation, so no test can reach the production one to prove the rule fires
    for a *future* member.
- **Every entry point reports an unresolvable version at startup (#295, #304).**
  #291 fixed `--version` and only that, leaving `__version_source__` with exactly
  one reader — so on a headless host `serve` and `run` shipped the sentinel in
  silence, `/v1/version` answered `0.0.0+unknown` as if it were a version, and
  the GUI rendered it. #291 verbatim, one reader over.
  - The rule is `version_report.log_version_diagnostic(log, diagnostic)` — one
    ERROR, or nothing — called by `serve_cmd`, `create_app`, `run_cmd`,
    `Daemon.__init__`, and the `main` **group callback**. Shared so they cannot
    drift to different levels or wordings. The CLI's `--version` is deliberately
    **not** a caller: its stderr goes through click because its stdout is the
    machine-readable line, and its option is eager and exits inside its own
    callback, so the group callback never runs for it (pinned).
  - **#304 was the reach gap, and it was the one that mattered operationally.**
    #295 wired the report to the two entry points it named; the other **36** of
    38 commands caught an unresolvable version and surfaced it nowhere. Since
    #296 deliberately traded a loud crash for graceful degradation, that made a
    cron `localmail sync` on a host with a failing `site-packages` mount run to
    completion with exit 0 and say nothing — where before #296 it failed loudly
    on the first night. The RED test reproduced the headline exactly: **36
    failures**, one per command.
    - **`cli.SELF_REPORTING_COMMANDS` (`{"run", "serve"}`) is what the group
      callback steps aside for — and the two are in it for different reasons.**
      Only `run`'s is about formatting: `run_cmd` calls `basicConfig` before it
      reports, so reporting for it in the group callback would win the
      per-process dedup with an *earlier, unformatted* line and silently
      downgrade it. **`serve` does not configure logging first** — it reports as
      the first statement in its body, ahead of the deferred `import uvicorn`,
      so its line goes through `logging.lastResort` exactly as the group
      callback's would; what it keeps is the `localmail.serve` **logger name**,
      which says *which* process is broken on a host running both planes.
      Verified by mutation: dropping `serve` from the set fails three existing
      ordering pins, and the failure names `localmail` vs `localmail.serve`. An
      earlier wording here (and in `cli.py`) said both commands "configure
      logging first"; that was false for `serve` and contradicted
      `log_version_diagnostic`'s own docstring two sections down, which reasons
      from `serve` *not* having configured logging. Do not restore it.
    - **Only one drift direction is survivable, so the set is derived and
      compared, never trusted.** A command listed but not reporting goes
      **silent** (#304 reopened for exactly the long-running processes #295 was
      about); a command reporting but not listed merely loses its logger name
      (and, for `run`, its formatting).
      `test_the_skip_set_is_exactly_the_commands_that_report_themselves` reads
      the **live** `main.commands` registry — so a command added later is in
      scope without anyone updating a list — and decides by walking each
      callback's **AST**, not its text: the reason for the rule is written in
      comments beside it, and #291 already paid for the lesson that a text match
      cannot tell prose from code. Mutation-pinned in both directions, plus a
      third mutation proving a prose mention does *not* count.
    - **A help request is skipped, and all four shapes are now pinned (#307).**
      The callback used to fire for `localmail <cmd> --help` — click resolves
      the subcommand before applying its `--help` — while bare `localmail`,
      `localmail --help` and an unknown command stayed silent, because
      `no_args_is_help` short-circuits ahead of it. Help does no archive work
      and touches neither config nor DB, and the line landed ahead of the text
      the operator had explicitly asked to read; the decision was to quieten
      the odd one out rather than make the other three loud. `--version` still
      reports, being the command whose whole job is diagnosing the install.
      - The rule is the pure
        [src/localmail/cli_help_request.py](src/localmail/cli_help_request.py)`::is_help_request`,
        shaped like `account_names.py::account_name_error`. It reads
        `ctx.help_option_names` rather than spelling `--help` (click lets a
        project add `-h`) and stops at a bare `--`, since click would not treat
        a later token as the option either. **Known imprecision, deliberate**:
        a help token consumed as an option *value* reads as a help request,
        because judging otherwise means knowing every option's arity — a second
        parser to keep in step with the first, for the cost of one suppressed
        diagnostic on a pathological invocation.
      - **The callback cannot answer this itself**, which is why there is a
        `_HelpAwareGroup`: by the time click runs the group callback the
        resolved subcommand's own arguments are off the context (`ctx.args` is
        empty whether or not `--help` was typed). They are still in place one
        frame out, in `Group.invoke`, so the *question* is asked there and the
        verdict passed via `ctx.meta`; the **report stays in the callback**,
        beside the `SELF_REPORTING_COMMANDS` skip it shares a decision with. A
        nested group's help (`localmail daemon status --help`) arrives as the
        root's pending `['status', '--help']`, which the scan covers and a rule
        reading only the first pending argument would miss.
      - **The three shapes that were already quiet are pinned too**, since
        their silence is a side effect of click's parse order rather than a
        choice — an `invoke_without_command=True` would flip them loud with
        nothing failing. And a **positive control** (`localmail sync` still
        reports) guards the other direction: a rule matching too broadly
        reopens #304 for the 36 commands it was filed about, and every
        quiet-shape assertion would still pass. Mutation-pinned — forcing
        `is_help_request` to `True` fails 43 tests, including the reach pins.
  - **The severity word is derived from the level, not written beside it
    (#302).** All three remedies opened with `warning:` while the record was an
    ERROR, so journald showed `ERROR … warning: …` and an operator told to grep
    for one found the other. `_SEVERITY_PREFIX` is now
    `logging.getLevelName(_REPORT_LEVEL).lower()`, so the two cannot be changed
    apart — the one-authority call again. The pin reads the word back off a
    record the module actually emitted rather than comparing against a literal
    `"error"`, which would pass against a remedy set and a level that agree with
    the literal and not with each other.
    - **Most paths print no level at all, which is why the word carries weight.**
      `run_cmd` has called `basicConfig`; `serve`, and the group callback that
      covers the other 36, have not, and nothing they import does — so those
      records go out through `logging.lastResort`: stderr, message only, no
      level, no timestamp, no logger name. Configuring logging in the group
      callback to fix that was **rejected**: it precedes every command, and
      installing a root handler for every one of them changes far more than the
      line it would format. The level still matters where it is not decoration —
      `run` after `basicConfig`, `create_app` under uvicorn's `dictConfig`, and
      any embedder constructing `Daemon` directly.
  - **`--version` survives the *other* broken install too (#305, closed).**
    The broad catch buys an unreadable METADATA only: `cli.py` imports the
    daemon — and so `sqlparse`, `psycopg`, `keyring` — at module scope, so a
    partial `uv sync` that dropped any third-party dependency killed every
    command with a bare traceback before click parsed a flag. The console
    script (and `python -m localmail`, via `__main__.py`) is now
    [src/localmail/cli_entry.py](src/localmail/cli_entry.py)`::main`, which
    imports `cli` inside a guard; the pure `startup_failure_report` decides the
    output.
    - **A guard at the entry point, not the issue's option 2** (imports
      deferred into every command body). Deferral moves the failure from startup
      to first use and has to be re-learned by every new command; one guard
      keeps it at startup and covers them all. `cli.py` is unchanged.
    - `--version` prints its stdout line and exits **0** (the liveness
      contract); stderr names the failing module and `REPAIR_COMMAND`. Any
      other command prints that stderr line and exits `DEPENDENCY_EXIT_CODE`
      (1). README's stderr contract widened to "version unresolvable **or the
      CLI cannot import**".
    - **The version diagnostic comes first on every branch**, the re-raise
      one included (#304): the group callback that normally reports it never
      runs when `cli` cannot import, and on a failing mount its `cause:` is
      the real fault while the dependency line points at `uv sync`.
    - **It catches `Exception`, not `ImportError`** (review of #450): a
      half-upgraded pydantic raises `SystemError` at import, and an unreadable
      file `PermissionError`. The broad catch is defensible because every
      branch reports what it caught (`render_exception_chain`, itself guarded
      with a type-name fallback), and an own-tree failure is re-raised.
    - **"Dependency" is decided by `ImportError.name`, else by the raising
      frame.** `from psycopg import x` failing names `psycopg`, so a
      half-upgraded package counts. Without a name (psycopg's
      "no pq wrapper available" for a dropped binary wheel or missing libpq,
      pydantic's `SystemError`) the last traceback frame outside `importlib`
      decides — which is also why `.name` is read only off an `ImportError`
      (a `NameError`'s is a variable). A failure inside our own tree keeps
      its traceback; so does one the import machinery raised on *our* import
      of a dependency file, its last non-`importlib` frame being ours — the
      safe direction. `--version` survives every case, with the repair text
      only for a dependency. **Known imprecision**: a localmail import naming
      a package that is not there (a typo, an undeclared dependency) reads as
      a broken dependency; the line still names the module.
    - **`cli_entry` imports nothing third-party** (`localmail` and
      `version_report` are stdlib-only), which is what lets it run on the
      install it diagnoses. Pinned end to end by subprocesses that block
      `sqlparse` on `sys.meta_path` (script and `-m` paths), or shadow it with
      a package raising a nameless `ImportError` / `SystemError`, each with a
      positive control that it really breaks `import localmail.cli`; plus
      an own-tree block (`localmail.daemon`) that must keep its traceback.
      Every branch of `cli_entry` was mutation-checked.
    - **Changing the entry point needs a `uv sync`** to regenerate
      `.venv/bin/localmail`; `uv run` rebuilds it on the next call.
  - **ERROR, not WARNING.** `localmail run --log-level ERROR` is an offered
    `click.Choice` and `run_cmd` calls `basicConfig` with it *before* constructing
    the daemon, so at WARNING the line was filtered out entirely — and
    `basicConfig`'s root handler also removes the `logging.lastResort` escape that
    saves the `serve` path. A report the process can be told to discard is not a
    report. Pinned by a test that reads the choices off `run_cmd` itself, so
    adding a quieter one fails rather than silently reopening the hole.
  - **Reported once per process** (`_REPORTED`, with `reset_version_reports()` and
    an autouse conftest fixture — the `embed_worker._FAILURE_LOG` shape), because
    `serve` and `run` each report at two layers. Under `uvicorn --workers N` each
    worker is its own process and still reports. **Keyed on the diagnostic
    string, not on a "have we said anything yet" flag** — the flag form silences
    a *different* second problem for the life of the process, a suppression bug
    inside the module written to end suppression bugs. Both halves are pinned
    now; neither was, and deleting the dedup outright left the whole suite green,
    which is what let the `cli.py` comment assert "create_app's call below stays
    silent" with nothing behind it. (The `embed_worker._FAILURE_LOG` comparison
    is about the module-global-plus-reset shape only: that one also takes a
    `failure_log=` parameter defaulting to the global, and this has no such
    seam — three callers, all entry points, so there is nothing to inject.)
  - **Every call runs before the gate it precedes**, and that ordering is pinned,
    not just commented: the daemon reports before `retry_with_backoff` waits on
    Postgres (a host broken enough to lose its version may well have a DB down
    too, and that wait is unbounded); `create_app` reports before the
    `state_signing_key` check raises; and **`serve_cmd` reports before
    `pending_migrations`**, which is the one that actually mattered — that check
    raises `ClickException("… Is Postgres reachable?")` and `create_app` is never
    reached, so on an unreachable DB `serve` was still silent after #295's first
    pass. A diagnostic emitted after a raise is a diagnostic never emitted.
  - **`load_config` is a gate too, and it took a third pass to cover it.** The
    rule above was stated absolutely but applied to one gate per command:
    `serve_cmd` reported *after* `load_config`, and `run_cmd` reported only from
    inside `Daemon.__init__` — one gate later still. A missing or malformed
    config raises at `load_config`, so on a host mid-deploy neither command said
    anything. `serve_cmd`'s call is now the **first statement in its body**,
    ahead of the deferred `import uvicorn` (a partial `uv sync` that dropped the
    dist-info can equally have dropped `uvicorn`), the `--no-tls` usage check,
    `load_config`, and the schema check; `run_cmd` gained its own call between
    `basicConfig` and `load_config`, on `localmail.daemon` so the grep target is
    unchanged. The dedup is what makes the extra call sites free. The gap
    survived #295 because the test that pinned the schema gate drives the
    `LOCALMAIL_DSN_OVERRIDE` branch, which **skips `load_config` entirely** — a
    reminder that a pin proves only the path it takes.
  - **`/v1/version` gained no field in #295, deliberately — and gained three in
    #278/#300.** The reasoning then: the GUI's connect probe decodes
    `server_version` as a non-optional String — which is *why* the sentinel
    exists rather than a null — and a new key nothing renders was #278 from the
    other end (the About tab declared a `build_hash` the server never emitted,
    with four test files and a Rust `#[cfg(test)]` module mocking it into
    looking covered). Reversible; removing a shipped wire key is not. #300
    tracked the consequence: an unresolvable version was legible to a human on
    every entry point and to a *machine* on none.
    **Both are closed now** — see the build-provenance bullet below. What
    changed is not the objection but the fact it rested on: the new keys have a
    renderer, which is exactly the test #295 set ("a new key nothing renders").
    The machine-consumer case is stated in README for external monitoring and
    has **no in-tree reader** — do not cite it as though it were shipped. The
    `--version` half of #300 needed no flag: stderr is non-empty iff the version
    is unresolvable (or, since #305, the CLI cannot import), now stated in
    README and pinned. And `__version_source__`'s
    retention paid off as predicted — `version_source` is derived from it.
- **`__init__.py` exports three attributes, and `__version_diagnostic__` is
  rendered there rather than by each reader.** The exception type behind a
  `METADATA_UNREADABLE` resolution is known only at resolution time, so a reader
  handed just `__version_source__` drops it silently — and there are three
  reader *modules* now (`cli.py` reads it twice since #304: `_print_version` and
  the group callback). `unknown_version_diagnostic`'s `detail` is keyword-only **with no
  default** (#234's shape) for the same reason one layer down; there is exactly
  one production call site, which is what makes that free rather than noisy.
  Each reader imports with `from … import`, so a test must rebind the *reader's*
  binding — `localmail.__version_diagnostic__` reaches none of them.
- **The build identity is resolved from the checkout, not stamped at build time
  (#278, #300).** `/v1/version` now carries `build_hash`, `build_source` and
  `version_source`. Design:
  [docs/superpowers/specs/2026-08-15-build-provenance-design.md](docs/superpowers/specs/2026-08-15-build-provenance-design.md).
  - **There is no build**, which is why. Both CI workflows are test-only, there
    are no tags, nothing publishes, and *both* deployments run editable installs
    from a git checkout — so a hash stamped into a wheel would be absent on the
    only machines the row is ever read on. `STAMPED` is **reserved and
    unreachable**: nothing reads a `_build_info.py` and nothing writes one, so
    do not go hunting for the branch — the member exists only to settle the
    wire value before a release pipeline does. Implement the hatchling hook
    when there is one, not before.
  - **No source carries a remedy, and only `GIT_FAILED` logs** — where it
    deliberately parts from `version_report`. An unresolvable *version* is
    always a fault; an unresolvable *build hash* usually is not, since
    `NOT_A_REPO` is the correct state of an installed artifact, so copying
    `VersionSource`'s forced-remedy rule across would put an ERROR in front of
    an operator for a healthy install, i.e. #291 inverted.
    - **The silence is scoped, not absolute, and the scope is load-bearing.**
      `GIT_FAILED` is the one member that is a fault by construction, and
      `capture_output=True` means git's own account of it is already in hand.
      Discarding it is precisely the silent catch this codebase forbids of
      `version_report`'s identical broad catch — *"defensible only because it
      reports what it caught"* — so `_git_failed` logs one WARNING carrying
      either git's stderr and exit code or the rendered exception chain
      (`version_report.render_exception_chain`, reused so there is one
      rendering rule). WARNING, not the sibling's ERROR: a broken *version*
      breaks the install, while a broken *build hash* degrades one diagnostic
      field on a server that otherwise works. One line per process, since
      resolution is cached — no dedup machinery needed. It stays out of the
      response body for the reason the human diagnostic does: the route is
      unauthenticated and git's stderr carries filesystem paths.
    - **`NOT_A_REPO` is exit 128 and nothing else.** `!= 0` routed a
      signal-killed git (OOM reports `-9`) and a usage error from a future
      flag change into the *healthy* category — a broken host reported as an
      installed artifact, which is the collapse this whole feature exists to
      end, one probe in. The dirty probe's `not in (0, 1)` had the rule right
      and the two disagreed; they ask the same question now.
  - **Resolution is lazy and cached, never at import.** `import localmail` runs
    for every CLI command and a `git` subprocess there can hang on a stale
    mount — the #296 scenario. Caching also gives the semantics the row wants:
    pinned for the life of the process, so it reports what the process is
    *running*, not what the tree says now. That is live on an editable install,
    where a `git pull` moves the tree under a daemon that keeps executing the
    code it already imported. `reset_build_info()` + an autouse conftest
    fixture, the `reset_version_reports()` shape.
    - **The cache also keeps a *timeout*, and that is a known defect
      (#375).** On the Mac, `serve` under launchd intermittently hits
      `_GIT_TIMEOUT_S` (2 s) on `rev-parse` or `diff --quiet`. The same
      commands take 10–70 ms from a shell, even with launchd's environment.
      One slow probe on a loaded machine then reports `build_hash: null` until
      the next restart. So on the Mac a `git_failed` is not proof the deploy
      is wrong: check the log line and the process start time against the
      tree's HEAD.
  - **The repo it finds must be ours**, checked by requiring
    `<toplevel>/src/localmail/__init__.py` to resolve to the file we imported.
    Containment is not enough: a virtualenv inside a dotfiles repo *is*
    contained, and would report that project's SHA as localmail's build. Its
    own test, because it fails silently.
  - **`-dirty` measures tracked files only** (`git diff --quiet HEAD`). Scratch
    files would make every deployment read dirty forever, and a marker that is
    always on carries no information. A single
    `git describe --always --dirty` would halve the subprocess count and was
    **rejected**: the day someone tags a release it silently returns
    `v0.4.0-3-geec8e09-dirty`, changing the field's format under us.
  - **The probe is parsed with `splitlines()`, never `.split()`.** `git rev-parse
    --show-toplevel --short HEAD` emits two *lines*, and the first is a path:
    `.split()` splits on any whitespace, so a checkout under a directory
    containing a space yielded 3+ tokens and reported a healthy tree as
    `GIT_FAILED`. Found by review before it shipped, and pinned by
    `test_a_repo_path_containing_a_space_still_resolves`.
  - **The wire strings are declared, never derived.** `BuildSource`'s value IS
    its wire string; `VersionSource` carries a separate `wire_name`, because its
    own values are hyphenated debugging aids (`"not-installed"`) while this
    API's wire enums are underscored (`rewrite_note_code` ships
    `not_configured`). `reject_empty_wire_name` enforces non-emptiness at class
    creation, beside `reject_empty_diagnostic` and for the same reason.
  - **The diagnostic text is deliberately NOT on the wire.** `/v1/version` is
    unauthenticated and `__version_diagnostic__` embeds rendered exception text
    carrying errno values and filesystem paths (#303). `version_source` is an
    identifier; the human line stays in the logs where #295 put it. If a
    machine-readable *reason* beyond the enum is ever wanted, it belongs on an
    authenticated endpoint.
  - **`--version` gained no flag.** stderr is non-empty iff the version is
    unresolvable — true since #291, now stated in README and pinned by
    `tests/test_cli_version_stderr_contract.py` — or, since #305, the CLI
    cannot import (`tests/test_cli_entry.py`; `CliRunner` never reaches it). stdout stays the single line
    and exit stays 0, so neither is a failure signal.

Common gotcha when running ad-hoc commands: shells often have `VIRTUAL_ENV`
set to some other pyenv venv, which makes `uv run` warn and (with `--active`)
pick the wrong interpreter. Prefix with `unset VIRTUAL_ENV && …` to be safe.

**Three `uv` footguns met while landing #314.** Each degrades a *running* archive
without announcing itself; the second and third were reproduced on this host, the
first is uv's documented resolution behaviour:

- **Every sync must carry `--extra extraction --extra mcp`.** uv installs only
  the default dependency set and prunes the rest, so omitting them uninstalls
  `docling`, `mcp` and `rapidocr` — the last arriving transitively via
  `extraction`, and being the OCR engine `auto` finds on Linux — costing MCP and
  every scanned-PDF extraction. uv 0.11 has no `default-extras`, so there is no
  declarative fix.
- **`uv sync --dry-run` is not read-only.** On uv 0.11.32 it *replaced* the
  project environment while reporting only what it "would" do, leaving the wrong
  interpreter **and no extras** — observed with the extra flags present, so the
  flags are no protection. Do not reach for it to "just check".
  - **`uv lock --dry-run` is a different command and *is* read-only** —
    verified, not assumed, because of the sibling above: `uv.lock`,
    `pyproject.toml` and the installed versions all compare byte-identical
    across `uv lock --upgrade-package <pkg> --dry-run`. That is the command to
    reach for when sizing a dependency bump.
  - **A branch checkout re-resolves the environment.** Switching to `main` and
    back mid-session silently downgraded `pypdf`/`icalendar` to the versions
    the *other* branch's lock names, and the next `uv run` re-installed them
    again. Re-sync deliberately after any checkout you intend to measure
    against; do not assume the venv followed you.
- **`.python-version` (`3.13`) beats `UV_PYTHON`.** Every uv command reads it,
  including `uv run`, and only an explicit `--python` overrides it. That is why
  `python-ci.yml` passes `--python ${{ matrix.python }}` to both `uv sync` and
  `uv run`: without it the 3.12 matrix leg silently syncs and tests 3.13 and the
  label lies. The matrix carries **both** interpreters because #314's defect is
  an interpreter difference and `requires-python` still admits 3.12.

## Layout

```
src/localmail/
  __main__.py       # `python -m localmail` → cli_entry.main (the supervisor's launch path)
  cli.py            # click CLI (commands)
  cli_entry.py      # console script: imports cli in a guard (#305)
  daemon_cli.py     # `localmail daemon …` subgroup (2B.4), mounted on cli.main
  cli_account_resolve.py # pure: Found / SeedThenUse / NotFound for a CLI account name (2A.2d)
  cli_sync_toggle.py # pure: enable-account / disable-account planner (reject/noop/apply)
  cli_help_request.py # pure: is_help_request — keeps the version line off help (#307)
  cli_search_query.py # pure: compose_cli_query — flags ahead of the free text (#374)
  config.py         # pydantic models + TOML loader
  db.py             # connection pool + migration runner
  secrets.py        # dispatcher: the seven secret functions over the configured
                    #   backend (keyring | file); configure() is called by load_config
  secrets_store.py  # pure: username scheme, JSON encoding, mode_is_private,
                    #   directory_exposure (#246)
  secrets_file.py   # FileSecretStore — the 0600 file backend for headless hosts
  secrets_migrate.py # pure planner for `migrate-secrets` (keyring → file)
  account_names.py  # pure: account_name_error — blank / length / no ':' (#217)
  account_seed.py   # init-db's TOML → DB account seed (plan_account_seed + seed_accounts)
  oauth_gmail.py    # OAuth2 desktop flow + token refresh
  imap_client.py    # open_connection() context manager (password / XOAUTH2)
  imap_dates.py     # pure: aware_internal_date — the one INTERNALDATE rule (#415)
  date_header.py    # pure: parse_date_header — one Date: read for date_sent
                    #   and date_local (#426)
  parser.py         # bytes -> ParsedMessage (pure; no IO; NUL-strip + empty->None)
  header_block.py   # pure: one message's header occurrences in wire order —
                    #   ?headers=full|list and parser._headers_dict share it (#379)
  pgtext.py         # pure: strip_nuls / strip_nuls_all — the one NUL rule
                    #   + replace_surrogates — the one lone-surrogate rule (#380)
  text_window.py    # pure: TextWindow/TextPage — character paging of stored text (slice D)
  ocr_policy.py     # pure: plan_ocr / unknown_engine_message (#248)
  version_report.py # resolve_version + pure unknown_version_diagnostic (#291)
                    #   + METADATA_UNREADABLE (#296) + log_version_diagnostic (#295)
                    #   + pure render_exception_chain (#303) + _SEVERITY_PREFIX (#302)
  build_report.py   # pure enum + BuildInfo, lazy git resolution (#278, #300)
  attachments.py    # write_attachments(conn, parsed, root) -> JSONB rows (content-addressable)
                    #   + part_blobs: a mail's parts by their own size and type (#487)
  embedded_images.py # pure: mark_embedded / is_embedded — an image the HTML
                    #   body shows is not an attachment (#365)
                    #   + rests_on_type: when a MIME type decides a mark (#487)
  embedded_backfill.py # the same mark for rows stored before #365; re-reads
                    #   a mail for its parts' own types where they decide (#487)
  related_parts.py  # pure: nested_related_parts — the parts beside the HTML
                    #   body in a multipart/related below the top level (#484)
  nested_backfill.py # appends those parts to rows stored before #484
  blob_temps.py     # writer temp naming (new_temp_path) + its collector (sweep_blob_temps) (#237)
  fetch_retry.py    # bounded BODY[] hold (#222A) + give-up tombstones/rewind planner (#239)
  uids.py           # pure UID arithmetic: archive allocation, checkpoint clamp,
                    #   SEARCH windows (uid_search_specs, #472)
  retry.py          # next_backoff (pure) + retry_with_backoff (stop-aware) (#133)
  upgrade_estimate.py # `estimate-upgrade`: size/duration for lock-heavy migrations
  sync.py           # upsert_*, process_one_message, sync_mailbox, sync_account,
                    #   record_failed_message, retry_failed_messages, folders_to_sync
  worker.py         # WorkerContext shared by daemon threads
  idle.py           # run_inbox_idle_loop, _one_inbox_session, _idle_step
  idle_wait.py      # wait_for_idle — an IDLE wait that hears a stop and
                    #   reports a check that ended early (e.g. a closed connection)
                    #   + bye_text / unread_bye_text / EarlyEndings (#480)
  poller.py         # run_poll_loop, _one_poll_pass
  daemon.py         # Daemon class: signal handling, per-account thread spawn,
                    #   reconcile loop (hot reload) + daemon_commands drain
  daemon_accounts.py # pure: account_config_from_row — DB row → AccountConfig (2A.2b)
  daemon_reconcile.py # pure: plan_reconcile — spawn/teardown/respawn diff keyed
                    #   on accounts.updated_at (2B.1)
  heartbeat.py      # daemon_heartbeats writes + clears (2B.2, Plane A)
  shutdown_budget.py # remaining_seconds/supervisor_kill_after (pure) +
                    #   wind_down_threads — the one shutdown budget (#221 A)
                    #   + unfinished_names / thread_stack, for its warnings
  importer/         # archive imports (2A.5): sources.py (mbox/maildir readers),
                    #   paths.py ([imports].roots allowlist), job_state.py and
                    #   ownership.py (pure), runner.py (run_import)
  api/              # transport-free service library; every reader takes a
                    #   keyword-only allowed_account_ids (per-user ACL, 0016)
    auth.py         # login / tokens / API-key bearer verification
    acl.py, ids.py, errors.py, client_ip.py   # ACL resolve, parse_int_id,
                    #   APIError family, trusted-proxy XFF peeling
    login_eligible_sql.py, revocation_sql.py  # one authority each (Rule 2, #241)
    accounts.py, messages.py, attachments.py, browse.py, browse_cursor.py
    search.py       # run_search: the /v1/search + MCP search gate
    search_cursor.py # pool / keyset cursor codec + resolve_cursor_plan (#308, #327)
    search_projection.py # pure: HIT_FIELDS / fields_error / project_hit (slice E)
    search_response.py # SearchResponse + search_response: the one /v1/search
                    #   response constructor, refusing a mock page (#358)
    conditional.py, range_requests.py   # pure ETag / Range rules (#54, #59)
    sanitize.py     # nh3 HTML sanitiser for message bodies + embedded_image_cids,
                    #   which sync reads (#365)
    admin/          # admin-only services: accounts, users, api_keys (+
                    #   api_key_names), imports, daemon, oauth (+ oauth_state),
                    #   auth, csrf, session_tokens
  serve/            # FastAPI wrapper (`localmail serve`)
    app.py          # create_app: pool, routers, MCP mount, supervisor
    routes/         # /v1: auth, accounts, messages, attachments (+ blob_response),
                    #   search, changes, version
    request_validation.py # ProblemJsonValidationRoute — 422 → problem+json 400 (#370)
    admin/          # /admin HTMX panels + /v1/admin JSON routers, forms, CSRF
    oauth/          # MCP AS consent screens + DCR rate-limit guard
    daemon_supervisor.py, daemon_control_socket.py   # Plane B (2B.4/2B.5)
    tls.py, middleware.py
  mcp/              # MCP server mounted at /mcp: server.py (FastMCP tools),
                    #   tools.py (transport-free wrappers), auth.py (opaque
                    #   bearer verifier), discovery.py (RFC 9728), oauth/ (the
                    #   opt-in authorization server, incl. resource_indicator.py)
  search/           # hybrid search subsystem (Phases 1 + 2)
    __init__.py     # public API: create_searcher, Searcher, SearchPage, SearchResult
    arms.py         # retrieval arms: arm_bm25_messages, arm_bm25_chunks, arm_vector_chunks, arm_vector_attachment_chunks
    chunking.py     # chunk_message() -> ChunkSpec list; chunk_attachment_text() -> ChunkSpec list
    embed_worker.py # run_embed_worker_once, run_embed_worker (background thread)
    embeddings.py   # FastEmbedBackend + EmbeddingBackend ABC
    attachment_kind.py # pure: extension_of / is_allowlisted / preferred_filename / is_pdf (#216)
    extractor.py    # LightweightExtractor (11 formats) + ExtractorBackend ABC; DoclingExtractor via [extraction] extra
    extract_worker.py # run_extract_worker_once, run_extract_worker (background thread)
    extract_queue.py  # the one claim/eligibility predicate + fetch_queue_counts (#277)
                    #   + QueueCounts (4-bucket partition + allowlist-blind claimable)
                    #   + decorrelated extension join (#280) + misfiled guard (#284)
    lang_detect.py  # LinguaDetector + FixedDetector + run_lang_detect_pass for messages.body_lang
                    #   + CLAIMABLE/DECLINED/RELABELABLE_WHERE_SQL, retry_declined (#251),
                    #   reopen_all (#255)
    lang_text.py    # pure: normalize_for_detection — the one detector-input rule (#255)
    text_empty.py   # pure: is_blank — the one "nothing to index" rule (#266)
    attachment_presence.py # pure: HAS_ATTACHMENT_SQL — the one "has
                    #   attachments" rule, filter and hit flag alike (#364)
    page_cache.py   # in-process LRU cache for paginated result pools;
                    #   checks its value type at put (#328)
    pool_entry.py   # PoolEntry: the cached pool, every field required (#328)
    sweep_pacing.py # pure: SweepOutcome + idle-streak/sleep arithmetic (#259)
    failure_pacing.py # pure: how often a repeating batch failure reports (#267)
    query.py        # parse_query() -> ParsedQuery, SearchFilters, filter DSL
    reranker.py     # FastEmbedReranker + Reranker ABC
    rewriter.py     # Phase 4 --smart: build_rewrite_prompt/parse_rewrite_response/apply_rewrite (pure) + PEP562 back-compat re-exports
    rewriter_backends.py # _HttpJsonRewriter base + Ollama/OpenAI/Anthropic backends + build_rewriter() factory
    rewriter_url.py # pure: base_url_error — the one base-URL rule (#235)
    rewrite_cache.py # bounded thread-safe LRU+TTL cache of --smart rewrites
    rewrite_status.py # pure: rewrite_status / rewrite_note_code (#175, #176)
    searcher.py     # Searcher orchestrator, rrf_fuse(), make_snippet(), SearchResult
    sort_axes.py    # pure: SortMode/SortOrder, their defaults, and
                    #   resolve_sort/sort_applicability_error — one
                    #   authority per axis (#312, #324)
                    #   + sort_membership_error, shared by run_search and
                    #   Searcher.search so one rule is worded once (#348)
    date_keyset.py  # pure: the date walk's ORDER BY, keyset predicates,
                    #   undated top-up and the one SQL emitter (#323)
    keyset_walk.py  # pure: walk_for_text / keyset_walk_error — a text cursor
                    #   needs its query back (#326)
    relevance_order.py # pure: what may ENTER the rank path's sort key and in
                    #   what order — relevance_key/date_key (#359) +
                    #   finite_scores, which keeps a NaN out of slot 0 (#361)
    argument_errors.py # SearchArgumentRefused + its four subclasses — the
                    #   one family every api boundary maps to 400 (#344);
                    #   owns the wire label's join and enforces its form at
                    #   class creation (#350), states the pre-IO contract
                    #   (#349)
    snippet_width.py # pure: snippet_width_error — the one snippet-width
                    #   type/floor rule, read by the api gate (capped) and
                    #   by Searcher._snippet_width (uncapped) (#390)
    attachment_names.py # pure: NAMES_TSV_SQL / names_match_sql — file names
                    #   in the lexical match; must equal 0038's index (#426, #429)
                    #   + NAME_CONTAINS_SQL, the attachment_name: filter
    hit_dates.py    # date_local: each hit's Date: on the sender's clock (#426)
    attachment_text_match.py # pure: which documents a keyword query
                    #   matches, composed per term from chunk matches (#475)
    arm_attachment_text.py # arm 5: tsvector FTS over attachment chunks (#475)
    attachment_hits.py # the date walk's snippet for an attachment-only hit
    retrieval_plan.py # PREPARE_RETRIEVAL + jit off: how retrieval is planned
    sender_identity.py # pure: FROM_ME_SQL / SENDER_KEY_SQL / is_from_me +
                    #   fetch_my_addresses — the one "the user sent this"
                    #   rule, filter and hit flag alike (#493)
migrations/         # 0001_init.sql … 0040_attachment_chunks_fts.sql
gui/                # Tauri 2 + Svelte 5 desktop client (see gui/README.md and
                    #   "Desktop GUI admin mode" below); Rust in gui/src-tauri
docs/               # manual/users/ (end-user HTML manual), mcp-usage.md,
                    #   operations/ (runbooks), superpowers/{specs,plans},
                    #   handoffs/ (per-session notes)
tests/
  acceptance/       # standalone eval harnesses — FIVE (run_recall_eval.py,
                    # run_attachment_eval.py, run_rrf_k_sweep.py,
                    # run_browse_explain.py, run_chunk_insert_bench.py);
                    # browse_explain_lib.py is a library, not an entry point;
                    # probe_docling_ocr.py is a no-DB OCR before/after probe
    _harness_lock.py  # harness_db_lock + the AST rule requiring it (#337)
  conftest.py       # memory_keyring fixture, db_dsn/db_conn fixtures,
                    #   close_leaked_pools (#321), db_session_lock (#335)
  _db_session_lock.py # one pytest session per test database (#335)
  _lock_probe_db.py # the scratch database its tests lock in: kept, never dropped
  _pool_leaks.py    # pool seams + the rules that keep them patched (#321)
  _snippet_width_rules.py # AST rule: no hand-written snippet-width check (#390)
  _search_response_fakes.py # real search_response(...) pages for MCP fakes (#358)
  _resolved_query.py # a parsed query with its "me" addresses resolved (#493)
  _attachment_text_corpus.py # seeded archive for the #475 keyword tests
  _fake_google_oauth.py, _attachment_corpus.py
  _eml.py           # MIME fixture builders (no .eml files on disk)
  _fake_imap.py     # in-memory IMAP fake with IDLE support
  _gated_supervisor.py  # DaemonSupervisor whose stop() parks — busy-guard pins
                    #   hold their window open instead of racing a timer (#299)
  _search_family_rules.py  # pure AST rules: a SearchArgumentRefused member is
                    #   declared in argument_errors.py, every named exception
                    #   Searcher.search (and its helpers) raises is one, and
                    #   every family raise site has its own provocation (#347)
  _rerank_wiring_rules.py  # pure AST rule: every .rerank( in src/ goes through
                    #   _safe_rerank, which holds both degradation guards (#361)
  _html_sink_rules.py  # pure text rule: no {@html} sink in gui/src/**.svelte (#395)
  _multilingual_corpus.py  # synthetic 50-message corpus for multilingual eval
  fixtures/         # multilingual_queries.example.json
  test_*.py
config.example.toml
```

User-facing config lives at `~/.config/localmail/config.toml` (override with
`$LOCALMAIL_CONFIG` or `localmail --config PATH …`).

## Schema essentials

Tables (grouped; every `CREATE TABLE` across `migrations/`):

- **Mail:** `accounts`, `mailboxes`, `messages`, `message_labels`,
  `attachment_blobs`, `failed_messages`, `transient_fetches`, `import_jobs`.
- **Search:** `message_chunks`, `attachment_text`, `attachment_chunks`,
  `embedding_models`, `failed_chunkings`, `failed_embeddings`,
  `failed_extractions`, `transient_extractions`.
- **API / auth:** `api_users`, `api_tokens`, `api_login_attempts`,
  `user_accounts`, `channel_subscriptions`.
- **MCP OAuth AS:** `oauth_clients`, `oauth_authorization_codes`,
  `oauth_refresh_tokens`, `oauth_registration_attempts`.
- **Daemon control:** `daemon_heartbeats`, `daemon_commands`.
- `schema_migrations`.

Migration `0020_accounts_canonical.sql`
extended `accounts` with `folder_allow`, `folder_deny`, `folder_deny_flags`,
`sync_enabled`, `updated_at`, lifted the `NOT NULL` constraint from
`imap_host`/`imap_port`, widened `auth_method` to include `'archive'`, and
added the `accounts_live_requires_host` check constraint (live accounts must
have a host). Migration `0036_api_keys.sql` extended `api_tokens` with
`api_key_name` (NULL = a session token; non-NULL = an API key, and the column
*is* the credential kind), dropped `NOT NULL` from `api_tokens.expires_at`
under the `api_tokens_only_keys_are_immortal` CHECK, added the partial unique
index `api_tokens_one_key_per_service_user`, and extended `api_users` with
`is_service` (default FALSE — an API key's principal, never a person). Dedup
model:

- **Messages — per-account, by `Message-Id`**: same Message-Id in INBOX + 3
  Gmail labels produces one `messages` row + four `message_labels` rows. The
  same Message-Id on a different account is a separate `messages` row
  (provenance preserved).
- **Messages — fallback when no Message-Id**: dedup by SHA-256 of the raw
  RFC822 bytes (`messages.raw_sha256`, partial unique index when
  `message_id IS NULL`).
- **Attachments — content-addressable, global**: identical bytes appear on
  disk and in `attachment_blobs` exactly once across the whole archive
  regardless of account/message. `messages.attachments` JSONB stores
  `[{"filename": "<original-name-from-this-email>", "sha256": "<hex>",
    "content_id": "<cid-without-brackets>", "embedded": true}, …]` —
  `content_id` is present on any part that has a Content-ID, which does
  **not** mean inline (many PDFs have one); `embedded` marks an image the HTML
  body shows, up to 1 MB (#365), omitted otherwise. The original filename is
  preserved per-message so files can be restored with the names they had when received; the bytes, mime type, size,
  and on-disk path live on the `attachment_blobs` row.

On-disk path: `<attachments.root>/blobs/<aa>/<bb>/<full-sha256-hex>` (two-level
hex fan-out). The path is opaque — never derive filenames from it; always go
through the JSONB.

**Nullability**: only `raw_bytes`, `size_bytes`, `headers`, and `attachments`
are `NOT NULL` on `messages`. `subject`, `body_text`, `body_html`, `from_addr`,
`to_addrs`, etc. are all nullable — real mail occasionally lacks any of them.
The parser normalizes empty strings to NULL so `WHERE body_text IS NULL` is
the canonical "no body" query.

**`body_lang` / `body_lang_attempted_at`**: `body_lang` is the detected ISO
639-1 code, NULL when unknown — that is the only thing it means, and the `lang:`
filter depends on it. "The detector has already run on this body and declined"
is recorded separately in `body_lang_attempted_at` (migration `0035`), which is
what keeps a declined row out of the claim. See the #251 notes under Search
subsystem before touching either column.

**Date columns** (`date_sent`, `date_received`, `internal_date`):
- `date_sent` — email header `Date:`. Sender-supplied, may be wrong/future,
  usually accurate. Nullable.
  - **A `-0000` header is stored as UTC (#431).** `parsedate_to_datetime`
    returns it naive (so too an unknown zone like `XYZ`, which the default
    policy renders as `-0000`, and a header with no zone at all), and a naive
    value reaches Postgres as `timestamp`,
    read in the session zone — #415's mechanism. `parser._date_sent` goes
    through the pure `date_header.date_sent_instant`, which attaches UTC
    (RFC 5322 3.3 defines `-0000` as UTC); `sender_local_time` keeps the
    naive reading, so `date_local` is still `None` for it. **Rows synced
    before the fix were not repaired**: on the Mac (session zone
    `Australia/Perth`) 2,865 of 132,320 carry a `-0000` Date and are 8 h
    off; none has a NULL `internal_date`, so the list/search/changes wire
    `date` (the COALESCE) is right, but every raw reader of `date_sent` sees
    it: the **message-detail** `date` (`api/messages.py`, so MCP
    `get_message` too), the `after:`/`before:` filters, arm 4's fan-out cap
    (`search/arms.py`'s one `ORDER BY m.date_sent`), `localmail search`'s
    printed date, and the `Date:` line in embedded chunk text. The DGX session is UTC, so
    its rows were stored correctly. A repair would re-parse `raw_bytes`, not
    shift by an offset.
- `internal_date` — IMAP server INTERNALDATE (RFC 3501), "when this email
  arrived at the mailbox". Populated by `sync.py:upsert_message` on insert;
  legacy rows (pre-migration-0018), and rows sync could not date, are NULL
  until backfilled via
  `localmail backfill-internal-date`. Nullable.
  - **It is the instant the server reported, and must arrive aware (#415).**
    imapclient's default `normalise_times=True` returns a *naive* host-local
    time; psycopg sends naive as `timestamp`, and Postgres reads that in the
    **session** zone. So every synced row was off by host minus session
    offset: +10/+11 h on the DGX (Sydney host, UTC container), +2 h on the
    Mac (Brisbane host, Postgres.app's Perth default) — and the Mac's history
    is mixed (0, +1.5, +2 h) because its host zone changed over time, which is
    why no SQL offset can repair it. `open_connection` sets
    `normalise_times = False`; the pure
    [src/localmail/imap_dates.py](src/localmail/imap_dates.py)`::aware_internal_date`
    refuses a naive value rather than letting the session pick a zone,
    and is shared by sync and backfill: sync stores NULL (with one WARNING
    per mailbox pass), backfill leaves the row as it was. `FakeIMAPClient` hands out aware
    datetimes, i.e. behaves like the fixed client, which is why no sync test
    saw it. **Repair is `backfill-internal-date --refetch`**: every row is
    re-read from the server and overwritten (`IS DISTINCT FROM`, so `updated`
    counts real changes); a message in several mailboxes gets the
    **earliest** INTERNALDATE (Gmail reports one per message; elsewhere a
    copy a client APPENDed gets a later one). What it cannot repair it
    reports, in three separate counts: `missing` (the server no longer has
    it), `unusable` (it answered without a usable date), and skipped
    mailboxes (SELECT refused, or UIDVALIDITY changed — exit 1, remedy
    `sync` then re-run, since sync never rewrites `internal_date` on an
    existing row). A message labelled only in a skipped mailbox is in no
    count. Paused accounts are named and left out unless given with
    `--account`. Each mailbox commits as it finishes and no transaction is
    held across IMAP traffic, so an interrupted run keeps its work; only a
    SELECT refusal is caught, a connection error aborts. Restart the daemon
    before repairing, or an unfixed one keeps writing shifted values.
    Archive imports were not affected by this defect — their dates are built
    aware in UTC.
- `date_received` — local sync timestamp, `NOT NULL`. Not a meaningful
  "received" date; reflects "when localmail wrote this row". Used by
  `/v1/changes` as a safe-horizon filter (`< now() - changes_safe_horizon_s`)
  and for audit.

The canonical "show me recent mail" ordering is
`ORDER BY COALESCE(internal_date, date_sent) DESC NULLS LAST, id DESC`,
backed by the expression index `messages_recent_idx`. Used by the
`/v1/changes` initial-fetch branch, the new keyset browse path
(`api.list_messages` → `/v1/messages`), and `Searcher._date_keyset_search`
— the one date-ordered keyset walk, which serves `sort=date`, any
blank-query search, and (see **Browse & search pagination** below) both
the descending direction above and its exact reverse.

**Planner choice under the per-user ACL filter (#72, resolved)**:
`messages_recent_idx` does *not* include `account_id`, but the
planner uses it anyway as a date-ordered walk and applies the
`account_id = ANY(...)` predicate as a per-tuple filter. The
acceptance harness in [tests/acceptance/run_browse_explain.py](tests/acceptance/run_browse_explain.py)
proves this across 200,000-row synthetic archives in balanced /
skewed / tail multi-account distributions: every probe picks
`Index Scan using messages_recent_idx`, never a bitmap heap scan
or full sort. No covering index keyed on `account_id` is needed
(or warranted — it would duplicate the existing
`messages_acct_date_idx` without solving anything the LIMIT
short-circuit doesn't already solve). The index-eligibility
regression is pinned by `tests/test_api_browse_plan.py` —
specifically that the COALESCE expression, the `DESC NULLS LAST`,
and the secondary `id DESC` are all load-bearing for the plan,
and that the index alone can serve the query when competing
indexes are temporarily hidden.

**Mid-keyset perf (#75, resolved)**: deep-keyset pagination
(`cursor.ts` not None) used to walk ~`total_rows / 2` tuples per
51-row page because the cursor predicate (`expr < X OR (expr = X
AND id < Y) OR COALESCE IS NULL`) was treated as a post-walk
`Filter:` rather than an `Index Cond:`. Two interacting causes:
the `OR COALESCE IS NULL` disjunct admitted NULL-tail rows but
prevented any range bound; even after removing it, the OR-form
keyset (`expr < X OR (expr = X AND id < Y)`) still degraded to
a Filter at production scale (Postgres refuses to decompose a
mixed-column OR into an index range bound when an Index Scan
alternative is on the table).

The shipped fix uses SQL **row comparison** —
`ROW(COALESCE(internal_date, date_sent), m.id) < ROW(%s, %s)` —
which Postgres composes as a single `Index Cond` on
`messages_recent_idx`. The scan starts AT the cursor and only
emits matching rows. NULL-tail rows are reached via a separate
"top-up" query in `list_messages` when the dated portion runs
short of `limit + 1`; the response cursor transitions to the
NULL-tail flavour (`ts=None`) naturally via `page_rows[-1]`.

200k-row, ACL=1 heavy, skewed distribution, mid-keyset 51-row
LIMIT: **100,014 → 13 rows removed by filter; 28.3ms → 0.072ms
execution; ~500k → 424 buffer hits**. The residual filter rows
are bounded by the per-tuple ACL cost (~`page_size /
acl_fraction`), not by table size. Tracked by
`tests/test_api_browse_plan.py::test_dated_cursor_predicate_composes_index_range_bound`
(unit-scale eligibility) and
`tests/acceptance/run_browse_explain.py` (operational
`--predicate-form {current,pre75}` before/after). Do NOT
rewrite the predicate as the OR-form even though it's
semantically equivalent — the planner does not optimize it.

**Canonical browse SQL emitter (#77, simplified by #85)**:
`BROWSE_ROW_SQL_TEMPLATE`, `compose_browse_sql(where=…)`, and
`build_where(account_ids=…, folder_ids=…, cursor=…,
null_tail_only=…)` in
[src/localmail/api/browse.py](src/localmail/api/browse.py) are
the only authoritative SQL emitter for the browse path. Both
the unit-scale eligibility tests
(`tests/test_api_browse_plan.py`) and the EXPLAIN harness
(`tests/acceptance/run_browse_explain.py`) compose the
production SQL via these primitives — there is no duplicate
inline SQL to drift against. Any refactor of the SELECT /
FROM / ORDER BY shape or of the WHERE-clause emitter
automatically lands in the tests + harness. The `pre75`
predicate variant in the harness is the one deliberate
exception: it reuses `BROWSE_ROW_SQL_TEMPLATE` for the
SELECT / FROM / ORDER BY shape but substitutes a local
buggy `_PRE75_BUGGY_WHERE` so the operator can reproduce
the pre-fix planner choice.

**Folder-filter shape (#78, simplified by #85 — EXISTS semi-join)**:
the `folder_ids` branch of `list_messages` adds
`AND EXISTS (SELECT 1 FROM message_labels ml WHERE
ml.message_id = m.id AND ml.mailbox_id = ANY(%s))` inside
the WHERE clause; there is **no** `JOIN message_labels` in
the FROM clause and **no** `SELECT DISTINCT`. EXISTS short-
circuits the labels scan on the first matching row per outer
message, so there is no row multiplication and no DISTINCT
is required. Pre-#85 the production SQL used `SELECT
DISTINCT … JOIN message_labels …`, which forced a post-join
Sort+Unique pass over every projected column on top of the
Nested Loop; the EXISTS rewrite turns that 3-node chain
(`Nested Loop + Incremental Sort + Unique`) into a single
`Nested Loop Semi Join`. The #85 benchmark at 200k rows ×
broad folder showed ~45-50% fewer buffer hits per page
across every folder-filter probe; the operationally
significant signal is the buffer-hit reduction, not the
sub-ms execution time delta (synthetic data fits in cache).
The planner's choice for the *messages* side of the
semi-join is still selectivity-dependent — at narrow
selectivities (~5% labelled) it can correctly start from
`message_labels`; at broad selectivities (~50%) it prefers
the date-ordered `messages_recent_idx` walk. At production
scale every folder-filter probe picks `Index Scan using
messages_recent_idx`. The acceptance harness exercises this
via `run_browse_explain.py --folder-filter`, which seeds two
mailboxes per account (`selective` ~5%, `broad` ~50%) and
appends four folder-filter probes: ACL=1+selective,
ACL=1+broad, ACL=1+broad mid-keyset, ACL=all+broad-across-
accounts. The SQL-shape eligibility regression is pinned by
`tests/test_api_browse_plan.py` —
`test_messages_recent_idx_is_eligible_for_{narrow,broad,multi}_folder_filter`
prove that with every competing `messages` index hidden,
`Index Scan using messages_recent_idx` still serves the
messages side under the semi-join. Those tests do NOT
forbid Sort nodes — at fixture scale the planner correctly
inverts the semi-join (starts from `message_labels`, looks
up messages by PK via `messages_recent_idx`, then Sorts to
restore the ORDER BY); the DISTINCT-regression signature
(`Unique` node + Sort over every projected column) only
surfaces at scales where the date-ordered walk is preferred,
which the acceptance harness covers.

**The wire `date` field MUST match this sort key.** Every paginated
list endpoint (`/v1/messages`, `/v1/search`, `/v1/changes`) emits
`date = COALESCE(internal_date, date_sent)` — never raw `date_sent`.
Emitting `date_sent` while the SQL sorts by COALESCE makes the
displayed order look broken on any row whose two dates disagree
(forwarded mail, mailing lists, sender clock skew, mid-rollout
backfill). Tests in `test_serve_browse_route.py`,
`test_serve_search_route.py`, `test_serve_changes_route.py`
enforce this invariant — keep them green when touching wire
serialisation.

Folder filtering supports `folder_allow`, `folder_deny`, and **`folder_deny_flags`**
(by RFC 6154 IMAP special-use flag, e.g. `\Trash`, `\Junk`, `\All`). Prefer
flag-based denial — it survives provider locales (`[Gmail]/Bin` vs `Trash`).

## Sync model

- One-shot via `localmail sync`: useful for cron and smoke testing.
  `--limit-per-folder K` caps how many UIDs are processed per mailbox per run;
  the next run resumes from `mailboxes.uidnext`.
- Daemon via `localmail run`: per account, **two threads** — one IDLE on INBOX,
  one periodic poll on every other folder. **All daemon threads share a single
  `psycopg_pool.ConnectionPool`** (`Daemon.pool`): IDLE + poll per account,
  plus the optional `embed_worker` and `extract_worker` threads. They
  coordinate via a `threading.Event` stop signal and reconnect with
  exponential backoff (1s → 60s cap) on failure. SIGTERM/SIGINT cleanly stop
  IDLE and join threads.

  **Every IMAP socket carries TCP keepalive (60 s idle, 30 s interval), and
  that is #416's fix.** Something on the network path drops a silent TCP
  flow without telling either end (Mac: after 7–9 min; DGX: under 7), and a silent connection
  is IDLE's normal state. The renewal's `DONE` was the first byte after the
  silence and got a reset: ~48 tracebacks a day per account, on Gmail and on
  `hherb-dmc`, from both hosts, all at `idle.py`'s renewal `idle_done()`.
  - **Measured, not argued**, with read-only parallel IDLE probes to Gmail:
    from the Mac 60–420 s of silence survived and 540 s was reset at
    `DONE`; from the DGX 420 s was already reset; from both, 540 s with
    keepalive survived. (Repeat it before changing the constants;
    the probe was a scratch script, not kept.)
  - **The 29-minute cadence was ours, and the issue's diagnosis was wrong.**
    The crashes came every ~29 min only because `idle_renew_seconds` was
    1740: any silent timeout below that looks identical. Lowering the
    renewal to 600 s was tried first and **still reset on its first
    renewal** on the DGX. Do not "fix" this class by shortening the renewal.
  - **The renewal default is 600 anyway** (was 1740), because 1740 renewed
    *at* RFC 2177's 29-minute server limit. Both hosts carried 1740 because
    they copied `config.example.toml`, so
    `tests/test_idle_renew_default.py` pins the example to the default.
  - Keepalive is set in `imap_client.open_connection`, so the poll plane,
    long FETCHes and the admin probe get it too. A test fake that replaces
    `IMAPClient` must now offer `socket()`.

  **The IDLE wait is `idle_wait.wait_for_idle`, never a bare `idle_check`.**
  imapclient's `idle_check(timeout)` had two effects on the loop, both
  reproduced over real sockets and pinned by `tests/test_idle_connection.py`:
  - **It is deaf to the stop event.** `_idle_step` waited 30 s at a time, so
    every daemon stop and every account respawn took 30 s minus the time
    already waited (27.4 s for a stop 3 s in; 0.4 s now), against a default
    `shutdown_grace_seconds` of the same 30. The wait is cut into
    `STOP_POLL_SECONDS` (1 s) checks.
  - **It swallows EOF and returns `[]` at once.** A server that closed the
    connection without a BYE made the loop spin without a pause, writing a
    heartbeat each round (~200,000 rounds a second with that write stubbed
    out; the real rate was not measured), until the next renewal (up to
    10 min): nothing logged, no new INBOX mail noticed. An empty answer more than
    `EARLY_RETURN_SLACK_SECONDS` early is `ended_early`, and `_idle_step`
    answers it by **renewing**: `idle_done()` raises on a dead connection (the
    caller reconnects) and costs one INBOX sync on a live one. It is not
    treated as proof of a dead connection, because a TLS record with no
    application data wakes the socket too.
  - **Every re-issue of IDLE syncs INBOX first, announced mail or not.** The
    loop used to sync only on a notification from `idle_check`, which lost two
    kinds: mail announced with the reply to `DONE`, and mail announced in the
    reply to a command of the previous sync (imapclient discards that EXISTS).
    The poll thread skips INBOX, so such mail waited for the next
    notification. A renewal (10 min) now bounds it, at one SELECT + SEARCH.
  - **The reconnect backoff starts over after a session that held for more
    than `MAX_BACKOFF_SECONDS` (60).** The old reset ran only when a session
    *returned*, i.e. on a stop, so from the seventh drop of a daemon's life on
    every reconnect waited 60 s. A session that drops at once still backs off.
  - **On a stop the closing DONE and LOGOUT get `STOP_REPLY_SECONDS` (5) each,
    not `imap_timeout_s`** (60, twice the shutdown grace), and a missing reply
    is one WARNING. A server or path that went silent held the stop that long.
  - `FakeIMAPClient.idle_check` waits out its timeout like the real one; a test
    keeps it short by patching `idle.HEARTBEAT_SECONDS`.
  - **The shutdown warning names the threads still running**
    (`shutdown_budget.unfinished_names`) and is silent when all finished.
    `_teardown_account` uses it too (it logged "stopped workers" whatever
    happened) and keeps the stuck threads in `_overrun_threads`, so the
    shutdown warning can name them later.
  - **A folder sync hears a stop between batches (#479).** `sync_mailbox` takes
    `should_stop`, asked before each 50-message batch, when everything done so
    far is checkpointed; it used to run its whole pass. The parameter has **no
    default**: a worker that forgot it would be deaf to a stop, silently. `None`
    is for `sync_account` (the one-shot CLI, which Ctrl-C ends). A stop before
    the first batch must leave `uidnext` alone, never take the empty-folder
    branch, which records the server's UIDNEXT and would skip all of it. One
    batch, and the SELECT and SEARCHes before the first, are still
    uninterruptible, so 50 large bodies on a slow link can outlast the grace.
  - **A stop that ended a sync still issues the IDLE after it**, with the
    reply bounded by `STOP_REPLY_SECONDS` (`idle._start_idle`). Skipping the
    IDLE instead would leave the closing DONE waiting for a reply that cannot
    come.
  - **The checkpoint starts from `last`, never from the stored `uidnext`
    (review of #481).** After a UIDVALIDITY change the stored one belongs to
    the old numbering. `highest_seen` started there, so a pass stopped after its
    first batch checkpointed past everything not yet fetched, and a *completed*
    pass over a folder rebuilt with fewer messages skipped new mail until the
    UIDs caught up. Nothing recorded either loss. The line dates from the first
    commit; #479 made the first shape reachable by an ordinary stop. The fix
    does not repair a folder already renumbered: that takes a lower `uidnext`
    by hand. The DGX journal from 2026-11-29 on shows no UIDVALIDITY change;
    the Mac was not checked.
  - **The warning is followed by one per thread with its stack**
    (`shutdown_budget.thread_stack`), at both sites. It checks `is_alive()`
    first because a finished thread keeps its ident and the system hands
    idents out again. File, line and function only: `format_stack` quotes the
    source from disk, which a deploy's `git pull` has already replaced.
  - **A BYE during IDLE is raised with the server's text (#480)**
    (`idle_wait.bye_text` → `ServerSaidBye`), before `DONE` is sent. It used to
    be taken for new mail, and the log and `last_error_msg` then said `socket
    error: EOF` (over TLS sometimes `SSLEOFError`). imapclient cuts the line
    into tokens, so the text is joined again (quotes are lost). One with an
    unbalanced `(` or `"` fails in imapclient's parser first and is logged as
    its `ProtocolError`.
    - **A BYE that comes only in the reply to `DONE`** is read off imaplib's
      `untagged_responses` after that call fails (`unread_bye_text`), which goes
      through imapclient's private `_imap`; pinned against a real client.
    - **After a BYE the closing DONE and LOGOUT get `STOP_REPLY_SECONDS` too.**
      A server that says BYE and leaves the socket open otherwise held the
      report back for `imap_timeout_s` twice, deaf to a stop meanwhile.
  - **Ten early endings in a row on one connection log one WARNING**
    (`EarlyEndings`, `EARLY_ENDINGS_TO_REPORT`), once per run of them. Mail is
    not missed meanwhile, each one syncs INBOX; it is the cost that was
    invisible.
  - **Two DGX stops on 2026-12-26 overran 30 s, and why is not known.** The
    old line named no thread. An unanswered `DONE` is bounded now, and an INBOX
    sync ends after its batch. An extract or embed sweep, which reads the stop
    only between sweeps, was never ruled out. With #478 the first measured stop
    there took 1.0 s.

  **The pool's connections carry the fresh-connect bounds too (#414).**
  `Daemon._connect` applied `connect_timeout`, `tcp_user_timeout` and
  `statement_timeout` (#140/#142), but `open_pool` was built from the bare DSN,
  and every IDLE/poll heartbeat and sync goes through the pool. One rule now,
  `db.bounded_connect_kwargs`, passed to both. Pinned by asking a real pool
  connection (`SHOW statement_timeout`, `conn.info.get_parameters()`), not a spy.
  - **A pool statement past `db_statement_timeout_s` now fails, and the likely
    one is a lock wait, not a slow query.** The IDLE and poll threads insert
    the same Message-Id (and any thread the same global `attachment_blobs`
    row), and the loser's `ON CONFLICT DO NOTHING` waits until the winner's
    whole 50-message batch commits — which can include `_uid_still_on_server`,
    an IMAP probe bounded by `imap_timeout_s` (60 s, more than the 30 s
    statement bound). Sync's per-message `except` therefore **re-raises**
    `db.DB_CONTENTION_ERRORS` (`QueryCanceled`, `DeadlockDetected`,
    `LockNotAvailable`) after its `ROLLBACK TO`: recording them was #231's
    `failed_messages` pollution again, and advanced `uidnext` past healthy
    mail. The pass aborts into the worker's backoff and resumes from the
    committed checkpoint, idempotently. The cost is that a message whose own
    statement genuinely needs >30 s wedges its mailbox, loudly, until the bound
    is raised — the loud-recoverable-wedge call. The extract worker treats the
    same classes as transient (#153 budget, not `retry_count`). Pinned with a
    real second session in `tests/test_db_contention.py`, plus a positive
    control that a `DataError` is still a poison pill. The slowest *worker
    claim* measured on the 130k Mac archive is the embed chunk claim at 144 ms;
    no other pool statement was timed.
  - **The operator's `options=` survives.** A libpq `options` kwarg *replaces*
    the DSN's `options=` and `PGOPTIONS`, so before this fix an operator's
    `-c search_path=…` was silently dropped — on every worker connection once
    the pool was bounded. `bounded_connect_kwargs(dsn, …)` carries the DSN's
    (else `PGOPTIONS`, libpq's precedence) in front of ours; ours come last, so
    the configured `statement_timeout` wins.
  - **The embed worker and language detection re-raise them too (#425).**
    They used to record a `failed_chunkings`/`failed_embeddings` row or a
    "declined" stamp, which took the item out of its queue. Now message
    chunking and lang detection fail the sweep (the loop logs it and retries),
    and a chunk's embedding UPDATE falls to `_embed_table`'s batch-level
    fallback. Unlikely in practice: their claims lock their own rows, so it
    needs a slow index insert.
    - **The cost is sync's loud wedge, over a wider scope.** A raise discards
      its step's whole uncommitted batch, and the next sweep re-claims the
      same `ORDER BY id` batch. So a row whose statement times out on every
      attempt wedges its step until `daemon.db_statement_timeout_s` is
      raised; re-running does not help. Lang detection was therefore moved
      to the **last** step of `run_embed_worker_once`, so a wedged lang row
      stalls only lang detection. Embedding still slows down: the raising
      sweep is paced as an empty one, so embedding drains one batch per
      backoff ceiling. Message chunking is still the first step,
      and a wedged one stops embedding too. Pinned by
      `test_a_contended_language_pass_does_not_cost_the_sweep_its_embeddings`.
    - **The CLI sees it differently per site.** `embed-backfill` and
      `lang-backfill` exit with the traceback from chunking and lang
      detection. At the embedding UPDATE, `embed-backfill` logs the batch
      WARNING, stops early and still prints `done`. The CLI's pools carry no
      `statement_timeout`, so there it takes a deadlock or `lock_timeout`.
    - Pinned in `tests/test_worker_db_contention.py` with a trigger raising
      each SQLSTATE, plus a `DataException` control per site. **Not
      `psycopg.errors.DataError.sqlstate`**: that is the DB-API base class,
      its sqlstate is `None`, and the trigger then raised `UndefinedObject`.
  - **The importer and `retry-failed` re-raise them too (#437).** Both wrote
    a `failed_messages` row, so a contended message was reported as
    malformed. Their connections are bare `psycopg.connect` with no
    timeout, so a lock wait just blocks: what raises is a deadlock, or a
    lock/statement timeout an operator configured. Against the daemon's
    sync threads an import shares only the global `attachment_blobs` rows
    (dedup is per account, and the daemon never syncs archive accounts),
    but the embed worker and lang detection claim archive `messages` rows
    `FOR UPDATE`, which a new `message_labels` row's foreign-key check
    (`FOR KEY SHARE`) waits on — argued from lock rules, not reproduced;
    `retry-failed` on a live account's row can also meet it on a
    Message-Id.
    - `run_import` logs a WARNING naming the uid, mailbox and exception
      type, then re-raises **without** `ROLLBACK TO` (closing the connection
      discards the transaction anyway, and a failing rollback would replace
      the contention error in `error_msg`). Its outer handler marks the job
      `failed`, with an `error_msg` that leads with the remedy (`database
      contention; re-run the import (idempotent): …`) for any contention
      class, raised inside the per-message `try` or not. `localmail import`
      now exits 1 on a failed job, where it used to exit 0.
    - `retry_failed_messages` logs the row and how many were recovered,
      then raises, leaving that row's `retry_count` alone. Rows retried
      before it stay committed (each is committed in turn, pinned by a
      three-row test). The WARNING is emitted before the `ROLLBACK TO`, so a
      failing rollback cannot lose it. The CLI turns it into a one-line
      `ClickException` naming `e.diag.message_primary`: psycopg's `str(e)`
      carries the server's DETAIL/CONTEXT lines, which a real deadlock always
      has, and would push the remedy off the line.
    - **A failed job reports the counters as of the worker connection's
      last commit (#439)**, not its in-memory totals. Closing the connection
      rolls back everything after that commit, poison pills'
      `failed_messages` rows included, so the in-memory counts described
      work that no longer existed. `run_import` keeps a `committed` snapshot,
      taken after `_flush`, after a new mailbox's `upsert_mailbox` commit
      (which commits the messages before it too), and after the loop's final
      commit (so a failure after it, now only the worker connection's
      `close()`, still reports every message; since #442 the "completed"
      write is retried on its own and never reaches the handler). Each snapshot point and the handler's use of
      `committed` fails a test in `tests/test_importer_runner.py` when
      removed (the `_flush` point and the handler share one). The rolled-back
      poison pills are re-recorded by the re-run, which re-processes them —
      and so are the committed ones, which since #440 bump their existing
      `failed_messages` row rather than adding a second.
    - Pinned in `tests/test_import_retry_db_contention.py`, reusing #425's
      trigger.
  - **Recording a poison pill re-raises them too (#441).**
    `record_failed_message` swallows a failure of its own `failed_messages`
    upsert (its nested savepoint exists so a logging failure cannot kill the
    caller), and it swallowed contention with it. In the daemon that was the
    worst case: `uidnext` advanced past a message recorded nowhere, lost
    until a manual rewind. It now logs a WARNING (before the rollback, the
    `retry_failed_messages` rule), rolls back to `fail_log` and re-raises a `DB_CONTENTION_ERRORS` class, so the message lands in
    each caller's existing contention handling: sync aborts the pass,
    an import fails the job, `retry-failed` stops. Any other failure to log
    is still swallowed. Pinned at the function and at all three callers in
    `tests/test_record_failed_contention.py`, by patching `upsert_message`
    into a poison pill and raising on the `failed_messages` INSERT, with a
    `DataException` control each.
  - **The cause of #414's stall is still unknown**: the DGX journal for it had
    rotated away. `run_forever` registers `faulthandler` on
    `STACK_DUMP_SIGNAL` (SIGUSR1), so the next stall is `kill -USR1 <pid>`
    and read off stderr. Registered **before** `start_workers` (pinned: a dump
    registered later misses the stall), only on the main thread (pinned, like
    SIGTERM/SIGINT), and best-effort — `faulthandler` refuses a `None` or
    fileno-less stderr, and a diagnostic aid must not stop the daemon starting.
    Before registration SIGUSR1 still terminates the process, which includes
    the startup backoff wait. Under `serve` the dump lands in the supervisor's
    200-line ring and can be cut short. The stale-heartbeat watchdog #414 also suggests is
    deferred until a dump shows what hangs (operator decision).

  Pool sizing: by default `compute_daemon_pool_size(...)` in `db.py` derives
  the cap from `(2 * n_accounts) + workers + headroom`, floored at
  `POOL_BASELINE_MIN`. Set `daemon.pool_max_size` in `config.toml` to
  override for tight Postgres `max_connections` budgets or higher concurrency.
  The chosen value is logged at startup ("daemon pool sizing: max_size=…").

  **Startup backoff (#133)**: `Daemon.__init__` does DB IO during
  construction — `_load_syncable_accounts` (a one-shot `psycopg.connect`,
  before the pool opens, since pool sizing needs the account count) then
  `open_pool`. The **synchronous** `_load_syncable_accounts` touch goes
  through `retry.retry_with_backoff` so a briefly unreachable Postgres at
  launch (DB still coming up under systemd, transient blip) makes the daemon
  *wait* — bounded exponential backoff between
  `daemon.startup_backoff_initial_s` (default 1.0) and
  `daemon.startup_backoff_max_s` (default 60.0) — rather than crashing on
  construction. `open_pool` is **not** wrapped: it opens with `wait=False`
  (returns immediately, fills lazily on background threads) and so never
  raises synchronously on an unreachable DB — wrapping it would catch only
  config errors, which aren't transient. By the time `_load_syncable_accounts`
  returns, Postgres has answered; a blip in the window before a worker first
  acquires a connection is absorbed by the IDLE/poll loops' own 1s→60s
  backoff. The shared `retry.next_backoff` (pure: `min(current*factor, max)`)
  plus `retry_with_backoff` (respects the stop event; first attempt is
  immediate; a stop signal during a wait raises `RetryAborted`) live in
  [src/localmail/retry.py](src/localmail/retry.py). Signal handlers install in
  `run_forever` *after* construction, so during a startup-backoff wait
  SIGTERM/SIGINT fall to the default handler (process exits) — the
  `RetryAborted` escape is for an injected `stop_event` (tests, future daemon
  control), not the systemd path, where the supervisor owns kill semantics.

`sync_mailbox` checkpoints `mailboxes.uidnext` after each 50-message batch, so
a crash mid-run loses at most one batch of progress. Re-running is safe — the
existing-id check + `ON CONFLICT DO NOTHING` make inserts idempotent.

### Failure handling (poison-pill messages)

Per-message work runs inside a Postgres `SAVEPOINT msg` so a single bad row
(unexpected encoding, NUL byte the parser missed, etc.) only loses itself,
not the surrounding 49 messages in the batch. On exception:

1. `ROLLBACK TO SAVEPOINT msg` — discards just this message's writes.
2. `record_failed_message` inserts the full RFC822 bytes + error class +
   message + traceback into `failed_messages` (its own nested SAVEPOINT so a
   logging failure can't kill the outer transaction). Re-failures upsert and
   bump `retry_count`.
3. `mailboxes.uidnext` still advances past the failed UID — we don't get
   stuck retrying the same poison pill on every run.

Recovery flow: fix the parser bug, run `localmail retry-failed`. The retry
path calls the same `process_one_message` as live sync, so any fix that works
for new messages also works for the backlog.

The parser itself does two pre-emptive sanitizations to keep poison pills
rare: NUL bytes are stripped from every text field (Postgres `TEXT` rejects
them), and attachment-only messages get synthesized
`subject = "{attachments only}"` / `body_text = "{attachments: name1, name2}"`
so they remain searchable and visible (original bytes/filenames are intact
in `messages.attachments` + the blobs tree).

### Concurrent writers: the IDLE thread vs the poll thread (#231)

The two per-account threads are **not** partitioned by message. The IDLE thread
owns INBOX and the poll thread owns every other folder, but Gmail delivers one
Message-Id to INBOX *and* several labels at once, so both threads routinely
process the same message concurrently, on separate pool connections. Three
invariants follow; all are pinned by
[tests/test_sync_concurrent_writers.py](tests/test_sync_concurrent_writers.py).

- **`upsert_message` is check-then-INSERT, so the check can lose.** The INSERT
  carries `ON CONFLICT DO NOTHING`; on no `RETURNING` row it re-reads the
  winner's id and reports `inserted=False`. Without this the loser raised
  `UniqueViolation`, which `process_one_message` recorded in `failed_messages`
  **as if the message were malformed** — polluting `list-failed` with healthy
  mail.

  **The re-read depends on READ COMMITTED** (psycopg's default). The conflicting
  INSERT blocks on the speculative-insert lock until the winner commits or
  aborts, and the SELECT then takes a fresh per-statement snapshot that includes
  it. Under REPEATABLE READ the INSERT raises `SerializationFailure` instead —
  do **not** raise the isolation level on the sync path without revisiting
  `upsert_message`.

  `DO NOTHING` carries **no conflict target**, because the dedup key spans two
  partial unique indexes (`messages_acct_msgid_uniq`,
  `messages_acct_rawsha_uniq`) and one target can't cover both. It therefore
  also swallows a violation of some *other* unique constraint (a desynced
  `messages_id_seq` after a restore without `setval`), so the no-match branch
  raises a named `RuntimeError` rather than asserting — a bare `AssertionError`
  would be a *worse* `failed_messages` entry than the `UniqueViolation` it
  replaced, and vanishes under `python -O`.

- **Attachment blob temps are per-writer.** Each writer uses
  `<sha>.<pid>.<uuid>.tmp`, never a shared `<sha>.tmp`. With a shared name one
  writer could truncate (open-for-write) the temp another was about to
  `replace()` into place, installing a **short or zero-length blob at the
  canonical content-addressed path**. Both writers hold identical bytes, so
  whichever `replace` wins is correct. Do not "simplify" this back to a shared
  name.

  The cost is that a hard kill (SIGKILL/OOM/power loss) between write and
  replace strands a temp — the old shared name was accidentally self-limiting,
  since the next writer of that blob reopened the identical path. **#237 adds
  the collector**: [src/localmail/blob_temps.py](src/localmail/blob_temps.py)
  owns *both* the minting (`new_temp_path`, called by `write_attachments`) and
  the matching (`is_writer_temp`), so a rename of the format can never silently
  strand every future orphan. `sweep_blob_temps` runs at `Daemon.start_workers`
  (best-effort — a leaked temp costs disk, a raise costs the daemon) and on
  demand via `localmail sweep-blob-temps [--dry-run]`.

  **The gate is age, not pid liveness**, even though the pid is right there in
  the name: that pid's process may be long gone *and* its number recycled, and
  unlike `import_jobs.owner_pid` (#162) there is no row recording the owning
  host to disambiguate. `[attachments] temp_max_age_s` (default 86400) is what
  keeps a live writer's temp safe, so keep it generous — a real write finishes
  in milliseconds and there is no upside to tightening it. Because it is the
  *only* protection it is **floored at 1s** (`Field(ge=1)`, and
  `--max-age-seconds` is a `click.IntRange(min=1)`): `is_expired` is
  `now - mtime > max_age_s`, so at 0 the sweep deletes a temp whose `replace()`
  has not run yet, failing that write and poison-pilling a healthy message. The
  name match is
  deliberately strict (`<64 hex>.<digits>.<32 hex>.tmp`), never a `*.tmp` glob:
  the sweep deletes without asking, and the blob tree is a directory operators
  poke at. A temp that vanishes *before* `stat` is **not** counted as removed —
  the age gate never judged it, so claiming it (especially under `--dry-run`,
  whose whole job is to say what would happen) reports an intent the sweep never
  formed. A temp that vanishes at `unlink` **is** counted, since by then the
  sweep had decided; its bytes are not, because it did not free them.

- **The UID SEARCH runs in windows of `uids.UID_SEARCH_WINDOW` (50,000)
  UIDs.** imaplib refuses a response line over 1,000,000 bytes and a SEARCH
  reply is one line, so a full sync of a large `[Gmail]/All Mail` raised
  `SEARCH => got more than 1000000 bytes` on every poll pass forever (live on
  the Mac's `List-subscriptions` account, ~1,000 crashes a day from
  2026-11-07, the day it was added; All Mail never synced). The pure
  `uids.uid_search_specs` tiles `first .. UIDNEXT-1` with closed ranges and
  keeps the **last one open** (`lo:*`), so a stale or missing UIDNEXT still
  finds every UID; with no usable UIDNEXT it is the single `first:*` sweep
  incremental sync always used, and that tail stays unbounded. A full sync
  now windows from UID 1 (`1:50000`, …, `lo:*`) rather than asking `ALL`.
  The open tail can echo a UID an earlier window found (the `*` quirk), which
  `sorted(set(...))` drops. Not a global `imaplib._MAXLINE` patch: that is a
  private name, and the reply would stay unbounded.
  `FakeIMAPClient.max_search_results` models the cap and `reported_uidnext`
  a stale or expunged-tail UIDNEXT.
- **Every blocking IMAP call is bounded** by `[daemon] imap_timeout_s`
  (default 60s), threaded through `WorkerContext.imap_timeout_s`. Unbounded,
  imapclient blocks forever on a network black-hole and the worker holds its
  pool connection, never observes the stop event, and gets respawned as a
  duplicate on the next reconcile — the IMAP analogue of the Postgres bounds in
  `daemon.db_*_timeout*` (#140/#142). It is **operator-tunable rather than a
  constant** because it is a per-recv bound: a slow-but-progressing FETCH is
  safe, but a server-side stall with nothing on the wire (a Gmail SEARCH over a
  very large `\All` folder) is indistinguishable from a black-hole, and the
  resulting `socket.timeout` makes the IDLE/poll loops livelock in
  reconnect-with-backoff. IDLE waits are unaffected — imapclient's
  `idle_check()` drops the socket to non-blocking and polls on its own timeout,
  restoring this one in a `finally`. The admin "Test connection" probe uses its
  own much shorter `accounts.PROBE_TIMEOUT_SECONDS` because it runs
  synchronously inside a request and holds a threadpool slot.

### UID numbering: `src/localmail/uids.py` (#215, #222A)

`message_labels` carries `UNIQUE (mailbox_id, uid)`. For IMAP mail the UID is
the server's truth; for **archive imports it is invented**. All UID arithmetic
lives in the pure [src/localmail/uids.py](src/localmail/uids.py)
(`next_uid_after`, `should_reallocate_uid`, `checkpoint_uidnext`, plus the one
thin read `max_label_uid`), shared by `sync.py` and `importer/runner.py`.

- **`message_labels.uid` has exactly one reader: `sync.backfill_internal_date`,**
  which uses it as an IMAP FETCH key. Every *read* surface — search
  (`search/arms.py`), browse (`api/browse.py`), account listing
  (`api/accounts.py`), message fetch (`api/messages.py`) — keys on `mailbox_id`
  alone and never sees the uid. Re-allocation is safe only because the two can
  never meet: it is gated on `auth_method == 'archive'`, archive accounts carry
  no `imap_host`, and `backfill-internal-date` requires a live connection.
  **Widening `should_reallocate_uid` (or the importer) to a live account would
  make `backfill_internal_date` FETCH a synthetic UID against the real server
  and write another message's INTERNALDATE onto this row.** Re-check both
  claims before touching that gate.
- **Imports continue from `MAX(uid) + 1` per mailbox, resolved at first touch of
  that mailbox in the run** — never a counter restarting at 0. Mailboxes resolve
  on `(account_id, name)` and the importer names them from the source's filename
  stem, so `2023/Inbox.mbox` and `2024/Inbox.mbox` land in the *same* mailbox;
  a per-run counter recycled committed UIDs and every collision poison-pilled a
  perfectly good message into `failed_messages` (`upsert_label`'s
  `ON CONFLICT (message_id, mailbox_id)` arbitrates the PK, not the uid index).
  Re-import stays idempotent at the message level; only the label's uid churns
  upward, which nothing reads.
  - **`MAX(uid)` counts `failed_messages` rows too (#440,
    `uids.max_reserved_uid`).** A poison pill gets no label, so a counter
    reading labels alone could hand a *new* pill an old pill's uid, and
    `record_failed_message`'s upsert then overwrote the old pill's stored
    bytes: a lost record, not a duplicate. And a re-run pill is recorded under
    the uid of its existing row for the same bytes
    (`runner._failed_uid`, keyed `(account_id, mailbox_id, raw_sha256)`), so
    it bumps `retry_count` instead of adding a row. The lookup is per mailbox
    (a pill in Inbox and Sent keeps a row in each); within one, identical
    bytes twice in a source also share a row, so `retry_count` can read 1
    after a single run. Duplicates made before the fix are not merged.
    `retry_failed_messages` still allocates from `max_label_uid`: it re-records under the stored uid, so it cannot
    overwrite another row.
- **`retry_failed_messages` re-allocates the UID for archive accounts only**, and
  re-records a still-failing row under its *stored* uid so the
  `UNIQUE (account_id, mailbox_id, uid)` row upserts instead of multiplying.
  This is the recovery path for rows a pre-fix import already poisoned —
  replaying their stored uid collides forever. A live account's UID is replayed
  verbatim: a collision there is a genuine invariant violation worth surfacing,
  which is also why `upsert_label` was **not** made collision-tolerant.
- **An empty `BODY[]` is probed, not assumed.** `_uid_still_on_server` runs one
  `SEARCH UID n:n`. Gone → expunged between our SEARCH and this FETCH; advance
  (holding the watermark would pin the mailbox forever for a message that no
  longer exists). Still present, **or the probe itself raises** → transient; set
  `hold_at` and clamp the checkpoint through `checkpoint_uidnext`. The clamp is
  load-bearing: `highest_seen` is a running max, so a later UID in the same run
  would otherwise carry the watermark past the stuck one. `failed_messages` is
  **not** an option here — `raw_bytes` is `NOT NULL` and retry re-parses it, so
  an empty-body record would fail forever or insert a bogus empty message.

  **The probe is skipped once `hold_at` is set.** UIDs ascend, so from the first
  hold onward `min(highest_seen + 1, hold_at) == hold_at` and the answer cannot
  change the outcome. That matters because whatever empties one `BODY[]` tends
  to empty the whole tail, and each probe is a round trip bounded only by
  `imap_timeout_s` against an already-sick server while the worker pins its pool
  connection.

  **The hold is bounded** by `[daemon] max_body_fetch_hold_s` (default 1800),
  tracked per `(mailbox_id, uid)` in `transient_fetches` (migration `0033`) via
  [src/localmail/fetch_retry.py](src/localmail/fetch_retry.py). *Still present*
  is not *will ever be fetchable*: a **zero-length message** reads as no-body
  (`raw = b""`) yet the probe finds it, and a corrupt store entry can omit the
  body indefinitely — either would pin the mailbox permanently. Unbounded that is
  worse than the bug it fixes, because the tail is re-fetched on every run and
  `idle.py::_sync_inbox` runs on **every IDLE notification**, i.e. per new mail.
  Past the window sync logs a distinct *"giving up"* WARNING and advances; a
  successful fetch calls `clear_attempts`, so it measures one **continuous**
  outage. The per-run `load_attempts` preload means the common no-history path
  costs no per-message DELETE, and `record_attempt` uses a nested SAVEPOINT with
  the SAVEPOINT **outside** the try (like `record_failed_message`, so `ROLLBACK
  TO` is always valid), reporting a fresh hold on failure so bookkeeping trouble
  makes sync hold rather than give up on a history it could not read.

  **A duration, not an attempt count — do not "align" it with #153.**
  `transient_extractions`' consecutive-failure cap is the obvious analogue, but
  that counter is driven by a timer-paced sweep, so there a count *is* a
  duration. Here the pace is event-driven, so a count would be spent at the
  mailbox's traffic rate: five IDLE notifications in ten seconds (another client
  toggling flags is enough) would exhaust a 5-attempt budget and drop a message
  over a blip that resolved a minute later, while the poll plane got 25 minutes
  from the same number. Nor would a count bound the re-fetch traffic — that comes
  from holding the watermark, which happens per pass regardless of counting.

  **Two lifecycle rules keep the table honest.** A UIDVALIDITY reset calls
  `clear_mailbox` alongside `clear_mailbox_labels`: the UID space is renumbered,
  and a surviving near-expiry row would make sync give up on an unrelated new
  message at its first sighting. Each checkpoint calls `reclaim_below(resume_at)`:
  rows under the resume point are dead by construction (sync never revisits those
  UIDs), and without it every expunged-but-recorded-as-held UID leaks a row
  forever — which the probe skip below makes routine.

  **Giving up leaves the row in place, now as a tombstone (#239).** Two separate
  reasons, both load-bearing. (1) When a *lower* held UID keeps the watermark
  below an expired one, the expired UID stays reachable and is re-seen every
  pass; clearing its history at give-up time would re-mint it a fresh window on
  the next pass, silently undoing the give-up for as long as any lower hold
  lasts. (2) The row is the **only queryable record that the message is
  permanently absent** — every sibling failure path here keeps one
  (`failed_messages`/`retry-failed`,
  `failed_extractions`/`retry-failed-extractions`) and this one used to keep
  nothing but a WARNING. `sync_mailbox` calls `fetch_retry.mark_gave_up`, which
  stamps `transient_fetches.gave_up_at` (migration `0034`) via
  `COALESCE(gave_up_at, now())` — **never restamping**, so `gave_up_at` keeps
  meaning "since when has this message been missing" across re-sightings, and
  expiry stays sticky because `first_seen_at` is untouched.
  **`reclaim_below` therefore skips `gave_up_at IS NOT NULL`** — the watermark
  passing the UID is exactly when the record must survive. It still collects
  live holds orphaned above the old watermark (a held UID later expunged drops
  out of SEARCH and is never re-seen).

  **`mark_gave_up` runs in a nested SAVEPOINT**, like `record_attempt` beside it
  and `record_failed_message` before both. It is bookkeeping *about* a failure
  on the same branch of the same batch transaction, so unguarded a failure in it
  poisons the transaction, the checkpoint right after it fails too, and the
  whole pass dies into the worker's reconnect backoff — 49 healthy messages lost
  to the row that was only reporting on the 50th. The realistic trigger is a
  deploy landing the code before migration `0034` (`UndefinedColumn`).

  **Ops surface:** `localmail list-failed-fetches [--account N] [--limit K]` and
  `localmail retry-failed-fetches [--account N] [--forget] [--older-than-days D]
  [--dry-run]`. Retry rewinds each affected mailbox's `uidnext` to its **lowest**
  tombstoned UID via the pure `fetch_retry.plan_uidnext_rewind` (which skips a
  mailbox whose watermark is already at or below that UID — rewinding *forward*
  would skip mail); the re-scan of everything above is idempotent through
  `upsert_message`'s existing-id check + `ON CONFLICT DO NOTHING`, just not free.
  A tombstone otherwise clears on a successful re-fetch (`clear_attempts`, via
  the `held_attempts` preload) or a UIDVALIDITY reset (`clear_mailbox` — the UID
  space is renumbered, so the recorded uid is no longer actionable).

  **Retry *arms* the tombstone (`fetch_retry.arm_for_retry`); it does not purge
  it.** Both halves of that are load-bearing. It must **reopen the hold window**
  (`attempt_count = 0, first_seen_at = now()`) because `load_attempts` does not
  filter tombstones — a rewound row still carrying its original `first_seen_at`
  expires on sight, so sync gives up again without ever re-fetching and the
  command is a no-op that costs a full re-scan. And it must **keep the row**
  because `mailboxes.uidnext` is not ours alone: `update_mailbox_progress` writes
  it unconditionally from a resume point the daemon computed at the *top* of its
  pass, so a daemon already mid-pass on that mailbox overwrites the rewind at its
  next checkpoint. Purging there would make that silent — no re-fetch, no record,
  and a command that reported success; armed, the same race costs one re-run,
  which the command's own output says. `gave_up_at` is untouched by the arming
  (the message is still absent, and has been since the original give-up), so a
  re-driven row stays in `list-failed-fetches` until it actually arrives — which
  is why the CLI labels the reopened `first_seen_at` **`held_since`**, not
  `first_seen`. **Do not "simplify" this back to a purge.**

  **Retention is manual, deliberately** (`--forget`, optionally scoped by
  `--older-than-days`). A tombstone is written once per distinct unfetchable UID
  and upserted thereafter, so growth is bounded by the number of genuinely
  broken messages — not a runaway. An automatic sweep would trade that
  negligible growth for silently deleting the sole record of permanently lost
  mail, which is the failure #239 exists to end; `failed_messages` and
  `failed_extractions` make the same call. Do not add a background expiry.

  **The probe skip is keyed on `server_emptying_bodies`, not `hold_at`.**
  `hold_at` is only assigned on the still-holding branch, so on the run where
  every held UID has finally expired it stays `None` — and using it as the guard
  would re-probe the entire tail one UID at a time, on precisely the worst run.

### Degenerate `Message-Id` (#222B)

`parser.normalize_message_id` collapses an identity-free `Message-Id` to `None`
so the `raw_sha256` dedup fallback engages. The form that matters is the **empty
angle-addr** (`<>`, `< >`) — `email.policy.default` already reduces a
whitespace-only header body to `""`, which the old `if message_id` guard caught,
but `<>` survived as a truthy, non-unique string and collapsed distinct messages
onto one row (discarding the second's body and attachments). The fix is
prospective; an already-collapsed pair cannot be recovered.

**The header *read* is guarded too, and that half is interpreter-dependent
(#314).** `normalize_message_id` never ran on the form it was written for:
`email.policy.default` parses structured headers on **read**, and that parser is
**not total** — CPython 3.12.3 raises `IndexError` out of `get_obs_local_part`
for `<>`, and other malformed forms raise `AttributeError`. The exception
escaped `parse_message`, which runs under a per-message SAVEPOINT, so one broken
header sent otherwise-healthy mail to `failed_messages` **permanently**: the same
bytes re-parse the same way on every `retry-failed`. CPython **3.13 guards the
empty case**, which is why one archive can behave differently on two hosts.

- The rule is `parser._header_text`, which reports a header the stdlib cannot
  parse as **absent** — for `Message-Id` that is the same answer `<>` gets on an
  interpreter that *can* parse it, so the `raw_sha256` fallback engages either
  way. **The catch is broad because the failure is**: `IndexError`,
  `AttributeError` and `HeaderParseError` all arrive from different malformed
  forms, and a narrower tuple lets the next one through as a poison pill.
- **It is two sites, not one.** `_headers_dict` reads every header through
  `msg.items()`, which parses each value, so guarding the `Message-Id` read alone
  left the message poisoned one line later. It iterates `raw_items()` — the same
  sequence, unparsed — and parses per occurrence, so a failing one falls back to
  its raw text and degrades **only that header**, never the whole `headers`
  column. **Since #379 that walk is `header_block.entries_from_message`**, which
  `_headers_dict` now only groups — so grep for the rule there, not in
  `parser.py`. The serving path reaches the same walk, which means the fallback
  now also runs per request rather than once at sync (#382).
- **`In-Reply-To` / `References` need no guard**: the plural `parse_message_ids`
  already catches `HeaderParseError` per id. Verified against 3.12.3 — do not add
  one "for symmetry".
- **The test raises at the policy seam, not from a fixture.** On 3.13 no real
  input provokes the failure, so a fixture-driven test would silently stop
  exercising the guard on exactly the stdlib that still needs it. Same shape as
  `version_report`'s renderer-fallback pin, and for the same reason.
- **The guard belongs here, not in a pinned interpreter.** A pin is undone by a
  single `uv sync` (see the uv footguns under Commands) while the archive keeps
  ingesting.

## Search subsystem (Phases 1 + 2 shipped)

Hybrid lexical (tsvector) + vector (pgvector) search over messages and
attachment text. See
[docs/superpowers/specs/2026-05-16-hybrid-search-design.md](docs/superpowers/specs/2026-05-16-hybrid-search-design.md)
for the full design,
[docs/superpowers/plans/2026-05-16-hybrid-search-phase1.md](docs/superpowers/plans/2026-05-16-hybrid-search-phase1.md)
for the Phase 1 plan, and
[docs/superpowers/specs/2026-05-16-hybrid-search-phase2-design.md](docs/superpowers/specs/2026-05-16-hybrid-search-phase2-design.md) /
[docs/superpowers/plans/2026-05-16-hybrid-search-phase2.md](docs/superpowers/plans/2026-05-16-hybrid-search-phase2.md)
for the Phase 2 plan.

- Code lives under `src/localmail/search/` — `chunking.py`, `embeddings.py`,
  `reranker.py`, `query.py`, `rewriter.py`, `searcher.py`, `arms.py`,
  `page_cache.py`, `embed_worker.py`, `sweep_pacing.py`, `failure_pacing.py`,
  `extractor.py`, `extract_worker.py`.
  Public API: `localmail.search.create_searcher`.
- All numeric tunables in `LocalmailConfig.search` (`SearchConfig`).
  **No magic numbers elsewhere in search code.**
- Lexical retrieval via PostgreSQL built-in `tsvector` + `ts_rank_cd` with
  `setweight()` — no third-party extension required. Arms 1 and 2 (whole-message
  and chunk-level FTS) use `websearch_to_tsquery('simple', ...)` for
  language-neutral tokenisation (`plainto_tsquery` until #419; smart
  expansion terms still use it). The docstrings in `arms.py` still use
  "BM25" as shorthand; the actual implementation is `tsvector`/`ts_rank_cd`
  throughout.
- **The free text carries web-search syntax (#419, `api_minor` 4)**: `OR`
  (any case — Postgres reads `or` too, so `cats or dogs` now means either),
  `"phrase"`, `-excluded`. `plainto_tsquery` made every word required, so a
  planner's `invoice OR bill` needed the word "or". The rules all live in
  `search/query.py`:
  - `query._tokenize` keeps `"` delimiters in a free-text token (filter
    values still lose them), because the parser dropping quotes is what made
    a phrase two words. `'` is not a quote at all since #373 (see the
    #367 entry's #373 bullet).
  - A bare `-` token is dropped: `websearch_to_tsquery` reads `Order
    confirmation - Qantas` as `!'qantas'`, so a pasted subject excluded its
    own last word.
  - `semantic_text` (quotes gone, `OR` and `-word` removed) is what the
    embedding, reranker and snippet terms read, and what **rankability**
    reads: `sort_axes.is_rankable` needs a positive term. Every row scores
    0 against a pure negation, so on the rank path each arm's `ORDER BY
    score LIMIT` kept an arbitrary tie-set of the archive. `-acme` is
    therefore served by the date walk (still a *text* walk, so its FTS
    predicate holds), and a stated `sort=rank` for it is the #324 400.
  - `excluded_text` is applied to the **message** by `arms._message_where`,
    on every arm (five since #475) and the date walk. The lexical `!word` alone excluded
    nothing on the rank path: the vector arms match no words, arm 2 negates
    per chunk, and an OR-ed `--smart` synonym matches past it. Two shapes are
    left out of it: an exclusion beside an `OR` (`a -b OR c` is `(a & !b) |
    c`), and one with no word (`-"`, whose empty tsquery would exclude
    everything). It reads `fts_v2` and, since #426, the attachment file
    names (which match a positive word too), and since #475 the
    attachments' extracted text.
  - A phrase or plain word is **not** a hard filter on the rank path: the
    vector arms still add semantic neighbours, as they always did for plain
    words. `sort=date` is the exact-match ordering.
  - Measured warm on the 130k Mac archive: `invoice OR bill` ~100 ms on
    arm 1 (the old smart OR form costs the same), a phrase 26 ms. Pure
    negation on the date walk is 1 ms (it was ~0.5 s per lexical arm as a
    seq scan on the rank path, which it no longer takes). Measured before
    #426 added the file-name expression to the walk's filter and to the
    exclusion; not re-measured.
  - Splits that keep no compound lexeme (`ab_cd`) now parse as adjacency
    (`<->`) where `plainto` ANDed the parts, so a message holding the parts
    only far apart no longer matches. `e-ticket` is unchanged: both forms
    require the `e-ticket` lexeme itself.
  - **The GUI re-joins a typed query** when absorbing operators and on a
    popover Apply (`filter_parse.joinTokens`). Since #421 its tokenizer
    keeps each token's typed spelling beside the text (`tokenizeRaw`'s
    `raw`, with closed `"…"` pairs kept, like the server's `_tokenize`; an
    unclosed `"` is dropped, where the server keeps it), and a token typed
    with quotes is re-emitted as typed: `"OR"` stays a word and `"-acme"` a
    required term. The one exception is a raw spelling with an apostrophe
    *outside* its quotes, which a pre-#373 server reads as a quote opener; it
    falls back to wrapping the whole text, as an unquoted token with `'` or
    whitespace is. That fallback still keeps a leading `-` outside the
    added quotes (`"-a b"` would require the phrase it was asked to
    exclude).
- Vector retrieval via pgvector HNSW + `halfvec(768)`. Default embedder:
  EmbeddingGemma-300M via fastembed (Gemma Terms — runtime download).
- One embed_worker thread per process (account-agnostic; backend-bound).
  Lazily chunks messages it sees without chunks. Failure model mirrors
  `sync.py`:
    - **Per-message SAVEPOINT** around chunking — poison messages land in
      `failed_chunkings` (keyed on `message_id`) and are skipped on
      subsequent sweeps once `retry_count >= embed_worker_max_chunk_retries`.
    - **Per-chunk SAVEPOINT** around the embedding UPDATE — poison chunks
      land in `failed_embeddings` and are skipped likewise.
    - **Both failure-recording paths use a nested SAVEPOINT** so a logging
      failure can't abort the outer transaction.
    - **Batch-level backend errors do NOT mark chunks as failed.** Transient
      errors (network blips, model load failures) just roll back and back
      off; chunks get re-claimed next sweep. Permanently-broken backends
      surface via repeated WARNINGs rather than silently poisoning the
      entire queue.
- Phase 2 (attachment search) — **shipped**, see
  [docs/superpowers/specs/2026-05-16-hybrid-search-phase2-design.md] and
  [docs/superpowers/plans/2026-05-16-hybrid-search-phase2.md].
  Phase 5 (polish) — separate design + plans.

**The sweep result names both queues, and the loop's backoff reads both
(#259).** `run_embed_worker_once` returned a bare count of embedded chunks,
which `run_embed_worker` read as "did this sweep do work". But the sweep also
runs one `body_lang_detect_batch_size` slice of language detection, so a sweep
that laboured through 200 rows reported `0`, the loop concluded the queue was
empty, and it slept the full backoff — **~340 rows/min**, against the far
higher rate `localmail lang-backfill` achieves on the same queue. Harmless in
steady state (new mail arrives far below one lang batch per sweep, so the
backoff is correct), but on the 100k-row backlog #251 unwedged it was the
difference between ~5 hours and ~25 minutes.

- The rule is the pure
  [src/localmail/search/sweep_pacing.py](src/localmail/search/sweep_pacing.py),
  which owns **both** halves — `SweepOutcome.made_progress` (what counts as
  work) and `next_idle_streak` / `sweep_sleep_seconds` (how long to sleep on
  it). Co-located for the same reason as `blob_temps.py`'s minting-beside-
  matching and `shutdown_budget.py`'s two budgets: writing them apart is what
  produced the defect.
- **`SweepOutcome.__bool__` raises `TypeError`.** `LangDetectPass` merely
  declines to define one, which leaves `if not result:` silently always-False;
  raising makes the implicit read that caused #251 *and* #259 impossible rather
  than just discouraged. `lang_visited` counts rows **visited**, not labelled —
  a declined batch still leaves the queue for good.
- The backoff ceiling is `search.embed_worker_idle_backoff_max_steps`
  (default 6 → 35 s at a 5 s interval), not the hardcoded `6` it used to be;
  `next_idle_streak` takes `max_steps` keyword-only **with no default** so the
  config stays the one authority. `0` disables the backoff.
- **`embed-backfill` still breaks its first loop on `sweep.embedded`**, not on
  `made_progress`: it has a second tight loop that drains the language queue
  and reports `visited`/`labelled` separately. The three acceptance harnesses
  *do* break on `made_progress` — they want a fully-populated corpus, and the
  loop cannot spin because every visited row is stamped attempted.
- **The sweep's third pass — lazy chunking — is deliberately not counted.** It
  feeds the embedding queue rather than draining one of its own, so under a
  working backend its output is already reported as `embedded` in the same
  sweep — counting it would double-report. And both chunking passes return rows
  *selected*, not rows drained, which is what made them untrustworthy as a
  progress signal while a zero-chunk row could be re-selected on every sweep
  (#266 — see the blank-text bullet below).
- **A broken embedding backend no longer paces the loop while a language
  backlog drains.** `_embed_table` catches batch-level backend errors itself
  and returns 0 rather than raising, so `run_embed_worker`'s `except` never
  sees them; with `lang_visited > 0` the streak resets and the backend is
  retried once per base poll interval instead of once per ceiling. Deliberate
  (the sweep really is doing work), but it is why the loop's docstring no
  longer claims the backoff throttles a broken backend.

**The log volume that retry pace implies is bounded separately (#267).** A
traceback for each of the two chunk tables every ~5 s — ~24/min, for as long as
the backlog lasts — is what that pace costs unthrottled. The rule is the pure
[src/localmail/search/failure_pacing.py](src/localmail/search/failure_pacing.py):
**report a failure, with its traceback, when it is the first on record for that
table, when the exception type changes, or when
`search.embed_worker_failure_report_interval_s` (default 300, `0` disables) has
elapsed since the last report; otherwise stay silent and count.** The next
report names how many it swallowed, so nothing is lost, only deferred.

- **This is not the shape #153 and #239 settled on, and should not be aligned
  with it.** Those log one *terminal* "giving up" line, bounded by a cap and
  backed by a queryable row (`transient_extractions` / `transient_fetches`) with
  a `retry-…` command to clear it. Nothing here is terminal — the backend is
  retried forever and nothing is written to the database on that path, so the
  log is the whole record and it has to keep re-arming.
- **The record holds the exception type, not just a count.** A count alone
  cannot tell a continuing failure from a *different* one arriving mid-incident;
  the second would be suppressed and, worse, reported as a continuation of the
  first, leaving the one traceback on record naming the wrong problem.
- **Success does not clear the record**, which is why the rule is a duration
  rather than a consecutive-failure streak. A backend alternating 200/503 — the
  "network blip" the batch-level handler exists for — makes every failure the
  first of a fresh streak under reset-on-success, so every one carries a
  traceback and the throttle buys nothing. Recovery is expressed by the interval
  instead. An empty-claim sweep likewise touches nothing: only the failure
  branch writes, since the log records what has been *said*, not what the
  backend is doing.
- **Every report carries the traceback**, including the periodic ones. Logging
  it only once per process leaves a long incident undiagnosable from a rotated
  log or the supervisor's `deque(maxlen)` ring buffer, with no way back short of
  restarting the daemon — which also destroys the failing state.
- **The mapping is process state (`embed_worker._FAILURE_LOG`), and
  `run_embed_worker_once`'s `failure_log=` defaults to it.** Throttling log
  output is a process concern, and making the *default* correct is what removes
  the footgun rather than merely making it loud: the four looping callers (the
  daemon loop, `embed-backfill`, three acceptance harnesses) pass nothing and
  are throttled anyway. #234's keyword-only-no-default shape is for a parameter
  whose safe value cannot be the default; here it can. `reset_failure_log()` +
  an autouse conftest fixture keep one test's broken backend from silencing the
  next test's WARNING, the same shape as `secrets.reset_to_default()`.
- **The line names `type(exc).__name__`** and does not leave it to the
  traceback: `str(exc)` is empty for `ConnectionError()`, `MemoryError()` and
  much of what a backend raises, and the message line is what a log grep shows.
  (`version_report` cites this reasoning but renders more — see #296 there: the
  exceptions it *reproduces* come from the OS and the codec machinery, which
  populate `errno`/`filename`/`reason`, so the premise that `str(exc)` adds
  nothing does not hold for them. Not "always", though — that site's own
  docstring names `MemoryError` and `RecursionError` as reachable through the
  same branch, and `format_exception_only(MemoryError())` is the bare type name.
  The type name leading is what covers both cases.)

**Phase 4 (`--smart` query rewriter) — shipped**, see
[docs/superpowers/specs/2026-06-07-smart-query-rewriter-design.md](docs/superpowers/specs/2026-06-07-smart-query-rewriter-design.md)
and [docs/superpowers/plans/2026-06-07-smart-query-rewriter.md](docs/superpowers/plans/2026-06-07-smart-query-rewriter.md).
Opt-in (`search.rewriter_enabled_by_default` + the per-call `--smart`/`smart=`
flag). [search/rewriter.py](src/localmail/search/rewriter.py) is pure helpers
(`build_rewrite_prompt`, `parse_rewrite_response`, `apply_rewrite`); the IO
backends live in [search/rewriter_backends.py](src/localmail/search/rewriter_backends.py)
— a template-method base `_HttpJsonRewriter` (does prompt-build + parse;
subclasses implement only `_request`) plus three `httpx`-only backends selected
by `search.rewriter_backend` (`ollama` default | `openai` | `anthropic`) via the
`build_rewriter(cfg)` factory. `OllamaLLMRewriter` → Ollama `/api/generate`
(`format`-constrained JSON); `OpenAICompatRewriter` → any OpenAI-compatible
`/chat/completions` (`response_format` json_object); `AnthropicRewriter` →
Anthropic `/v1/messages` (assistant `"{"` prefill forces JSON, no tool-use). All
use `temperature=0`. The cloud backends read their API key at construction from
the env var named by `rewriter_openai_api_key_env` / `rewriter_anthropic_api_key_env`
(never config/DB); a missing key raises `MissingApiKey`, which `create_searcher`'s
guard turns into graceful "no `--smart`". `rewriter.py` keeps the old deep import
path working via a PEP 562 `__getattr__`.

**The base URL is validated at construction, beside the API key (#235).** A
malformed `ollama_host` / `rewriter_openai_base_url` / `rewriter_anthropic_base_url`
used to surface *per request* as `rewrite_note_code: unreachable`, "could not
reach the rewriter service" — a permanent `config.toml` typo reported in
transient wording, on every search forever, sending the operator to the network.
`InvalidRewriterUrl` is a sibling of `MissingApiKey` (same `RewriteParseError`
base, same guard, same degradation), so the wire says `not_configured` and
`smart_available` is correctly `False`. **No wire contract changed** — the
alternative, a new `invalid_config` note code, would have added a value to an
enum documented across CLAUDE.md, the MCP tool docstrings, and the HTTP schema.

- The rule is the pure
  [src/localmail/search/rewriter_url.py](src/localmail/search/rewriter_url.py)`::base_url_error`,
  shaped like `account_names.py::account_name_error` — a message, or `None`.
- **`httpx.URL` alone is not a validator.** It is permissive: only an
  unparseable port raises `InvalidURL`. The far more common mistake —
  omitting the scheme — parses happily as `scheme='localhost'`, and the request
  then fails as an `HTTPError`, i.e. the same misleading "unreachable". The
  check is therefore scheme-in-`{http,https}` **and** non-empty host, *plus*
  the httpx parse so nothing that passes here can still raise at request time.
- Each backend declares `base_url_setting`, the `SearchConfig` attribute name.
  Stringly-typed on purpose: the name is what lets the error tell the operator
  which key to edit, and a subclass that omits it makes
  `_HttpJsonRewriter.__init__` raise a named `TypeError` rather than silently
  skipping the check (a `raise`, not an `assert` — asserts vanish under
  `python -O`, the same reasoning as `upsert_message`'s named `RuntimeError`).
- **Keep the `httpx.InvalidURL` catch in `Searcher.search`** (added by #229).
  It is the backstop for a rewriter constructed some other way, and costs
  nothing.

No new uv extra (`httpx` is already a dep). The rewriter produces
`rewritten_text` (vector arm +
reranker), `expansion_terms` (OR-ed into the lexical arms — see below), and
`extracted_filters` (NL → structured). **`apply_rewrite` merge precedence:
explicit operators win** — the LLM fills only the scalar filter slots
(`after`/`before`/`from`/`to`/`subject`/`has_attachment`) the user left `None`;
it never sets account/folder/lang. **Failure policy lives in the Searcher, not
the rewriter**: the backends raise typed exceptions
(`httpx.HTTPError` subclasses, `RewriteParseError` — incl. a 200-with-missing-
`response`-key); `Searcher.search` catches `(httpx.HTTPError, RewriteParseError)`,
keeps the un-rewritten query, logs `smart rewrite skipped: …`, and surfaces it
on **`SearchPage.rewrite_skipped`** (the CLI prints a `note:`). Relative dates
are resolved LLM-side via an injected `today` (deterministic prompt; testable).
Expansion terms OR into the lexical arms through
`arms.build_lexical_tsquery(free_text, expansion_terms)` →
`websearch_to_tsquery('simple', free) [ || plainto_tsquery('simple', term) … ]`
(free text via websearch since #419; the synonyms stay plain words); **with no
expansion terms it returns the bare free-text tsquery alone**. The callers
re-apply the free text's `-word` exclusions to the message
(`arms._message_where`), so a synonym cannot bring an excluded word back. The multi-term fragment is **parenthesised** because `@@` binds
tighter than `||` in Postgres. `rewriter_max_expansion_terms` (default 8) caps
the OR fan-out. No new migration, **no new uv extra** (`httpx` is already a dep;
Ollama is an external HTTP service). `continue_page`/`grow_pool` reuse the
cached enriched `parsed` and do not re-rewrite (`rewrite_skipped` is a page-1
signal).

**`--smart` over the wire (HTTP + MCP):** the rewriter is also exposed on the
network read surfaces — `POST /v1/search` accepts a `smart` body field and the
MCP `search` tool a `smart` param; both responses carry `rewrite_skipped`
(always present, default `false`). `api.search.run_search` gates it via the
public **`Searcher.smart_available`** property (`self._rewriter is not None`) —
never reaching into `searcher._rewriter` (#71). It computes `effective_smart =
smart and searcher.smart_available` so the Searcher's "no rewriter configured"
`RuntimeError` is never triggered: when `smart` is requested but unavailable,
the un-rewritten query runs and `rewrite_skipped` is `true` (**graceful
degradation** — unlike the CLI, which hard-errors, being interactive). `smart`
applies on the page-1 branch only (`cursor is None`); continuation/keyset pages
report `rewrite_skipped=false`. See
[docs/superpowers/specs/2026-06-08-smart-over-mcp-http-design.md](docs/superpowers/specs/2026-06-08-smart-over-mcp-http-design.md).

**Structured rewrite outcome (#176, #175):** every search response also carries
`rewrite_status` — a 5-value enum (`applied` / `unavailable` / `failed` /
`not_attempted` / `not_requested`) — and an optional curated `rewrite_note`
(actionable detail, e.g. `rewriter model '…' is not available; pull it with:
ollama pull …`). `rewrite_skipped` is **kept but now derived**
(`rewrite_skipped_for_status(status) == status in {unavailable, failed}`). The
pure module [search/rewrite_status.py](src/localmail/search/rewrite_status.py)
holds the constants, the `classify_rewrite_failure(exc, *, model)` classifier
(curated messages only — no raw exception text on the wire; model name is the
sole interpolated value), and `rewrite_skipped_for_status`. `Searcher.search`
classifies its own page-1 outcome onto `SearchPage.rewrite_status` /
`.rewrite_note` (the `rewrite_skipped` *field* is gone from `SearchPage`);
`api.search.run_search` owns the layer-specific statuses — `unavailable` (smart
requested, no rewriter), `not_attempted` (continuation page — **the #176 fix**
for the silent-no-op), and `not_requested` (smart off, or the empty-ACL
short-circuit). The empty-ACL short-circuit also reports `total_estimate: None`
(uniform with the normal path — **#175**; never `0`). See
[docs/superpowers/specs/2026-06-08-rewrite-outcome-status-design.md](docs/superpowers/specs/2026-06-08-rewrite-outcome-status-design.md).
Every response also carries a machine-readable **`rewrite_note_code`** (1:1 with
the curated note, `null` when the note is `null`): `missing_model` / `unreachable`
/ `unparseable` (the three `failed` causes), `not_configured` (`unavailable`),
`continuation_page` (`not_attempted`). The **code is canonical** —
`rewrite_status.classify_rewrite_failure(exc)` returns the code (no `model` arg)
and the pure `note_for_code(code, *, model=None)` renders the human note from it,
so the two cannot drift. See
[docs/superpowers/specs/2026-06-15-rewrite-note-code-design.md](docs/superpowers/specs/2026-06-15-rewrite-note-code-design.md).

**Phase 2 notes**:
- `LightweightExtractor` handles 11 formats (PDF, DOCX, XLSX, PPTX, ODT, RTF,
  TXT, Markdown, HTML, CSV, ICS). `DoclingExtractor` is optional, enabled via the
  `[extraction]` uv extra.
- **The extension half of the allowlist reads the *original filename*, never
  `attachment_blobs.path` (#216).** That path is content-addressable
  (`blobs/<aa>/<bb>/<sha256hex>`) and has **no extension by construction**, so
  every `Path(path).suffix` comparison was against `""` — silently reducing
  "MIME *or* extension" to "MIME only" and leaving mis-typed attachments
  (`application/octet-stream` from mobile clients) permanently unindexed. The
  rule is the pure
  [src/localmail/search/attachment_kind.py](src/localmail/search/attachment_kind.py)
  (`extension_of`, `is_allowlisted`, `preferred_filename`, `is_pdf`), shared by
  the worker gate, the docling-fallback decision, and both extractors'
  `extract`/`supports`. `extract` takes a keyword-only `filename=`; filenames
  come from `messages.attachments` via `extract_worker._blob_filenames`, whose
  containment predicate is served by `messages_attachments_gin`. A blob is
  content-addressable and global, so it can carry several original names —
  **any** one with an allowlisted extension admits it.
- **A turned-away blob gets a `type-skipped` sentinel row, and that is
  load-bearing (#216).** The gate used to `continue` with no row and no log.
  Two consequences, the second severe. The skip was invisible — no
  `failed_extractions`, nothing queryable. And the blob never gained an
  `attachment_text` row, so it stayed eligible and was re-claimed every sweep:
  since `_claim_batch` is `ORDER BY first_seen_at LIMIT
  extract_worker_batch_size` (default 20), **one full batch of images ahead of
  everything else made every sweep return `touched=0`**, which the CLI backfill
  loop and the daemon worker both read as "queue drained". Extraction then
  stopped for the whole archive. This was live on the Mac deployment: 16,542
  unprocessed blobs, 19 extracted, 0/20 allowlisted in the next claim. The
  sentinel makes the blob ineligible, so the queue advances. It also means
  widening an allowlist does **not** re-open skipped blobs — clear them with
  `DELETE FROM attachment_text WHERE extractor = 'type-skipped'`
  (`retry-failed-extractions` deliberately does not, it is about *failures*).
- `extract_worker` uses `conn_factory` (not pool) so each sweep gets a fresh
  connection — prevents server-side idle timeouts on long extractions.
- `extract_worker` spawn is gated by `cfg.search.run_extract_worker`.
- There is no `failed_attachment_chunkings` table (intentional Phase 2 scope
  decision); persistent attachment-chunk failures surface as repeated WARNING logs.
- `_extract_xlsx` blob-path workaround: openpyxl detects format by file extension,
  so the worker passes `io.BytesIO(path.read_bytes())` instead of the
  extension-free blob path. No other Office extractor has this issue.
- **The OCR engine is configurable and defaults to `auto` (#248).**
  `DoclingExtractor` used to hardcode `ocr_options=EasyOcrOptions(...)`. EasyOCR
  is **not** a docling dependency, so on any install without it every scanned PDF
  raised `ImportError` out of `convert()` — on the **poison-pill** path, burning
  `retry_count` until the blob was given up on. Scanned PDFs are precisely what
  the docling fallback exists for; 743 such rows accumulated on the live Mac
  archive within hours of #216 making the path reachable. The hardcoding also
  **overrode a better default**: docling's own `PdfPipelineOptions.ocr_options`
  is `OcrAutoOptions`, which probes ocrmac → rapidocr → easyocr and, when none
  is installed, passes pages through **without raising** — an honest
  `lightweight-empty` sentinel instead of a failure.
  - The pure [src/localmail/ocr_policy.py](src/localmail/ocr_policy.py)
    (`plan_ocr`, `unknown_engine_message`, `OCR_AUTO`, `OCR_DISABLED`) maps
    `search.extractor_ocr_engine` to `(do_ocr, engine_kind)`. It sits at the
    **top level, not under `search/`**, because `config.py` imports `OCR_AUTO`
    as the field default and `localmail.search`'s `__init__` imports `config` —
    same reason `account_names.py` and `fetch_retry.py` live there.
  - The config value **is docling's own registry kind**, resolved through
    `factory.create_options(kind=…)`, so there is no mapping table to drift
    against a docling upgrade. Validation is against the **live**
    `factory.registered_kind` rather than a `Literal` in our config — engines get
    added and renamed (this build registers `tesserocr`, not `tesseract_cli`).
    The one value we own is `"none"` (disable OCR; docling has no such kind).
  - **A missing/unknown engine is an `ExtractorConfigurationError`, which
    subclasses `TransientExtractorError`.** That subclassing is the load-bearing
    part: `_is_transient` already recognises it, so `retry_count` is never burned
    and the bound becomes the #153 transient budget — which exists for exactly
    this shape (not-the-blob's-fault, possibly permanent). Detection is
    `_exc_chain_has_import_error` — matching the **type**, never the message
    text, since each engine words its own. It catches *any* missing docling
    dependency, not only an engine, which is why the WARNING since #405 says
    "a module docling needs". A dedicated `attachment_text` sentinel
    was rejected: it would make the blob ineligible for re-claim, so fixing the
    config would silently *not* re-open the documents it was fixed for (the
    one-way door `type-skipped` documents). Recovery is
    `localmail retry-failed-extractions`.
  - `pyproject.toml`'s `[extraction]` extra installs **`ocrmac ; sys_platform ==
    'darwin'`** — a thin Apple Vision wrapper, no torch and no model downloads.
    On Linux `auto` finds rapidocr instead, which docling pulls in
    transitively (and which the October 2026 round had to cap, see below).
    Measured on the live Mac archive: cold pipeline init ~100 s,
    then **~1.7 s/page warm** — docling caches the pipeline internally, so the
    per-blob `DocumentConverter()` construction is not worth caching ourselves.
- **`ExtractedText` strips NUL bytes on construction, and that is a fix not a
  nicety (#249).** Postgres `TEXT` rejects `\x00` and `attachment_text.extracted_text`
  is the type's only consumer, so a NUL surviving to the INSERT aborted it,
  escaped `_process_blob` into the worker's outer safety net, and was recorded as
  a poison pill under the extractor name **`'unexpected'`** — permanently, since
  the same bytes always re-extract to the same NUL. 128 blobs on the live Mac
  archive (112 PDFs, 10 `text/plain`, 5 `octet-stream`, 1 html) had been given up
  on this way. Normalising in `__post_init__` rather than in each of the eleven
  `_extract_*` methods means a twelfth cannot forget (same by-construction
  reasoning as #67's unconditional ACL check). The rule itself is the pure
  [src/localmail/pgtext.py](src/localmail/pgtext.py)`::strip_nuls`, now the single
  implementation shared by `parser.py`, `extract_worker.py`'s failure logging, and
  this boundary — it had been copy-pasted into the first two and simply missing
  from the third.
- **`ExtractedText` also collapses whitespace-only text to the `''` sentinel
  (#266).** `_chunk_attachments_lazily` claims `extracted_text <> ''`, but
  `chunk_attachment_text` returns `[]` for text whose `normalize_whitespace` is
  empty — so a stored whitespace-only row (a scanned page of nothing, layout
  that extracted to spaces) passed the claim, produced no chunk, and was
  **re-claimed on every sweep forever**. Enough of them sorting low in the
  `ORDER BY sha256` claim fill the batch and attachment ingestion stops
  archive-wide: the #216 shape, with the same invisibility (blob chunking has
  no failure table, by design). Placed in `__post_init__` beside the #249 NUL
  strip, and for the same by-construction reason.
  - The rule is the pure
    [src/localmail/search/text_empty.py](src/localmail/search/text_empty.py)`::is_blank`,
    shared with the worker's backstop below. It is `not text or text.isspace()`
    — allocation-free and short-circuiting, where `not text.strip()` copies a
    possibly-megabyte string whenever there is leading/trailing whitespace.
    `tests/test_text_empty.py` pins `is_blank(t) == (normalize_whitespace(t) ==
    '')` over every character Python calls whitespace, including the
    `str.splitlines()` boundaries (`\x0b`, `\x1c`–`\x1e`, `\x85`, U+2028).
  - **The backstop is gated on `is_blank`, NOT on the chunker's bare `[]`.**
    `_chunk_attachments_lazily` heals a claimed row that is blank by stamping
    `extracted_text = ''` in place (one INFO line), which is how rows stored
    before the boundary drain out — on first claim, with no migration. Healing
    on `[]` alone would be shorter and today means the same thing, but the
    UPDATE is destructive and **one-way** (`_claim_batch` skips any blob that
    already has an `attachment_text` row, so nothing re-extracts it): a future
    chunker rule that returned `[]` for text with substance would silently
    delete real extracted text archive-wide. Gated this way that case logs a
    WARNING and stays claimable — a loud wedge, which is recoverable, over a
    quiet one-way door, the same call as `type-skipped` and the rejected `'und'`
    sentinel. Healed rows are `extracted_text = '' AND extractor NOT IN
    ('size-skipped', 'type-skipped', 'lightweight-empty')`.
  - **It changes what `_process_blob` sees**, deliberately: step 3's gate is
    `if lw_text.text`, so a whitespace-only lightweight result now falls to step
    4 — the docling/OCR fallback for PDFs (usually right: a lightweight
    extraction of pure space is a scanned page, exactly what the fallback exists
    for, at the cost of an OCR pass on those blobs — see #248 for the timings),
    and the `lightweight-empty` sentinel for everything else.
  - Consequence for `search-status`, **fixed by #277** (see the extraction
    queue bullet below): a healed row used to move into `blobs_pending`, which
    never drained. Pre-existing for every other sentinel; healing added to that
    bucket rather than creating it.
- **The extraction queue has one authority, and `search-status` composes it
  (#277).** `search-status` derived `blobs_pending = blobs_eligible -
  blobs_extracted`, where *extracted* meant `attachment_text.extracted_text <>
  ''`. But `_claim_batch` skips a blob the moment **any** `attachment_text` row
  exists, so every empty-text sentinel — `type-skipped` (#216),
  `lightweight-empty`, `size-skipped`, a #266-healed row — counted as
  outstanding work **forever**, as did every blob parked at a retry cap (#153,
  which writes no `attachment_text` row at all). On the live Mac archive that
  was `blobs_pending 288` against a genuinely empty queue: 106 sentinels + 182
  capped-out failures, none of which any worker would ever claim. Exactly the
  drift #251 found on the language half of the same command.
  - The rule is [src/localmail/search/extract_queue.py](src/localmail/search/extract_queue.py),
    which owns the claim predicate (`CLAIMABLE_WHERE_SQL`), the join shape it
    reads (`QUEUE_FROM_SQL`), the SQL mirror of the allowlist
    (`ALLOWLISTED_WHERE_SQL`), and the one thin read `fetch_queue_counts` —
    co-located for the same reason as `blob_temps.py`'s minting-beside-matching.
    **`_claim_batch` composes the same constants**, so the report cannot again
    describe a queue the worker disagrees with.
  - **Four buckets partition `blobs_eligible`**: `blobs_extracted` (a row with
    text), `blobs_no_text` (a row with `''` — every sentinel flavour),
    `blobs_gave_up` (no row, a retry budget exhausted), `blobs_pending` (no row,
    still claimable). `QueueCounts.__post_init__` **raises** when they fail to
    sum, since a gap can only come from a predicate bug and the number an
    operator reads is the command's whole product. `attachment_text.extracted_text`
    is `NOT NULL`, which is what makes the rowed pair exhaustive; `retry_count`
    and `transient_count` are too, which is what keeps `NOT (…)` from going
    three-valued and dropping a row out of *every* bucket. All three joined
    tables key on `sha256 PRIMARY KEY`, so no join can multiply a blob.
  - **`blobs_pending` is not the worker's queue depth — `blobs_claimable` is
    (review follow-up).** The four buckets are allowlist-scoped and
    `CLAIMABLE_WHERE_SQL` deliberately is not (#216 applies the allowlist in
    Python, after the claim), so a non-allowlisted un-rowed blob is real work
    the worker will claim and appears in **no** bucket. Shipping only the four
    would have left `blobs_pending 0` reading as "queue empty" on exactly the
    archive #216 was filed about — 16,542 blobs, 0/20 allowlisted in the next
    claim — i.e. #277's defect inverted, and the under-report is the quieter
    half. `CLAIMABLE_TOTAL_SQL` is its **own statement**, because the honest
    number must not inherit the allowlist, and it composes `QUEUE_FROM_SQL`
    rather than `QUEUE_COUNTS_FROM_SQL` so it never touches `messages` at all.
    It is therefore a different snapshot and is **excluded from the partition
    check** — a worker committing between the two statements can briefly put
    `claimable` below `pending`, and crashing over a race that resolves itself
    would be worse than reporting it.
  - **`ALLOWLISTED_WHERE_SQL` is a hand-maintained restatement of
    `attachment_kind.is_allowlisted`, and the two had drifted.** Pinned now by a
    differential test over the same inputs. Two divergences, both found in
    review: the SQL compared MIME **case-sensitively** and never lowered the
    *configured* values, so a `config.toml` carrying `"Application/PDF"` or
    `".PDF"` matched in the worker and in no counter — which makes SQL
    *under*-count uniformly, so the partition still sums and nothing raises,
    #277's failure mode wearing a different hat. And `'\.[^.]+$'` matched the
    whole of a bare dotfile (`.txt`) where `Path(".txt").suffix` is `""`; the
    regex is `'.(\.[^.]+)$'` now, requiring a character ahead of the final dot.
    Both operands are lowered — the config half in `allowlist_params`, so the
    fragment can assume it. **#280 moved the extension half of both details onto
    `EXTENSION_MATCH_JOIN_SQL`**; `ALLOWLISTED_WHERE_SQL` keeps only the MIME
    comparison's `lower()`, so grepping the named constant for the regex now
    finds nothing.
  - **`blobs_extracted` is now scoped to allowlisted blobs**, where it used to
    be a global `attachment_text` count. That is what lets the four sum; the two
    agreed on the live archive (9202) chiefly because only an allowlist
    *narrowed* after extraction separates them — the case-folding divergence
    above and a blob whose referencing messages were all deleted do too. (#280
    quotes 9203 for the same counter: a later snapshot, one more extraction, not
    a contradiction.)
  - **`blobs_gave_up` is recoverable and `blobs_no_text` is not.** The former
    clears with `localmail retry-failed-extractions`; the latter is terminal by
    design — no `retry-…` command reopens it, the deliberate escape hatch being
    the `DELETE` documented under `SKIPPED_EXTRACTOR` — so a steady non-zero
    reading is **normal**, the same shape as `body_lang_declined`. Break it down
    with `SELECT extractor, count(*) FROM attachment_text WHERE extracted_text =
    '' GROUP BY extractor`; a flat int payload was kept over a nested
    per-extractor map so `--format text` stays one number per line.
    **Only half of `blobs_gave_up` is listable**: the transient budget (#153)
    writes no `failed_extractions` row, so `list-failed-extractions` shows the
    poison-pill half only and a misconfigured OCR engine reads as "nothing
    wrong". Query `transient_extractions` directly for the rest.
  - **The invariant failure is operator-legible, and does not take the report
    with it.** `QueueCountsInconsistent` is a named `ValueError` so
    `search_status` can catch exactly it; the blob read is deliberately the
    **last** one the command makes, so an attachment-side gap still prints the
    embedding and `body_lang_*` counters (nulled blob keys, then a
    `ClickException`) rather than discarding eleven healthy numbers and a raw
    psycopg traceback. `QueueCounts.status_field_names()` / `.status_fields()`
    derive the payload keys from the dataclass fields, so a bucket added to the
    type cannot go missing from the command that exists to report it — the
    hand-copied projection was the last place this drift could hide, apart from
    `misfiled` — see #284 below, which is excluded on purpose. `__bool__`
    raises, like `SweepOutcome`'s (#259).
  - **The partition is one aggregate pass, not five queries.** **Do not split
    it**: one statement is one snapshot under READ COMMITTED, which is the only
    reason `__post_init__` can treat a gap as a predicate bug rather than as a
    worker committing mid-read — split, it becomes an intermittent crash on a
    live archive.
  - **The eligibility lookup is decorrelated, and that is #280's whole fix.**
    `search-status` measured **13:28.45** on the 127k-message Mac archive and
    now measures **0.97 s**, with every counter byte-identical (9491 / 9203 /
    106 / 182 / 0). That 0.97 s covers `CLAIMABLE_TOTAL_SQL` too, closing the
    measurement #277 left open. (Session 21 separately clocked the pre-fix
    eligibility counter *alone* at **13:04** and the four-bucket pass at
    **14:07**; those are components of the same 13:28, not rival totals.) The
    extension half reads original filenames out of `messages.attachments`
    (#216); written as a correlated `EXISTS` it was a `SubPlan` re-executed
    once per blob, because `messages_attachments_gin` needs a **constant**
    operand and correlating on `b.sha256` costs a `Seq Scan on messages`
    instead.
    - `EXTENSION_MATCH_JOIN_SQL` resolves it once for the whole archive as a
      `LEFT JOIN` over `SELECT DISTINCT`, and hangs off `QUEUE_COUNTS_FROM_SQL`
      rather than `QUEUE_FROM_SQL` — the latter is shared with `_claim_batch`,
      whose join keys must stay three primary keys. The shipped form does
      **not** restore the index plan: it is one `Seq Scan on messages` +
      `HashAggregate` for the whole archive, i.e. the scan paid once rather
      than once per blob. `messages_attachments_gin`'s remaining user is
      `extract_worker._blob_filenames`, which does pass a constant.
    - **A `LEFT JOIN`, not an uncorrelated `IN (SELECT …)`.** The subquery form
      reads better and plans the same way until the planner *estimates* the
      hashed subplan will not fit `work_mem`, at which point it plans the
      per-row form and the fix is undone on precisely the archives it was
      written for. The estimate is made at plan time from statistics — Postgres
      does not detect overflow at runtime and switch — so bad statistics can
      choose that form on an archive that would have fit. A hash join spills to
      disk instead.
    - **`jsonb_typeof(m.attachments) = 'array'` guards the expansion.** The
      correlated form carried `m.attachments @> …`, a single-relation qual the
      planner pushed below the lateral, so `jsonb_array_elements` only ever saw
      arrays; decorrelated there is no restriction on `messages` and every row
      is expanded. `jsonb_array_elements` raises `22023` on an object or scalar
      and the column is `JSONB NOT NULL DEFAULT '[]'` with no `CHECK`, so one
      malformed row — a restore, a hand `UPDATE` — would abort the statement,
      escape `search_status`'s narrow catch, and take the eleven healthy
      counters with it. No writer produces one today; the guard keeps the
      failure mode where the read ordering put it.
    - **`DISTINCT` is load-bearing, and no runtime guard covers it.** A blob is
      content-addressable and global, so every message carrying those bytes
      names it independently; without it a blob several messages named
      admissibly fans out into one row per message, inflating every counter.
      The partition check does **not** catch this — the fan-out multiplies
      `eligible` and the buckets equally, so each duplicated row still matches
      exactly one bucket, the sum holds and `misfiled` stays `0`. The only
      symptom that reaches an operator is `pending` diverging from `claimable`,
      i.e. #277's failure mode returning.
      `test_a_blob_two_messages_both_named_admissibly_is_counted_once` is the
      sole pin; it is load-bearing, not redundant.
    - The regression pin is a **plan** assertion, because nothing about the
      answers changes, and it is two assertions because either alone has a
      hole. `test_extract_queue_sql.py` walks `EXPLAIN (FORMAT JSON)` and
      requires that no scan of `messages` sit under a `SubPlan` — structural,
      so it holds at any scale, but blind to a `LEFT JOIN LATERAL`
      re-correlation, which keeps the join and merely makes it per-blob. So it
      also walks `EXPLAIN (ANALYZE)` and requires `Actual Loops == 1` on a
      **seeded** fixture; on the empty tables `db_conn` yields every form
      reports `0` loops and that assertion would be vacuous. Both keep the
      pre-#280 predicate verbatim as a negative control — the same role
      `--predicate-form pre75` plays in `run_browse_explain.py`.
  - **The buckets have one authority: `BUCKET_WHERE_SQL` (#284).** The SELECT's
    aggregates, `__post_init__`'s sum, and the `misfiled` guard are all derived
    from that mapping, so a fifth disposition cannot reach one and miss
    another. `misfiled_count_sql` closes the gap the sum check leaves — a sum
    is *implied by* a partition but does not *imply* one, so a blob counted
    twice plus a blob counted not at all adds up correctly. It casts each
    predicate to `int` and demands exactly `1`; `IS DISTINCT FROM` rather than
    `<>` because the total goes SQL `NULL` as soon as any predicate does, which
    is what relaxing one of the `NOT NULL` columns the predicates pivot on
    would produce, and a `NULL` filter condition counts nothing and reports the
    archive healthy. It takes its buckets as a **parameter** so the detector can
    be tested against contrived predicates — the production four are
    structurally incapable of overlapping, which is why nothing tested this.
    `misfiled` is the one field `status_field_names()` excludes: its only
    non-zero value raises, so reporting it would put a permanently-`0` line in
    front of an operator. **Its scope is one blob against the four buckets** —
    it cannot see a blob duplicated by a join fan-out (see `DISTINCT` above),
    because each duplicate still lands in exactly one bucket. Because the field
    defaults to `0`, an aggregate that stopped arriving — deleted, or degraded
    to a constant — would leave `class_row` filling that default and the guard
    silently off, reporting every archive healthy. The pin therefore asserts on
    `QUEUE_COUNTS_SQL` **without calling `misfiled_count_sql`**: each bucket
    predicate must appear exactly twice (its own `FILTER`, and the misfiled
    sum). Comparing the function's output against the SQL built from it is a
    tautology that survives replacing the whole expression with
    `0 AS misfiled` — as does the substring `"AS misfiled"`.
- **Transient classification of third-party docling failures (#47)**:
  `extract_worker._is_transient` recognises only the narrow builtin
  `_TRANSIENT_EXC_TYPES` (`ConnectionError`/`TimeoutError`/`MemoryError`) plus
  `TransientExtractorError` — broadening it (e.g. `OSError`) would mis-classify
  permanent `ENOENT`/`EACCES`. docling's network errors are *third-party*
  classes (`requests`/`httpx`/`urllib3`/`huggingface_hub`/`aiohttp`) outside
  that hierarchy, so `DoclingExtractor.extract` opts them in **at the wrapper**:
  a `convert()` failure whose cause/context chain contains a package in
  `extractor._TRANSIENT_THIRD_PARTY_MODULES` is re-raised as
  `TransientExtractorError` (retried next sweep, not poison-pilled). The
  chain walk is the shared pure `extractor.iter_exc_chain` generator, reused
  by both `_is_transient` and `_exc_chain_has_transient_module`. To add a
  newly-observed transient package, extend the frozenset — never widen the
  builtin `_TRANSIENT_EXC_TYPES`. **Transient retry cap (#153, resolved)**: the
  transient path deliberately never touches `retry_count` (reserved for
  poison-pill semantics), so a *permanently* failing third-party network error
  (`huggingface_hub` 401/403 from a misconfigured token, 404 for a removed
  model) used to re-attempt every sweep forever. The fix adds a **separate**
  counter table `transient_extractions` (migration `0025`, keyed on `sha256`,
  independent of `failed_extractions`): `extract_worker` bumps
  `transient_count` on each transient classification via
  `_record_transient_safely` (nested SAVEPOINT, like `_record_failure_safely`),
  the `_claim_batch` query excludes a blob once `transient_count >=
  cfg.extract_worker_max_transient_retries` (default 5 — larger than the
  poison-pill cap of 3 because transients are often genuinely recoverable, but
  now bounded), and a successful extraction calls `_clear_transient` so the cap
  measures **consecutive** failures only (the claim returns the prior
  `transient_count` as a 5th column so the reset DELETE is skipped on the common
  no-history path). At the cap the worker logs one distinct *"giving up"*
  WARNING instead of repeating the per-sweep retry line. Recovery: `localmail
  retry-failed-extractions` now clears **both** `failed_extractions` and
  `transient_extractions` rows (per-blob with `--sha256`, else all). The pure
  boundary `transient_budget_exhausted(count, cap)` (`count >= cap`) matches the
  SQL `transient_count < cap` filter.

**Language detection: a declined row leaves the queue (#251).** `body_lang`
detection had stopped **archive-wide on both deployments** — the Mac frozen at
7744 labelled against 100020 pending, for weeks. `run_lang_detect_pass` claimed
`body_lang IS NULL AND body_text IS NOT NULL ORDER BY id LIMIT N`, and a row the
detector *declined* stayed NULL, so it kept satisfying the predicate and, under
a stable ordering, was re-claimed **in the same position forever**. Once the
first `body_lang_detect_batch_size` rows were all unlabelable — separator
blocks, bare URLs, bodies under the 20-char floor — nothing behind them was ever
reached. Same shape as #216's un-rowed blob.

- **The record lives in its own column, not in `body_lang`.** Migration `0035`
  adds `messages.body_lang_attempted_at`; the claim gains
  `AND body_lang_attempted_at IS NULL`. `body_lang` keeps meaning exactly
  "detected language, else unknown", so **no reader changes**. A sentinel value
  (`'und'`) was rejected: it would have needed four readers to learn to exclude
  it (`arms.py`'s `lang:` filter, `searcher._maybe_warn_unpopulated_body_lang`,
  `search-status`, migration 0015's index) and would have repeated the
  **one-way door** CLAUDE.md already documents for `type-skipped` — lowering
  `body_lang_min_confidence` would silently not re-open the rows it was lowered
  for. `localmail lang-backfill --retry-declined` (→ `lang_detect.retry_declined`)
  is the escape hatch the sentinel cannot have.
- **`CLAIMABLE_WHERE_SQL` / `DECLINED_WHERE_SQL` are the one authority**, shared
  by the claim, `search-status`'s two counters, and (by hand, with a test)
  migration 0035's index predicate. The drift they prevent is what hid the bug:
  `search-status` reported 100020 rows "pending" that the worker would never
  claim. A test pins that the two predicates are disjoint and jointly exhaustive.
- **`0035` replaces 0017's index under a NEW name** (`messages_body_lang_pending_idx`
  → `messages_body_lang_claimable_idx`). `CREATE INDEX IF NOT EXISTS` matches on
  **name only**, so recreating the old name with the new predicate would have
  silently no-opped on every host that already had it, leaving the worker on an
  index that no longer matches its claim.
- **The return type carries both counts** — `LangDetectPass(visited, labelled)`.
  This is the second half of the bug, and it is load-bearing: the function used
  to return *labelled*, and both drain loops broke on 0, so skipping declined
  rows alone would still have stopped them on the first unlabelable batch.
  Loops terminate on `visited == 0`. There is deliberately **no `__bool__`** —
  an implicit reading of this exact value is the defect.
- **Poison rows are stamped too.** The exception branch rolls back to its
  savepoint, discarding the stamp, so `_mark_attempted_safely` rewrites it under
  a *second* nested savepoint — `SAVEPOINT` outside the `try`, like
  `record_failed_message` and `record_attempt`. Without it a body that reliably
  crashes the detector starves the queue exactly as a declined one did.
- **`body_lang_pending` was redefined** to mean claimable work only; the
  turned-away remainder is the new `body_lang_declined`. Rows labelled before
  0035 keep a NULL `attempted_at` — legal, and never consulted, since the claim
  excludes `body_lang IS NOT NULL` first.

**The detector sees the body with URLs stripped (#255).** Unwedging detection
in #251 immediately exposed the next defect: **17% of all labels** on the live
Mac archive (17129 of 100922) named a language with no plausible presence in
it — Yoruba the second most common at 7593 rows, plus `fi`, `eo`, `et`, `cy`,
`la`, `az`. The mail is English marketing/newsletter traffic whose bodies are
mostly tracking URLs with high-entropy path segments; lingua scores that soup
above `body_lang_min_confidence` and lands on a low-resource language. The
errors are **correlated**, so `lang:en` was excluding ~7600 English newsletters
— the inverse of the filter's purpose.

- **The rule is the pure
  [src/localmail/search/lang_text.py](src/localmail/search/lang_text.py)`::normalize_for_detection`**,
  applied *only* inside `LinguaDetector.detect`. `messages.body_text`, the FTS
  tsvector, chunking and embeddings all still see the original body — this
  changes what the detector reads, never what the archive stores.
- **The length floor measures the normalised text**, and that ordering is
  load-bearing. A body of pure tracking URLs clears the 20-char floor when
  measured raw and earns a confident wrong label; normalised it is empty and
  correctly declines.
- **Two changes were needed, not one.** URL-stripping alone resolved 69% of the
  bad rows, full-accuracy mode alone 48%, together **99%**. The issue framed
  them as alternatives. `body_lang_low_accuracy` now defaults **False**, and
  `LinguaDetector.__init__`'s own default was aligned to match so the two
  cannot drift.
- **Three assumptions measured false, all recorded so they are not re-tried.**
  Full accuracy is **227 MB peak RSS, not ~1 GB** (low is 239 MB — full is
  *cheaper* and 2.3× faster; lingua loads per-language models lazily either
  way), so the old config comment was simply wrong. Raising
  `body_lang_min_confidence` 0.65 → 0.90 moved implausible labels 64 → 62 of
  500 — low-accuracy lingua is *confidently* wrong, so a confidence floor
  cannot discriminate. And the U+034F preheader padding the issue highlights
  contributes **nothing**: an ablation shows invisible-character, email,
  HTML-tag and separator-rule stripping each add **zero** once URLs are gone.
  **Do not add normalisation steps here without a measurement.**
- **`reopen_all` / `lang-backfill --relabel` is the escape hatch
  `retry_declined` cannot be.** A row carrying a wrong label is neither
  claimable nor declined, so `--retry-declined` cannot reach it; only a policy
  change needs this and it discards every label, hence the confirmation prompt.
  `RELABELABLE_WHERE_SQL` joins the other two as one authority per predicate —
  claimable and declined are disjoint subsets of it.
- **A "detected but implausible" sentinel was rejected**, for the reason #251
  rejected `'und'` and #216's `type-skipped` documents: it is a one-way door.

**`bm25_field_boosts` weight normalization**: `arms.py` normalises the raw
boost values by `max(raw)` to satisfy `ts_rank_cd`'s `[0, 1]` weight
requirement. Config values above 1.0 are therefore treated as *relative*
weights, not absolute — e.g. `{"subject": 3.0, "from": 2.0, "body": 1.0,
"to": 0.5}` is equivalent to `{"subject": 1.0, "from": 0.67, "body": 0.33,
"to": 0.17}` after normalization.

**`body_html` in FTS (migration 0006)**: the generated column `fts_v2` on
`messages` includes `body_html` concatenated with `body_text` at weight C.
This deviates slightly from the plan (which had only `body_text`). HTML
markup tokens (tags, attribute names) may dilute ranking slightly for
heavily-marked-up messages; this can be revisited in a later migration if
needed. The current approach is fine for plain-text–heavy archives.

**`_split_statements` in `db.py`**: the migration runner delegates to
`sqlparse.split` so dollar-quoted bodies (`$$ ... $$` / `$tag$ ... $tag$`),
single-quoted string literals, and `--` / `/* */` comments don't trip the
splitter on embedded semicolons. Pure-comment fragments after the final
statement are dropped; comments attached to a real statement are preserved.

`pyproject.toml` floors `sqlparse>=0.6`, and that floor is **security-driven**
rather than functional: three HIGH advisories (dollar-quote ReDoS,
`TokenList.__init__` CPU DoS, quadratic `group_comments`) and one medium
string-breakout advisory all land on `<= 0.5.5`. Nothing attacker-controlled
reaches the parser — this function is its only consumer and it reads our own
numbered migration files — so the bump is hygiene, not incident response,
which is why it was **verified rather than assumed**: splitting every
migration on disk yields byte-identical statement lists under 0.5.5 and 0.6.0.

**`pypdf>=6.16.1` and `icalendar>=7.1.3` are the security floors where the
input IS attacker-controlled**, which is the case the sqlparse note above
contrasts against. Both are parsed straight out of email attachments —
`extractor._extract_pdf` calls `PdfReader`/`page.extract_text()`, and
`_extract_ics` calls `Calendar.from_ical` — so the four DoS advisories they
carry (Dependabot #66–#69: an infinite loop in pypdf's
`TreeObject.insert_child`, unbounded runtime/memory retrieving outlines and
extracting XForm objects, and algorithmic complexity in icalendar's
`Component.__eq__`) are reachable by anyone who can email the archive.

- **They are still floors and not an incident**, because the blast radius was
  already bounded: a hostile attachment costs one extraction slot and then
  poison-pills under #153's transient budget. What it cannot do is stall the
  archive, which is what makes this a bump rather than a rollback.
- **The icalendar floor is the fix, not a formality.** Its vulnerable range is
  `>= 7.1.0, < 7.1.3` — *above* the old `>=6.0` floor — so the declaration
  read as unaffected while the resolver, picking the newest compatible
  release, landed squarely inside the window (the lock held 7.1.0). A floor
  that a vulnerable version satisfies is not a floor. Do not read a
  `vulnerable_version_range` against the declared floor; read it against
  `uv.lock`.
- **Verified rather than assumed**, the same way sqlparse was: extraction over
  six PDF/ICS shapes (native, multipage, outlined, scanned, a two-event
  calendar, an empty one) is **byte-identical** across the bump, and the 99
  extraction tests pass. The script is not kept — it builds its fixtures with
  reportlab/PIL exactly as `test_extractor.py` does, which is where a
  permanent regression gate for this already lives.

**`transformers>=5.10.0` is the third security floor, and the one that is
*not* on an attacker-controlled path** (Dependabot #70, HIGH, CVE-2026-9856,
range `< 5.10.0`). It arrives via docling under the `[extraction]` extra,
`grep -rn transformers src/` is empty, and the advisory is a path traversal in
`save_pretrained` via chat-template names — a **write** path localmail never
calls. So this is the sqlparse case (hygiene), not the pypdf/icalendar one.

- **It is declared even though nothing imports it**, which is the corollary of
  the lesson `icalendar` taught: the lock is the state, the floor is the
  constraint, and a lock-only fix says nothing about what a re-resolution may
  pick. Listing a package we do not import follows `ocrmac` beside it — that
  one is there for the same reason, to shape what docling does.
- **The advisory was reachable in the lock and invisible in the manifest**:
  `transformers` appeared in neither `[project.dependencies]` nor any extra,
  so there was no floor to read against at all. Read
  `vulnerable_version_range` against `uv.lock`.
- **Verified end to end, not by the test suite**, because the suite cannot see
  this: every docling test mocks the converter, so nothing in it loads the
  layout models a transformers bump moves. A one-off probe built an image-only
  PDF (PIL + reportlab, as `test_extractor.py` does), confirmed
  `LightweightExtractor` finds no text in it, and ran a **real** OCR pass
  through `DoclingExtractor` before and after. The extracted string is
  byte-identical (`"Invoice 4711 total 250 EUR"`), and the run reports
  `Loading weights: 770`, which is what proves the bumped package is on the
  path rather than merely installed. The probe is not kept, for the reason the
  pypdf/icalendar one was not.
- **The bump was larger than the pre-measurement**: `uv lock --dry-run` had
  reported 5.8.1 → 5.15.1 plus one `safetensors` bump and "nothing else". The
  real re-lock moved **three** packages — `transformers 5.16.1`,
  `safetensors 0.8.0`, `tokenizers 0.23.1` — partly because the declared floor
  changes the resolution and partly because a release landed in between. A
  dry-run measures the resolution at the moment it runs; it is not a promise
  about the one that ships.

**`httpx2>=2.12.0` (dev group) and `vitest ^4.1.11` (`gui/`) are dev-only
floors** (Dependabot #72–#77, closed with #367's PR). Neither is reachable by
mail: `httpx2` exists only for Starlette's `TestClient` (#192), and `vitest`
never ships.

- **`httpx2>=2.12.0` also floors `httpcore2`** without naming it, because each
  `httpx2` release pins `httpcore2` exactly (`==2.12.0` for 2.12.0). That pin is
  a constraint, so the declared floor governs what any re-resolution may pick.
  That makes this unlike the `transformers` case above, which had no floor to
  read against at all.
- **`httpx2-jsfetch` entered the lock under an emscripten-only marker** and is
  installed on neither host.
- **`npm audit fix` moved `nanoid` 3.3.16 → 3.3.19** in the same PR (vite →
  postcss, build-time, a lock-only patch bump). Dependabot had not raised it
  yet; `npm audit` did, so read `npm audit` as well as the Dependabot list
  when touching `gui/`.
- **Dependabot #71 (`accelerate <= 1.14.0`) is left open on purpose.** No fixed
  release exists. It arrives via `docling-slim[standard]` (ibm-models 4 no
  longer depends on it), under the `[extraction]` extra, and the path traversal needs a malicious
  sharded checkpoint index. The layout models come from the HF hub, never
  from mail. Revisit when a fixed release lands.

**The October 2026 round (Dependabot #81–#114) raised five floors, added two
caps and one npm lock, and only pypdf is on an attacker-controlled path.** 32
alerts were open: the range holds 34 numbers, and #100 and #102 (devalue) were
auto-dismissed by Dependabot. Each floor's and cap's reasoning sits beside it
in `pyproject.toml`.

- **`pypdf>=6.19.0`**: eight HIGH DoS advisories (#105–#112), the same family
  as #67–#69 and the same reach, `_extract_pdf` over an emailed PDF.
- **`urllib3>=2.8.0`, `oauthlib>=4.0.0` and `pyjwt>=2.15.0` (in `[mcp]`)** are
  hygiene, and each is **newly declared** because none was. They arrived
  transitively with no floor to read the range against, the `transformers`
  lesson.
  - urllib3's only reverse dependency is `requests`. Its peers are Google, the
    HF hub and rapidocr's model host (`modelscope.cn`); nothing mail-borne
    reaches it.
  - oauthlib's two advisories are in its *server* endpoints. localmail is only
    ever the OAuth client (`InstalledAppFlow` and the admin `Flow`).
  - `mcp` itself requires `pyjwt[crypto]`. In the MCP SDK only the *client*
    credentials extension imports it, and the mounted server never loads that.
    oauthlib's signed-token helpers and google-auth's `id_token` also import
    it lazily, but `src/` calls none of them. So #90 is CRITICAL in name only
    here.
- **`docling>=2.118.1` was a raised floor, not a new one** (it was `>=2.94.0`).
  #113 is filed against `docling-slim` and #114 against `docling`. docling
  2.118.1 pins `docling-slim==2.118.1`, so one floor clears both. The
  advisory is in HTML browser-rendering, and `DoclingExtractor` is PDF-only.
- **docling was locked at 2.118.1, not the newest release** (superseded:
  it is on 2.141.0 since the deferred bump, below). A plain
  `--upgrade-package docling` lands on 2.138, which moves `docling-ibm-models`
  3 → 4 (new layout models) for no security gain. The lock was made with
  `-P 'docling==2.118.1' -P 'docling-slim==2.118.1'`. A later bare
  `uv lock --upgrade` will take that major; treat it as its own change, with
  its own OCR probe.
  - **The pin did not hold the rest of the extraction stack still**, and an
    earlier wording here implied it did. docling-slim 2.118.1 requires
    `docling-parse>=7`, so the native PDF parser moved 6.2.0 → 7.22.3 (a
    major, released the day before the lock). docling-core moved 2.78 →
    2.101.1, and `doclang` 0.7.3 arrived as a new dependency.
- **Two caps were needed, and the review found both** (`rapidocr<3.10`,
  `opencv-python<5`, in `[extraction]`).
  - **rapidocr 3.10.0 broke OCR outright.** docling 2.118.1's
    `rapid_ocr_model` imports `COMMON_LANG_ALIASES` and `PP_OCRV6_LANGS` from
    `rapidocr.utils.model_resolver`. 3.10.0 (released 2026-10-08) removed
    both, but docling's declared range (`>=3.9.1,<4`) admits it, so the
    resolver took it. Every rapidocr pass raised `ImportError`, which surfaces
    as an `ExtractorConfigurationError` (#248). rapidocr is the engine `auto`
    finds on Linux, so every scanned PDF on the DGX would have spent its
    transient budget and been given up on.
  - **The Mac never showed it**, because `auto` picks ocrmac there, and the
    first probe ran only `auto`. Probe the engine each host actually uses.
  - **The rapidocr re-resolution then put OpenCV 5 in the lock**: 3.10 swapped
    to `opencv-python-headless`, uncapped, and the lock took 5.0.0.93. But
    `docling-ibm-models` 3.13.2 (TableFormer) imports cv2 and declares
    `<5.0.0.0`. docling requests neither of its OpenCV extras, so nothing
    enforced that cap. It is enforced now, and the lock holds
    `opencv-python` 4.14.0.94.
- **docling 2.118 changed how it chooses what to OCR, and that changed
  output.** The new default `OcrMode.DEFAULT` (= `PDF_AWARE_LAYOUT_REGIONS`)
  OCRs each layout region; 2.97 OCRed the bitmap-covered page. Under ocrmac,
  a scanned three-row table came back as loose lines with the table
  structure gone and one cell (`3`) dropped. rapidocr was unaffected.
  `extractor._ocr_the_whole_page` sets `OcrMode.FULL_PAGE` for every engine.
  That is the right reading here anyway: `DoclingExtractor` only sees PDFs
  the lightweight path found no text in, so its pages are images. It is
  pinned by `test_pdf_pipeline_options_ocr_the_whole_page`, which skips in CI
  because CI does not install `[extraction]`.
- **Verified by a before/after probe, not by the suite**, for the reason
  `transformers` was: every docling test mocks the converter, and the OAuth
  tests mock the flow.
  - **First pass:** `LightweightExtractor` over seven PDF shapes (outlines,
    page labels, embedded files, FlateDecode, multipage, scanned), the consent
    URL and token-exchange request **both** production flows build
    (`InstalledAppFlow`, admin `Flow`, HTTP transport mocked), and one real
    `DoclingExtractor` pass under `auto` over a one-line scanned PDF and a
    native one. All byte-identical. That docling evidence was **too narrow to
    see either defect above**.
  - **Second pass, after the review:** `main` ran in its own worktree venv, so
    `main` was compared with the branch. It ran a real `DoclingExtractor` over
    three PDFs (a scanned invoice, a scanned table, a native table) under
    **both** `rapidocr` and `auto` (= ocrmac on the Mac). All six outputs are
    byte-identical to `main` with the caps and `FULL_PAGE` in place; before
    them, three rapidocr outputs were `ImportError`s and two ocrmac outputs
    differed. The probes were not kept, like their predecessors (one is
    kept since the 2.141 bump: `tests/acceptance/probe_docling_ocr.py`).
  - **Not covered:** aarch64. The DGX's rapidocr and OpenCV run the same
    Python with different native wheels, so a scanned PDF there is the
    post-deploy check.
- **docling 2.118 `torch.compile`s its layout model by default**, so the first
  extraction in a process now logs a block of `torch._dynamo` graph-break
  warnings (~35 lines, once per process) into `daemon.err.log`. The output is
  unchanged; this is noise, not a fault. Do not "fix" it without a reason.
  (Gone on 2.141: the same probe logs 35 `_dynamo` lines on 2.118.1 and none
  on 2.141.0, on the Mac.)
- **`npm audit fix` in `gui/` moved `devalue` 5.8.1 → 5.9.4** (#99, #101, #103,
  #104) and `source-map-js` 1.2.1 → 1.2.2 (build-time, not yet raised by
  Dependabot), lock-only. All four are hygiene for one reason that covers the
  parse-side #99 as well as the `stringify`/`uneval` ones: devalue is
  `"dev": true`, pulled in only by svelte. The GUI is plain Vite + Svelte with
  no SvelteKit server, so devalue never touches a request.
- **#398: on 2.118.1, setting `extractor_ocr_engine = "ocrmac"`
  explicitly fails every pass**, because ocrmac wants `en-US` rather than
  `en`, while `auto` did not forward the language list. Fixed with the 2.141
  bump by the `iso:en` default (see the bump's bullets below).

**docling converts PDFs and nothing else, and before this it converted
anything (the October 2026 second round, Dependabot #115–#132).** The round
added 15 docling advisories (#116, #118–#131), every one in a non-PDF backend
(HTML, JATS, ODF, ODS, LaTeX, BoxNote, `DoclingDocument` JSON) or in remote
fetching. #116 is fixed in 2.120.3, the rest in 2.131/2.132, and every
release from there needs
`docling-ibm-models>=4.0.2`, i.e. new layout models. Checking whether
"`DoclingExtractor` is PDF-only" made them unreachable found it did not.

- **The hole:** `DocumentConverter` admits every `InputFormat` unless given
  `allowed_formats`, and it picks a backend by **sniffing the bytes** of our
  extension-less blob path. Meanwhile `is_pdf` routed the blob there on a MIME
  type and filename the sender wrote. Reproduced on the live install: HTML
  bytes sent as `application/pdf` / `invoice.pdf` fail pypdf, fall back to
  docling, and come back as extracted text from the **HTML backend**. That
  put #122 (the unbounded `rowspan` DoS) on a mail-borne path.
- **The ODT variant failed only because `odfdo` is not installed**, and it
  failed in the wrong class. The `ImportError` read as a missing OCR engine,
  so a hostile file was held on the transient budget and logged as `OCR
  engine 'auto' (search.extractor_ocr_engine) is not usable`. A future docling that pulls `odfdo` in would
  have made #116 (local file read, contents embedded in the output, which we
  store and serve) live.
- **The fix is `extractor._pdf_only_converter_kwargs`** (renamed
  `_converter_kwargs` by #400, which also moved the pipeline options into it
  and deleted the second, bare construction path — see below). It
  closes the class for every docling version rather than chasing it per
  advisory, and a disguised file is now refused as a plain `ExtractorError`,
  a poison pill.
- **It fails closed** (review of #399). It first returned `{}` when
  `InputFormat` could not be imported, on the theory that docling was then
  absent. But it is only called after `DocumentConverter` imported, so that
  branch is reachable in production only from a docling that *moved*
  `InputFormat` — exactly the upgrade deferred below — and it would have
  reopened every backend with nothing logged and CI green. It raises
  `ExtractorConfigurationError` now: the install's fault, held on the #153
  transient budget, cleared by `retry-failed-extractions`. The 8 tests that
  fake `_try_import_docling` stub this function too (9 since #400, the
  wiring tests excepted, which install fake docling modules); measured on
  #399's function, without the stub 3 fail
  and **5 keep passing while testing nothing**, because
  `ExtractorConfigurationError` is a `TransientExtractorError` and satisfies
  their assertions before the fake `convert()` runs.
- **Filed, not fixed, from the same review:** #400 (the pre-existing
  `except Exception: converter = None` drops the OCR configuration silently,
  and a construction failure in the bare fallback is poison-pilled — under
  `'docling'`, not `'unexpected'` as filed: `_process_blob` records a
  docling raise under `dl.name`) and #401 (the opaque-bearer `/mcp` path never checks a
  token's RFC 8707 binding). **Both are fixed now** (#401: see the RFC 8707
  bullet under the MCP server section).
- **#400: there is one converter, configured, or none.** The fallback is
  deleted rather than logged, by operator decision. It existed for docling
  builds without the option classes, which the `docling>=2.132` floor no
  longer admits, so the only way left to reach it was a broken install. And
  what it produced there was an extraction made with docling's default OCR
  engine, languages and mode, stored as an `attachment_text` row that
  nothing ever re-extracts: the one-way door `type-skipped` documents.
  - `_converter_kwargs(cfg)` returns `allowed_formats` and `format_options`
    together and fails closed on an unimportable `InputFormat` or
    `PdfFormatOption`; `_build_pdf_pipeline_options` raises on an
    unimportable `PdfPipelineOptions` rather than returning `None`. A
    `DocumentConverter(...)` that raises is wrapped too, and the options
    are built *inside* that guard, so a non-import failure there (a
    pydantic `ValidationError` on a bad language list) is wrapped as well.
    Each is an `ExtractorConfigurationError`: held on the #153 transient
    budget, cleared by `retry-failed-extractions`, never a `'docling'`
    poison pill. Construction never sees the blob, so none of it is the
    blob's fault. (The two import sites convert `ImportError` only; any
    other exception raised *while importing* reaches the guard instead.)
  - **The same silent default sat one call deeper (review of #404).**
    `_try_import_ocr_factory` caught `Exception` and returned `None`, so
    `ocr_options` was left unset — on docling 2.141 that is `auto`,
    `lang=[]` and region mode, i.e. every setting this bullet protects,
    dropped with no log line. And `_ocr_the_whole_page` skipped a missing
    `OcrMode`, storing a region-mode extraction. Both were "older docling"
    tolerances the floor no longer admits. `_import_ocr_factory` (renamed:
    it no longer returns `None`) and `_ocr_the_whole_page` raise
    `ExtractorConfigurationError` now. `PdfFormatOption` was inside the
    guarded `try` before #400 and briefly was not; it is again.
  - **No new log line.** The worker already logs every transient or
    configuration error as a per-blob WARNING carrying the exception text,
    which is what the issue asked for.
  - The fakes that stubbed `_pdf_only_converter_kwargs` stub
    `_converter_kwargs` now. Each new pin was mutation-checked: restoring
    the fallback, returning `None` for missing pipeline options, and
    dropping `format_options` each fail exactly the test written for it.
    The review round added six more, each caught by its own test: the
    factory or `OcrMode` silent again, the options built outside the guard,
    the guard narrowed to `TypeError`, and `cfg` replaced by `SearchConfig()`
    in either `_converter_kwargs` or `extract` — the last **survived every
    test** until the wiring test asserted the extractor's own config reaches
    the pipeline (its stub had ignored its argument).
  - **#405: a docling that is present but will not import is held, not
    "not installed".** `_try_import_docling` caught every `ImportError` and
    returned `None`, so a partial `uv sync` stored `lightweight-empty` for
    every scanned PDF: the same one-way door, one step earlier. It now asks
    `importlib.util.find_spec("docling")` first, never the exception text:
    `None` is the only "absent"; any failure after that, **including a
    non-`ImportError`** (a native `.so` raising `OSError`, which used to
    escape as an `'unexpected'` poison pill) and a `find_spec` that itself
    raises, is an `ExtractorConfigurationError`. The worker calls it **only
    for PDFs** now, since nothing else reaches docling and a broken docling
    must not hold a text file. The failed import is retried per PDF, so a
    repaired install is *usually* picked up without a restart — but only
    the modules that failed leave `sys.modules`, so after repairing a
    half-*upgraded* venv the retry loads new files beside old in-memory
    ones (the mixing the 2.141 bullet warns about): restart then. Pinned in
    `tests/test_docling_import_state.py`, which fakes presence (patched
    `find_spec`) and failure (`sys.modules["docling.document_converter"]`)
    so it means the same with or without `[extraction]`; three mutations
    (restore `except ImportError: return None`, drop the PDF gate, hoist
    `find_spec` out of the `try`) each fail their own test. The same issue's
    second half was wording: any `ImportError` out of `convert()` was logged
    as "OCR engine … is not usable", so the line now says "a module docling
    needs", names the engine as the likely one, and names the `uv sync`
    repair — with `--extra mcp`, per the uv footgun under Commands, as every
    remedy string in `extractor.py` now does. **No log line was added**: a
    broken import gets the worker's per-blob `transient extractor error`
    WARNING only, not the one-shot engine WARNING, since it never reaches
    `convert()`.
- **Pinned three ways** in `tests/test_docling_input_formats.py`:
  - real docling refuses HTML and ODT labelled `.pdf`, asserting the
    *class* (neither configuration nor transient) and docling's own
    "not allowed" wording, so an unrelated parse failure cannot pass;
  - a positive control proves a real PDF still converts, so a converter
    refusing everything cannot pass the refusals;
  - a CI-runnable wiring test fakes `docling.datamodel.base_models` and
    asserts the converter gets `allowed_formats=[PDF]` (since #400 there is
    one path, and the test also asserts its `format_options`);
  - an unimportable `InputFormat` (or, since #400, `PdfFormatOption`)
    raises rather than returning `{}`.

  Mutation-proven: returning `{}` fails five tests, and the positive control
  alone survives.
- **The docling bump was deferred, by operator decision**, because the fix
  makes those advisories unreachable while the bump changes extraction
  output. The 15 alerts were dismissed as "vulnerable code not used" once
  #399 was on `main`. The bump followed as its own PR (next bullet).
- **docling `>=2.132.0`, locked at 2.141.0, with `docling-ibm-models` 4.0.3
  (the bump deferred from the second October round).** (Superseded: locked
  at 2.142.1 / ibm-models 4.0.4 since the fourth round, below.) The floor is the
  highest first-patched version across #116 and #118–#131. 2.141.0 was the
  newest release on 2026-10-21, a day old; the next docling release moves a
  bare `uv lock --upgrade`, so re-run the probe when it does.
  - **What else moved:** docling-core, docling-parse, rapidocr, OpenCV and
    torch are unchanged. The lock gains `langcodes` (docling-slim) and
    `python-oxmsg` + `olefile` (`docling-slim[standard]`), and drops
    `jsonlines`. `python-oxmsg` is an Outlook `.msg` reader, i.e. a new
    non-PDF backend, so `_pdf_only_converter_kwargs` (#399; `_converter_kwargs`
    since #400) is now the only
    thing between it and mail. The re-lock also re-scoped many dependency
    markers (`sys_platform != 'emscripten'` and the like); not investigated,
    and `--locked` passes in CI.
  - **The OCR language default is `["iso:en"]` now, and that is the part
    that changes production.** docling >= 2.132 maps an `iso:` value to each
    engine's own code (ocrmac `en-US`, rapidocr `en`) and passes a bare value
    to the engine untouched. Under the old `["en"]`, 2.141's `auto` *skipped
    ocrmac* on the Mac (`OcrLanguageNotSupportedError`, caught, logged at
    INFO) and picked rapidocr — so the deploy would have moved the Mac's
    scanned-PDF OCR from Apple Vision to rapidocr with nothing reporting it.
    The bump's first probe ran under that default and labelled its `auto`
    cells "ocrmac"; they were rapidocr. Closes #398 too: an explicit ocrmac
    accepts `iso:en`. The 2.132, 2.135 and 2.138 docling-slim wheels carry the
    same resolver, so the floor holds. Pinned against real docling
    by `tests/test_ocr_language_default.py` (skips without `[extraction]`, so
    not on CI). **A `config.toml` that sets a bare `extractor_ocr_languages`
    keeps the old behaviour**; the Mac's does not set it, the DGX's is
    unchecked.
  - **Verified by `tests/acceptance/probe_docling_ocr.py`, which is kept in
    the tree now**, because the #397 and #399 probes lived in a scratchpad
    and were gone a session later. It runs a real `DoclingExtractor` over a
    scanned invoice, a scanned table and a native table, under each engine
    named, and prints JSON to diff between a venv on `main` and one on the
    branch. It is deliberately not a `run_*.py`: those are database harnesses
    and must take the session lock (#337).
    - It records what makes two outputs attributable: package versions
      (fixture builders included), platform, which `localmail` tree ran, the
      OCR options production built per engine, and docling's own
      engine-selection log lines (`ocr_selection`) — the line that would have
      shown the ocrmac skip. Versions are read *before* the slow run.
    - **It exits 1 when any cell errored or lacks a token its fixture holds**,
      matched as whole tokens (a dropped `1` is a substring of `12.50`). Two
      venvs failing the same way used to diff clean and exit 0.
    - `tests/test_docling_ocr_probe.py` pins that the scanned fixtures have no
      text layer, that every engine runs every fixture under its own name,
      the exit status, the missing-text check and the versions block, each
      mutation-proven.
  - **Result, `main` (2.118.1) vs branch (2.141.0), on the Mac**, engines
    `auto`, `rapidocr`, `ocrmac`. `ocr_selection` is `Auto OCR model selected
    ocrmac.` on both. All three `auto` cells and both scanned `rapidocr` cells
    are byte-identical. On `main`, every explicit `ocrmac` cell fails (#398)
    and `native_table` under rapidocr loses the Qty column; the branch passes
    all nine. Still unverified on aarch64.
  - **The branch was built in its own worktree and venv, not in the
    deployment tree.** docling is imported lazily per extraction, so syncing
    a new docling into the venv the daemon runs from changes what a *running*
    daemon imports at its next scanned PDF, with no restart — and one that
    already imported docling can end up mixing old modules in memory with
    new submodules from disk.
  - **The rapidocr cap is now conservative, not required.** docling 2.132+
    reads `list_supported_langs` and tolerates rapidocr 3.10, according to
    its own source. It stays: lifting it swaps OpenCV for
    `opencv-python-headless`, which is its own probe. The OpenCV `<5` cap is
    still required: ibm-models 4.0.3's TableFormer still imports cv2, and the
    package declares `<5` only inside its opencv extras, which docling does
    not request.
  - **`_pdf_only_converter_kwargs` (`_converter_kwargs` since #400) is
    untouched**, and its tests pass against
    2.141, both the real-docling refusals and the wiring fakes.
- **`mcp>=1.30.0` (#132) and `fsspec>=2026.6.0` (#117, newly declared) are
  hygiene.**
  - #132 is unbounded session accumulation in *stateful* Streamable HTTP;
    localmail mounts with `stateless_http=True`, which the advisory exempts.
    The lock is held on 1.x deliberately (`-P 'mcp==1.30.0'`): a plain
    upgrade lands on **2.3**.
  - fsspec's template injection needs `ReferenceFileSystem`, which nothing
    here opens.
- **mcp 1.30 announced a default flip that would have locked out every
  bearer agent, and `validate_token_resource=False` is set now.** Unset, it
  behaves as `False` and warns that 3.0 makes it `True` whenever
  `resource_server_url` is set, which localmail always sets. The SDK check
  refuses any token whose `AccessToken.resource` is not the server's, and
  **neither verifier populates it** — not `LocalmailTokenVerifier`, and not
  `access.load_access` even for a resource-bound OAuth token — so `True`
  would refuse every agent, OAuth clients included. Do not set it `True` on
  an AS-only deployment. Explicit `False` is the honest value: on the AS path
  `access.load_access` enforces the RFC 8707 binding itself, NULL meaning
  unrestricted. Since #401 the opaque path goes through it too (it still mints
  no bound tokens, but honours the ones an earlier AS-on run minted). Pinned by `test_build_leaves_token_resource_checks_to_our_verifier`,
  which also asserts the warning stays out. Against `main` (mcp 1.28.1) it
  *prevents* ~90 warnings the bump would add, one per built app; it removes
  none.
- **`rustls >= 0.23.45` in `gui/src-tauri/Cargo.toml`** (#115, TLS 1.3
  handshake messages accepted across encryption levels). It is a **direct**
  dependency of the GUI, the client every `serve` connection uses, so the
  floor is declared in both its `[dependencies]` and `[dev-dependencies]`
  entries; the lock took 0.23.46.
- **`npm audit fix` moved vite 8.0.16 → 8.3.4** and its build-time toolchain.
  It is lock-only, and the launch-editor advisories are dev-server only.
  Dependabot had not raised them, `npm audit` did, so read both.

**The third October 2026 round (Dependabot #136–#167) bumped three and left
Pillow open, by operator decision.** Nothing in it is mail-reachable, measured
rather than argued.

- **Pillow 13.0.0 (29 alerts, 3 CRITICAL) is blocked by fastembed** —
  **resolved by the fourth round, below.** Every
  fastembed release up to 0.9.0, and its `main`, declares `pillow<13`; the fix
  is upstream PR qdrant/fastembed#830. "Nothing else caps it" was **wrong**:
  docling 2.141's whole stack (docling-slim, -core, -parse, -ibm-models) also
  declared `pillow<13`. It went unnoticed because a uv
  `override-dependencies = ["pillow>=13.0.0"]` replaces those requirements
  too, so it resolved cleanly. The override was **rejected**: Pillow 13 is a
  major (with API removals) under docling, torchvision and rapidocr, and the
  exposure did not justify it. When #830 ships, bump fastembed's git `rev`
  and Pillow together, then run the OCR probe on both hosts.
  - **Why waiting is safe:** a scanned PDF is mostly embedded JPEG, and
    docling-parse's default config *does* hand embedded JPEG/JP2 bytes to
    `PIL.Image.open`. So this was measured: a spy on `Image.open` around a real
    `DoclingExtractor` pass over a PDF with a `/DCTDecode` image, under `auto`
    (ocrmac) and `rapidocr`. The embedded JPEG never reached it. pdfium
    decodes it, and the one call is docling re-reading its own temp file of
    the rendered page. A docling upgrade can change that, so re-measure
    before relying on it. The script was not kept.
- **`pypdf>=6.21.1`** (#148, LOW): needs `page.images`, which `_extract_pdf`
  never calls. Verified on **300 real archive PDFs**: `LightweightExtractor`
  output is byte-identical under 6.20.1 and 6.21.2, and the 17 that raise
  raise the same type in both.
- **`certifi>=2026.10.19`** (#138, CRITICAL, newly declared): compromised
  emSign intermediates. The bump removes **one** root, `emSign ECC Root CA -
  G3` (C1, C3 and G1 remain in the bundle; compared old against new). certifi
  is the trust store for httpx and requests only: Google OAuth, model
  downloads, the cloud rewriters.
  - **IMAP is not covered, and it is the connection that carries the
    credentials.** `imap_client.open_connection` passes no `ssl_context`, so
    imapclient calls `ssl.create_default_context()`, which reads the **OS**
    store. Both hosts' stores still hold G3 on 2026-10-22: the Mac's
    `/etc/ssl/cert.pem` names it, and the DGX has
    `/etc/ssl/certs/emSign_ECC_Root_CA_-_G3.pem`. Dependabot cannot see
    that half; it closes with an OS / `ca-certificates` update, not here.
    Re-check both stores after the next OS update.
- **`vitest ^4.1.12`** (#136, #137): dev-only. The lock also moved its
  transitive `chai` 6.2.2 → 6.3.0 and `tinyrainbow` 3.1.1 → 3.2.0. `npm audit`
  is clean after it.
- **The re-lock rewrote nvidia/cuda markers again** (dropping
  `sys_platform == 'linux'`). `uv export --all-extras --all-groups` from the
  two locks differs only in certifi and pypdf, so the rewrite is equivalent.

**The fourth October 2026 round (Dependabot #139–#184) closed Pillow, by moving
fastembed to PyPI and docling to 2.142.1.** fastembed#830 merged on 2026-10-24
and shipped in fastembed 0.9.1.

- **fastembed comes from PyPI again (`>=0.9.1`).** The `[tool.uv.sources]` git
  rev existed only for EmbeddingGemma support (fastembed PR #592), which 0.9.1
  carries. A one-off probe embedded four multilingual documents and a query,
  and reranked them, under both. The full vectors' hashes and the rerank
  scores are **bit-identical** across 0.8.0 (the git rev) and 0.9.1. That is
  what matters here: the stored `halfvec`s are only comparable to new query
  vectors if the model output did not move.
- **`pillow>=13.0.0` is declared in the core dependencies** (#139–#181: 41
  alerts, 5 CRITICAL), for the `transformers` reason. The dev group's floor
  was raised to match.
- **docling had to move, because the 2.141 stack caps Pillow below 13.** The
  first docling to lift that is 2.142, which `pillow>=13.0.0` makes the
  effective floor. The lock holds **2.142.1**
  (`-P 'docling==2.142.1' -P 'docling-slim==2.142.1'`), and `pyproject.toml`
  caps `docling<2.143`:
  - **2.143.x and 2.144.0 regress the OCR probe.** `native_table` under
    rapidocr comes back with the Qty column empty (`3` and `1` missing),
    deterministically. Bisected: Pillow 12 vs 13, docling-parse 7.22 vs 7.24
    and ibm-models 4.0.3 vs 4.0.4 make no difference; docling 2.142.x passes
    and 2.143.1 fails with everything else held. The cap is what stops a
    bare `uv lock --upgrade` landing there; a `-P` pin alone does not survive
    one. Lift it only with a passing probe on both hosts.
  - **It is not a production path today.** `DoclingExtractor` only sees PDFs
    the lightweight path found no text in, and `native_table` has a text
    layer. The scanned fixtures pass on every version. It is still the probe
    failing, under the engine the DGX uses, so it decides the lock.
  - **Result on the Mac, `main` vs branch:** all nine cells (three fixtures ×
    `auto`, `rapidocr`, `ocrmac`) byte-identical, `ocr_selection` unchanged
    (`ocrmac`), exit 0.
  - **Result on the DGX (aarch64), `main` vs branch:** all six cells (`auto`,
    which selects rapidocr there, and `rapidocr`) byte-identical, exit 0;
    the embedding probe and the JPEG spy agree with the Mac. Run from a
    throwaway worktree with its own venv, so the daemon's venv never saw it.
- **The embedded-JPEG measurement was re-run, as the third round required.**
  A spy on `PIL.Image.open` around a real `DoclingExtractor` pass over a PDF
  with a bare `/DCTDecode` image (asserted, so a fixture that lost its JPEG
  fails instead of passing vacuously): **0** calls with JPEG bytes on
  2.141.0 and on 2.142.1, under `auto` and `rapidocr`, on both hosts.
  2.142.1 also stopped re-reading its own rendered PNG, the one call 2.141
  made. Not kept.
- **`filelock>=4.2.1`** (#182 HIGH, #183/#184 LOW, newly declared; locked
  4.2.4) and **`setuptools>=84.1.0`** (#179 LOW, in `[extraction]` beside
  torch, which pulls it in) are hygiene: `ReadWriteLock`/`SoftFileLock` and
  Windows-only paths respectively.
- **Dependabot #115 (rustls) is stale, not open.** It still reports
  `= 0.23.40`, while `gui/src-tauri/Cargo.lock` has held 0.23.46 since the
  second round. Dismiss it; do not chase it.

**The November 2026 round (Dependabot #186–#196, 11 HIGH) raised pypdf and
declared pyasn1.** The re-lock moved exactly those two packages.

- **`pypdf>=6.21.4`** (#186, #191–#196): page tree, dictionary cloning, page
  labels, strict-mode exceptions, encrypted files, cross-reference streams and
  the xref trailer search. Mail-reachable, the #66–#69 family. Verified the
  third round's way: `LightweightExtractor` over **300 archive PDFs** is
  byte-identical under 6.21.2 and 6.21.4 (284 extract, the same 16 raise
  `ExtractorError`), each venv in its own worktree.
- **`pyasn1>=0.6.5`** (#187–#190, newly declared): hygiene, and more so than
  argued. It arrives via google-auth → pyasn1-modules, and its only importer,
  `google/auth/crypt/_python_rsa.py`, cannot import here because `rsa` is not
  in the lock. Loading the OAuth flow modules leaves `pyasn1` out of
  `sys.modules`.

**The second November round (Dependabot #197–#200) raised two floors, both
hygiene.**

- **`oauthlib>=4.0.1`** (#197, HIGH): the device-flow bearer leak is in the
  *server* endpoints, and localmail is only an OAuth client. The re-lock moved
  oauthlib alone. The `InstalledAppFlow` consent URL is byte-identical under
  4.0.0 and 4.0.1, and the 196 OAuth tests pass.
- **`rustls >= 0.23.46`** in `gui/src-tauri/Cargo.toml` (#198–#200). The lock
  already held 0.23.46, so the floor only records it; the alerts are stale
  like #115. None is reachable anyway: the GUI enables `ring`/`std`/`tls12`
  only (no `brotli`, no post-quantum key exchange), and its code never
  Debug-formats a TLS session.
- **The four rustls alerts (#115, #198–#200) were dismissed** during the
  third November round (below) as stale (`inaccurate`), naming the lock's
  0.23.46.

**The third November round (Dependabot #201–#209, four HIGH) declared
`mail-parser>=4.6.3` and `soupsieve>=4.0.0` in `[extraction]`, both
hygiene.** The re-lock moved exactly those two (4.3.0 → 4.11.0, 2.9.1 →
4.1.3, two soupsieve majors).

- **Both arrive only through `docling-slim[standard]`**: mail-parser is its
  EML backend, soupsieve sits under beautifulsoup4 for its HTML backends
  (`uv tree --frozen --invert`). `src/` imports neither, and
  `_converter_kwargs` refuses every non-PDF format (#399), so no mail reaches
  either. Declared for the `transformers` reason: no floor, and the lock sat
  inside every range.
- **Verified**: docling's `html_backend` and `email_backend` still import, a
  bs4 `.select()` works under soupsieve 4, the 85 extraction/docling tests
  pass, and the OCR probe (`auto`, `rapidocr`, `ocrmac`, on the Mac) is
  byte-identical to `main` in all nine cells, exit 0, `ocr_selection`
  `ocrmac` on both. The DGX was not probed: neither package is on the PDF
  path, so there is nothing aarch64-specific to see.

**The December 2026 round (Dependabot #210–#247) raised three floors and one
crate; pypdf is the mail-reachable one, and it is a major.** The re-lock moved
exactly `pypdf` 6.21.4 → 7.4.2, `filelock` 4.2.4 → 4.7.0 and `sqlparse`
0.6.0 → 0.6.1. Run on the DGX, so every measurement below is aarch64.

- **`pypdf>=7.2.0`** (#246, HIGH, memory exhaustion through crafted CMap
  entries). Text extraction loads a font's CMap, so an emailed PDF reaches it.
  **Not byte-identical this time**, measured over every PDF in the DGX
  archive, 6.21.4 against 7.4.2. The set is 4,003 blobs: the 3,514 typed
  `application/pdf` and the 489 others that carry a page count (420 of them
  PDFs under another type):
  - 2,030 byte-identical, 207 raise the same error under both.
  - 1,759 differ **only in whitespace**: the non-whitespace characters are the
    same, in the same order. On a 230-PDF sample the moves are repairs:
    `word ,` → `word,`, `non -refundable` → `non-refundable`, split words
    rejoined, `SupportSoftware` → `Support Software`. The change arrives
    between 7.0.0 and 7.2.0 (on a 40-PDF sample 4 differ at 7.0.0, 39 at
    7.2.0), so no release fixes #246 without it.
  - 1 differs in characters: control bytes (`\x10`, `\x11`) now decode as
    the parentheses they stood for.
  - **6 that extracted now raise**: `The filter name /Fl is deprecated and has
    been removed in pypdf 7.0.0`. All six are one sender's invoices. They fall
    to the docling fallback (`_process_blob` step 4a), which extracts each
    (3.5–18.6 s, run for real). Without `[extraction]` they would be
    `failed_extractions` rows under `lightweight`.
  - **Stored text is not re-extracted**, so nothing already in
    `attachment_text` changes; only PDFs extracted after the deploy get the
    new spacing. The hyphen repair matters for keyword search (#475): a code
    split as `QX7 -KLM` does not match `QX7-KLM`.
  - The `fontTools is required` log line is not new (164 PDFs logged it under
    6.21.4, 42 under 7.4.2); nothing was added for it.
  - The probe was a scratch script and is not kept: it needs a real archive.
- **`filelock>=4.3.0`** (#211–#240, 30 alerts) and **`sqlparse>=0.6.1`**
  (#247, PHP output filter) are hygiene. `_split_statements` over all 37
  migrations is byte-identical under 0.6.1. The OCR probe (`auto`, which
  selects rapidocr here, and `rapidocr`) is byte-identical in all six cells.
- **`cookie` 0.18.1 → 0.18.3** in `gui/src-tauri/Cargo.lock` (#210). It
  arrives through tauri, so there is no floor to declare. The advisory needs
  private cookies in a process that forks; the GUI uses neither. **Not built
  here**: the DGX has no webkit/gtk dev libraries, so CI's cargo jobs are the
  check.
- **`uv.lock` was written by uv 0.14.0, run as `uv tool run uv@latest
  lock`.** The DGX's uv 0.11.32 rewrites the lock's `revision = 5` as `3`;
  nothing else differed, but do not let an older uv restamp it.
- **Left open, each for a reason:**
  - **#243 (transformers < 5.25.0, HIGH) is blocked by the docling cap.**
    transformers 5.25 needs `huggingface-hub>=2.4`; docling up to 2.142.1
    requires `<2`. Lifting the cap was probed in a throwaway venv: docling
    2.159.2 (with ibm-models 4.0.6, docling-parse 7.29.1, transformers 5.27.1,
    hub 2.8.0, fastembed 0.10.0) **still drops the Qty cell** of
    `native_table`, under `auto` and `rapidocr`. The scanned fixtures pass.
    The cap stays. Embeddings under that stack are bit-identical to today's.
    The advisory is in `transformers serve`, which nothing here runs.
  - **#71 (accelerate) is not fixed by a newer release.** 1.15.0 and 1.16.0
    exist and are outside the advisory's `<= 1.14.0`, but 1.16.0's
    `load_checkpoint_in_model` still joins `weight_map` entries onto the
    checkpoint folder unchecked (read in the installed source). Bumping it
    would close the alert and fix nothing, so it was tried and taken back out.
  - **#245 (Pillow <= 13.0.0)** has no fixed release. It needs `ImageMath`
    division on a crafted TIFF; `grep -rn ImageMath src/` is empty.
  - **#242 (vite, dev server)** needs `npm audit fix`; the DGX has no Node.
    (**Done in #486**, see the npm round below; the DGX has Node since.)
  - **#115 and #198–#200 (rustls) are open again** although the lock still
    holds 0.23.46 and they were dismissed in November. Stale; not chased.

**The npm round in #486 (Dependabot #242) cleared `npm audit` in `gui/`, and
one of its three bumps is a major.**

- **`npm audit fix`, lock only:** vite 8.3.4 → 8.4.6 (the network-exposed dev
  server, rated critical; dev-server only) with rolldown 1.2.14 → 1.6.0, and
  ws 8.21.0 → 8.23.4.
- **`jsdom ^31.3.0`** (was `^25`), for parse5 8.1.1. `npm audit fix` will not
  cross a major, so this one is declared. It is the vitest environment and
  never ships.
  - **jsdom 31 has its own `URL.createObjectURL`, and it refuses the Blob the
    components build.** Under vitest the `Blob` global is Node's, and jsdom's
    function accepts only its own (`Cannot read properties of undefined
    (reading '_buffer')`). `AttachmentPreviewModal.test.ts` stubbed it only
    when missing, so four tests failed; it stubs it always now.
  - **It needs Node `^22.22.2`, `^24.15.0` or `>=26`.** CI installs 22; check
    the Mac's Node before running the GUI tests there.
- **The DGX can run every GUI check since this round:** Node 22.24.0 under
  `~/.local`, and the webkit/gtk development libraries. `npm run check`,
  `npm test`, `cargo test --locked` and `cargo clippy --all-targets` all run
  there.

**Acceptance eval harness**: `tests/acceptance/run_recall_eval.py` seeds the
synthetic multilingual corpus, runs the embed worker, and reports recall@K +
MRR@K per language. Phase-1 gates: recall@20 >= 80% and MRR@20 >= 0.5 for
de/en/es/ja. Norwegian is reported but not gated. Requires the fastembed model
`google/embeddinggemma-300m` to be in the local fastembed cache (downloaded
on first invocation, ~250 MB).

**RRF sweep harness**: `tests/acceptance/run_rrf_k_sweep.py` (added for #35)
seeds the chosen corpus + drains the workers exactly once, then re-runs the
query suite for each candidate `rrf_k` against the same chunk pool — only
fusion varies between sweeps. Use `--corpus {multilingual,attachment}`,
`--rrf-ks`, `--candidates-per-arm`. The #35 measurement showed that both
synthetic corpora are insensitive to `rrf_k` across [1, 1000] — fusion is
dominated by a single arm — so the default `rrf_k=60` is fine until
production data or an adversarial corpus exposes the bias hypothesised in
#35.

**Chunk-insert benchmark (#5, closed not-fixed)**:
`tests/acceptance/run_chunk_insert_bench.py` seeds N multi-chunk messages and
times the chunking loop's per-chunk `cur.execute` (production) against a batched
`cur.executemany` candidate, both inside the same per-message SAVEPOINT. #5
hypothesised that row-by-row chunk INSERTs were a backfill bottleneck. The
measurement (localhost Postgres, 1500 msgs × ~12 chunks) showed the loop is
**tokenization-bound** — ~880 chunks/s regardless of INSERT strategy, because
`chunk_message` spends its time in tiktoken `encode`, not INSERT round-trips. On
localhost `executemany` is ~4% *slower* (per-call batching overhead with no
round-trip latency to amortise). localmail is **single-host**, so Postgres is
always local — the remote-DB scenario where `executemany` would win never
applies. The production loop **stays row-by-row**; #5 is closed on this evidence.
Per-message poison isolation at the INSERT layer is pinned by
`test_embed_worker.py::test_insert_failure_isolates_poison_message_per_savepoint`
(NUL-byte chunk text → INSERT rejected → only that message rolls back).

## GUI server (Phase 1 of GUI)

Network-reachable HTTPS API exposing the same functionality as the search
subsystem, plus account/folder/message/attachment read paths and bearer-token
auth. See [docs/superpowers/specs/2026-05-17-localmail-gui-design.md](docs/superpowers/specs/2026-05-17-localmail-gui-design.md)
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
  See [docs/superpowers/specs/2026-05-18-per-user-account-acl-design.md](docs/superpowers/specs/2026-05-18-per-user-account-acl-design.md).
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
  [docs/superpowers/specs/2026-05-21-trust-proxy-headers-design.md](docs/superpowers/specs/2026-05-21-trust-proxy-headers-design.md).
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
    [src/localmail/api/revocation_sql.py](src/localmail/api/revocation_sql.py)`::credential_valid_sql(user=, credential=)`,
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
  [docs/superpowers/specs/2026-08-24-admin-api-keys-design.md](docs/superpowers/specs/2026-08-24-admin-api-keys-design.md).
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
    [src/localmail/api/login_eligible_sql.py](src/localmail/api/login_eligible_sql.py)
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
  [`src/localmail/api/admin/accounts.py`](src/localmail/api/admin/accounts.py)
  exposes `list_accounts`, `get_account`, `create_account`,
  `update_account`, `delete_account` (cascade-or-refuse: refuses when
  messages exist unless `force=True`), `store_password`,
  `clear_secret`, and `probe_connection` (renamed from `test_connection`
  to avoid pytest auto-collection). The web OAuth flow for Gmail accounts
  lives in
  [`src/localmail/api/admin/oauth.py`](src/localmail/api/admin/oauth.py)
  — `start_oauth` returns a Google consent URL and writes a stateless
  HMAC-signed state token via
  [`src/localmail/api/admin/oauth_state.py`](src/localmail/api/admin/oauth_state.py)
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
  [tests/test_session_cookie_scope.py](tests/test_session_cookie_scope.py),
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
  [`serve/admin/accounts_panel_router.py`](src/localmail/serve/admin/accounts_panel_router.py)
  (~330 lines) + pure form logic
  [`serve/admin/account_forms.py`](src/localmail/serve/admin/account_forms.py)
  (unit-tested in isolation via `tests/test_account_forms.py`). Templates under
  `serve/admin/templates/accounts/` (`list.html`, `form.html`,
  `_form_fields.html`, `_row.html`, `_test_result.html`, `_secret_status.html`,
  `_delete_confirm.html`);
  auth-method field toggle in the served static file
  [`serve/admin/static/accounts-panel.js`](src/localmail/serve/admin/static/accounts-panel.js)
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
  [`src/localmail/api/admin/users.py`](src/localmail/api/admin/users.py):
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
  [`serve/admin/user_forms.py`](src/localmail/serve/admin/user_forms.py)
  (unit-tested in `tests/test_user_forms.py`). Method-bound CSRF throughout (a
  PATCH token can't replay on DELETE). **No new migration** — reuses
  `is_admin`/`disabled_at`/`sessions_invalidated_at` + `user_accounts` (0016).
  Closes the `/admin/users` 404.
- **Imports admin screens (Sub-plan 2A.5, shipped):** server-rendered HTMX
  screens at `/admin/imports` + a JSON `/v1/admin/imports` router, sharing the
  service layer
  [`src/localmail/api/admin/imports.py`](src/localmail/api/admin/imports.py):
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
  [src/localmail/serve/daemon_supervisor.py](src/localmail/serve/daemon_supervisor.py):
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
  ([src/localmail/serve/daemon_control_socket.py](src/localmail/serve/daemon_control_socket.py))
  is newline-delimited JSON over a Unix socket at
  `${runtime_dir}/localmail-supervisor.sock` (mode 0600): `handle_control_request`
  is a pure dispatcher (supervisor in, dict out, never raises),
  `ControlSocketServer` wraps it with an accept loop, `send_control_request` is
  the client half the CLI uses. `create_app` builds the supervisor on
  `app.state.daemon_supervisor` (real when `supervise_daemon`, stub otherwise)
  **side-effect-free** — the child spawns only on an explicit `start()`, and the
  control socket binds only in the lifespan when `enable_control_socket=True`
  (the `serve` CLI path), so TestClient apps never bind a shared socket. HTTP
  routes ([src/localmail/serve/admin/daemon_router.py](src/localmail/serve/admin/daemon_router.py),
  admin-gated, method-bound CSRF): `GET /v1/admin/daemon` fuses supervisor
  process state + `daemon_heartbeats` + recent log (`supervise_daemon_externally`
  derives from the supervisor's own `state == external`, not config, so a
  swapped stub reports correctly); `POST /v1/admin/daemon/{start,stop,restart}`
  (Plane B; 409 on the external stub); `POST /v1/admin/daemon/reload` and `POST
  /v1/admin/accounts/{id}/restart-sync` (Plane A → `enqueue_command` reusing 2B.3,
  not re-implemented; restart-sync 404s an unknown account before enqueue). CLI
  ([src/localmail/daemon_cli.py](src/localmail/daemon_cli.py), registered via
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
  ([src/localmail/serve/admin/daemon_panel_router.py](src/localmail/serve/admin/daemon_panel_router.py),
  mounted at `/admin`): a full page + a self-polling HTMX partial at
  `/admin/_partials/daemon-status` (the `#daemon-status` div re-carries its
  `hx-get`/`hx-trigger="every {{DAEMON_PANEL_POLL_SECONDS}}s"` after each
  `outerHTML` swap). Status table is red past `heartbeat_stale_seconds` (server
  `stale` flag, no client clock); lifecycle buttons are **disabled when
  `supervise_daemon_externally`**; Plane-A reload + per-account restart-sync
  buttons stay enabled. Each mutating control carries its own **method-bound**
  CSRF token via the reusable
  [serve/admin/csrf.py](src/localmail/serve/admin/csrf.py)`::csrf_token_context`
  helper (returns `csrf_token_for` legacy single-arg + `csrf_token_for_method`
  — the latter is the shared #125 mint, consumed by the account screens in 2A.3).
  Restart-sync buttons are deduped per account (idle+poll workers share one).
  The `/v1/admin/*` endpoints stay pure machine-JSON (no HTMX content
  negotiation); the panel polls the dedicated HTML partial. **No new migration.**
  **2B.5 follow-ups resolved (#148, #149):** the panel's mutating buttons use
  `hx-swap="none"`, so a rejected control (busy-guard **409**, CSRF **400**)
  used to look inert; the served static
  [admin/static/daemon-panel.js](src/localmail/serve/admin/static/daemon-panel.js)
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
    The new [src/localmail/shutdown_budget.py](src/localmail/shutdown_budget.py)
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
  [`src/localmail/api/range_requests.py`](src/localmail/api/range_requests.py)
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
  in [`src/localmail/serve/routes/attachments.py`](src/localmail/serve/routes/attachments.py)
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
  [`src/localmail/api/conditional.py`](src/localmail/api/conditional.py)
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
  [`test_serve_attachments_conditional.py::test_304_does_not_call_open_attachment_bytes_or_filename`](tests/test_serve_attachments_conditional.py)
  (spy-on-imports asserts zero invocations) and
  [`test_304_acl_denied_returns_404_not_304`](tests/test_serve_attachments_conditional.py)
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
  [`test_200_runs_exactly_one_acl_check`](tests/test_serve_attachments_conditional.py).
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
  rule is the pure [src/localmail/header_block.py](src/localmail/header_block.py):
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
  [docs/superpowers/specs/2026-09-17-message-attachment-index-design.md](docs/superpowers/specs/2026-09-17-message-attachment-index-design.md).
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
    [src/localmail/text_window.py](src/localmail/text_window.py), on both text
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
  [docs/superpowers/specs/2026-09-19-search-hit-projection-design.md](docs/superpowers/specs/2026-09-19-search-hit-projection-design.md).
  `POST /v1/search` takes `fields` (each hit gets exactly the named keys) and
  `snippet_chars` (window width, `1..search.snippet_max_chars`, default cap
  1000). `api_minor` is **3**. The rules are the pure
  [src/localmail/api/search_projection.py](src/localmail/api/search_projection.py).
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
    [src/localmail/search/snippet_width.py](src/localmail/search/snippet_width.py)`::snippet_width_error`,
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
      [tests/_snippet_width_rules.py](tests/_snippet_width_rules.py)`::snippet_width_duplication_error`,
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
    transport.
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
      [src/localmail/api/search_cursor.py](src/localmail/api/search_cursor.py)`::resolve_cursor_plan`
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
        [src/localmail/search/sort_axes.py](src/localmail/search/sort_axes.py),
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
        [gui/src/lib/search_paging.ts](gui/src/lib/search_paging.ts) —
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
    [docs/superpowers/specs/2026-08-24-search-sort-order-design.md](docs/superpowers/specs/2026-08-24-search-sort-order-design.md);
    plan:
    [docs/superpowers/plans/2026-08-24-search-sort-order.md](docs/superpowers/plans/2026-08-24-search-sort-order.md).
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
          [src/localmail/search/date_keyset.py](src/localmail/search/date_keyset.py)**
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
          to [src/localmail/search/sort_axes.py](src/localmail/search/sort_axes.py),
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
            [src/localmail/search/keyset_walk.py](src/localmail/search/keyset_walk.py)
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
          [src/localmail/search/sort_axes.py](src/localmail/search/sort_axes.py)**,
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
      [src/localmail/search/argument_errors.py](src/localmail/search/argument_errors.py)`::SearchArgumentRefused`;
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
        pure [tests/_search_family_rules.py](tests/_search_family_rules.py),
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
          ([tests/test_searcher_guards_precede_io.py](tests/test_searcher_guards_precede_io.py))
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
        [src/localmail/search/relevance_order.py](src/localmail/search/relevance_order.py)`::relevance_key`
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
        [src/localmail/search/relevance_order.py](src/localmail/search/relevance_order.py)`::finite_scores`,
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
        [tests/_rerank_wiring_rules.py](tests/_rerank_wiring_rules.py)`::rerank_wiring_error`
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
    rule is [src/localmail/search/attachment_names.py](src/localmail/search/attachment_names.py),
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
    lower(%s))`, so `_`/`%` are literal (unlike the `ILIKE` substring
    filters beside it). The rule is `attachment_names.NAME_CONTAINS_SQL`,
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
  [docs/superpowers/specs/2026-12-26-attachment-keyword-search-design.md](docs/superpowers/specs/2026-12-26-attachment-keyword-search-design.md);
  plan:
  [docs/superpowers/plans/2026-12-26-attachment-keyword-search.md](docs/superpowers/plans/2026-12-26-attachment-keyword-search.md).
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
    [src/localmail/search/attachment_text_match.py](src/localmail/search/attachment_text_match.py)**,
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
    [src/localmail/search/retrieval_plan.py](src/localmail/search/retrieval_plan.py),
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
  green. Now [src/localmail/api/search_response.py](src/localmail/api/search_response.py)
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
  [docs/superpowers/specs/2026-09-14-search-request-honesty-design.md](docs/superpowers/specs/2026-09-14-search-request-honesty-design.md);
  plan: [docs/superpowers/plans/2026-09-14-search-request-honesty.md](docs/superpowers/plans/2026-09-14-search-request-honesty.md).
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
    [src/localmail/related_parts.py](src/localmail/related_parts.py)`::nested_related_parts`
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
      ([src/localmail/nested_backfill.py](src/localmail/nested_backfill.py))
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
      [src/localmail/cli_search_query.py](src/localmail/cli_search_query.py)`::compose_cli_query`;
      every string flag value (`--account`, `--folder` and `--label`
      included, which were emitted unquoted or unstripped) goes through
      `search/query.py::quoted_filter_value`, the stripping rule
      `api.search._quote_value` now delegates to, so the two composers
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
    `account:`/`folder:`/`attachment_name:` stays free text, because
    `subject: meeting` and `reply to: bob` are ordinary queries. Pinned by
    `tests/test_query_operator_values.py`.
  - **Unknown keys:** unknown filter keys (`filter_key_error`, inside
    `build_query_string`) and unknown top-level fields (the route, via
    `extra: "allow"` + `model_extra`) are a 400 problem+json naming the key.
    `forbid` was not used: FastAPI answered it with a 422 whose `detail` is
    an array, not problem+json.
  - **Every schema error on `/v1/search` is a problem+json 400 (#370, #389).**
    The search router's `route_class` is
    [src/localmail/serve/request_validation.py](src/localmail/serve/request_validation.py)`::ProblemJsonValidationRoute`,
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
      hook, so "refused" is an HTTP property today.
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
      - A `from`/`to`/`subject` value that is empty once `_quote_value`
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
    [src/localmail/search/sender_identity.py](src/localmail/search/sender_identity.py):**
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
      host; a non-zero count means an account sends under an address other
      than its stored one (an alias), which the rule cannot know.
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
  - **`-from_me:true` is free text, not `from_me:false`**, like
    `-has:attachment`: a negated operator is not an operator. That is
    #496, which stays open.
  - **39 mutations, each caught** (three needed a new test: unresolved
    addresses read as nobody, the MCP tool's lax boolean, and the regex's
    dot). **A mutation run whose database is gone reports every mutation as
    surviving or, worse, as caught by nothing**: the database tests skip.
    The harness now refuses a run that skipped anything.

## MCP server (search Phase 3)

Remote, multi-user MCP server exposing the archive's read surface to AI
agents. Mounted into the existing `serve` FastAPI app at `/mcp` over
**Streamable HTTP** — no new listener; TLS and the `--no-tls`/`--bind
127.0.0.1` rules inherit from `serve` unchanged. Endpoint URL:
`https://<host>:<port>/mcp`. Operator/agent guide:
[docs/mcp-usage.md](docs/mcp-usage.md). No new migration (reuses
`api_users` / `api_tokens` / `user_accounts`).

- **Auth = opaque bearer reusing `api_tokens`.** `LocalmailTokenVerifier`
  ([src/localmail/mcp/auth.py](src/localmail/mcp/auth.py)) wraps the existing
  `api.auth.verify_token` and carries the user id in `AccessToken.subject`. The
  sync DB lookup is offloaded via `anyio.to_thread.run_sync` so the verifier
  never blocks the event loop. Agents get a token from `POST /v1/auth/login`
  (refresh: `/v1/auth/refresh`) and pass `Authorization: Bearer <token>` to
  `/mcp` — there is **no** OAuth authorization-server flow; clients configure the
  token directly.
- **Five ACL-scoped read tools** in
  [src/localmail/mcp/{server,tools,auth}.py](src/localmail/mcp/server.py), each
  calling `localmail.api` accessors directly (no HTTP hop, **no `wire.py`** — the
  api/ layer already returns the wire-shaped dicts, so HTTP routes and MCP tools
  share that serialization). Per-user ACL applies to every tool (results scoped
  to the token user's granted accounts).
  - `search(query="", sort=None|"rank"|"date", sort_order, limit, cursor,
    account_ids, folder_ids, date_from, date_to, from_addr, to, subject,
    has_attachment, lang, from_me, smart)` — `query` optional and nullable (#364);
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
- **Wiring**: `FastMCP(token_verifier=…, auth=AuthSettings(issuer_url,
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
  [src/localmail/mcp/discovery.py](src/localmail/mcp/discovery.py) holds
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
  [docs/superpowers/specs/2026-06-10-mcp-protected-resource-discovery-design.md](docs/superpowers/specs/2026-06-10-mcp-protected-resource-discovery-design.md).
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
  [docs/superpowers/specs/2026-06-15-mcp-oauth-authorization-server-design.md](docs/superpowers/specs/2026-06-15-mcp-oauth-authorization-server-design.md).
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
  [docs/superpowers/specs/2026-06-16-oauth-refresh-token-family-revocation-design.md](docs/superpowers/specs/2026-06-16-oauth-refresh-token-family-revocation-design.md).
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
  [docs/superpowers/specs/2026-06-16-access-token-family-containment-design.md](docs/superpowers/specs/2026-06-16-access-token-family-containment-design.md).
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
- **Integration test** [tests/test_mcp_integration.py](tests/test_mcp_integration.py):
  runs uvicorn in a thread + a real `mcp` client over Streamable HTTP, asserting
  the 5-tool list + ACL scoping (marked `integration`, skipped if the `mcp`
  client isn't installed).

## Desktop GUI admin mode (`gui/`, phases 2+3+4 shipped)

The Tauri 2 + Svelte 5 client gained an operator/admin mode gated on
`is_admin`. Design:
[docs/superpowers/specs/2026-07-23-admin-mode-tauri-gui-design.md](docs/superpowers/specs/2026-07-23-admin-mode-tauri-gui-design.md);
phase 1 (backend bearer auth) shipped in PR #203, phases 2+3 (frontend shell
+ Accounts panel) in the plan
[docs/superpowers/plans/2026-07-24-admin-mode-gui-phase2-3.md](docs/superpowers/plans/2026-07-24-admin-mode-gui-phase2-3.md),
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
  [gui/src-tauri/src/commands/admin/daemon.rs](gui/src-tauri/src/commands/admin/daemon.rs)
  (`daemon_tests.rs` split out) — `get_admin_daemon` (GET), `lifecycle_admin_daemon`
  (POST `/daemon/{start,stop,restart}`, decodes the **202** transitional status),
  `reload_admin_daemon` + `restart_account_sync` (POST, decode `{command_id}`).
  TS wrapper [gui/src/lib/api/admin_daemon.ts](gui/src/lib/api/admin_daemon.ts).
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
  [gui/src/lib/daemon_view.ts](gui/src/lib/daemon_view.ts)`::restartSyncAccountIds`.
  **CI-trap note:** any admin panel that fetches on mount MUST be stubbed in
  `AdminView.test.ts` **and** `MainView.test.ts` (both mount the overlay) or an
  unhandled promise rejection leaks while vitest still reports "passed" (the
  bug PR #205 caught post-push).
- **Rust proxies** live in
  [gui/src-tauri/src/commands/admin/accounts.rs](gui/src-tauri/src/commands/admin/accounts.rs)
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
    test. [tests/_html_sink_rules.py](tests/_html_sink_rules.py)`::html_sink_error`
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
  [gui/src-tauri/src/http/body.rs](gui/src-tauri/src/http/body.rs)`::read_capped`,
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
    [gui/src-tauri/src/save_file.rs](gui/src-tauri/src/save_file.rs)`::write_replacing`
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
  Latest is `0040_attachment_chunks_fts.sql`; next free slot `0041_*.sql`.
  (2B.4 and 2B.5 added no migration — the supervisor, routes, CLI, and admin
  panel are stateless and reuse `0023_daemon_heartbeats.sql` +
  `0024_daemon_commands.sql`.)

## Testing notes

- `LOCALMAIL_TEST_DSN` defaults to the **`localmail_test`** database, not the
  live `localmail` one. This is intentional and important — running pytest
  must not touch live archives.
- **One pytest session at a time per test database, enforced (#335, #329).**
  `db_conn` opens every test with `TRUNCATE … RESTART IDENTITY CASCADE` over
  every data table, so two pytest processes on one database delete each
  other's seeded rows and seed rows into each other's queries. Nothing errors
  — the truncate *succeeds* — so it surfaces as impossible archive states
  ("48 rows where 9 were seeded"), mid-insert reads, and tests that pass alone
  and fail in company, all of which read as product bugs. The `db_session_lock`
  fixture holds a **session-level Postgres advisory lock** keyed on the
  database name; `db_dsn` requests it, so `apply_migrations` cannot run before
  the lock is held and two sessions cannot race the migration runner either.
  That ordering is a **fixture-graph dependency, not a statement order**, and
  is pinned as such — a line-order pin inside one function reads as though it
  covers this and is undone by any refactor that splits them. Rules:
  [tests/_db_session_lock.py](tests/_db_session_lock.py).
  - **#335 named the wrong mechanism, and the correction is the point.** It
    attributed this to `TRUNCATE` *blocking* on a connection left open by a
    previous test's `open_pool`. Measured against that: with a `lock_timeout`
    armed on the truncate, three full-suite runs and seven targeted runs
    recorded **zero** blocked truncates, while one concurrent pytest process
    reproduced the exact tests the issue names on the first attempt. A second
    session explains every symptom the issue lists; a lingering pool explains
    none of them. Note the issue *does* carry a real `DeadlockDetected`
    traceback, so contention is not impossible — it simply did not reproduce
    across those ten instrumented runs, and it is not what #329 was. Do not
    reach for a truncate-side fix without first reproducing one; the
    instrumentation was temporary and is not in the tree.
  - **A second session waits, then fails by name** — as a single
    `pytest.exit` line, not a raise: a session fixture that raises reports one
    ERROR block per dependent test, ~850 lines for a single file against a
    suite of ~1000 DB tests, which buries the one sentence saying what to do.
    `DEFAULT_LOCK_TIMEOUT_S` is the literal 600 s (a full suite is ~3 min
    here); `resolve_lock_timeout_s` applies the
    `LOCALMAIL_TEST_DB_LOCK_TIMEOUT_S` override **per call, not at import** —
    read at import, a typo was a bare `ValueError` that failed collection of
    the whole suite, including the ~2000 tests that never touch a database.
    The two are kept apart so the test pinning "long enough for a full suite"
    asserts the constant; asserting the resolved value turns the documented
    override into a red suite. The wait is announced once through
    pytest's terminal reporter — fixture-setup output is captured, so a plain
    `print` would be invisible for exactly as long as the wait lasts, which is
    the window where silence reads as a hung run.
  - **An advisory lock, not a row in a table**, because it dies with its
    backend: a run killed with SIGKILL releases it instead of wedging every
    later run. **Keyed per database**, so a session pointed at its own DSN
    never blocks on the shared one — the escape hatch for anyone who genuinely
    wants two suites at once.
  - **That same property is the guard's own failure mode, so it is re-checked
    rather than trusted.** The lock rides the most idle connection in the
    suite — open for the whole run with no traffic — which is the first thing
    a Postgres restart, an `idle_session_timeout`, a failover or a reaped TCP
    flow takes out. The lock then dies with that backend, a second session
    acquires freely, and **nothing notices**: psycopg does not see a dead
    backend until the connection is used, so `conn.closed` still reads `False`
    and even `close()` returns clean. `db_conn` therefore calls
    `verify_still_held` immediately **before** its `TRUNCATE` — guarding the
    destructive act itself, which bounds the damage to one test — and that
    ordering is pinned structurally. The check asks `pg_locks`, **not** whether
    the connection is alive: a pooler issuing `DISCARD ALL` releases every
    advisory lock while the socket survives, and a liveness ping would call
    that healthy.
  - **Postgres already scopes advisory locks per database** (`pg_locks` keys
    them by database OID), so the per-database key is defence in depth and is
    what keeps `busy_message` honest about *which* database is contended — it
    is **not** what provides the isolation. Three comments claimed otherwise
    and were wrong; the refutation is one query (`pg_try_advisory_lock(K)`
    succeeds concurrently in two databases). It matters because a shared probe
    database *does* collide: the exclusion tests below create their own.
  - **`database_name` defers to libpq** (`psycopg.conninfo.conninfo_to_dict`),
    never to `urlsplit`. `LOCALMAIL_TEST_DSN` may legitimately carry the
    keyword/value form (`host=… dbname=…`), which `urlsplit` returns *whole*
    as the "database name" with no error — so two sessions spelling one
    database differently derived two keys, both acquired, and the guard
    excluded nothing. That is the same silent failure the blake2b rule below
    exists to prevent, one function earlier; it also put `password=…` into
    `busy_message`, which is printed to the terminal and into CI logs.
  - **The key is a blake2b digest, never `hash()`.** `hash()` is salted per
    process, so two sessions would derive different keys, both acquire, and
    the guard would exclude nothing while every unit test still passed. That
    is the one way this fails silently, so it is pinned **across processes**
    (`test_the_key_is_stable_ACROSS_processes` spawns a subprocess) — the
    same-process assertion beside it is satisfied by the broken version.
  - **The exclusion tests create their own scratch database**, because the
    live session holds `localmail_test`'s lock for the whole run — that is the
    fix — so a test cannot acquire that key to prove anything. It must be
    one no other suite uses (see the next bullet for its name): a
    fixed probe database means every concurrent suite contends on one key, so
    the test file for the concurrency guard would itself break the escape
    hatch the guard documents. Measured against the shared `postgres` it used
    to use: two suites, **6 failures apiece**. `CREATE DATABASE` needs only
    `CREATEDB`, which the test role has — and notably *not* the superuser that
    `CREATE EXTENSION vector` would, since nothing migrates that database.
    A missing maintenance database is caught as `psycopg.OperationalError`
    alone, not `Exception`: the broad form also swallowed a bug in the
    fixture's own DSN rewrite and reported it as an environment fact, turning
    the entire exclusion proof into six silent skips on a green suite.
  - **That scratch database is named after the test database and kept
    (`<test database>_lockprobe`); nothing drops it.** It used to be
    `localmail_locktest_<pid>`, dropped at session teardown, and that drop was
    the "one test shard is always slow" of sessions 106–109. `DROP DATABASE`
    makes Postgres run a checkpoint and wait for it, and the checkpoint
    fsyncs every relation file created in the cluster since the last one;
    each test's `TRUNCATE` creates new files for every table and index.
    - **Measured from the Postgres log on the DGX:** `sync files=321168`,
      `sync=90.6 s` at the end of an 8-shard suite; 40,403 files and 10.8 s
      for that shard alone. It was charged to the teardown of whichever test
      ran last in the session owning the probe, so the slow test kept
      changing. Found with `-o faulthandler_timeout=4`, which printed the
      stack of the stuck teardown.
    - **The 8-shard suite went from 2:16 to 0:47** on the DGX with nothing
      else changed. A single-process run there took 3:55; the same run was
      not timed before the change. **CI did not get faster**: the pytest
      step took 272 s and 295 s on this branch against 198 s and 256 s on
      `main`'s last run, which is within the runners' spread. The drop is
      evidently cheap on a fresh CI container.
    - **Still one probe per suite.** `lock_probe_dsn` (now in `conftest.py`)
      requests `db_dsn`, so the session already holds the lock on its test
      database: a second session on that database never gets this far, and a
      suite on another database gets another probe. The rules are
      [tests/_lock_probe_db.py](tests/_lock_probe_db.py)
      (`probe_database_name`, `ensure_probe_database`).
    - **A connection an earlier run left in the probe is terminated at
      setup**, and setup waits until it is gone: `DROP … WITH (FORCE)` used
      to see to that. A name over Postgres' 63 bytes is refused, since
      Postgres would cut it with only a NOTICE.
    - **Only a client's connection counts** (`backend_type = 'client
      backend'`; final review of #489). An autovacuum worker visiting the
      probe holds no lock, and a role that is neither a superuser nor in
      `pg_signal_autovacuum_worker` may not terminate one, so setup would
      have failed for every lock test. Not reproduced: the DGX and CI roles
      are superusers, and autovacuum cannot be summoned. Pinned with a
      parallel worker standing in for it.
    - **Pinned by reading the syntax tree** of `_lock_probe_db.py` and
      `conftest.py` for a `DROP DATABASE` in any string that is not a
      docstring, plus the database's OID staying the same across a second
      `ensure_probe_database`. Ten mutations, each caught, and an
      eleventh for the client-only rule.
    - **Anything that drops a scratch database after a test run pays the
      same checkpoint** (a shard runner, a mutation harness). Drop after the
      results are out, or in the background.
  - **CI reports `1 skipped`, and that is pre-existing.** The `0 skipped`
    reading is macOS-only. The control run on `main` at `815e74b` reads
    `2950 passed, 1 skipped` against 2951 collected, so the skip predates this
    work; do **not** read it as a missing uv extra (this repo's usual meaning
    for a non-zero skip count) without checking a `main` run first. The
    count has grown since: `main` at `e91471e` reads `4 skipped` on CI, and
    #399 adds 3 more (its real-docling tests, since CI installs no
    `[extraction]`).
  - **Adding `pytest-xdist` needs `_db_session_lock.py` changed first.** It is
    not a dependency today. Each worker is its own process, so under one shared
    DSN exactly one acquires and the rest block for `DEFAULT_LOCK_TIMEOUT_S`
    and then fail — which reads as the guard being broken rather than as the
    workers sharing a database they must not share. The fix then is per-worker
    DSNs (`PYTEST_XDIST_WORKER` suffixing), which the per-database key already
    supports. Migrating such a database needs `CREATE EXTENSION vector`
    (migration **`0004`**, not `0001`), and `vector` is **not** a trusted
    extension, so that needs superuser — which the reference cluster's role
    does not have. This does not generalise: CI passes `POSTGRES_USER:
    localmail` to the `pgvector` image, making that role the bootstrap
    superuser, so the constraint does not bind there. Measure before relying
    on it either way.
  - **The guard covers the database now, not just pytest (#337, fixed).** The
    **five** standalone harnesses under `tests/acceptance/` truncate the same
    tables against the same `LOCALMAIL_TEST_DSN` and took no lock, so running
    one beside a suite reproduced exactly this corruption, in both directions
    and with the same silence. (This entry and the #337 issue both said
    **six**; `browse_explain_lib.py` touches the database but is imported by
    `run_browse_explain.py`, never started, so its work already runs inside
    that harness's lock. The Layout section's own list has always named five.)
    Each entry point now wraps its database work — from `apply_migrations`
    onward — in
    [tests/acceptance/_harness_lock.py](tests/acceptance/_harness_lock.py)`::harness_db_lock`.
    - **The helper and the rule that requires it live in one module**, the
      `blob_temps.py` minting-beside-matching call, and here the reason is
      sharper than usual: **nothing collects these files.** They match no
      `python_files` pattern, so no conftest fixture can arm them and the
      call has to be written into each `main()` by hand — which is precisely
      the kind of obligation that is forgotten. `harness_lock_error` walks
      each entry point's **AST** and reports any `DB_ENTRY_CALLS` member
      (`apply_migrations`, `open_pool`, `connect`) sitting outside a
      `with harness_db_lock(...)`. Entry points are enumerated from the
      filesystem, so a sixth harness is in scope the day it lands.
    - **"Somewhere in main" is not the rule; "before the first touch" is.**
      A harness that migrates and *then* locks has taken no lock at all — the
      truncate has already run — so the rule is about position, not presence.
    - **The walk follows `main` into its helpers, and that was a review fix,
      not the original shape.** Reading `main` alone left the rule blind to
      the most natural refactor there is — extract the database phase — and
      `run_chunk_insert_bench.py` **already has that shape**: `_run_mode`
      holds both the `psycopg.connect` and the `TRUNCATE`, so the only thing
      the rule checked in that file was the `apply_migrations` in `main`.
      Hoisting `_run_mode`'s call out of the `with` left every truncate
      unlocked and the rule silent — #337 admitted by the guard written to
      end it. A helper reached from *inside* the lock is not followed (it is
      covered whatever it does); one reached from outside is followed with
      its own lock-covered set computed, so a helper that takes the lock
      itself passes. Mutual recursion is bounded by a `seen` set.
    - **Module-level database work is reported separately**, because no
      `with` inside `main` can cover something that already ran at import.
    - **`_local_functions` keeps the *last* `def main`**, which is what
      Python binds; the rule used to read the first, i.e. audit a `main`
      that never runs.
    - **The lock check matches a name, so the module must import the real
      helper.** A local `harness_db_lock` that yields `None` satisfies the
      position rule while locking nothing. The import check runs *after* the
      position rule — it is the backstop for shadowing, which only matters
      once the position rule passes.
    - **Two imprecisions, both deliberate and both written down.** A callee
      *rename* (`from psycopg import connect as pg_connect`) dodges the rule,
      because following it means resolving imports rather than reading call
      names — the earlier claim that "an aliased import cannot dodge it" was
      true only of `import psycopg as pg`. And the combined
      `with harness_db_lock(dsn), psycopg.connect(dsn):` is *reported* though
      it is genuinely locked, since only the `with` body is covered — it
      fails closed, so it costs a spurious report and never a missed one.
    - **#340 — the DSN is compared too, in each lock block only.** The rule
      used to compare call positions and never arguments, so locking one
      database while working against another passed.
      `_mismatched_dsn_calls` now compares each `DB_ENTRY_CALLS` member's
      DSN *spelling* (first positional, else a `conninfo=`/`dsn=` keyword)
      against the lock's, inside each `with harness_db_lock(...)` body —
      #340's option 1. **Not caught (#459):** a mismatch inside a helper
      reached under the lock (there the database is a parameter with its own
      name — `run_chunk_insert_bench` locks `args.dsn` and connects `dsn` in
      `_run_mode` — so comparing across the call needs argument binding), and
      a name rebound inside the body (`dsn = live`). **Fails closed
      otherwise:** a rebound copy (`d = args.dsn; connect(d)`) is reported,
      and a DSN is `<unreadable>` — which never matches, **not even another
      `<unreadable>`** (review of #458: `harness_db_lock(**a)` with
      `connect(**b)` passed) — when it is not readable or the call carries
      any other keyword or `**`, since `dbname=`, `host=` or `open_pool`'s
      `connect_kwargs=` override the conninfo string. No harness passes such
      keywords today. Pinned by `tests/test_acceptance_harness_lock_dsn.py`;
      no harness changed.
    - **The AST, not the text**, for the reason `_mentions_version_option`
      gives: every harness names the helper in prose while explaining why it
      calls it, and a substring scan reads that as compliance.
    - **A contended database announces one line and exits `BUSY_EXIT_CODE`
      (3).** `SystemExit("some message")` prints the string and exits **1** —
      which is also what an eval returns when it fails its own acceptance
      gates, so a shell loop could not tell the two apart. It shipped that way
      first and the end-to-end test is what caught it; the unit test's
      `code != 0` had passed *vacuously*, because `code` was the message
      string. Message and status are separate channels on purpose.
      - **The replacement was vacuous too, and the constant is pinned against
        literals now.** Both assertions compared the observed status against
        `BUSY_EXIT_CODE` itself, so both sides moved together: `BUSY_EXIT_CODE
        = 0` left the whole file green while the real harness subprocess
        exited **0** on a contended database — the constant's own stated
        purpose, unenforced. A self-referential comparison is the same trap as
        the `!= 0` it replaced, so the value is asserted directly, the
        `DEFAULT_LOCK_TIMEOUT_S` arrangement one module over. `2` is excluded
        as well: that is argparse.
    - **The lock is re-checked, not trusted for the length of the run.**
      `_db_session_lock` states the obligation in the imperative — the lock
      rides the most idle connection in the run and dies silently with its
      backend — and `db_conn` discharges it before every `TRUNCATE`. The
      harnesses did not, while holding it across the longest work in the tree
      (a ~250 MB model download, a ~100 s docling init, a 100k-row seed) with
      destructive statements at the far end. Two halves now: `harness_db_lock`
      verifies **on the way out**, raising `SessionLockLost`, which cannot
      undo a truncate that already raced but turns "this run's numbers are
      quietly wrong" into a failed run; and `checkpoint(lock)` is called
      before the two truncates that are *far* from acquisition
      (`run_browse_explain`'s final clean-up, `run_chunk_insert_bench`'s
      per-mode truncate, which on the default `--mode both` fires after a
      complete benchmark). The exit check runs **only when the body completed**
      — rewriting every harness crash into `SessionLockLost` would bury the
      real cause.
    - **`acceptance_coverage_error` is the reverse cross-check, and it was
      missing.** `harness_entry_points` globs `run_*.py`, which is a naming
      habit rather than a rule, so a harness called `bench_*.py` or dropped in
      a subdirectory took no lock and was never asked to — coverage shrinking
      with every test still green. Every module under `tests/acceptance/` that
      names a `DB_ENTRY_CALLS` member must be an entry point or be listed in
      `COVERED_LIBRARIES`, and an allowlisted library may do no database work
      at **import** time, since that runs before the importing harness locks.
      This is `_pool_leaks.py`'s `pool_constructor_calls` arrangement, which
      exists because `missing_seam_error` asks only whether a name is present.
      It is also what finally pins the standing claim that
      `browse_explain_lib.py` is safe by virtue of being imported.
    - **The end-to-end pin runs a real harness subprocess against the database
      this very pytest session is holding**, requesting `db_session_lock` so
      the precondition is real rather than assumed. Every other test injects a
      fake `acquire`, so this is the only one proving the wiring — that the
      import resolves on the harness's own `sys.path`, that `--dsn` reaches
      the helper, and that the refusal survives as a process exit code. It
      drives `run_browse_explain.py` because that harness has **no required
      argparse arguments**: argparse runs *before* the lock, so a harness
      needing `--queries` would exit 2 first and pass the test for the wrong
      reason.
    - **`busy_message`/`waiting_message` say "test run", not "pytest
      session".** The holder may now be a harness, and naming pytest sends an
      operator hunting a process that need not exist — a confident, wrong
      diagnosis, which is the one thing those strings exist to avoid.
    - **Two mutations survived the first battery and both were test defects,
      not code defects.** `_is_lock_call` forced to `True` left every test
      green, because the only non-compliant fixture had no `with` at all and
      never reached it; and the assertion that caught the replacement,
      `"apply_migrations" in problem`, was satisfied by the *remedy* sentence
      ("from apply_migrations onward") rather than by the uncovered-call list
      — the `__version__ in output` trap, one module over. The assertions
      anchor on `"session lock: apply_migrations"` now, and there are
      fixtures for a wrong context manager of **both** AST shapes
      (`psycopg.connect(...)` is an `Attribute`, `ExitStack()` a `Name`;
      each branch survived until its own fixture existed).
    - **The `DB_ENTRY_CALLS` comment cited a pin that could not hold.** It
      named `test_the_db_entry_calls_are_the_ones_the_harnesses_actually_use`
      for the dropped-name property, but that test asserts a non-empty
      *intersection*, which `apply_migrations` satisfies for all five — so
      dropping `open_pool` or `connect` was a surviving mutation, and the rule
      then stopped seeing a pool opened before the lock. The directional
      `test_every_db_entry_call_name_is_reached_by_some_harness` is the pin;
      the per-file one keeps its narrower claim (each entry point is a DB
      harness) and now says so.
    - **The end-to-end pin bounds its own counterfactual.** It spawns a fully
      destructive harness against the database the suite is using, and its
      safety rested entirely on the lock still being held — the one thing
      that must be re-checked rather than assumed. It calls
      `verify_still_held` immediately before the spawn and passes
      `--total-rows 1`, so a wrong precondition costs one row instead of
      100,000. It does **not** pin that `--dsn` is read, which its docstring
      used to claim: the subprocess inherits `LOCALMAIL_TEST_DSN`, so the
      harness resolves the same database from its own default either way.
      The argparse rationale beside it was backwards too — a required-argument
      harness exits **2** and *fails* the assertion (which demands 3), rather
      than passing it for the wrong reason; that wording was left over from
      the draft asserting `!= 0`.
  - **The leaked-pool warning that ran alongside this is #321, now fixed** —
    see the next entry. It was never the cause of the corruption above; the
    instrumented runs showed zero contention.
- **Leaked test pools are closed by one autouse fixture, not by 38 files
  (#321).** Two seams, both real. `create_app` opens its pool eagerly
  (`open=True`) and closes it only in the FastAPI lifespan's `finally`, so a
  bare `create_app(...)` or a `TestClient(app)` used without `with` leaks it;
  and **`Daemon.stop()`/`join()` never close `self.pool`**, so 13 daemon tests
  across four files plus one `create_searcher` test leak one each through
  `db.open_pool`. The pool then holds its
  connections until the GC reaches it, and `ConnectionPool.__del__` joins the
  pool's own worker thread *from inside that thread* → `RuntimeError: cannot
  join current thread`, reported as a `PytestUnraisableExceptionWarning`
  against whichever unrelated test was running when the collection fired.
  **That is why the warning names a different set of files on every run and
  never names the leak site** — the handoff's five and this session's four
  overlap in one file. Rules:
  [tests/_pool_leaks.py](tests/_pool_leaks.py); fixture
  `conftest.close_leaked_pools`; 37 tests in
  [tests/test_pool_leaks.py](tests/test_pool_leaks.py).
  - **The `db.open_pool` half was invisible on macOS and reported on
    Linux/3.13.** The GC decides when `__del__` runs, so a platform can hide
    the whole thing: three green macOS full runs read 2 warnings while CI's
    3.13 leg read 3. **Do not conclude from a clean local run that this class
    of leak is gone** — instrument the seam instead. A temporary
    `pytest_sessionstart` plugin that wraps `localmail.db.ConnectionPool` and
    reports unclosed pools at `pytest_sessionfinish` named all 14 sites with
    their creation stacks in one run; reading the warning would never have,
    because it names the wrong file by construction.
  - **The per-file sweep #321 proposes was measured and rejected**: **41
    files, 162 call sites** — and as worded (wrap each in
    `with TestClient(...)`) it breaks the tests that exist to assert
    `create_app` alone is side-effect-free, since running the lifespan is
    exactly what binds the daemon control socket. The sweep also buys
    discipline where the seam buys construction: a new inline `create_app(...)`
    cannot reintroduce the leak.
    **Three counts, deliberately kept apart** — an earlier wording reported
    `34` for all of them, which is a number no measurement produces. `41`
    files call `create_app` (the sweep's scope, the set `162` also measures);
    `33` of those actually leak one (the other 8 close it, or stub
    `create_app` outright); `5` more leak a `db.open_pool` pool, disjoint from
    the 33 — hence `38` affected files in the heading.
  - **A seam is the `ConnectionPool` name in the module that builds the pool** —
    `localmail.serve.app` and `localmail.db`, listed in `POOL_SEAMS`. Each is
    resolved from that module's globals on every call, so patching it reaches
    every caller. Patching `create_app` itself would reach none of them: each
    test module binds it into its own namespace at import time.
  - **`missing_seam_error` reports rather than skips.** An aliased import
    (`... as Pool`) leaves the attribute absent, nothing patches, every pool
    leaks again — and no test fails, because closing a pool that was never
    recorded is a no-op. It deliberately does **not** check the seam's
    *identity*: swapping in a different pool class under the same name is a
    legitimate change the wrapper handles correctly.
  - **The fixture skips a seam whose module is not in `sys.modules`**,
    which keeps ~0.5 s of FastAPI import off every unit-only run (a bare
    `pytest tests/test_pgtext.py` is 0.27 s in-pytest, so the import would
    have doubled it). That inference — absent module ⟹ no collected test can
    call `create_app` — holds only because pytest imports every collected
    module before running any test, so it is sound for a **module-level**
    import and false for a function-local one. Seven such imports existed, in
    four files; they are hoisted, and the pure
    `function_local_serve_app_imports` scans every `.py` under `tests/` to
    keep it that way. It reads the **AST**, not the text, because
    `test_pool_leaks.py` quotes the forbidden import verbatim in the source
    strings it feeds the scanner as test cases — a substring scan flags those
    three lines. (The `_mentions_version_option` precedent is a *docstring*
    case; an earlier wording here claimed this rationale quoted the import
    too, and it does not. The reason is sound, the example was wrong.)
  - **The inference is verified at teardown, not trusted — and that is the
    load-bearing half.** A scanner cannot enumerate the ways a module arrives:
    the sibling `from localmail.serve import app`, an
    `importlib.import_module`, a `__import__`, or a lazy import inside `src/`
    — `cli.py`'s `serve_cmd` has one, so **production code** can load the
    module mid-test with no test-file import anywhere. Three such routes were
    live in the tree when this shipped, one of them inside the file that
    enforces the rule. `late_seam_error` therefore compares what is loaded at
    teardown against what was patched at setup and raises naming the test, so
    every route is caught by its outcome. The scanner stays as belt to that
    braces — it names the offending *line*, which the outcome check cannot.
  - **`POOL_SEAMS` is checked against `src/`, not just against itself.**
    `missing_seam_error` asks only whether the *name* is present, so a third
    module growing a pool, an existing one switching to a fully-qualified
    `psycopg_pool.ConnectionPool(...)` call, or a move to
    `AsyncConnectionPool` all leave the name intact, nothing patched, and no
    test failing. `pool_constructor_calls` walks every `src/localmail/**/*.py`
    for a call whose callee ends in `ConnectionPool` and the set of modules
    must equal `POOL_SEAMS` — mutation-proven in both directions (drop a seam;
    add a third constructor).
  - **The fixture owns a private `pytest.MonkeyPatch`.** Sharing the
    `monkeypatch` fixture meant a test calling `monkeypatch.undo()` reverted
    the seam patch too; five files call it, and one is two tests away from
    building a `Daemon` afterwards.
  - **A broken seam ends the run with one line** (`pytest.exit`), the call
    `db_session_lock` makes for the same reason — the condition is a property
    of the tree, identical for all ~3000 tests, and an ERROR block per test
    buries the sentence that says what to do. The *fixture's* use of
    `missing_seam_error` is pinned, not just the pure rule: replacing the
    report with a `continue` used to leave the whole suite green.
  - **`error::pytest.PytestUnraisableExceptionWarning` in `filterwarnings`
    is the regression gate.** Without it the only evidence this fixture still
    works was a human comparing warning counts between runs — and the leak is
    invisible on macOS while reported on Linux/3.13, so nobody would compare
    on the platform that shows it. The test it fails is arbitrary (the GC
    picks it); the message, `cannot join current thread`, is the diagnosis.
    It is one of **two** entries now — `PytestUnhandledThreadExceptionWarning`
    joined it for #299's worker-survival channel; the two are independent
    gates over different thread failure modes, so neither subsumes the other.
  - **`unclosed` filters before closing** so the count `close_pools` returns
    is the number of pools that genuinely leaked; `close()` is idempotent, so
    the filter is about the claim, not about safety.
  - **Measured**: `main` at `5dbaea0` runs 2988 passed with **6** warnings
    (2 pre-existing `websockets` deprecations, #25, + **4**
    `cannot join current thread`); the branch runs **2** warnings — the
    websockets pair alone — on macOS *and* on both CI legs. Only the warning
    count generalises across platforms: the pass count is `3025 passed,
    0 skipped` on macOS and `3024 passed, 1 skipped` on CI (both legs,
    verified) — the same 3025 tests, with the `1 skipped` that the #335 entry
    above records as pre-existing. macOS is the odd one out on skips, not CI.
    The instrumented run reports **0 of 131** `localmail.db` pools unclosed,
    where the first pass reported 14. Closing costs nothing measurable (a
    serve-heavy pair of files: 6.84 s with, 6.99 s without).
  - **"Safe by construction" is scoped to `create_app` and `open_pool`
    callers.** About a dozen test files build a `psycopg_pool.ConnectionPool`
    directly; those bypass both seams and are unrecorded. They all close what
    they build today, and the `filterwarnings` gate above is what now makes it
    a failure rather than a warning if one stops.
  - **`Daemon` does not close its own pool, and that is unchanged production
    behaviour** — `run_forever` owns the process, so the pool dies with it.
    The fixture is a *test* backstop; it is not a statement that `Daemon`
    should close it, and #321 is not the place to change that.
- **A busy-guard pin holds its window open; it never races a timer (#299).**
  The two tests #299 filed as flaky were flaky for a reason the issue did not
  name, and only one of them needed a change.
  - **The reported flake was a concurrent pytest session — #329/#335, closed
    by #336.** Measured rather than argued: an instrumented copy of the
    route-level pin used **6.7 ms of its 3000 ms** budget, a 450× margin, which
    cannot explain a test the issue reports failing in **3 of 3** runs. The
    mechanism was then reproduced directly, by running the pair beside a
    non-pytest process performing the per-test `TRUNCATE` a second session
    would: **8 of 8** runs failed, 2 with both tests failing — the issue's
    pattern exactly. And the failure is **not a timing one**: the interferer
    truncates `api_users`, the admin session's principal vanishes, the route
    303s to the login page, and `_poll_state` decodes HTML as JSON. Control on
    current `main`: **20 of 20** clean.
  - So **`test_route_driven_login_failures_persist_audit_rows` got no
    change.** It has no concurrency of its own and its exact-count assertion
    is correct; #336 is the fix. Do not "harden" it — there is nothing there
    to harden, and a retry or a tolerance would hide the next real #335.
  - The busy-guard pins were rewritten anyway, because **a pin that must win a
    wall-clock race is one a loaded runner eventually breaks and the next
    session then learns to ignore** — the failure mode this file already
    records for pins that "were weaker than they read".
    [tests/_gated_supervisor.py](tests/_gated_supervisor.py)`::GatedStopSupervisor`
    parks `stop()` on an event, so the second request is issued while the
    first is **provably** in flight. Only `stop()` is overridden;
    `request_stop` and the guard it consults are the production ones, and the
    guard reads *the thread*, not what the thread runs.
  - **The parked thread holds no lock**, which is load-bearing: it waits
    *before* delegating to `super().stop()`, the call that takes `_lock`.
    Parking under the lock would block the very `request_stop` whose refusal
    is being asserted, and the test would hang rather than fail.
  - **Both pins start the child synchronously**, not through the route: a
    routed start spawns a lifecycle thread of its own, which would still be in
    flight when the first stop lands and answer it with the very 409 the test
    attributes to the stop.
  - **`gate_timed_out` keeps the residual bound honest.** The wait cannot be
    unbounded (a test failing before its `finally` would hang the suite), but
    an expired park lets the lifecycle thread finish and the guard then
    *correctly* returns 202 — which reads as a broken guard. Asserting the flag
    reports the window instead of a verdict: the rule that a test whose subject
    is a refusal must pin *why* it was refused.
    - **The flag must be read BEFORE the verdict it explains**, which review
      caught the unit pin not doing: it sat after a `pytest.raises`, so an
      expired window aborted on `DID NOT RAISE` and the explanatory assertion
      was never reached — the misleading message the flag exists to replace,
      in the pin that introduced the flag. Both consumers now observe first
      (capture the state and the refusal), then read the flag, then judge.
  - **The settle assertion stays inside the `try`.** Both rewritten pins first
    moved it after the `finally`, where `sup.stop()` sets STOPPED from the main
    thread whatever the lifecycle thread is doing — so the poll passed with the
    accepted op wedged **forever** (measured), satisfied by the test's own
    teardown. On `main` it had been inside the `try` and was genuine. The pin
    releases the gate itself and watches the *accepted* stop settle, keeping the
    teardown as belt-and-braces.
  - **`_lifecycle_thread` is read off the supervisor, never `threading.enumerate()`.**
    A process-wide scan asserting "exactly one" thread by production name is a
    cross-test coupling — those threads are daemons and no `stop()` joins them —
    so the file that exists to remove wall-clock margins would have rested on
    one. `_spawn_lifecycle` assigns the attribute under `_lock` before
    `Thread.start()`, so it is set the moment `request_stop` returns.
  - **The double is single-use, and says so.** Both events latch and `release()`
    is permanent, so every signal means "at some point, ever". A second park on
    the same instance would return instantly from the previous cycle's signal
    and put the busy-guard assertion back on the clock with nothing failing.
  - **Two mutation results are recorded rather than smoothed over.** The
    *unit* busy-guard pin (`test_daemon_supervisor.py`) **survives** removing
    the gate — without it the window is milliseconds against a microsecond
    assertion path, so no mutation can demonstrate the gate there; it removes a
    small race, not an observable one. And
    `test_a_gated_stop_parks_instead_of_finishing` was first written asserting
    only that the state was still STOPPING, which survived that same mutation
    **by luck** — the identical lucky-win the gate exists to remove. It joins
    the thread now. Its timeout is one-sided by construction: it bounds only
    how long a *broken* gate is given to reveal itself.
  - **The three `time.sleep()` calls in `test_daemon_extract_thread.py` are
    deleted, not lengthened.** `start_workers()` calls `Thread.start()` for
    every worker synchronously, `Thread.start()` returns only once the thread
    is registered, and `threading.enumerate()` covers the active *and* limbo
    tables — so they waited for something that had already happened. Do not
    add one back; `_live_thread_names()` carries the reason.
    - **They were also proving survival, and that half had to be replaced.**
      Registration precedes the target running a line, so a name lookup passes
      for a worker that raises microseconds later: mutating `run_extract_worker`
      to raise on entry was caught **9 runs in 10** with the sleeps and **0 in
      10** without. The replacement is not a longer sleep but
      `filterwarnings = error::pytest.PytestUnhandledThreadExceptionWarning`
      (`pyproject.toml`), which fails **3 of the 4** tests on that mutation with
      no timer at all — deterministic where the sleep was probabilistic. An
      `is_alive()` at the same point would **not** work: it is True for a thread
      that has not yet been scheduled, i.e. a pin weaker than it reads.
- The `memory_keyring` fixture (autouse) intercepts every `keyring` call so
  real Keychain entries aren't written/read during tests.
- **If exactly the three `LISTEN`/`NOTIFY` tests fail** with
  `could not access status of transaction …` while everything else passes, it
  is a stale entry in Postgres' shared NOTIFY queue, **not** clog corruption
  and not a localmail bug. Cycling the sync daemon clears it — diagnosis and
  fix in
  [docs/operations/postgres-maintenance-runbook.md](docs/operations/postgres-maintenance-runbook.md).
- `tests/_fake_imap.py::FakeIMAPClient` is the only place to extend when sync
  or daemon code needs new IMAP verbs.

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
