# Sync model

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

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

  **An account over its quota is retried after minutes, not seconds**
  (`reconnect.py`, session 119). Gmail answers the first command after a login
  that itself succeeds with `BYE [OVERQUOTA] Account exceeded command or
  bandwidth limits.` On the DGX that lasted about half an hour at a time for
  `hherb-dmc` through 2 January 2027, with passes that worked in between. At
  the 60 s ceiling both workers logged in once a minute against an account
  already over its limit: 364 poll passes in 15 hours, two tracebacks each.
  No mail was lost; the next pass resumes from the last checkpoint.
  - **Why that account was over its quota is not known.** Its first sync
    (92,000 messages) had finished the night before, but `List-subscriptions`
    stored 490,000 in the same two days without one refusal. Other clients of
    the same mailbox were not looked at.
  - **Two backoffs, one per kind of failure** (`ReconnectBackoff`): 1 s → 60 s
    for anything else, 5 min → 15 min for a quota refusal. They do not advance
    each other: a dropped connection says nothing about the quota, and a
    refusal proves the connection works. Both start over when a poll pass
    works, or when an IDLE session held for more than `MAX_BACKOFF_SECONDS`.
  - **15 min is the ceiling because INBOX waits behind it too.** Once the
    quota is back, new mail is at most that late, at about 100 logins a day
    for each worker while it is not (1,400 before).
  - **`is_over_quota` reads the error text**, since imaplib raises a BYE as a
    plain `IMAP4.abort`: RFC 5530's `[OVERQUOTA]` code, or Gmail's wording
    without it. Only IMAP errors count, anywhere in the `raise … from` chain,
    so the same words in a mail being parsed do not.
  - **The refusal is one WARNING with no traceback** (`report_failure`): the
    server's answer is the whole story. Other failures keep `… crashed for
    <account>` at ERROR with the traceback.
  - **The wait re-beats `reconnecting` every `HEARTBEAT_SECONDS`**
    (`wait_reconnecting`), ordinary waits included. A worker that waits on
    purpose for 15 min would otherwise read `STALE` after
    `heartbeat_stale_seconds` (120). The pieces are counted down rather than
    read off a clock, so a test can freeze `time.monotonic`.
  - Not done: the two workers of one account do not share the refusal (each
    finds out with its own login), and the wait is not kept across a restart.
    So `localmail daemon restart-account N` tries at once.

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
  [src/localmail/retry.py](../../src/localmail/retry.py). Signal handlers install in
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
[tests/test_sync_concurrent_writers.py](../../tests/test_sync_concurrent_writers.py).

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
  partial unique indexes (`messages_acct_msgid_rawsha_uniq`,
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
  the collector**: [src/localmail/blob_temps.py](../../src/localmail/blob_temps.py)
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
lives in the pure [src/localmail/uids.py](../../src/localmail/uids.py)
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
  [src/localmail/fetch_retry.py](../../src/localmail/fetch_retry.py). *Still present*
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

### Two different messages under one `Message-Id` (#503)

**Both are kept: losing mail is not acceptable** (operator ruling, 2027-01-01).
Until migration `0042` the dedup key was `(account_id, message_id)`, so the
second mail was dropped and only its label survived, on the first one's row.

- **The rule is the pure `message_identity`**: one message only when sender,
  recipients, subject, date and body are equal. What may differ is what
  delivery adds to the header block. In doubt the answer is "different": a
  second row for one message is visible and harmless, the opposite is silent
  loss. A mailing list's footer therefore makes a second row.
- **Measured on the DGX** (2027-01-01, all 39,446 mails in All Mail): four mails
  had been dropped, and every pair differs in `Date`. Two pairs share the
  sender but not the subject, one differs only in date and body, and **one only
  in the date**. No pair differs in the sender, which is all #503 proposed to
  compare. No honest copy with other bytes turned up, so nothing would have been
  stored twice.
- **The body is compared as bytes without white space, not as parsed parts.**
  The parser reports an attached mail as an empty part (#485), so two mails
  differing only there would look equal. It also costs nothing on a mail built
  to be slow to parse.
- **Always from `raw_bytes`, never from the stored columns**: those hold what the
  parser of their day made of the mail.
- **The lookup asks for the same bytes first** (`_existing_message_id`), which
  answers nearly every re-sighting. Only a miss reads bodies, at most
  `MAX_SAME_ID_COMPARED` (20), so a sender who reuses one ID for ever cannot
  make each arrival cost more. A copy of an older one is stored again.
- **The index holds the raw hash, not the rule.** `messages_acct_msgid_rawsha_uniq`
  stops two threads from storing the same bytes twice. Two threads that store two
  *different-bytes* copies of one message at the same moment both succeed: a
  duplicate, accepted. Gmail serves the same bytes under every label.
- **Migrate before restarting.** The new code on the old index raises
  `RuntimeError` for a second mail, which lands in `failed_messages`
  (`retry-failed` stores it later). The old code on the new index works as it
  did.

**`localmail recover-dropped-messages`** (`dropped_recovery.py`) gets back what was
dropped before.

- One FETCH of `RFC822.SIZE` and the `Date` header per mail picks suspects: a UID
  with no label, or with another size or date than its row. The body decides.
- **Being a suspect proves nothing**: Gmail reports a wrong `RFC822.SIZE` for
  33 DGX mails whose bytes are exactly the stored ones.
- **The UID without a label is the stored mail's.** `message_labels` is keyed by
  message and mailbox, so the dropped mail's UID overwrote it. `_settle` looks at
  that other UID first and links this one only if the row has lost its label.
- A mail with the same size *and* date as the stored one, in a folder that does
  not hold the stored one, is not found.
- If storing fails, the wrong label goes anyway: left behind, it would make
  every `retry-failed` collide on `(mailbox_id, uid)`.

### Stored ids with white space around them (#504)

The parser of July 2026 kept the white space of a folded `Message-Id` header, so
1,811 DGX rows held `' <a@b>'`. (CPython 3.12 hands the parser the space a folded
value starts with, 3.13 does not; both keep trailing white space.) Today's parser
strips it, the dedup compares text, and such a mail seen again got a second row.
Two had, when an old mail was filed under a new Gmail label. `In-Reply-To` was not
stripped until #504 either. NULs go before the strip: one in front of an id would
otherwise shield the white space behind it.

**`localmail repair-message-ids`** (`message_id_repair.py`) rewrites the stored ids
and merges the pairs.

- **Only rows with equal `raw_sha256` are merged**, because a merge deletes a row
  (operator rulings, 2027-01-01: merge identical copies; losing mail is not
  acceptable). Two rows under one id with other bytes both stay.
- **The older row survives**, with its chunks; the other row's chunks and its
  `failed_embeddings` rows go. `/v1/changes` reports insertions only, so a client
  that kept the removed id learns of it by a 404. If the removed row was the
  newest in the archive, acking it is a 400 until the next mail is stored.
- **What the parser derived is the older row's** (attachment entries, for one). A
  host that has not run `backfill-nested-attachments` may not see a nested image
  only the newer row listed until it does; the bytes are the same.
- **Both rows in one folder**: the label keeps the higher UID, as sync would.
- **`_merge` locks both rows `FOR UPDATE` before it reads the labels.** The
  daemon may be storing a label on the row to be deleted; the lock waits for it,
  and the cascade would otherwise delete a label nobody had read.
- **One race is left, and costs a `retry-failed`.** Sync looks a mail up without
  locking its row. If the merge deletes that row before sync stores the label,
  the label's foreign key fails and the mail goes to `failed_messages`, bytes
  included; `retry-failed` then finds the surviving row (without the flags). A
  lock in sync would cost a query on every mail seen again, for a window of
  milliseconds per merged pair.
- **Each pair is printed as soon as it is committed**: a run that stops returns no
  result, and the next one no longer sees the removed row.
- **The older row takes the newer one's `internal_date` when it has none.** An
  archive account has no server to fetch it from again.
- **Each repaired row is its own transaction**, so the daemon waits for one row at
  most. If the daemon stores a clean copy between the lookup and the write, the
  unique index stops the run, and the next run merges the two.
- **A row, or its copy, that is gone at the write is left alone**, counted in
  `skipped`, and the command exits 1. Without migration 0042 the old unique index
  stops every run at the same pair, so the command then names `init-db`.
- **The rule is `normalize_message_id`, in Python**: `btrim` and `str.strip` do not
  strip the same characters.
- **Run it before `recover-dropped-messages`.** That command looks a suspect up by
  its clean id, so a padded row that becomes a suspect (Gmail misreports its
  size, for example) would be stored a second time. (Running this afterwards
  merges them again.)
