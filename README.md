# localmail

<p align="center">
  <img src="assets/banner medium.png" alt="localmail" width="480">
</p>

Mirrors one or more IMAP accounts (password or Gmail OAuth2) into a local
PostgreSQL database. The archive is **read-only with respect to upstream**:
localmail never deletes, modifies, or sends mail. Downstream agents read from
Postgres and the attachment tree without touching IMAP.

> **End-user docs:** this README is the operator/developer reference. For a
> step-by-step guide aimed at end users — setup, the daemon, the CLI, the
> browser-based **admin UI** (with screenshots), importing existing mail, and
> AI-agent access — see the [user manual](docs/manual/users/index.html).

## Layout

- Email rows + headers + raw RFC822 + extracted plaintext/HTML live in Postgres.
- Attachments are stored content-addressably at
  `<attachments.root>/blobs/<aa>/<bb>/<full-sha256-hex>` — identical bytes are
  written exactly once across the whole archive regardless of how many emails
  or accounts reference them. Each message's `attachments` JSONB column
  records `[{"filename": "<original-name-from-this-email>", "sha256": "<hex>"}, …]`
  (a part with a Content-ID also carries `"content_id"`, which HTML bodies
  reference via `cid:`, and an image of up to 1 MB embedded in the HTML
  body carries `"embedded": true`), preserving the *per-email* filename so
  files can be restored with
  the names they had when received.
- Secrets (IMAP passwords, OAuth refresh tokens) live in the OS keyring by
  default — macOS Keychain on darwin, Secret Service (gnome-keyring / KWallet)
  on Linux — or in a 0600 file for headless hosts. See
  [Headless secret storage](#headless-secret-storage).
- Per-account topology (host, email, auth method, folder allow/deny) lives in
  the `accounts` database table. A single TOML file seeds it on `init-db`; the
  DB is authoritative thereafter.

## Quickstart

Requires Python ≥ 3.12 (the repo's `.python-version` selects 3.13), PostgreSQL
with the `pgvector` extension, and [uv](https://docs.astral.sh/uv/).

```bash
# 1. Install dependencies. Always pass both extras: uv installs only what each
#    sync names and *uninstalls* the rest, so a bare `uv sync` later removes
#    docling (attachment extraction/OCR) and the MCP server.
uv sync --extra extraction --extra mcp

# 2. Configure
mkdir -p ~/.config/localmail
cp config.example.toml ~/.config/localmail/config.toml
# edit ~/.config/localmail/config.toml: set DSN, attachments root, add [[accounts]]

# 3. Initialise schema
uv run localmail init-db

# 4. Store credentials
uv run localmail add-account work-fastmail           # password account
uv run localmail oauth-login horst-gmail             # Gmail OAuth (browser opens)

# 5a. One-shot sync (good for cron, smoke testing, initial backfill)
uv run localmail sync
uv run localmail sync --account horst-gmail
uv run localmail sync --account horst-gmail --limit-per-folder 10   # smoke test

# 5b. Or run the daemon (IDLE on INBOX + periodic poll on other folders)
uv run localmail run        # foreground; supervise via systemd / launchd
```

## CLI

Two **global** options go *before* the subcommand — `localmail --config PATH
<command>`, not `localmail <command> --config PATH`, which is an error.

`--config PATH` overrides the config file. The default is `$LOCALMAIL_CONFIG`,
else `$XDG_CONFIG_HOME/localmail/config.toml`, else
`~/.config/localmail/config.toml`.

`localmail --version` prints the installed version; it reads no config and
touches no database, so it still answers on a half-set-up host. It is the only
`localmail` command that reports the version — on a machine running just the
sync daemon, `/v1/version` would mean starting `serve`.

If the version cannot be read at all it prints `0.0.0+unknown` and explains why
**on stderr**, naming the exact command to run. There are three causes and the
remedies differ: nothing is installed (`uv sync`, or `uv tool install
localmail`); the install is damaged, which needs reinstalling *over* what is
there rather than adding to it; or the metadata could not be read at all. That
third case prints a `cause:` line naming the exception — read it before acting,
because the catch behind it is deliberately broad (an import must never fail
here) and also sees failures that are not about the file at all. An `OSError`
there means checking the filesystem under `site-packages` first, since no
reinstall fixes a failing mount. When the exception was raised *from* another
one, the cause line follows the chain — `RuntimeError: finder failed <- caused
by OSError: [Errno 5] …/METADATA` — because the errno and the filename you act
on are usually in the inner one. stdout stays the single machine-readable
version line, so scripts that parse it are unaffected, and the exit status
stays `0` — the stderr line is the failure signal, so do not consume stdout
alone when you are verifying an install.

**A missing dependency is reported too.** A partial `uv sync` that dropped a
package `localmail` imports (`psycopg`, `sqlparse`, `keyring`, …), or left one
half-upgraded, used to kill every command — `--version` included — with a bare
traceback. `--version` now still prints its stdout line and exits `0`, and
stderr names the failing module and the repair
(`uv sync --extra extraction --extra mcp`). Every other command prints that
same stderr line and exits `1`. A failure inside `localmail` itself keeps its
traceback on every command but `--version`, since reinstalling would not fix
it; `--version` still answers, naming the failure without the repair.

**Every command reports it, not just `--version`.** A broken install is
announced once by whichever `localmail` command you run, before it reads
`config.toml` and before it touches Postgres — so a host that is broken in more
than one way still tells you about its version first, and a nightly cron
`localmail sync` on a host whose `site-packages` mount has started failing says
so instead of exiting 0 in silence. `serve` and `run` report through their own
loggers at **ERROR**, once per process, so a headless deployment surfaces it
where its operator actually looks. ERROR rather than warning because `run
--log-level ERROR` is a supported choice and a report you can be configured out
of is not a report; the line's own `error:` prefix is derived from that level,
so it still carries a severity on the paths that print no level. Nothing is
logged when the version reads normally, and `/v1/version` reports the same
four outcomes as a machine-readable `version_source` (see below).

For scripts, the contract is: **stderr is non-empty if and only if the install
is broken — the version could not be resolved, or the CLI could not be
imported.** (This holds for what `localmail` itself writes; a dependency
emitting an import-time warning would also land on stderr.) stdout stays the
single `localmail, version X.Y.Z` line and the exit status stays `0` in every
case, so neither is a failure signal — check stderr. `version_source` on
`/v1/version` is the machine-readable form of the *version* half only: a host
that cannot import the CLI cannot run `serve` to answer it.

`GET /v1/version` (unauthenticated) reports six fields: `api_major`,
`api_minor`, `server_version`, `build_hash`, `build_source`, `version_source`.

`build_hash` is the short git SHA of the checkout the server is running,
suffixed `-dirty` when tracked files differ from it — the answer to "did the
daemon get restarted after my pull?". It is `null` when there is no identity to
report, and `build_source` says why: `git_checkout`, `not_a_repo`,
`git_unavailable`, `git_failed` (plus `stamped`, reserved for a future release
pipeline — no server emits it today).

`version_source` is `installed` on a healthy install, and `not_installed`,
`metadata_incomplete` or `metadata_unreadable` when `server_version` is the
`0.0.0+unknown` sentinel — so a monitoring client can alert on a broken install
rather than displaying the sentinel as though it were a version. Both source
fields are always present; only `build_hash` is nullable.

Asking for **help** is the one exception: `localmail <command> --help` stays
quiet, as bare `localmail` and `localmail --help` already did. Help does no
archive work and touches neither config nor database, and the line was landing
ahead of the text you had just asked to read. Use `localmail --version` when
what you want *is* the state of the install.

### Sync & accounts

> **The database is canonical for accounts.** `config.toml` `[[accounts]]`
> blocks are a *seed*: `localmail init-db` merges them into the `accounts`
> table, after which the DB is authoritative. The daemon, the one-shot `sync`,
> and every account command read and write the DB — not the TOML. A TOML block
> still serves as the seed source for `add-account` / `oauth-login` when the
> named row does not exist yet, but editing TOML after a row exists has no
> runtime effect (a drift warning is logged at `init-db`).

| Command | Purpose |
| --- | --- |
| `localmail init-db` | Apply pending schema migrations, then seed `[[accounts]]` from `config.toml` into the database. Idempotent; the DB is authoritative, so existing rows are never overwritten (a drifted TOML value logs a warning and is ignored). |
| `localmail list-accounts` | Show accounts in the database and whether a secret is stored. |
| `localmail add-account NAME [--password TEXT]` | Prompt for an IMAP password (or take `--password`) and store it in the configured secret store. Resolves `NAME` against the DB; if absent but declared in `config.toml`, the DB row is created from that block first. Refuses `oauth2` accounts (use `oauth-login`) and `archive` accounts. |
| `localmail oauth-login NAME` | Run the Gmail OAuth desktop consent flow. Stores the refresh token in the configured secret store. Resolves `NAME` against the DB (seeding from `config.toml` if absent). |
| `localmail remove-account NAME [--delete-row] [--force]` | Clear stored secrets for an account. `--delete-row` also removes the DB account row (`--force` cascades when messages reference it). |
| `localmail enable-account NAME` / `localmail disable-account NAME` | Resume or pause syncing for an account by flipping `sync_enabled` in the DB. A paused account spawns no daemon threads; a one-shot `localmail sync --account NAME` still runs it. Archive accounts are rejected; re-running on an account already in the target state is a no-op. |
| `localmail sync [--account NAME] [--limit-per-folder K] [--no-ssl]` | One-shot incremental sync over the syncable database accounts (live + `sync_enabled`). `--account NAME` syncs one account even if it is paused (`sync_enabled = false`); archive accounts are rejected. |
| `localmail run [--log-level …] [--no-ssl]` | Foreground daemon: per-account IDLE thread on INBOX + periodic poll thread for other folders. IDLE is renewed, and INBOX synced, every `[daemon] idle_renew_seconds` (default 600) and the other folders are polled every `[daemon] poll_seconds` (default 300); a per-account `poll_seconds` in a TOML `[[accounts]]` block is not honoured. Every IMAP socket carries TCP keepalive, so a network path that silently drops idle flows does not reset IDLE. **Hot-reloads accounts** — add/remove/pause/resume an account or rotate its credentials and the running daemon converges within `[daemon] reload_seconds` (default 30 s), no restart needed. SIGTERM/SIGINT shut down cleanly. A worker whose connection fails reconnects after 1 s, doubling to 60 s. When the server answers that the account is over its quota (Gmail: `[OVERQUOTA] Account exceeded command or bandwidth limits`) the worker waits 5 min, doubling to 15 min, and logs one WARNING per attempt; `localmail daemon status` shows it `reconnecting` with the server's answer, and syncing resumes by itself once the server takes commands again (`localmail daemon restart-account N` tries at once). If Postgres is briefly unreachable at launch, startup retries with bounded exponential backoff (`[daemon] startup_backoff_initial_s`→`startup_backoff_max_s`, default 1→60 s) rather than crashing; the daemon's Postgres connections — its fresh connects (startup account read, command drain, reconcile, heartbeat clear) and every connection in the pool its workers sync and heartbeat through — are bounded on every phase so no network fault stalls a worker, startup or hot-reload for the OS TCP default: the TCP connect by `[daemon] db_connect_timeout_s` (default 10 s), server-side query execution by `[daemon] db_statement_timeout_s` (default 30 s, `0` disables — catches a slow/stuck query; a sync statement that times out waiting on the other sync thread aborts that pass, which retries, rather than recording the message as failed), and a post-connect black-hole (packets dropped *after* connect) by `[daemon] db_tcp_user_timeout_ms` (default 30000 ms, `0` = OS default; libpq `tcp_user_timeout`, Linux-effective, ignored on platforms without `TCP_USER_TIMEOUT`). The workers' **IMAP** calls are bounded the same way by `[daemon] imap_timeout_s` (default 60 s) — without it a network black-hole blocks a worker forever, pinning its pool connection and leaving it deaf to the stop signal. It is a *per-recv* bound, so a slow but progressing download is safe; raise it if an account gets stuck reconnecting, since a server-side stall with nothing on the wire (a Gmail `SEARCH` over a very large `\All` folder) is indistinguishable from a black-hole. IDLE waits use their own bound and are unaffected. The daemon records per-thread liveness heartbeats in the `daemon_heartbeats` table — covering each account's IDLE + poll threads plus the embed/extract/reconcile process workers — and a heartbeat is considered stale after `[daemon] heartbeat_stale_seconds` (default 120 s); the admin daemon-status endpoint (2B.4) exposes this liveness state. The running daemon also drains a `daemon_commands` queue at the top of each reconcile tick — `reload-now` (converge immediately instead of waiting out `reload_seconds`), `restart-account` (tear down + respawn one account's threads, e.g. for a wedged connection), and `drain-stop` (graceful shutdown) — and `LISTEN`s for an enqueue `NOTIFY` so a queued command wakes the loop at once rather than on the next poll (disable the listener with `[daemon] command_listen_enabled = false`; its poll interval is `[daemon] command_listen_poll_seconds`, default 5 s). Enqueue these commands via the `localmail daemon` CLI subgroup or the admin HTTP routes (2B.4). If a worker ever stalls (its heartbeat goes stale while the daemon stays up), `kill -USR1 <daemon pid>` writes every thread's stack to stderr — the journal under systemd, the plist's `StandardErrorPath` under launchd (`daemon.err.log` in the install guide), the daemon panel's recent log under `serve` (a 200-line buffer, so a large dump may be cut short) — without stopping the daemon; capture it before restarting. The handler is installed once the daemon has started its workers; before that (e.g. while startup waits for Postgres) SIGUSR1 terminates it. Any `options=` in `[database] dsn` (or `PGOPTIONS`) is kept on these connections, ahead of the daemon's own `statement_timeout`. |
| `localmail list-failed [--account NAME] [--limit K]` | Show messages that sync skipped due to errors. |
| `localmail retry-failed [--account NAME]` | Re-attempt every failed message. Successful retries move from `failed_messages` to `messages`. |
| `localmail list-failed-fetches [--account NAME] [--limit K]` | Show messages whose body the server never handed over (sync gave up on them). |
| `localmail retry-failed-fetches [--account NAME] [--forget] [--older-than-days N] [--dry-run]` | Rewind the affected folders so the next sync re-fetches them; `--forget` drops the records instead. Records clear when the message arrives, so the command is safely re-runnable. |
| `localmail backfill-internal-date [--account NAME] [--refetch] [--no-ssl]` | Fill `messages.internal_date` from the server's IMAP `INTERNALDATE` (body-free FETCHes). Without `--refetch` only NULL rows are filled; with it every row is re-read and overwritten, which repairs dates stored before #415 (see [Browse & search pagination](#browse--search-pagination)). Covers the live DB accounts; paused accounts only when named with `--account`. Exits 1 when a mailbox could not be read. |
| `localmail recover-dropped-messages [--account NAME] [--dry-run] [--no-ssl]` | Fetch and store mail that versions before migration `0042` dropped because another mail had the same Message-Id. Needed once; restart the daemon on the new version first, and run `repair-message-ids` before it. Deletes nothing, safe to interrupt and re-run. Covers the live DB accounts; name a paused one with `--account`. Exits 1 when a mailbox was skipped or a mail could not be stored. See [Recovering from failed messages](#recovering-from-failed-messages). |
| `localmail repair-message-ids [--dry-run]` | Strip white space that versions of July 2026 and before could store around a Message-Id. A message stored that way is not recognised when it is seen again (filed under a new label, imported again) and is stored twice. Where that has happened and both copies are byte for byte the same mail, they are merged: the older one gets the folders of both, the newer one is deleted, and its id answers 404. `In-Reply-To`, which every version before this command stored unstripped, is repaired too. Prints each merged pair. Needed once; restart the daemon on the new version first, and run this before `recover-dropped-messages`. Exits 1 when it was stopped or left a message alone; run it again then. Database only; safe to interrupt, to re-run and to run beside the daemon (should `list-failed` show a `ForeignKeyViolation` afterwards, `retry-failed` settles it). |
| `localmail backfill-embedded-attachments [--dry-run]` | Mark images embedded in the HTML body on messages stored before the upgrade to `api_minor` 8, so they stop counting as attachments. Needed once; restart the daemon on the new version first. Database only, safe to interrupt and re-run, also after `backfill-nested-attachments` (about 10 s for a 40k-message archive). A part is judged by its own MIME type, as it is when the mail arrives; where only the type says whether a shown part is an image, the stored mail is re-read for it ([#487](https://github.com/hherb/localmail/issues/487)). A message whose mail cannot say (it no longer parses, or does not hold the part) is reported and left as it was. |
| `localmail backfill-nested-attachments [--dry-run]` | Store the images that sit beside the HTML body in a nested `multipart/related` on messages stored before [#484](https://github.com/hherb/localmail/issues/484) was fixed, so the message view can show them. Needed once; restart the daemon on the new version first. Re-reads every stored mail, writes the missing parts to the blob tree and appends them to the message, so existing attachments keep their index. Safe to interrupt and re-run. A dry run over a 40k-message, 9 GB archive took about 2½ minutes and found 7,122 parts on 2,122 messages, 88 MB of new blobs. |
| `localmail import PATH --account NAME --kind mbox\|maildir` | Import an mbox file or maildir directory into an existing `archive` account, synchronously. See [Importing archive mail](#importing-archive-mail). |
| `localmail migrate-secrets [--dry-run]` | Copy every account's secrets from the OS keyring into the file backend, for headless hosts. `--dry-run` previews. See [Headless secret storage](#headless-secret-storage). |
| `localmail sweep-blob-temps [--dry-run] [--max-age-seconds S]` | Delete attachment temp files a hard kill stranded in the blob tree. |

### Daemon control (2B.4 / 2B.5)

Two control planes. **Plane A** (DB-mediated) works whether the daemon is
supervised by `localmail serve` or by an init system; **Plane B** (process
lifecycle) requires `localmail serve` to be running with
`[serve] supervise_daemon = true` (the default), which owns `localmail run` as
a child and binds a Unix control socket at
`${runtime_dir}/localmail-supervisor.sock` (mode 0600).

| Command | Purpose |
| --- | --- |
| `localmail daemon status` | Show daemon process state (from the supervisor socket when supervised, `external` otherwise) plus per-thread liveness from `daemon_heartbeats`. Heartbeats always print; an unreachable socket is reported, not an error. |
| `localmail daemon reload` | **Plane A.** Enqueue `reload-now` so the running daemon re-reads its account set immediately instead of waiting out `reload_seconds`. |
| `localmail daemon restart-account NAME` | **Plane A.** Enqueue `restart-account` to tear down and respawn one account's IDLE + poll threads (e.g. a wedged connection). |
| `localmail daemon start` / `stop` / `restart` [`--no-wait`] | **Plane B.** Drive the supervised child over the control socket. The supervisor runs the lifecycle op on its own thread and returns at once, so the command **polls status until the daemon settles** (running / stopped) — `--no-wait` skips the poll and prints the transitional state. Exits non-zero with a clear note when the daemon is supervised externally (`supervise_daemon = false`), when `localmail serve` is not running, or when the supervisor accepts the connection but stops answering. |

#### How long a stop takes

`[daemon] shutdown_grace_seconds` (default 30) is the **total** wall-clock
budget the daemon spends winding its worker threads down, not a per-thread
timeout: every worker is signalled first and they wind down concurrently, so
the budget bounds the slowest one rather than their sum. An idle daemon stops in
a second or two; a worker caught mid-sync finishes the batch it is on (up to 50
messages) and the next run resumes from there. If threads are still running when
the budget is exhausted, the daemon logs a warning naming the budget and those
threads, then one more per thread showing where it was. Raise the budget if they
were downloading a batch, or if `extract_worker` or `embed_worker` was still
working on one; anything else is worth a look first.

The supervisor deliberately waits **longer** than that before escalating
SIGTERM to SIGKILL — the child is still closing its connection pool and exiting
when its last join returns, so killing it at that exact instant would turn
every ordinary stop into a SIGKILL. You do not configure the difference.

The admin UI (`localmail serve`) also exposes a **daemon-control panel** at
`/admin/daemon`: a status table (per-thread state, current folder, heartbeat
age — red when stale — and last error), the same start / stop / restart /
reload / per-account restart-sync controls, and a recent-log tail, refreshed
live via an HTMX poll. The lifecycle buttons are disabled with a note when the
daemon is supervised externally. The HTTP lifecycle routes
(`POST /v1/admin/daemon/{start,stop,restart}`) return **202 Accepted** with the
transitional status — the panel and CLI poll `GET /v1/admin/daemon` to observe
the daemon settling. A rejected control action (a busy-guard **409** while
another lifecycle op is in flight, or a stale-token **400**) surfaces a brief
toast on the panel rather than leaving the button looking inert.

The **account management panel** at `/admin/accounts` provides server-rendered
HTMX screens to list, create, edit, and delete IMAP accounts; store passwords
in the keyring; run test-connection (lists live IMAP folders, including Gmail
OAuth2 accounts, and reports a genuine connect failure — wrong host/port/password,
DNS, TLS — as a friendly inline error rather than a server error); and
enable/disable per-account sync. The Gmail "Connect"
button starts the OAuth2 consent flow; on completion the browser lands on the
edit page (`/admin/accounts/{id}?oauth=success`). All mutating actions carry
method-bound CSRF tokens (`X-CSRF-Token` header).

The **user management panel** at `/admin/users` provides server-rendered HTMX
screens to create and delete API users, grant or revoke per-account access (a
checklist over every account on the user's edit screen), toggle admin rights,
reset passwords, enable/disable accounts, and revoke a user's outstanding
sessions. The UI refuses any action that would remove the last remaining admin
or lock out your own account, and renders such controls disabled. The same
operations are exposed as a JSON API under `/v1/admin/users`.

### Importing archive mail

localmail can import existing mbox files or maildir directories into an
`archive` account. The import is idempotent — already-imported messages are
skipped via the per-account dedup live sync uses, so
re-running is safe. A message that fails to import keeps one `failed_messages`
row across re-runs (its retry count goes up), and a different failing message
never takes over that row (#440).

Importing **two sources whose filenames share a stem** into the same account is
also safe. Folders are named after the source's filename stem, so
`2023/Inbox.mbox` and `2024/Inbox.mbox` both land in a folder called `Inbox`;
each import continues numbering where the previous one left off. Before this was
fixed (#215) the second import restarted its numbering and every one of its
messages was rejected into `failed_messages` — not because anything was wrong
with them, and with no way to retry successfully.

1. **Create an archive account** at `/admin/accounts` (auth method: `archive`,
   no IMAP host required), or with `POST /v1/admin/accounts`. There is no CLI
   path: `config.toml` `[[accounts]]` blocks accept only `password` and
   `oauth2`, and `localmail add-account` refuses an archive account (it has no
   secret to store).

2. **Allow the source directory** in `config.toml` (needed for imports started
   from the panel or the JSON API):

   ```toml
   [imports]
   roots = ["/path/to/archives"]   # empty = panel/API imports disabled
   ```

3. **Start an import** from the `/admin/imports` panel (select the archive
   account, the source kind `mbox` or `maildir`, and the path), or run it
   directly from the CLI:

   ```bash
   uv run localmail import /path/to/archives/backup.mbox --account myarchive --kind mbox
   uv run localmail import /path/to/archives/maildir/    --account myarchive --kind maildir
   ```

   A panel or API import's path must resolve under one of the configured
   `roots`; it is rejected otherwise. `localmail import` does not consult
   `roots` (you are already in a shell on the host) and takes any existing
   path; it prints the final counts and exits 1 when the job ends `failed`. The received date from each source message (mbox `From_`
   envelope line or maildir file mtime) is stored as `messages.internal_date`.
   Progress and status are visible in the `/admin/imports` panel; a job idle
   longer than `[imports].stale_seconds` (default 60) is shown in red. Progress
   counters and the Cancel button update at least every
   `[imports].checkpoint_seconds` (default 2) — and after the first message — so
   even a small or slow import (a few large attachments) stays responsive. A CLI
   import in progress is unaffected by restarting the `serve` process: startup
   reconciliation only clears import jobs whose owning process is actually gone,
   so the live CLI job keeps running and still blocks a second concurrent import.
   The job's final status is written on a fresh connection, tried up to
   `[imports].terminal_write_attempts` times (default 5),
   `[imports].terminal_write_backoff_s` apart (default 10 s, so ~40 s in all).
   If every attempt fails, an ERROR line names the job and gives the `UPDATE`
   that records its real outcome; the row stays active (blocking other
   imports) until you run it or `serve` restarts and reaps it as
   "interrupted". `localmail import` then exits 1, its last stderr line a
   one-line error.

### Search backfill & status

| Command | Purpose |
| --- | --- |
| `localmail embed-backfill [--no-progress]` | Drain the message-chunk embedding queue in the foreground; exit when empty. Also drains the language-detection queue after embeddings finish. |
| `localmail extract-backfill [--no-progress]` | Drain the attachment-extraction queue (Phase 2): extract text from PDFs, DOCX, etc. |
| `localmail lang-backfill [--no-progress] [--retry-declined] [--relabel [--yes]]` | Populate `messages.body_lang` for every message with NULL body_lang. Required once after first install so the `lang:` search token returns rows. `--retry-declined` first re-opens rows a stricter detector policy turned away; `--relabel` discards **every** existing label and re-detects the archive (prompts unless `--yes`). |
| `localmail search QUERY… [--account NAME]… [--folder NAME]… [--after YYYY-MM-DD] [--before YYYY-MM-DD] [--from S] [--to S] [--subject S] [--has-attachment] [--label L] [--page-size N] [--candidates-per-arm N] [--rerank-pool N] [--no-rerank] [--smart] [--no-cache] [--format text\|json] [--verbose]` | Hybrid lexical + vector search over the local archive (see [Search](#search) below). There is no sort flag: the CLI always uses the default ordering (relevance when the query has words to rank, otherwise newest first). |
| `localmail search-status [--format text\|json]` | Report chunk/extraction backlog, language-detection progress, and failure counts. |
| `localmail estimate-upgrade [--format text\|json]` | Pre-flight size and duration estimate for the lock-heavy migrations; run before `init-db` on a large archive (see the upgrade note below). |
| `localmail list-failed-embeddings [--limit K] [--format text\|json]` | Show recent `failed_embeddings` rows. |
| `localmail retry-failed-embeddings [--chunk-table message_chunks\|attachment_chunks]` | Clear `failed_embeddings` so the embed worker re-picks them up. |
| `localmail list-failed-extractions [--limit K] [--format text\|json]` | Show recent `failed_extractions` rows. |
| `localmail retry-failed-extractions [--sha256 HEX]` | Clear `failed_extractions` + `transient_extractions` (one blob with `--sha256`, else all) so the extract worker re-picks them up. |

### GUI server (HTTPS API)

| Command | Purpose |
| --- | --- |
| `localmail serve [--bind 127.0.0.1] [--port 8443] [--tls-cert PATH] [--tls-key PATH] [--no-tls]` | Run the HTTPS API server. TLS is mandatory unless `--bind 127.0.0.1 --no-tls`. |
| `localmail add-api-user USERNAME [--password TEXT \| --password-stdin] [--admin]` | Create an API user (argon2id-hashed password; `--admin` sets `is_admin` for the admin UI). New users have **no account grants** — they see no mail until `grant-account` is run. |
| `localmail list-api-users [--with-grants]` | List configured API users. `--with-grants` shows each user's account grants. |
| `localmail remove-api-user USERNAME` | Delete an API user and all its tokens. |
| `localmail add-api-key NAME [--grant ACCOUNT]…` | Mint a never-expiring API key for a machine consumer; the key is printed once, on stdout. See [Giving another process access](#giving-another-process-access-api-keys). |
| `localmail list-api-keys` | List API keys, their granted accounts, and when each was last used. |
| `localmail revoke-api-key NAME` | Revoke the key but keep its principal and grants, so `add-api-key NAME` re-keys it. |
| `localmail remove-api-key NAME` | Delete the key's principal, its key and its grants. |
| `localmail grant-account USERNAME ACCOUNT_NAME` | Grant `USERNAME` read access to `ACCOUNT_NAME` (per-user account ACL). Idempotent. |
| `localmail revoke-account USERNAME ACCOUNT_NAME` | Revoke `USERNAME`'s access to `ACCOUNT_NAME`. |
| `localmail rotate-tls --cert PATH --key PATH [--hostname H] [--force]` | Generate (or regenerate) a self-signed TLS cert + key. |
| `localmail grant-admin USERNAME` / `localmail revoke-admin USERNAME` | Toggle `api_users.is_admin` for the admin UI. Shell-only bootstrap. |
| `localmail revoke-admin-sessions USERNAME` | Invalidate every credential `USERNAME` holds — admin cookie sessions, `/v1` + `/mcp` bearer tokens, OAuth refresh tokens, and in-flight authorization codes. Credentials issued *after* the command still work, so "revoke, then log in again" is the recovery path. Admin privilege itself is untouched — use `revoke-admin` for that. |

> **Upgrading to migration 0016.** Per-user account ACL is now enforced
> at the API boundary: by default a freshly-created user can read **no**
> accounts and every `/v1/*` call returns empty lists / 404s. Run
> `localmail grant-account USERNAME ACCOUNT_NAME` once per (user, account)
> pair to restore the pre-0016 default-allow posture. Pre-existing users
> need explicit grants for any account they should keep reading. See
> [docs/superpowers/specs/2026-05-18-per-user-account-acl-design.md](docs/superpowers/specs/2026-05-18-per-user-account-acl-design.md)
> for the full design.

> **Upgrading on a populated archive?** Before running `localmail
> init-db` against a large pre-existing `messages` table, read
> [docs/operations/upgrade-runbook.md](docs/operations/upgrade-runbook.md)
> and run `localmail estimate-upgrade` first. Migration 0006 holds an
> `ACCESS EXCLUSIVE` lock for the duration of an `ADD COLUMN ...
> GENERATED STORED` table rewrite, which can take minutes to hours
> on a multi-million-row archive.

## Gmail OAuth2 setup

Gmail requires OAuth2 for IMAP since 2022. To configure an OAuth2 account:

1. **Create a Google Cloud project** (free):
   - Go to <https://console.cloud.google.com/projectcreate>.
   - Pick any project name; no billing required.

2. **Configure the OAuth consent screen**:
   - APIs & Services → OAuth consent screen.
   - User type: **External**.
   - Fill in app name, support email, developer email.
   - Scopes: leave blank in the form (the IMAP scope is requested at runtime).
   - **Test users (CRITICAL — skip this and you will get `Error 403:
     access_denied` at consent time):** in the new console UI this lives at
     OAuth consent screen → **Audience** → **Test users** → **+ Add users**.
     Add the literal Google account address you will sign in with — Google
     ignores dots in Gmail addresses for *routing* (`a.b@gmail.com` and
     `ab@gmail.com` are the same mailbox), but the test-users list expects
     the canonical form the account is registered under. Leave the project
     in "Testing" status indefinitely; promoting to production would require
     Google's verification audit because `https://mail.google.com/` is a
     restricted scope.

3. **Enable the Gmail API** (the IMAP scope lives under it):
   - APIs & Services → Library → Gmail API → Enable.

4. **Create OAuth client credentials**:
   - APIs & Services → Credentials → Create Credentials → OAuth client ID.
   - Application type: **Desktop**.
   - After creation, click **Download JSON**. Save it as
     `~/.config/localmail/gmail_client_secret.json`
     (or anywhere; just point `[gmail_oauth] client_secrets_file` at it in
     config.toml).

5. **Configure the account in config.toml**:

   ```toml
   [gmail_oauth]
   client_secrets_file = "~/.config/localmail/gmail_client_secret.json"

   [[accounts]]
   name              = "horst-gmail"
   email             = "you@gmail.com"
   imap_host         = "imap.gmail.com"
   auth_method       = "oauth2"
   oauth_provider    = "gmail"
   # Flag-based denial (RFC 6154) — survives locale renames (e.g. Bin vs Trash)
   # and provider differences. Prefer this over folder_deny by name.
   folder_deny_flags = ["\\Trash", "\\Junk", "\\All"]
   ```

   `name` is the account's canonical key (keyring entry, database row, the
   `init-db` seed key), so it must be unique across all `[[accounts]]` blocks —
   a duplicate fails config load with an error naming the offending name.
   It also **may not contain `:`**: the keyring stores an account's IMAP
   password under `<name>` and its OAuth refresh token under `<name>:refresh`,
   so a name like `gmail:refresh` would address another account's token slot.
   Blank and over-long (>128 char) names are rejected too. The same rule
   applies when creating an account from the admin UI, the JSON API, or the
   CLI — names are fixed at creation, so renaming means recreating.

6. **Run the consent flow once**:

   ```bash
   uv run localmail oauth-login horst-gmail
   ```

   This opens a browser, you grant access, and the refresh token is written
   to the keyring. Sync uses the refresh token to mint short-lived access
   tokens — no further interaction required unless you revoke access at
   <https://myaccount.google.com/permissions>.

### Why deny `\All`?

Gmail surfaces every message under both its INBOX/label folders *and* under
`[Gmail]/All Mail` (the `\All` special-use folder). localmail stores
a message once per account, so the same message in INBOX and All Mail produces
one `messages` row with two `message_labels` rows. That's fine, but
`All Mail` adds no new information. Excluding it roughly halves the upfront
sync time.

## Recovering from failed messages

Sync wraps each message in a Postgres SAVEPOINT. If a single message hits an
unexpected exception (a poison-pill encoding, an edge case the parser
chokes on, etc.) only that message is rolled back — the surrounding batch
keeps going. The raw RFC822 bytes + error details are stored in the
`failed_messages` table for later recovery:

```bash
uv run localmail list-failed                # show the queue
uv run localmail retry-failed               # re-attempt with current parser
uv run localmail retry-failed --account N   # one account only
```

Successful retries delete the `failed_messages` row and insert the message
into `messages` via the same code path live sync uses. Persistent failures
bump `retry_count` and `last_retry_at`. A database deadlock (or a lock or
statement timeout you configured), for example against the running daemon,
is not counted against the message, including one hit while recording the
failure itself: sync leaves the message to be fetched again, `retry-failed`
stops with an error (rows recovered before it stay recovered) and an import
job is marked `failed`, with `localmail import` exiting 1. Re-run either.

For rows belonging to an **archive** account, retry assigns a fresh message
number rather than reusing the stored one. Imported numbers are synthetic, so a
row left behind by the pre-#215 collision bug would otherwise clash forever and
never recover. Live IMAP accounts keep their stored UID exactly — there it is
the server's own identifier and a clash means something genuinely wrong, which
should surface rather than be papered over.

**Two different messages with one Message-Id.** Some senders give the same ID
to different mails (a newsletter that reuses it, a mail server's delivery
notice). localmail keeps both. Two copies count as one message only when sender,
recipients, subject, date and body are all the same. So a mail that came back
through a mailing list with a footer added is stored beside the copy you sent.

Before migration `0042` ([#503](https://github.com/hherb/localmail/issues/503))
only the first mail with an ID was kept. The others are still on your mail
server. Fetch them once after the upgrade, with the daemon on the new version:

```bash
uv run localmail repair-message-ids                  # first: or some may be stored twice
uv run localmail recover-dropped-messages --dry-run   # how many there are
uv run localmail recover-dropped-messages             # store them
```

It asks the server for the size and date of every mail in every synced folder
and downloads only those that do not match what is stored (5½ minutes for
40,000 messages in 93,000 folder entries). For an archive account, import the source again: what is
stored already is skipped.

**Messages the server won't hand over.** If a fetch returns an empty body,
localmail asks the server whether the message is still there. If it has been
deleted meanwhile, sync moves past it. If it is still present — a server hiccup
— sync deliberately does *not* advance, so the next run tries again instead of
losing the message silently. Because a message can be permanently unfetchable
(a zero-length message, a corrupt entry on the server), that retrying stops
after `[daemon] max_body_fetch_hold_s` (default 1800 s), at which point one
distinct *"giving up"* WARNING is logged and sync moves on. A successful fetch
resets the window, so it measures one **continuous** outage; `0` disables the
retrying entirely.

It is a duration rather than an attempt count on purpose. The IDLE thread
re-syncs INBOX on *every* notification — including another mail client merely
toggling a flag — so a count would be spent at your mailbox's traffic rate: five
notifications in ten seconds would exhaust a five-attempt budget and drop a
message over a blip that resolved a minute later, while the slower folder poll
got half an hour from the same number.

Giving up leaves a **record**, not just a log line — that message is genuinely
absent from your archive, and you should be able to find it:

```bash
uv run localmail list-failed-fetches                 # what sync gave up on
uv run localmail retry-failed-fetches --dry-run      # what a re-fetch would rewind
uv run localmail retry-failed-fetches                # rewind and re-fetch
uv run localmail retry-failed-fetches --forget       # accept the loss, drop the records
```

Retry rewinds each affected folder's resume point to the lowest given-up
message number, so the next sync reaches it again. Everything above that point
is re-scanned; already-archived mail is skipped, so it is always safe — but it
is not always cheap. If the message is *still* unfetchable (often the case —
that is why sync gave up), it takes a fresh hold on the folder's resume point,
so the re-scan repeats on every pass until that hold runs out after
`[daemon] max_body_fetch_hold_s` (default 30 min). On INBOX, where the daemon
re-syncs on every new-mail notification, that can be a lot of passes. Run
`--dry-run` first: it prints how far back each folder would be rewound, which
is the whole cost estimate.

A record is **kept** through the retry and clears only when the message
actually arrives — until then it really is still missing, so it stays listed.
That also makes the command safely re-runnable: if the sync daemon happened to
be mid-pass on that folder, it can carry the resume point forward again, and
re-running is the entire remedy.

There is no automatic expiry of these records: they are the only trace of
permanently lost mail, so removing them is your call (`--forget`, optionally
`--older-than-days N`).

### Orphaned attachment temp files

Attachments are written to a private temp name and then atomically renamed into
the content-addressed blob tree. A hard kill — SIGKILL, the OOM killer, power
loss — landing between those two steps leaves the temp behind, and nothing
reuses it. The sync daemon collects them at startup; you can also run it
directly:

```bash
uv run localmail sweep-blob-temps --dry-run   # report what would be reclaimed
uv run localmail sweep-blob-temps             # reclaim it
```

Only files older than `[attachments] temp_max_age_s` (default 24 h) are
removed, which is what guarantees a temp an in-flight writer still owns is
never touched. A real attachment write takes milliseconds, so there is no
reason to lower it — and since that margin is the only protection, the setting
is floored at one second.

### Which attachments get extracted

A blob is extracted when **either** its declared MIME type is in
`search.extractor_mime_allowlist` **or** one of the original filenames it was
received under has an extension in `search.extractor_extension_allowlist`.
Either match suffices because senders get this wrong in both directions — a real
PDF routinely arrives as `application/octet-stream` from a mobile client.

The extension comes from the filename recorded in `messages.attachments`, never
from the on-disk blob path: that path is content-addressable
(`blobs/<aa>/<bb>/<sha256hex>`) and has no extension at all.

A blob neither allowlist admits gets an `attachment_text` row with
`extractor = 'type-skipped'` and empty text, so the decision is queryable:

```sql
SELECT b.mime_type, count(*) FROM attachment_text t
  JOIN attachment_blobs b USING (sha256)
 WHERE t.extractor = 'type-skipped' GROUP BY 1 ORDER BY 2 DESC;
```

That row is also what makes the blob ineligible for the next claim. If you widen
an allowlist and want the skipped blobs reconsidered, delete the rows first —
nothing does it automatically:

```sql
DELETE FROM attachment_text WHERE extractor = 'type-skipped';
```

### Reading the attachment counters

`search-status` divides the **eligible** blobs — the ones an allowlist admits,
see [Which attachments get extracted](#which-attachments-get-extracted) — into
four counts that add up to `blobs_eligible`, so the four together account for
every eligible blob:

| Count | Meaning |
|---|---|
| `blobs_extracted` | Text was extracted and stored. |
| `blobs_no_text` | Processed, but produced no text: skipped by size or type, extracted to nothing, or whitespace-only. |
| `blobs_gave_up` | Not processed — a retry budget ran out. |
| `blobs_pending` | Outstanding work the extract worker will still pick up. |

Only `blobs_pending` is a backlog, and it does reach zero. A steady non-zero
`blobs_no_text` is **normal** — those blobs are finished, just with nothing to
index — so treat it like `body_lang_declined`. Break it down by cause with:

```sql
SELECT extractor, count(*) FROM attachment_text
 WHERE extracted_text = '' GROUP BY extractor ORDER BY 2 DESC;
```

`blobs_gave_up` is the one to act on. `localmail retry-failed-extractions` puts
them back in the queue. `localmail list-failed-extractions` shows why for the
poison-pill half only — a blob parked by the *transient* budget (a broken OCR
engine, an expired Hugging Face token) writes no `failed_extractions` row and
has no list command, so query it directly:

```sql
SELECT * FROM transient_extractions ORDER BY last_transient_at DESC;
```

### `blobs_claimable`: the number that is not in the table

The four counts above cover eligible blobs. The extract worker's queue is
**wider than that** — it claims every unprocessed blob and applies the
allowlist afterwards, disposing of a miss with a `type-skipped` row. So a blob
outside both allowlists is real work the worker will do, and it appears in none
of the four counts.

`blobs_claimable` is that full queue depth, and `blobs_pending` is its
allowlisted subset. On an archive that is mostly images, `blobs_pending: 0`
alongside `blobs_claimable: 16000` is the honest reading: nothing left to
*index*, but hours of claiming and skipping still to go. If the two are far
apart and stay that way, widening `extractor_mime_allowlist` — or accepting
the skips — is the decision to make.

### `attachment_texts_unchunked`: extracted, not yet searchable

An attachment's text is found by search, by keyword or by meaning, only once
it has been cut into chunks. `attachment_texts_unchunked` counts the
documents whose text is stored and not yet chunked; the embed worker (or
`localmail embed-backfill`) drains it to zero. It is non-zero right after the
upgrade to migration `0040`: until then a document was cut off at 1,000,000
characters, and the migration puts every document that was cut back in this
queue so that it is chunked whole.

A document is chunked whole, whatever its length
([#475](https://github.com/hherb/localmail/issues/475)).
`search.extractor_max_extracted_chars` (unset by default) brings a limit
back: text past it is neither embedded nor searchable. Without one, a very
large text attachment (`extractor_max_blob_bytes` admits 50 MB) becomes tens
of thousands of chunks to embed and index.

### Scanned PDFs and OCR

A PDF whose pages are images carries no text stream, so the pure-Python
extractor gets nothing and the docling fallback takes over. docling can OCR
those pages, but it **ships no OCR engine of its own** — one has to be
installed alongside it.

The fallback also takes a PDF the pure-Python extractor refuses outright.
Since pypdf 7 that includes a PDF whose streams name their filter by its
abbreviation (`/Fl` for `/FlateDecode`): 6 of about 3,900 PDFs in one archive,
all from one invoicing system. They are still extracted, by docling, at a
few seconds each. Without the `extraction` extra they land in
`failed_extractions` instead.

`search.extractor_ocr_engine` (default `"auto"`) decides which:

| value | behaviour |
|---|---|
| `"auto"` | Use whichever engine is installed (docling probes ocrmac → rapidocr → easyocr). If none is, pages pass through un-OCR'd and the PDF is recorded as `lightweight-empty` — no error. Install an engine later and OCR starts working with no config change. |
| `"none"` | Skip OCR entirely. docling still contributes layout and table-structure analysis, so the fallback keeps some value. |
| an engine name | Pin one: `easyocr`, `ocrmac`, `rapidocr`, `tesseract`, … Validated against what your docling build actually registers. |

**With the `[extraction]` extra installed, `"auto"` finds a working engine on
both platforms and there is nothing else to configure.** On macOS the extra adds
**ocrmac** (a thin Apple Vision wrapper). On Linux, **rapidocr** arrives as a
dependency of `docling[standard]` and runs on `onnxruntime`, which is already a
core localmail dependency via fastembed. Verified on both: macOS logs
`Auto OCR model selected ocrmac`, Linux logs
`Auto OCR model selected rapidocr with onnxruntime`.

Neither path uses easyocr, so neither pulls torch *for OCR*. (On Linux, docling
itself may still pull torch as its own dependency — on an aarch64 host with CUDA
that is roughly 5 GB of venv. The OCR engine does not use it.)

Pin an engine only to override that choice — e.g. `"none"` to skip the OCR cost
on a large archive, or a specific engine to force it.

To check OCR on a host — after an upgrade, or on a new platform — run the probe.
It extracts three generated PDFs (a scanned invoice, a scanned table, a native
table) through the real docling pipeline and prints JSON, including which engine
`auto` actually selected. It exits 1 when any engine failed or missed text the
fixture holds. It touches no database:

```bash
uv run --extra extraction python tests/acceptance/probe_docling_ocr.py \
    --engine auto --engine rapidocr --engine ocrmac   # drop ocrmac off macOS
```

OCR languages (`search.extractor_ocr_languages`, default `["iso:en"]`) take the
`iso:` form so docling maps each to the engine's own code. A bare `"en"` is
passed to the engine as-is, and on macOS that makes `auto` skip ocrmac.

An engine that is *named* but not importable, or a name docling does not
register, is a **configuration** error: one WARNING naming the problem, and the
blob's extraction is **held** on the transient counter rather than failed, so
`retry_count` is never spent on a problem no retry can fix. Fix the config and
run `localmail retry-failed-extractions` to release them. The same holds when
docling cannot build its converter with the configured OCR settings (a broken
or half-upgraded docling): the PDF is held, never extracted with docling's
defaults, because a stored extraction is not redone later.

### How extraction failures are classified

Attachment extraction follows the same SAVEPOINT discipline but distinguishes
two error classes (so a docling model-download blip doesn't permanently mark
a perfectly fine PDF as failed):

- **Transient** — `TransientExtractorError`, `ConnectionError`, `TimeoutError`,
  or `MemoryError` anywhere in the cause chain. Rolled back to the per-blob
  SAVEPOINT, logged as a WARNING, **no** `failed_extractions` row written.
  The blob remains eligible for the next sweep with `retry_count` untouched.
  docling's third-party network failures (`requests` / `httpx` / `urllib3` /
  `huggingface_hub` / `aiohttp`, e.g. a model-fetch blip) aren't builtin
  `ConnectionError` subclasses, so `DoclingExtractor` opts them into
  `TransientExtractorError` at the wrapper — they retry instead of being
  recorded as poison-pills. So that a *permanently* failing third-party network
  error (e.g. a `huggingface_hub` 401/403 from a misconfigured token, or a 404
  for a removed model) can't loop the worker forever, transient failures are
  counted in a separate `transient_extractions` table — independent of
  `retry_count`. After `search.extract_worker_max_transient_retries` (default 5)
  **consecutive** transient failures the blob stops being re-attempted and one
  distinct *"giving up"* WARNING is logged; a successful extraction resets the
  counter (#153, resolved).
- **Configuration** — an OCR engine that is named but not installed, or a name
  docling does not register (#248), or a docling that is installed but cannot
  be imported — a partial `uv sync` that dropped one of its dependencies
  (#405). Not the blob's fault and not fixable by retrying, so it is held on
  the same transient counter and **never** burns `retry_count`. A missing
  engine logs one WARNING per process naming it and the way out; a docling
  that will not import logs the per-blob `transient extractor error`
  WARNING, carrying the import error and the `uv sync` repair. A scanned
  PDF is stored as `lightweight-empty` only when docling is not installed
  at all, or ran and found no text (`extractor_ocr_engine = "none"`, or
  `auto` with no engine installed).
- **Poison-pill** — corrupt PDF, encrypted, parser raise, anything else.
  Recorded in `failed_extractions` with `retry_count += 1`, permanently
  skipped once `retry_count >= search.extract_worker_max_retries` (default 3).
  That includes an attachment that **claims to be a PDF and is not one**: an
  attachment's MIME type and filename are whatever the sender wrote, so the
  docling fallback is restricted to PDF input and refuses an HTML or
  OpenDocument file labelled `.pdf` instead of handing it to the backend for
  that format.

Extracted text is stripped of NUL bytes before it is stored (#249). Postgres `TEXT`
rejects `\x00`, and a document that contains one would otherwise fail its
INSERT and be recorded as a poison-pill under the extractor name `unexpected` —
permanently, since the same bytes always re-extract to the same NUL.

```bash
uv run localmail list-failed-extractions      # show recorded poison-pills
uv run localmail retry-failed-extractions     # clear failed + stuck-transient state so they re-queue
```

## Headless secret storage

By default IMAP passwords and Gmail refresh tokens go in the OS keyring, which
is the right place on a desktop: your login unlocks it.

**On a headless host it cannot work.** A lingering systemd *user* service starts
at boot with no PAM session, and the gnome-keyring `login` collection is
unlocked by PAM at interactive login and by nothing else. So the collection is
locked, every read raises `KeyringLocked`, the daemon dies, `Restart=always`
brings it back, and it dies again — until someone SSHes in and unlocks it by
hand. That is not a misconfiguration to fix; it is what a login keyring is.

Point localmail at a file instead:

```toml
[secrets]
backend = "file"
# file_path = "~/.config/localmail/secrets.json"   # this is the default
```

The file is written 0600 through an atomic rename, so a reader never sees a
partial write and the secret is never briefly world-readable. **File permissions
are the only protection**, deliberately — the disk is already encrypted, and
anyone who can read a 0600 file owned by the service user is already that user
or root. If the mode is ever found readable by group or other, reads are
**refused** with the exact `chmod` to run rather than quietly using it.

The *directory* is graded too, because write access to a directory allows
renaming the entries inside it whatever their own modes — so a writable parent
lets somebody swap the 0600 file for one of their own and the mode check still
passes. A **world-writable** parent is refused (`chmod o-w`); a
**group-writable** one logs one warning per process and carries on, since a
directory you created under the common umask-002 + private-group setup lands at
0775 with your own group and is safe in practice. Read and execute bits are
ignored — `~/.config` is routinely 0755, and listing a directory reveals only
the file's name.

To move an existing install without re-driving the Gmail consent flow on a
machine with no browser, unlock the keyring one final time and copy across:

```bash
uv run localmail migrate-secrets --dry-run   # show what would move
uv run localmail migrate-secrets             # copy keyring -> file
# then set backend = "file" and restart
```

The keyring is left intact, so the migration is re-runnable and reversible by
just switching `backend` back.

## GUI server

`localmail serve` exposes the local archive over a small HTTPS API consumed
by the desktop client (and any other downstream tool that wants a network
boundary instead of direct DB access). Routes live under `/v1/`:
`auth`, `accounts`, `messages`, `attachments`, `changes`, `search`,
`capabilities`, `version`, `health`.

```bash
# 1. One-time: create a TLS cert (self-signed is fine for localhost / LAN).
uv run localmail rotate-tls \
  --cert ~/.config/localmail/tls.crt \
  --key  ~/.config/localmail/tls.key

# 2. Create an API user (argon2id-hashed password in the DB).
uv run localmail add-api-user alice

# 3. Run the server.
uv run localmail serve \
  --bind 127.0.0.1 --port 8443 \
  --tls-cert ~/.config/localmail/tls.crt \
  --tls-key  ~/.config/localmail/tls.key
```

`--bind 0.0.0.0` requires TLS (refused otherwise). `--no-tls` is only
honoured on `127.0.0.1` for local dev.

The read surface, all bearer-authenticated except `version` and `health`, and
all scoped to the caller's account grants:

| Route | Purpose |
| --- | --- |
| `POST /v1/auth/login`, `/refresh`, `/logout`, `/change-password`; `GET /v1/auth/whoami` | Session tokens. An API key is refused by `refresh` and `logout`. |
| `GET /v1/accounts`, `GET /v1/accounts/{id}/folders` | Granted accounts and their folders. |
| `GET /v1/messages` | Keyset date-ordered browse (see below). |
| `GET /v1/messages/{id}?headers=compact\|full\|list` | One message. |
| `GET /v1/messages/{id}/raw` | The stored RFC822 bytes (`message/rfc822`). |
| `GET /v1/messages/{id}/attachments/{index}[/text]` | An attachment by position, or its extracted text (`api_minor` ≥ 2). |
| `GET /v1/attachments/{sha256}[/text]` | An attachment by hash (`Range`, `ETag`, always a download), or its extracted text. |
| `POST /v1/search` | Hybrid search (see below). |
| `GET /v1/changes`, `POST /v1/changes/ack` | Live tail and server-side polling cursors (see below). |
| `GET /v1/capabilities`, `GET /v1/version`, `GET /v1/health` | Feature flags, versions, liveness + DB check. |

Admin-only JSON routes live under `/v1/admin/` (`accounts`, `users`,
`api-keys`, `imports`, `daemon`) and the server-rendered admin UI under
`/admin/`; an API key never reaches either.

`api_minor` on `GET /v1/version` is the feature signal for additions that an
older server would silently ignore or misread:

| `api_minor` | Added |
| --- | --- |
| 1 | `GET /v1/messages/{id}?headers=list` |
| 2 | `GET /v1/messages/{id}/attachments/{index}[/text]`; `offset`/`limit` paging on both text routes |
| 3 | `fields` and `snippet_chars` on `POST /v1/search` (HTTP only; the MCP tool takes neither) |
| 4 | Web-search syntax in the search query: `OR`, `"phrase"`, `-word` |
| 5 | Attachment file names match the query; `attachment_filename` and `attachments` in `fields`; paging past a pool grow no longer repeats page 1 |
| 6 | `filters.attachment_name` (DSL `attachment_name:`) and the `date_local` hit field |
| 7 | The query's words match attachments' extracted text; `-word` excludes on it; a date-sorted hit found only through an attachment carries a snippet |
| 8 | An image shown inside the HTML body (up to 1 MB) no longer counts as an attachment (`has_attachment`, `has:attachment`, a hit's `has_attachments`); attachment entries carry `embedded` |
| 9 | `from_me` on every search hit, `/v1/messages` and `/v1/changes` row and message detail; `filters.from_me` (DSL `from_me:true`, `from_me:false`) |
| 10 | Leaving mail out: `filters.not_from`, `not_to`, `not_subject`, `not_attachment_name`, `not_lang`, and `-from:`, `-label:` and the like in the query |
| 11 | `from_me` also counts the other addresses listed on an account; `other_addresses` on the admin account detail, create and patch bodies |

### Giving another process access (API keys)

An API key lets a bot, a cron job, or an AI agent read the archive without a
password and without a token that expires.

```bash
localmail add-api-key my_mail_bot --grant work --grant personal
# lmk_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

The key is printed once, to stdout, and stored only as a SHA-256 — it cannot be
recovered. Everything else the command says goes to stderr, so
`KEY=$(localmail add-api-key my_mail_bot --grant work)` captures exactly the key.

The consumer presents it as an ordinary bearer credential, which works for both
`/v1/*` and `/mcp`:

```bash
curl -H "Authorization: Bearer $KEY" https://localhost:8443/v1/messages
```

A key reads only the accounts it was granted, and **never** reaches an admin
route — a leaked key cannot mint another key or change account configuration.

A key **never expires**, so a consumer must not send it to `/v1/auth/refresh`
or `/v1/auth/logout` — both refuse it with a 400. Refreshing used to hand back
an ordinary session token and destroy the key, which nothing can recover; a bot
simply keeps presenting the key it was given.

To rotate: `localmail revoke-api-key my_mail_bot` then `localmail add-api-key
my_mail_bot`. The account grants survive, so there is nothing to re-tick; the
old key stops working the moment it is revoked.

Admins can do all of this at **/admin/api-keys** in the web UI instead. Ticking
accounts there when re-keying an existing bot **adds** grants and never removes
them — take one away with `localmail revoke-account NAME ACCOUNT`.

### Login rate-limit config

```toml
[auth]
# Login rate-limit thresholds (all Postgres-backed; survive
# uvicorn --workers N and serve restarts).
login_per_user_max = 5
login_per_user_window_s = 60
login_per_ip_max = 20
login_per_ip_window_s = 60
login_global_max = 30
login_global_window_s = 60
login_attempt_retention_s = 86400  # 24h
login_cleanup_interval_s = 300     # 5m
```

> The three login-rate-limit caps (global / per-IP / per-user) are
> Postgres-backed, so they survive `localmail serve` restarts and apply
> consistently across `uvicorn --workers N`. Behind a reverse proxy,
> configure `auth.trusted_proxies` (see below) so the per-IP cap reads
> the real client from `X-Forwarded-For` instead of the proxy's IP.

### Behind a reverse proxy

The login rate limiter has separate global, per-IP, and per-user caps.
Behind a reverse proxy, `request.client.host` is the proxy's address —
not the real client — so every login appears to come from the proxy
and the per-IP cap collapses into a copy of the global cap.

Configure `auth.trusted_proxies` (a list of CIDRs) to recover the real
client IP from `X-Forwarded-For`. The list governs both admission ("is
this socket peer a trusted proxy?") and peeling ("which XFF entries
are proxies vs the client?"). Right-to-left peel of XFF — identical
to nginx's `set_real_ip_from` / Caddy's `trusted_proxies` semantics.

```toml
[auth]
# Same-host nginx/Caddy/Traefik fronting localmail serve on 127.0.0.1:
trusted_proxies = ["127.0.0.0/8"]

# Reverse proxy on a separate host in a private LAN:
# trusted_proxies = ["10.0.0.0/8", "127.0.0.0/8"]

# For a CDN/edge proxy (Cloudflare, Fastly, etc.) fetch the operator's
# current published IP ranges (e.g. https://www.cloudflare.com/ips/);
# they change over time, don't hard-code stale CIDRs from this README.

# Hard cap on entries we walk before giving up. Defaults to 3
# (client → CDN → ALB → app). Bump if your chain is longer.
# trusted_proxies_max_hops = 3
```

Default is `[]` — unchanged behaviour; the socket peer is used. Bad
CIDR values fail loud at config load.

**Do not combine this with `uvicorn --forwarded-allow-ips`.** That flag
rewrites `request.client.host` to the XFF-derived value before the
FastAPI handler runs, which defeats the admission check and lets any
direct client spoof the per-IP cap.

**Make sure your proxy actually sets `X-Forwarded-For`.** When the
socket peer is trusted but no XFF header is present (or it's empty),
the resolver falls back to the proxy's own IP — every client behind
that misconfigured proxy then lands in a single per-IP rate-limit
bucket. This is a proxy-config bug, not a localmail bug, but the
symptom (legitimate users tripping the per-IP cap) looks the same.
nginx: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`.
Caddy and Traefik set it by default.

### Browse & search pagination

`GET /v1/messages` returns one keyset-paginated page of messages in
`COALESCE(internal_date, date_sent) DESC NULLS LAST, id DESC` order
(the same ordering the search subsystem and `/v1/changes` use). The
response carries `next_cursor`; pass it back as `?cursor=…` to walk
the archive. The cursor is opaque (URL-safe base64) — do not parse it
client-side.

`/v1/messages` is the canonical **backfill / "load older"** endpoint;
`/v1/changes` is the live-tail subscription (capped at 200 rows per
call, with or without a `since` cursor). Clients use `/v1/messages`
for initial mail-list load and history scroll, and `/v1/changes` for
polling new arrivals. Each row of either carries `from_me` (`api_minor` ≥ 9):
whether the sender's address is one of your accounts' addresses. It repeats
the `From:` header; see "Mail the user sent" below.

`GET /v1/messages/{id}` takes `headers=compact|full|list`. `compact` (the
default) omits the `headers` key; `full` returns an object keyed by the header
name as spelled on the wire, each value that name's occurrences; `list` returns
one `{name, value}` entry per occurrence **in wire order**, which is what a
`Received` chain or an `Authentication-Results` sequence needs — an object
cannot express order across names, and splits `Received` from `received`. Any
other value is a 400. Grouping `list` by name reproduces `full` exactly.

`headers=list` is announced by `api_minor >= 1` on `GET /v1/version`: an older
server answers the unknown mode with 200 and no `headers` key.

`GET /v1/messages/{id}/attachments/{index}` serves attachment `index` — its
0-based position in the `attachments` array `GET /v1/messages/{id}` returns —
with the same bytes, `Range`, `ETag` and download headers as
`GET /v1/attachments/{sha256}`. Use it when the download should keep *this*
entry's name: a blob is content-addressed, so the hash route can only offer
one of the names it is carried under. Also use it when a message carries two
attachments of one filename. The index counts inline parts too, exactly as
the array does. An index past the end is a 404.

Extracted text is paged by **character** on both
`GET /v1/attachments/{sha256}/text` and
`GET /v1/messages/{id}/attachments/{index}/text`: pass `offset` and `limit`,
and read the next page from `next_offset` (`null` at the end). Omitting both
returns the whole text in `text`, as before; the four new keys are present
either way. Do not compute the next offset from
`text.length` in JavaScript — it counts UTF-16 units, not characters, and
skips text on any page containing a character above U+FFFF.

```json
{"text": "…", "offset": 0, "limit": 20000, "total": 128875, "next_offset": 20000}
```

Both are announced by `api_minor >= 2`. An older server answers the index
route with a 404 indistinguishable from a missing message, and — the silent
half — ignores `offset`/`limit`, returning the whole text with no
`next_offset`, so check the version before relying on paging.

### Server-side polling cursors

A client that keeps its own `since` cursor re-reads the 200-message tail
whenever it restarts. That is harmless for a mail UI, but not for a
consumer that turns each new message into work — it would replay old
mail. Such a client can stay stateless by letting the server hold the
cursor:

```
GET  /v1/changes?subscription=my-agent      → {"new_messages": [...], "next_cursor": "1234"}
POST /v1/changes/ack  {"subscription": "my-agent", "cursor": "1234"}   → 204
```

Poll, process, ack. Semantics:

- `subscription` and `since` are **mutually exclusive** (400) — pick a
  server-side or a client-side cursor, not both.
- **First use of a name starts at the current tip**, so the first poll
  returns nothing and a new subscriber never replays history. Poll once
  at startup to establish the subscription before you need it.
- Cursors are scoped per api-user *and* per name, and are **only**
  advanced by an ack — polling never advances them, so a crash between
  poll and ack redelivers rather than drops.
- **Acks never rewind.** A stale or replayed ack is a no-op, so retries
  are safe. For the same reason a cursor past the newest message is
  rejected (400) instead of silencing the subscription: only ack a
  `next_cursor` you were actually given.
- A name is 1–64 chars of `[A-Za-z0-9_-]`, capped at
  `[serve] max_subscriptions_per_user` (default 32) distinct names per
  user. Use a small set of stable names, not one per process or run.

`POST /v1/search` supports two cursor flavours, transparently:

- **Pool cursor** (`"<token>:<page>"`) — paged result from the
  hybrid retrieval pool. When the page advances past the cached pool
  and `can_grow_pool=true`, the route doubles `candidates_per_arm` up
  to `candidates_per_arm_max` (default 800), then flips
  `next_cursor` to `null`. The grown pool leaves out every hit already
  served and keeps the same token, so each message arrives once per paging
  session (#426; before `api_minor` 5, page 3 onwards repeated page 1).
  Re-presenting the cursor for a page served before a grow is a 409, like
  an expired one; the cursor that triggered the grow, and every later one,
  still works. A grow that finds nothing unseen is grown again, up to the
  cap, so no page before the last comes back empty.
- **Keyset cursor** (`"K|"` / `"KT|"` descending, `"KA|"` / `"KAT|"`
  ascending, each followed by base64) — used for `sort=date` and for any
  blank-query search, backed by a scan over
  `COALESCE(internal_date, date_sent)` (lexical when there is free text).
  Unbounded scroll; no pool cap. Same recall as the lexical retrieval arm.
  The prefix carries the direction — so a cursor paged back on its own
  continues the order it was minted in — and the `T` marks a cursor from a
  text walk, which is what makes the paging rule below enforceable.
  Treat the whole string as opaque; the prefixes are an internal
  discriminator, not API.

`sort_order` is `"asc"` or `"desc"` (default `"desc"`), and modifies
whichever `sort` criterion is in force. Ascending therefore requires that
the sort **resolve** to `date` — state it, or omit it on a query with
nothing to rank: `sort=rank` with `sort_order=asc` is a 400 — the rank path
serves a bounded candidate pool, so reversing it would return the least
relevant of the top hits rather than of the archive.

**A query with no free text cannot be ranked, and stating `sort=rank`
for one is a 400.** "No free text" is decided *after* the filter
operators are lifted out, so it covers a blank `query` and one made only
of operators (`subject:invoice`, `has:attachment`, `lang:en`, …). Such a
query has always been answered by the date walk — the lexical arms have
no terms and the vector arms would rank by distance to the embedding of
the empty string — so the stated `rank` was being dropped. It is reported
now rather than dropped, which is this API's rule for any stated
parameter the server will not honour.

The remedy is to **omit `sort`**, which resolves to the branch that
actually serves the request (`date` here, `rank` as soon as there is text
to rank), or to state `sort=date`. Omitting is what every paging client
already does, and what the desktop GUI does for a filter-only search.

**Every search response reports which ordering ran, as `sort_applied`**
(`"rank"` or `"date"`). That is the *resolution*, not the request — so a
client that omits `sort`, as the paragraph above recommends, can still tell
the user what it got. It is present on every branch, including a page that
comes back with `next_cursor: null` and the empty page a caller with no
account grants receives, which is why it is a field rather than something a
client infers from the cursor's prefix. A `serve` predating it omits the key;
clients should fall back to showing the request rather than guessing. Closes
[#345](https://github.com/hherb/localmail/issues/345).

**Every response also reports whether the query could be ranked at all, as
`rankable`.** `sort_applied` cannot answer that: a `date` you asked for and a
`date` imposed on a textless query are the same value there. Read `rankable`
if you offer the user a choice of ordering — it is what tells you whether
relevance is genuinely unavailable for this query or was merely not chosen.
Like `sort_applied` it is present on every branch and absent from a `serve`
predating it, in which case assume nothing rather than guessing. Closes
[#353](https://github.com/hherb/localmail/issues/353).

`sort_order=asc` on such a query is consequently **honoured**, not
refused: with no stated sort the request resolves to `date`, so it walks
the archive oldest-first and its cursor continues ascending. It used to
be a 400 naming `sort=rank`, a path the request would never have taken.
Both halves closed [#324](https://github.com/hherb/localmail/issues/324).

**Filters are honoured or refused, never dropped.** `query` is optional (omit
it or send `null`): a request with only `filters` is a search, answered newest
first. An unknown filter key is a 400 naming it, with a suggestion when one
is close (`has_attachments` is not `has_attachment`). An unknown top-level
field is a 400 too. Both used to be ignored, which answered a filtered
question with unfiltered results and a 200. `has_attachment: false` now means
"only messages without attachments" (DSL `has:no-attachment`) where it used
to be dropped. A filter value in the wrong format — a bad date, a non-numeric
id, an empty `lang` or one containing whitespace or quotes — is a 400 even
for a caller with no account grants. So is a NUL character (U+0000) or a
lone surrogate (such as JSON `"\ud800"`) in `query`, `from`, `to`, `subject`
or `lang`: Postgres text cannot hold either, and each used to be an unhandled
500 ([#377](https://github.com/hherb/localmail/issues/377)). They are refused
rather than stripped, since a stripped query is a different question. The
same holds for an operator typed into `query` whose value has a fixed shape:
`after:`, `before:`, `has:`, `account_id:` or `folder_id:` with no value, or
an id that is not plain ASCII digits (`account_id:abc`, `account_id:-1`), is a 400. Each used to be
kept as free text, so `has:"` searched for the word "has"
([#378](https://github.com/hherb/localmail/issues/378)). A text operator with
no value (`subject: meeting`, `reply to: bob`) is still ordinary text.
In `from:`, `to:`, `subject:` and `label:` the characters `%`, `_` and `\`
stand for themselves; before `api_minor` 10 they were wildcards. One of
those fixed-shape operators, or `from_me:`, with a `-` in front
(`-from_me:true`, `-has:attachment`, `-after:2026-01-01`) is a 400 as well,
naming the operator and, for `has:` and `from_me:`, the form to write
(`from_me:false`, `has:no-attachment`). It used to be read as words, split
at the colon: `-has:attachment` left out mail holding the word `has` and
required the word `attachment`, with a 200
([#496](https://github.com/hherb/localmail/issues/496)). In front of a text
operator (`-from:alice`) a `-` leaves that mail out, see below. `lang` takes a list as well as a string (`["en", "de"]` matches
either), and each member is held to the same rules; an empty list is refused, since it would match every language. A value of the wrong JSON type, or
out of range (a number for `lang`, `"limit": 500`, a string for `fields`, a
body that is not a JSON object), is a problem+json 400 too, its `detail` one
`location: message` per error (`fields.1: Input should be a valid string`).
So is a body that is not JSON (`body: JSON decode error at position 1: …`) or
not UTF-8 (`body: There was an error parsing the body`);
it used to be FastAPI's 422 with an array `detail`
([#370](https://github.com/hherb/localmail/issues/370)). That holds for
`/v1/search` only; other routes still answer 422. Pydantic still coerces where
it can (`"yes"` for `has_attachment` reads as `true`). An empty string for
`from`, `to`, `subject`, `attachment_name` or a date is an absent filter.
`attachment_name` (`api_minor` ≥ 6; DSL `attachment_name:`) keeps only
messages where some attachment's file name contains the value,
case-insensitively, with `_` and `%` literal. It is unindexed: on the
132k-message Mac archive a filter-only search for a name that matches
nothing walks the archive in ~0.2 s (warm), while a common one returns in
2 ms. Every hit's
`has_attachments` describes the message; it used to report whether the
*matched text* came from an attachment. Since `api_minor` 8
([#365](https://github.com/hherb/localmail/issues/365)) an image the HTML body
shows through `<img src="cid:…">` (a logo, a signature image) does not count,
so a message with nothing else has no attachments. A shown image over 1 MB
still counts, since that is usually a photo a mail app placed in the body, and
so does anything that is not an image by its type or file name. An embedded
image is listed with `"embedded": true` and is downloadable, and
`attachment_name` still finds it. The desktop GUI lists the files and keeps
embedded images behind a "Show N embedded images" toggle. The parts beside the HTML body in a
`multipart/related` are stored wherever that container sits (inside
`multipart/alternative` or `multipart/mixed` too, the shape most mail clients
send), after the mail's other parts; messages stored before
[#484](https://github.com/hherb/localmail/issues/484) was fixed gain them from
`localmail backfill-nested-attachments`. A `cid:` reference in
CSS or in a `background` attribute is not recognised and leaves the image
counted, as does an unusually large HTML body (over 1,000,000 characters, 30,000
tags or 20,000 distinct words, or a length times distinct words over
10,000,000,000). Messages stored before the upgrade count as
they did until `localmail backfill-embedded-attachments` has run.


**Leaving mail out** (`api_minor` ≥ 10,
[#498](https://github.com/hherb/localmail/issues/498)). `filters.not_from`,
`not_to`, `not_subject`, `not_attachment_name` and `not_lang` each take a
string or a list of strings and leave out the mail the filter without `not_`
would return for it:

```json
{"query": "invoice", "filters": {"not_from": ["noreply@", "newsletter"], "not_lang": "de"}}
```

- In the query text the same is a `-` in front of the operator:
  `-from:newsletter`, `-to:`, `-subject:`, `-attachment_name:`, `-lang:`, and
  also `-label:`, `-account:` and `-folder:`, which have no structured
  form. Quote a value with spaces: `-from:"Anna Schmidt"`.
- Folders, labels and accounts are named in full: Gmail's trash is
  `-folder:"[Gmail]/Trash"` (`[Gmail]/Bin` in some countries). A name nothing
  has leaves nothing out; the server logs a warning, the answer does not say.
- An exclusion holds for the whole query, so `-from:alice OR -from:bob` is a
  400. Leave the `OR` out: both apply anyway.
- Every exclusion applies, whether from the filters, the query or both, and
  beside a positive filter on the same field (`from:acme -from:bob`). A query
  holds at most 100; more is a 400.
- What cannot be compared is kept: mail with no sender, no subject or no
  detected language is not left out by `not_from`, `not_subject` or
  `not_lang`.
- `null` and an empty list exclude nothing. An empty string is a 400, and so
  are `-from: alice` with a space after the colon, `--from:alice` with two
  dashes, and a language that is not a two-letter code (`-lang:german`).
- The dash is the only negation. `NOT from:alice` and `- from:alice` are the
  filter `from:alice`, beside the word "not" in the first.
- An older server refuses the filters with a 400, but reads `-from:alice` in
  the query as words, *requiring* the word "alice", with a 200. Check
  `api_minor` before sending it.
- To search for the literal text, quote the whole token: `"-from:alice"`.

**Mail the user sent: `from_me`** (`api_minor` ≥ 9,
[#493](https://github.com/hherb/localmail/issues/493)). Every search hit,
every `/v1/messages` and `/v1/changes` row and the message detail carry
`from_me`: `true` when the message's sender address is an address of one of
your accounts, compared without regard to case and surrounding spaces, tabs
and line breaks,
and `false` otherwise (also for a message with no sender). A Gmail address
is read the way Gmail reads it: the dots before the `@` and a `+suffix` do
not matter, and `googlemail.com` is `gmail.com`, so an account stored as
`first.last@gmail.com` matches mail sent as `firstlast@gmail.com`. Every
other domain keeps its dots and suffixes.
`filters.from_me: false` leaves such mail out of a search ("which invoices
did I *receive*?"), and `true` keeps only it; the query operator is
`from_me:true` / `from_me:false`. A value that is not a JSON boolean is a
400 naming `from_me` (`"true"` and `1` are not coerced, over HTTP or MCP), an operator value
other than `true` or `false` is refused, and so is a filter that contradicts
an operator in `query`.

- **"Your accounts" are the accounts the calling user or API key is
  granted.** Mail from one of your accounts to another is marked. An address
  that belongs to an account you may not read is not, so the flag tells a
  restricted key nothing about accounts it cannot see. `localmail search` on
  the command line has no user and compares with every account.
- **It repeats the `From:` header and is not proof.** Anyone can write your
  address into that header, and such a message is marked as sent by you.
  It does not check that a message is in a Sent folder.
- **If you also send from other addresses** (an alias, an old address), list
  them on the account: `/admin` → Accounts → the account → "Other addresses
  you send from" (`api_minor` ≥ 11; `other_addresses` in the admin API). They
  count for old mail at once, and for everyone granted the account. Do not
  change the account's email for this: it is also the IMAP login.
- **Cost:** on a 40,000-message archive of which 3,508 messages are from
  the user, a date-ordered page takes 0.6 ms unfiltered, 1.3 ms with
  `from_me:false` and 3.5 ms with `from_me:true`. `from_me:true` with no
  query text walks the archive until it has a page, so with no such mail at
  all it reads everything: 55 ms there. There is no index for it.
- **Check it after an upgrade:** every message in a Sent folder should be
  marked. If an account's are not, it sends under an address that is not
  listed on it.

An apostrophe or unclosed quote in `query` (`O'Brien`, `don't`) no longer
swallows the filters: they are composed ahead of the query text, so no quote
in the text can reach a folder, date or attachment filter. Such a query used
to answer 200 with every filter silently dropped, or a 400 naming the open
quote when the result failed to parse. Closes
[#367](https://github.com/hherb/localmail/issues/367). An apostrophe is
ordinary text, not a quote: `O'Brien` matches a message containing `O'Brien`
(it used to be read as `OBrien` and match nothing lexically). Only `"`
quotes, so write a multi-word operator value as `from:"Anna Schmidt"`; the
undocumented `from:'Anna Schmidt'` no longer works. Closes
[#373](https://github.com/hherb/localmail/issues/373). Operators in the text
still count, though: if `query` carries one that conflicts with a structured
filter (`"query": "from:bob"` with `"filters": {"from": "alice"}`), the
query's value now wins where the filter's used to. Both are silent, and
[#369](https://github.com/hherb/localmail/issues/369) tracks refusing the
conflict instead; until then, don't send both. The desktop client resolves
it for you: an operator typed over a contradicting filter chip replaces that
chip's value when you search. A structured date must be a single token of
ASCII digits (`2024-01-15`, or `2024-1-15` as the query syntax allows);
`2024-01- 15` is refused rather than split. The MCP tools likewise refuse an
argument they do not declare, as a tool error that names it
([#368](https://github.com/hherb/localmail/issues/368)). Closes
[#364](https://github.com/hherb/localmail/issues/364).

When paging, send the cursor back with the same `query` and filters and
**leave `sort` and `sort_order` unset**. The cursor already carries the
ordering it continues, so a stated value that contradicts it on either
axis is a 400 rather than a silent restart at page 1 of a differently
ordered search.

A cursor carries a position, not a query, so re-sending a *different*
`query` or different filters alongside it is undefined — the same way it
always has been. **Dropping the query entirely is the one case that is
caught**: a cursor minted by a text search records that it came from one,
so paging it with no query is a 400 telling you to re-send it, rather than
the next slice of your whole archive returned as a continuation. Cursors
from a blank-query walk have no text walk to continue and page with or
without a query, which is what keeps that refusal from forbidding
blank-query pagination.

If a paged cursor's underlying pool was evicted from the in-memory
cache (TTL expiry, LRU eviction, or `serve` restart) the route
returns HTTP 409 with `type: /problems/search-cursor-expired`. The
GUI handles this transparently by re-issuing the original query
without a cursor and skipping past rows it already holds.

The two failures are different kinds and want different client handling. A
**409** is recoverable — the request was well formed and only the pool is gone,
so re-running it without a cursor continues where the user was. A **400** is
permanent for that cursor: re-issuing the identical pair cannot succeed, so a
client must retire the cursor rather than let infinite scroll re-fire it behind
an error banner. The desktop GUI does both, and never states a `sort` it knows
the server will refuse — not on a request that carries a cursor, and not a
`rank` on a query with nothing to rank — which is what makes both 400s
unreachable from it rather than merely handled. Its sort selector renders
`sort_applied` rather than the request, and disables **Relevance** when the
server reports the query is not `rankable`, so the control cannot assert an
ordering that is not in effect. The reason is rendered as text beside the
selector — not a tooltip, which a disabled control cannot make reachable by
keyboard — and clicking the ordering already on screen still records it as
your preference for the next search
([#354](https://github.com/hherb/localmail/issues/354),
[#353](https://github.com/hherb/localmail/issues/353)).

Wire `date` on every paginated response (`/v1/messages`, `/v1/search`,
`/v1/changes`) is `COALESCE(internal_date, date_sent)` — the same key
the SQL sorts by — so the displayed ordering always matches the field.
Legacy archives can backfill IMAP `INTERNALDATE` via
`localmail backfill-internal-date` once after upgrade.

Before [#415](https://github.com/hherb/localmail/issues/415), synced
`INTERNALDATE`s were stored as the host's local time read in the Postgres
session's time zone, so a hit could show a date hours in the future and
`sort=date` misordered it against rows dated by `Date:`. New mail is stored
correctly. Repair existing rows once with
`localmail backfill-internal-date --refetch`, which re-reads every value from
the server (body-free FETCHes only). Restart the sync daemon first. Rows it
cannot repair keep their old value and are counted: messages no longer on the
server, and messages returned without a usable date. A mailbox it cannot read
(refused, or its UIDVALIDITY changed) is named and the command exits 1; run
`localmail sync`, then the command again. Paused accounts are named and
skipped; repair one with `--account NAME`.

#### Compact hits: `fields` and `snippet_chars` (`api_minor` ≥ 3)

`POST /v1/search` accepts two optional fields:

- `fields`: a list of hit keys to return. Each hit then carries **exactly**
  those keys, in a fixed order. The permitted names are the default hit keys
  plus `snippet`, the plain-text snippet. (`snippet_html` is the same string
  under its historical name: the server has never emitted markup into it, so
  it is raw message text and a consumer rendering it as HTML must escape it.)
  The envelope (`next_cursor`, `sort_applied`, `rankable`, `rewrite_*`, …) is
  never projected. Since `api_minor` 5 two more opt-in names exist (#426):
  `attachment_filename`, the file whose extracted text matched (`null`
  unless the best match was an attachment's text; a file-*name* match leaves
  it `null`), and `attachments`, every
  attachment the message carries as `{filename, sha256, content_type, size, embedded}`,
  the `GET /v1/messages/{id}` entry shape, in stored order. A malformed
  stored entry keeps its position with every field `null` (`embedded` is
  `false`), so entry *i* is
  still `/v1/messages/{id}/attachments/{i}`. `attachments` costs one query
  per page, only when named. Since `api_minor` 6, `date_local` is the
  `Date:` header's instant on the **sender's own clock**
  (`"2023-07-12T09:58:24+10:00"`), where `date` is in the server's
  Postgres session zone and may be the arrival time instead. It is `null` when the message has no parseable
  `Date:` or the header says `-0000` (local zone unknown). One query per
  page, only when named (~3 ms warm for 50 hits on a 132k archive), plus a
  full read of any message whose header block passes 64 KiB.
- `snippet_chars`: the width of the snippet window, between 1 and
  `[search] snippet_max_chars` (default 1000). A cut window may gain a `…`
  at either end, so the text is at most `snippet_chars + 2` characters.
  Each page, continuations included, takes the width stated on its own
  request.

An unknown or empty `fields`, a `fields` list of more than 48 entries
(duplicates count; there are 15 hit fields), or an out-of-range or
non-integer `snippet_chars`, is a 400 problem+json. That holds for a caller granted no
accounts too. Omit both for today's response, unchanged.

A search with no free text (filters only), and any `sort=date` search, takes
the date walk, which returns an empty snippet. The one exception
(`api_minor` ≥ 7): on `sort=date`, a hit that matched only through an
attachment's text carries a snippet from the matching passage, sized by
`snippet_chars`, with `attachment_filename` naming the file. A hit whose
subject, body or file names matched still has none.

Example, the smallest useful hit for an agent:
`{"query": "invoice", "fields": ["message_id", "subject", "date", "snippet"], "snippet_chars": 120}`.

## MCP server

`localmail serve` can also expose the archive to AI agents over the
[Model Context Protocol](https://modelcontextprotocol.io/). The MCP server is
mounted **inside the same `localmail serve` app** at `/mcp` over Streamable HTTP
(no new listener; same TLS rules as `serve`). It is read-only and gives an agent
the archive's read surface as MCP tools.

Enable it with the optional extra plus a config flag (both required; default
off):

```bash
uv sync --extra extraction --extra mcp   # pulls mcp>=1.30.0; name both extras,
                                         # or uv uninstalls the one you leave out
```

```toml
[mcp]
enabled = true
```

If the extra is absent, `serve` still runs and logs an INFO line skipping the
mount. The endpoint is `https://<host>:<port>/mcp`.

Auth is an **opaque bearer token** reusing `api_tokens`: an agent obtains a token
via `POST /v1/auth/login` (refresh via `/v1/auth/refresh`) and passes it as
`Authorization: Bearer <token>`. Every tool is scoped to the user's per-account
grants (`localmail grant-account`), so a new user sees no mail until granted.

A spec-strict client can also **discover** that `/mcp` is a protected resource
(RFC 9728): an unauthenticated request gets a `401` whose `WWW-Authenticate`
challenge points at `/.well-known/oauth-protected-resource/mcp`, served at the
origin root. By default localmail is not an OAuth authorization server —
discovery only advertises the resource; the token is obtained out-of-band via
`/v1/auth/login`. Set `[mcp].resource_server_url` to the externally reachable
origin so the challenge and metadata are correct behind a proxy.

For zero-config MCP client onboarding localmail can optionally act as an **OAuth
2.1 authorization server**: enable it with `[mcp] authorization_server_enabled =
true` plus `[serve] state_signing_key = "<>=32 chars>"` (required; `serve` fails
loud if absent). The operator sets only `[mcp] resource_server_url`; the AS
issuer and all OAuth endpoints are auto-derived as `<resource_server_url>/mcp`.
A spec-strict client (e.g. Claude Desktop) then self-onboards via Dynamic Client
Registration, a browser login + consent screen (the user logs in with their
existing api_user credentials — no new user accounts are created), and PKCE
code exchange. Access tokens are stored in the existing `api_tokens` table, so
the per-user account ACL and `localmail grant-account` grants are unchanged.
Tokens auto-refresh; a browser re-login is needed only after ~30 days of
inactivity, on revocation (`localmail revoke-admin-sessions` cuts off access
tokens, refresh tokens **and** any authorization code still mid-flight), on
detected refresh-token reuse (a rotated token
replayed → the whole refresh chain is revoked **and the access tokens issued
from it are purged immediately** rather than lingering until expiry, RFC 9700
§4.14.2), or if the user is disabled. localmail also validates the RFC 8707
`resource` indicator at `/authorize` and binds the issued access/refresh
tokens' audience to `<origin>/mcp`, enforced on every `/mcp` request,
including after `authorization_server_enabled` is switched back off while
tokens it issued are still live (`/v1` REST is unaffected); set `[mcp] oauth_require_resource_indicator =
true` to make the `resource` parameter mandatory rather than optional. See
[docs/mcp-usage.md](docs/mcp-usage.md) for the
full operator guide including token lifetimes, DCR safeguards, and known
limitations.

Five read-only tools:

- `search` — hybrid lexical + vector search; page forward with `next_cursor`.
  Ranked by relevance, with equally relevant messages ordered newest first;
  `sort="date"` orders strictly by date instead. Filters are flat parameters
  (`account_ids`, `folder_ids`, `date_from`, `date_to`, `from_addr`, `to`,
  `subject`, `attachment_name`, `has_attachment`, `lang`, `from_me`, and
  `not_from`, `not_to`, `not_subject`, `not_attachment_name`, `not_lang`), plus
  `smart`; it takes no `fields` or `snippet_chars`.
- `get_message` — one message's headers, body, and attachment list;
  `headers` is `compact` (default), `full` or `list` as on
  `GET /v1/messages/{id}`.
- `get_attachment` — an attachment's extracted **text** or metadata (never raw
  bytes; download those from `GET /v1/attachments/{sha256}`).
- `list_messages` — keyset date-ordered browse, newest first.
- `list_accounts` — the accounts the agent may read.

See [docs/mcp-usage.md](docs/mcp-usage.md) for the full operator + agent guide
(setup flow, tool parameters, ACL scoping, and the config block).

## GUI client

A Tauri 2 + Svelte 5 desktop client lives in [gui/](gui/). It talks to a
running `localmail serve` instance over HTTPS and provides search,
message-reading, attachment download, and connection / account management.
See [gui/README.md](gui/README.md) for develop / build instructions.

**Downloads.** An attachment or raw message over 100 MiB is refused. A
download has a 300 s budget, body included (other GUI requests have 15 s), so
100 MiB needs at least ~2.8 Mbit/s; running out of it is reported as
`Timeout: {"seconds":300}` rather than a generic read error, and other transport
failures name their cause (e.g. `Connection refused`, or the OS's own timeout
for a server gone mid-download). A saved attachment is written to a temporary
file and renamed into place, so a failed save (a full disk) leaves the chosen
file as it was, never truncated. The temporary file sits beside the chosen
one, so its folder must be writable. Every other server response is capped
too: a JSON reply over 100 MiB fails with `TooLarge`, and an error reply's
text is kept only up to 64 KiB (the HTTP status is always reported).

**Admin mode.** When the logged-in user has `is_admin`, the header shows an
**Admin** button opening an admin overlay, driven over the same bearer token
the viewer already uses (no cookie, no CSRF; a native client carries no
ambient credential). Two panels are built:

- **Accounts** — account CRUD, pause/resume sync, IMAP password storage, and
  test-connection.
- **Daemon** — a self-refreshing status view (process state, per-worker
  heartbeats, recent log) plus controls, mirroring the web `/admin/daemon`
  panel. Reload and per-account restart-sync work regardless of who owns the
  daemon process; the start/stop/restart lifecycle buttons are disabled when
  the daemon is supervised externally (launchd / systemd), which is the case
  under the recommended two-agent deployment. A rejected control (a busy-guard
  **409**) surfaces as a visible message, never an inert button; it stays
  until your next action, while "Request accepted." clears after 5 seconds.

Users and Imports panels are not built yet; use the web admin at `/admin/*`
for those. Gmail **Connect** (OAuth) is likewise still web-only.

```bash
cd gui
npm install
npm run tauri dev          # development window with hot reload
npm run tauri build        # produces a platform-specific release bundle
```

## Development

```bash
uv sync --extra extraction --extra mcp
uv run pytest                # full suite (3000+ tests); DB tests skipped if no Postgres
uv run localmail --help
```

Two uv pitfalls: every `uv sync` must name both extras (uv prunes what a sync
does not name, silently removing docling, rapidocr and the MCP server), and
`uv sync --dry-run` is **not** read-only on uv 0.11 — it can replace the
environment. `uv lock --dry-run` is read-only. If `VIRTUAL_ENV` points at some
other venv, `unset VIRTUAL_ENV` before `uv run`. CI tests both Python 3.12 and
3.13, passing `--python` explicitly because `.python-version` otherwise wins.

`tests/conftest.py` auto-skips DB-dependent tests if no Postgres is reachable
at `LOCALMAIL_TEST_DSN` (defaults to
`postgresql://localmail:local%40%40mail@localhost:5532/localmail_test` — a
separate database from the live archive, so tests can't clobber real data).

**Only one test run may use a given test database at a time.** Every test
truncates every data table, so a second concurrent run would delete the first
one's seeded rows — silently, since the truncate succeeds. The suite takes a
Postgres advisory lock on the database for the length of the run; a second one
prints

```
waiting for another test run to release the test database 'localmail_test';
set LOCALMAIL_TEST_DSN to run against your own.
```

and then proceeds once the first finishes, or fails after
`LOCALMAIL_TEST_DB_LOCK_TIMEOUT_S` (default 600) seconds. To run two suites at
once, give each its own database via `LOCALMAIL_TEST_DSN` — the lock is keyed
on the database name, so distinct databases never block each other.

**The suite leaves one small database behind, on purpose.** The tests of that
lock take their own locks in a second database, named after the test database
(`localmail_test_lockprobe` by default). It is created on first use and kept:
dropping a database makes Postgres wait for a checkpoint that syncs every file
the test run created, which added up to 90 seconds to each run. If you drop a
scratch test database yourself after a run, expect that wait, and drop its
`_lockprobe` sibling too.

**The standalone acceptance harnesses take the same lock.** The five
`tests/acceptance/run_*.py` scripts truncate the same tables against the same
DSN, so until #337 they could corrupt a running suite exactly as a second
suite would. Each now holds the lock from `apply_migrations` to the end of its
run; started beside a suite, a harness prints the same waiting notice and then
proceeds. A harness that cannot get the lock inside the budget exits **3** —
distinct from the `1` an eval returns when it fails its own gates, so a shell
loop can tell "someone else is running" from "the numbers regressed".

Nothing is required of a harness author beyond wrapping the database work:

```python
with harness_db_lock(dsn):
    apply_migrations(dsn)
    ...
```

and that is enforced rather than remembered. The harnesses are not collected
by pytest — they match no `python_files` pattern, so no fixture can arm them —
so `tests/test_acceptance_harness_lock.py` walks each entry point's **AST**
and fails if a call that reaches the database sits outside the lock, following
`main` into the helpers it calls and reporting anything that runs at import
time. It enumerates the entry points from the filesystem, so a sixth harness is
in scope the day it is added, and a separate check fails if any other module in
that directory touches the database without being either an entry point or an
allowlisted library. The rule reads the AST rather than the text because every
harness names the helper in prose while explaining why it calls it.

The lock is re-checked rather than trusted: it rides an idle connection that a
restart or an idle-session reaper can drop in silence, so each harness verifies
it still holds the lock on the way out — and before any truncate that comes
long after acquisition. A lapsed lock fails the run instead of quietly
producing wrong numbers.

An autouse fixture closes every connection pool a test opened and did not
close. Two things leak them: `create_app` opens its pool eagerly and closes it
only in the FastAPI lifespan, so an app built without running one — a bare
`create_app(...)`, or `TestClient(app)` used without `with` — keeps it; and
`Daemon.stop()`/`join()` do not close `self.pool`, so daemon and searcher tests
keep theirs. Either way the connections are held until the garbage collector
reaches the pool, which then reports `RuntimeError: cannot join current thread`
against whatever unrelated test happened to be running at the time.

Nothing is required of a test that builds an app or a daemon. The one rule is
that a test module must import `localmail.serve.app` at **module scope**, never
inside a function, because the fixture patches the pool seam before the test
runs and pytest imports every collected module first. (The `localmail.db` seam
needs no such rule — `conftest.py` imports that module itself.)

You do not have to remember the rule for it to be enforced. A source scan over
every `.py` under `tests/` catches the two import spellings it can see and
names the offending line; and because no scan can enumerate the rest —
`importlib.import_module`, `__import__`, or a lazy import inside `src/`, which
`serve_cmd` has — the fixture also checks at teardown that nothing arrived
after it looked, and fails the test that let it in.

CI: `.github/workflows/python-ci.yml` runs the full pytest suite on every
push to `main` and every PR touching `src/`, `tests/`, `migrations/`,
`pyproject.toml`, `uv.lock`, or the workflow itself. The runner uses a
`pgvector/pgvector:pg18` service container so migration 0004's
`CREATE EXTENSION vector` clause works without extra setup. The Tauri/Svelte
GUI is covered by a separate `.github/workflows/gui-ci.yml`.

## Search

`localmail` ships a hybrid lexical (tsvector) + vector (pgvector) search
subsystem. Once initial backfill completes, you can search the local archive
from the CLI, from Python, or via the GUI / HTTPS API.

- **Phase 1** — message-body hybrid search (RRF fuse of three retrieval arms,
  optionally followed by a cross-encoder rerank, off by default — see
  `reranker_enabled` under [Tuning](#tuning)).
- **Phase 2** — attachment-text search: PDFs, DOCX, etc. are decoded by
  `docling` (install the `extraction` extra), chunked, embedded, and joined
  into the same fused result list.

### Setup

```bash
# Apply migrations (creates message_chunks, attachment_text tables, indexes).
uv run localmail init-db

# Backfill message-body embeddings. First run downloads ~1.2 GB of model
# weights into the system temp directory, unless you set a persistent model
# cache first (see "Set a persistent model cache" below). This also drains
# the `messages.body_lang` queue via `lingua-language-detector` once
# embedding finishes, so `lang:` filters work without a second command.
uv run localmail embed-backfill

# (Optional) Run only the body_lang pass — useful when chunks/embeddings
# are already up to date but body_lang is not (e.g. after upgrading from a
# pre-body_lang archive).
uv run localmail lang-backfill

# After LOWERING body_lang_min_confidence / body_lang_min_text_chars, or
# swapping the detector: re-open the rows the stricter policy declined.
# Without this they stay declined and the looser setting has no effect on
# them.
uv run localmail lang-backfill --retry-declined

# After changing the detector POLICY rather than a threshold (upgrading
# localmail, flipping body_lang_low_accuracy): discard every existing label
# and re-detect. --retry-declined cannot do this — a row carrying a wrong
# label is neither pending nor declined. Prompts unless --yes.
uv run localmail lang-backfill --relabel

# (Optional, Phase 2) Backfill attachment text for an existing archive.
# Requires the docling optional dep: `uv sync --extra extraction --extra mcp`.
uv run localmail extract-backfill

# Progress at any time (body_lang_populated / _pending / _declined):
uv run localmail search-status
```

`search-status` splits unlabelled messages into two counts.
`body_lang_pending` is work the detector will actually claim;
`body_lang_declined` is rows it has already run on and turned away — bodies
below `body_lang_min_text_chars`, detections below `body_lang_min_confidence`,
and bodies that made the detector raise. A steady non-zero `declined` is
normal (separator lines, bare URLs, one-word replies). Only
`--retry-declined` moves rows back from `declined` to `pending`; only
`--relabel` re-opens rows that already carry a label.

The running daemon also detects language on its own, one
`body_lang_detect_batch_size` slice per embed-worker sweep, so a backlog
drains without any of the commands above — it just takes longer, since each
sweep pays a poll interval. Reach for `lang-backfill` when you want a large
backlog cleared now (a fresh archive, or after `--relabel`); leave it to the
daemon otherwise.

Tracking URLs are stripped from the body before detection. Marketing and
newsletter mail is largely tracking links whose path segments are long runs
of high-entropy characters, and a language detector reads that as a
low-resource language: before this was fixed, 17% of all labels on a live
100k-message archive named a language with no plausible presence in it
(#255). A body that is *only* URLs normalises to nothing and is declined
rather than guessed at.

### Search from the CLI

```bash
uv run localmail search "Berlin conference"
uv run localmail search "invoice has:attachment after:2025-01-01 from:anna"
uv run localmail search "Heizung" --format json | jq
uv run localmail search "minutes lang:en before:2025-06-01"   # language + date filters
```

Free text requires every word, and accepts web-search syntax
([#419](https://github.com/hherb/localmail/issues/419)): `invoice OR bill`
matches either word (`or` in any case counts, so `cats or dogs` means
either), `"payment overdue"` the exact phrase, and `invoice -anthropic`
excludes a word. A dash standing alone (`Order confirmation - Qantas`) is a
separator, not an exclusion. Single quotes do not make a phrase.

The filter flags (`--from`, `--after`, `--has-attachment`, `--label`, …)
are applied whatever the query text holds: an unclosed `"` in the query no
longer swallows them ([#374](https://github.com/hherb/localmail/issues/374)).
`"` is stripped from a flag value, and a value with nothing else in it
(`--from '""'`) is a usage error. When the query text carries the same
operator as a single-valued flag (`from:bob` with `--from alice`), the
query's wins; `account:` and `folder:` are combined with `--account` and
`--folder`, and a `has:` contradicting `--has-attachment` is refused
(a usage error, exit 2).

An excluded word is excluded on every ordering, `--smart` synonyms included;
it is matched against the message's subject, body, addresses, (since
`api_minor` 5) attachment file names and (since `api_minor` 7) the
attachments' extracted text. Required words and phrases are exact on `sort=date` (HTTP and
MCP; the CLI has no sort flag); the default relevance ordering also returns
semantic neighbours that lack them.
A query of only exclusions (`-anthropic`) has nothing to rank, so it is
answered date-ordered. The syntax is announced by `api_minor >= 4` on
`GET /v1/version`; an older server reads `OR` and quotes as plain words and
`-word` as a *required* word.

Words also match attachment **file names** (`api_minor >= 5`, #426), at the
subject's weight: `"2312 Herb Fee Proposal 230712.pdf"` finds the message
carrying that file, and so does a fragment of it (`230712`, `Fee Proposal`).
Lexically, a query's required words must all sit in the name or all in
the message: split between the two, the words match neither (the relevance
ordering's semantic neighbours can still return it). A query that a message
with no words at all would satisfy (`-acme OR -beta`) is matched against the
message alone, never its file names.

Words also match the **extracted text of attachments** (`api_minor >= 7`,
[#475](https://github.com/hherb/localmail/issues/475)), as keywords and not
only by meaning: a booking code, an invoice number or a name that occurs
only inside a PDF finds the message, usually near the top under the relevance
ordering, and listed under `sort=date`. A code joined to other text by `/`,
`.`, `:` or `@` (`invoices/AB1234`) is indexed as one word, so the code alone
does not find it. The whole document is read, however
long. The rule is per document: the required words must all occur in one
attachment (anywhere in it), or all in the message, or all in the file
names. A word in the body and another in the attachment, or in two
different attachments, match lexically neither. A `"phrase"` matches where
its words are adjacent in the document. Text is only searchable once the
attachment has been extracted and chunked (`localmail search-status`).
A query of more than 2,000 distinct words does not search attachment text
by keyword; the message and its file names are still searched, and its
`-word` exclusions still apply to attachment text.

DSL operators: `from:`, `to:`, `subject:`, `label:`, `account:`, `folder:`,
`account_id:N`, `folder_id:N`, `after:YYYY-MM-DD`, `before:YYYY-MM-DD`,
`attachment_name:` (a case-insensitive substring of any attachment's file
name),
`lang:XX` (ISO 639-1 code; matches the `messages.body_lang` column populated
per-message by `lingua-language-detector`), `has:attachment` and
`has:no-attachment` (an image of up to 1 MB embedded in the HTML body is not an attachment;
any other `has:` value is refused — a 400 over HTTP and
MCP, a usage error with exit 2 on the CLI), `from_me:true` and
`from_me:false` (mail whose sender address is one of your accounts'
addresses, the other addresses listed on them included, or the rest; any other value is refused the same way). A `-` in
front of `has:`, `from_me:`, `after:`, `before:`, `account_id:` or
`folder_id:` is refused the same way too: write `from_me:false` or
`has:no-attachment`. A `-` in front of any other operator leaves that mail
out: `-from:newsletter`, `-folder:"[Gmail]/Trash"`, `-lang:de`; several all
apply. On the command line put the whole query in quotes, and `--` before it
if it starts with a dash, after any flags:
`localmail search --format json -- "-from:newsletter invoice"`. Each operator
may appear multiple times where it makes sense (e.g. multiple `lang:`
accumulate; `lang:en lang:de` matches either). Bodies shorter than
`search.body_lang_min_text_chars` (default 20) and detections below
`search.body_lang_min_confidence` (default 0.65) stay NULL and are excluded
from `lang:` queries.

### Smart query rewriting (`--smart`, opt-in)

```bash
uv run localmail search "tax stuff from the accountant last summer" --smart
```

`--smart` runs the free-text part of your query through an LLM before searching
(a **local** [Ollama](https://ollama.com) model by default; an OpenAI-compatible
or Anthropic cloud model if you choose — see below). The model is asked to produce
three things:

- a cleaner, semantically richer **rewritten query** for the vector arm,
- a few **synonym/expansion terms** OR-ed into the lexical (keyword) arms to
  broaden recall (capped by `search.rewriter_max_expansion_terms`), and
- **structured filters inferred from natural language** — e.g. "last summer"
  becomes `after:`/`before:`, "from the accountant" can fill `from:`.

**Explicit operators always win.** A filter you typed yourself (`after:`,
`from:`, `subject:`, …) is never overwritten by the model — the LLM only fills
slots you left empty. The model never invents `account:`, `folder:`, or `lang:`
filters.

With the default Ollama backend everything stays on the host: the query text is
sent only to your local Ollama instance, never to a remote service. (If you
switch `rewriter_backend` to `openai` or `anthropic`, the free-text query is
sent to that provider — choose accordingly.) If the LLM is unreachable, the
request times out, or the model returns malformed output, the search **falls
through to the original query** and prints a one-line `note: --smart rewrite
skipped …` (your search still runs — it's just not rewritten).

Setup (default, local Ollama): install Ollama and pull the model once
(`ollama pull granite4.1:3b-q8_0`), then enable the feature in `config.toml`:

```toml
[search]
rewriter_enabled_by_default = true       # build the rewriter at startup
rewriter_backend = "ollama"              # "ollama" (default) | "openai" | "anthropic"
rewriter_model = "granite4.1:3b-q8_0"    # set to match the chosen backend
rewriter_timeout_s = 10.0                # fall through if the LLM is slower
rewriter_max_expansion_terms = 8         # cap on synonyms OR-ed into the lexical arms
ollama_host = "http://localhost:11434"   # must include the scheme
rewriter_cache_size = 128                # cache repeated --smart rewrites; 0 disables
rewriter_cache_ttl_s = 1200              # cache entry lifetime in seconds
```

The base URL of whichever backend you pick (`ollama_host`,
`rewriter_openai_base_url`, `rewriter_anthropic_base_url`) is validated at
startup and must carry an `http://` or `https://` scheme and a host —
`localhost:11434` is **not** enough. A bad value degrades to "no `--smart`"
and logs one line naming the setting, rather than reporting "could not reach
the rewriter service" on every search.

To use a cloud model instead, set `rewriter_backend` and point `rewriter_model`
at that provider's model. The API key is read from an environment variable
(named by `rewriter_openai_api_key_env` / `rewriter_anthropic_api_key_env`,
default `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`) and is **never** written to
config or the database; an unset key degrades to "no `--smart`":

```toml
[search]
rewriter_enabled_by_default = true
rewriter_backend = "anthropic"           # or "openai"
rewriter_model = "claude-haiku-4-5"      # an "openai" example: "gpt-4o-mini"
rewriter_max_tokens = 1024               # cap on generated tokens (cloud backends)
# OpenAI-compatible base URL (includes /v1, per the OpenAI SDK convention):
# rewriter_openai_base_url = "https://api.openai.com/v1"
# Anthropic base URL (origin only; the client appends /v1/messages):
# rewriter_anthropic_base_url = "https://api.anthropic.com"
```

Without `rewriter_enabled_by_default = true`, passing `--smart` reports that no
rewriter is configured. Non-`--smart` search is completely unchanged.

Successful rewrites are memoised in a bounded per-process LRU+TTL cache keyed on
`(today, free_text)`, so a repeated identical `--smart` query skips a fresh
Ollama call (the date is part of the key, so relative dates like "last summer"
re-resolve after midnight). Failures are never cached. Set
`rewriter_cache_size = 0` to disable the cache entirely.

The same rewrite is available over the network read surfaces: `POST /v1/search`
accepts a `smart` boolean in the request body, and the MCP `search` tool a
`smart` parameter. Unlike the CLI — which hard-errors when no rewriter is
configured — the wire endpoints degrade gracefully: an un-rewritten search runs
instead.

Every search response describes what happened to the rewrite via four fields:

- `rewrite_status` — one of `applied`, `unavailable` (smart requested but no
  rewriter configured), `failed` (the rewrite errored), `not_attempted` (a
  continuation page — `smart` applies to page 1 only), or `not_requested`.
- `rewrite_note` — an optional curated, actionable detail (e.g. which
  `ollama pull` fixes a missing model). `null` when there's nothing to say.
- `rewrite_note_code` — a stable, machine-readable partner to `rewrite_note`
  for clients that want to switch on the cause without parsing prose: one of
  `missing_model`, `unreachable`, `unparseable` (the three `failed` causes),
  `not_configured` (`unavailable`), `continuation_page` (`not_attempted`), or
  `null` whenever `rewrite_note` is `null`.
- `rewrite_skipped` — kept for back-compat; `true` only for `unavailable` and
  `failed`.

### Search from Python

```python
from localmail.search import create_searcher

searcher = create_searcher()
# allowed_account_ids is required and has no default: None = no ACL (the whole
# archive), or a list of account ids to scope every retrieval arm to.
page = searcher.search("Berlin conference", allowed_account_ids=None, page_size=20)
for r in page.results:
    print(r.rank, r.score, r.subject, r.snippet)

# Page 2:
page2 = searcher.continue_page(page.search_token, page=2)

# Needle-in-haystack — widen the candidate pool:
# (the next page after a grow; already-served hits are left out)
deeper = searcher.grow_pool(page.search_token, candidates_per_arm=200, page=3)
```

### Embedding model

The default model is **EmbeddingGemma-300M** (`google/embeddinggemma-300m`),
distributed under the [Gemma Terms of Use](https://ai.google.dev/gemma/terms).
The model weights are downloaded at runtime by fastembed; by using the
default you accept those terms.

For a strictly Apache-2.0 alternative:

```toml
[search]
embedding_model = "Snowflake/snowflake-arctic-embed-l-v2.0"
embedding_dim = 1024
```

Re-run `localmail embed-backfill` after switching models (the design
supports coexisting `embedding_v1` / `embedding_v2` columns for in-place
migration — see Phase 5).

**Set a persistent model cache on any always-on deployment:**

```toml
[search]
fastembed_cache_dir = "~/.cache/fastembed"
```

fastembed's default cache is `/tmp/fastembed_cache`, and most Linux distros
clear `/tmp` on boot. After a reboot the daemon then re-downloads ~1 GB on
startup — and if it is killed mid-download (a `Restart=always` unit whose
service exits, say), the partially-written cache leaves a snapshot symlink
pointing at a blob that does not exist. Every subsequent start dies with
`onnxruntime … NO_SUCHFILE: Load model … model.onnx failed`, i.e. a restart
loop that never converges. A cache directory outside `/tmp` avoids both the
re-download and the loop. The optional reranker's model goes there too.

**Upgrading with a `~` in this setting:** localmail before 2027 did not
expand it, so the model sits in a directory literally named `~`, under
whichever directory localmail was started from. Stop localmail and move
`./~/.cache/fastembed` from there to `~/.cache/fastembed`, or the next start
downloads the model again. To remove the leftover, type `rm -r ./~`:
`rm -r ~` deletes your home directory.

### Tuning

All knobs live in `[search]` in `~/.config/localmail/config.toml`. The
defaults are calibrated for hundreds of thousands of messages on a
modern laptop. The most likely knobs to touch:

- `candidates_per_arm` (default 50) — increase for hard queries
- `candidates_per_arm_max` (default 800) — ceiling for transparent
  `grow_pool` growth on the `/v1/search` cursor path; once hit,
  `next_cursor` flips to null
- `rerank_pool_size` (default 100) — sized so the first `sort=rank` page
  fills the GUI's `limit=50` and one follow-up serves from cache before
  `grow_pool` fires
- `reranker_enabled` (default **false**) — the CPU-bound cross-encoder
  rerank pass overruns request timeouts when the cursor's `grow_pool`
  doubles the pool repeatedly (50 → 100 → 200 → 400 → 800). Flip to
  `true` on GPU hosts via `config.toml`.

  With it on, a reranker that misbehaves degrades rather than failing the
  search, at two granularities. If it *raises*, the whole batch falls back
  to the fused RRF scores. If it returns a *non-finite* score (NaN, ±inf),
  only those rows are affected: they are ranked **below every row the model
  did score**, because a NaN cannot be ordered at all — one in the page's
  sort key silently reorders rows whose own scores were fine — and
  "relevance unknown" is not a claim to relevance. They are ranked last
  rather than given their fused RRF score, which is a different scale
  entirely (RRF is positive and never above `1/61`; a cross-encoder returns
  raw logits, routinely negative), so splicing one in would promote the one
  row the model could not judge above the ones it judged and rejected.

  Either way there is one WARNING on the `localmail.search.searcher` logger
  naming the model; the non-finite one also says how many rows were
  affected, e.g.

  ```
  reranker 'jinaai/jina-reranker-v2-base-multilingual' returned 1 non-finite
  score(s) of 100 — ranking those rows below every row it did score
  ```

  A steady non-zero count there means the model is not usable for this
  archive. Search still works: the affected rows sink to the bottom of the
  pool and everything else keeps its cross-encoder ranking. If *no* score in
  a batch is usable the line reads `returned no usable scores` and that page
  falls back whole, at fused-RRF quality.
- `chunk_size_tokens` (default 512) — smaller for short messages
- `body_lang_enabled` (default true) — set false to skip language detection
- `body_lang_min_confidence` (default 0.65) — lower to label more messages
  (and accept more wrong labels); raise to be stricter. Lowering it only
  affects rows the detector has not seen yet; run `localmail lang-backfill
  --retry-declined` to apply it to rows the old floor turned away
- `body_lang_low_accuracy` (default **false**) — lingua's trigram-only mode.
  Measured on a live 100k-message archive it mislabels far more mail while
  costing *more* memory (239 MB vs 227 MB) and running 2.3× slower, so it is
  off by default; set true only on a memory-constrained host
- `embed_worker_idle_backoff_max_steps` (default 6) — how far the background
  worker stretches its poll interval when it finds nothing to do, capping the
  sleep at `embed_worker_poll_interval_s × (1 + steps)` (35 s at the
  defaults). A sweep counts as idle only when *neither* the embedding queue
  nor the language-detection queue advanced. Set `0` to poll at a fixed
  interval

### Acceptance evaluation

The Phase-1 acceptance harness lives at `tests/acceptance/run_recall_eval.py`.
It seeds a synthetic multilingual corpus, runs the embed worker, then evaluates
recall@K and MRR@K against a ground-truth query set:

```bash
LOCALMAIL_TEST_DSN=postgresql://... \
  PYTHONPATH=src:. uv run python tests/acceptance/run_recall_eval.py \
  --queries tests/fixtures/multilingual_queries.json \
  --k 20
```

Phase-1 gates: recall@20 >= 80% and MRR@20 >= 0.5 for de/en/es/ja.
Norwegian is reported but not gated. Author 20 queries per language in
`tests/fixtures/multilingual_queries.json` (see the `.example.json` for
format) before running the gate.

A companion sweep harness at `tests/acceptance/run_rrf_k_sweep.py` seeds
the corpus once and re-evaluates the query suite for each candidate
`rrf_k`, so the expensive embed pass is not repeated. Pass `--corpus
attachment` to exercise arm 4. The current default (`rrf_k=60`) was
verified against both synthetic corpora in #35 — see that issue for
the full table.

`tests/acceptance/run_chunk_insert_bench.py` times the chunking loop's
row-by-row vs batched-`executemany` chunk INSERTs. The #5 measurement
showed the loop is tokenization-bound (not INSERT-bound), so the
production loop stays row-by-row — see that issue for the full table.

## License

localmail is free software, licensed under the **GNU Affero General Public
License v3.0 or later** (`AGPL-3.0-or-later`). See [LICENSE](LICENSE) for the
full text.

The AGPL's network-use clause (section 13) matters here: if you run a modified
localmail as a network-accessible service (e.g. the `serve` HTTP/MCP server),
you must offer the corresponding source of your modified version to its users.

Each source file carries an SPDX header
(`# SPDX-License-Identifier: AGPL-3.0-or-later`) so its license travels with the
file even when copied out of this repository.
