# NEXT_SESSION.md — localmail handoff

> **Status as of 2026-12-26 (session 106).** `main` is **`767496f`** (#477
> merged: keyword search over attachment text, migration `0040`).
>
> **One open PR: #478** on `fix/daemon-stop-latency`, based on `main` at
> `767496f`: the IDLE wait hears a stop and no longer spins on a dropped
> connection, INBOX mail announced at a bad moment is no longer missed, **and
> this handoff**. Reviewed, and the findings fixed. No migration, no config
> change.
>
> **The DGX runs `767496f`** with `0040` applied (deployed before this session
> started; checked here). **The Mac does not**: it still needs #476 and #477
> together, and it is not reachable from the DGX.
>
> **Session 106 ran on the DGX**, in a worktree with its own venv.
>
> **Open issues: 22** (#479 and #480 filed from #478's review). **Open Dependabot alerts: 4** (#71, #242, #243,
> #245), each left open for a reason recorded in CLAUDE.md's December round.
>
> **`hherb-dmc`'s Gmail refresh token is expired on the Mac** (carried, not
> re-checked). Fix (yours, needs a browser): `localmail oauth-login
> hherb-dmc`, then `launchctl kickstart -k gui/$(id -u)/com.localmail.daemon`.
>
> **Leftover worktrees:** `.claude/worktrees/bottie-bearer-token-dbc203` on
> the Mac (carried; ask before removing), and
> `~/src/localmail-wt/daemon-stop` on the DGX (this session's; remove it once
> #478 is merged: `git worktree remove ~/src/localmail-wt/daemon-stop`).

## Project context (1-minute version)

`localmail` mirrors IMAP accounts (Gmail OAuth or password) into Postgres, and
is **strictly read-only w.r.t. IMAP**. The database is canonical for accounts.

- **Daemon** (IDLE + poll per account), **web admin UI** (HTMX).
- **Hybrid search**, the HTTPS `/v1` server, a remote **MCP server**, and the
  opt-in `--smart` rewriter.
- **Tauri 2 + Svelte 5 GUI** under `gui/`.
- **kastellan** consumes `/v1` over REST with an API key.

## What we shipped this session

### #477's deploy on the DGX, checked

- `0040` applied, both services on `767496f`, `api_minor` 7,
  `attachment_texts_unchunked` 0, no pending chunks.
- **Exact codes:** ten codes that occur in one attachment and in no message
  were all found. The date page returned exactly the carrying messages. On the
  ranked page a carrier was at place 1 (six times), 2 (three times) and 5
  (once), so "its message comes first" does not always hold.
- **A whole ranked search on the live archive** (not measured before): 268 to
  370 ms; the date page 47 to 113 ms.
- **New limit found:** a code joined to other text by `/`, `.`, `:` or `@` is
  not found by keyword (71 of 849 sampled occurrences, 8%). See "What's next" 3.

### PR #478 on `fix/daemon-stop-latency`

| SHA | What |
|---|---|
| `88bfadc` | The IDLE wait hears a stop; a dropped connection is reopened instead of spinning; the shutdown warning names threads |
| `f0eb6f7` | this handoff |
| next | the review's fixes, and this handoff updated |

- **Stop latency:** a stop took 30 s minus the time already waited (27.4 s
  for a stop 3 s into a wait), 0.4 s now. Every account respawn paid it too.
- **The spin:** a server that closed the connection without a BYE made the
  loop go round without a pause, writing a heartbeat each time, until the
  next renewal (up to 10 min), logging nothing. Not known to have happened on
  either host; it would show as a busy CPU and no log line.
- **Fixed from the review** (all but the last predate the PR):
  - INBOX is synced at every IDLE renewal. Mail announced in the reply to a
    sync command was missed until the next notification.
  - The reconnect backoff starts over after a session that held over 60 s.
    From the seventh drop in a daemon's life every reconnect waited 60 s.
  - On a stop the closing DONE and LOGOUT wait 5 s each, not 60 s.
  - Tearing down one account warns about a stuck thread (it logged "stopped
    workers"), and the later shutdown warning names it too.
  - Wrong statements in the comments, README, manual and this file.
- **Filed, not fixed:** #479 (`sync_mailbox` ignores a stop), #480 (the
  server's BYE reason is discarded).
- **Verification (DGX):** full suite `4960 passed, 2 skipped`; every mutation tried on the
  new tests fails one. mypy: only the known `imap_client.py:40`. The first
  commit was checked read-only against Gmail over TLS; the review's fixes were
  not. Nothing run on the Mac.
- **Not explained:** both DGX stops on 2026-12-26 went *past* 30 s. The IDLE
  wait plus Gmail's 0.7 s logout can do that only in a narrow window. Poll
  passes were ruled out (about 2.5 s every 5 min). An unanswered DONE (bounded
  now) or a long INBOX sync (#479) could do it. The old warning named no thread.

## What's next

### 1. **Review and merge #478** (yours), then restart the DGX daemon
- **Acceptance:** `gh pr checks 478` pass; merged; `/v1/version` shows the
  merge SHA after the deploy commands below.
- **The deploy's own stop still runs the old code**, so it can be slow and can
  still log the old warning. The **next** stop is the test: `journalctl --user
  -u localmail-daemon | grep -E "Stopping|Stopped|shutdown grace"` shows about
  a second between Stopping and Stopped. If a `still running: <thread>` line
  appears instead, that thread is the unexplained half; debug it.

### 2. **Deploy the Mac** (#476, #477, and #478 once merged) (carried)
- **Stop the daemon first**: `0040` rewrites `attachment_chunks` and rebuilds
  its vector index under an exclusive lock. `launchctl bootout` (or stop)
  `com.localmail.daemon`, pull, sync, `estimate-upgrade` (it under-projects
  this one), `init-db`, start the daemon, restart serve.
- **Acceptance:** `/v1/version` reports `api_minor` 7; `search-status` shows
  `attachment_texts_unchunked` falling to 0.
- **Time it:** the date page and a ranked search for `invoice` and `invoice
  total`. Nothing was measured there.
- **OCR probe:** `uv run --extra extraction python
  tests/acceptance/probe_docling_ocr.py --engine auto --engine ocrmac` exits
  0. Also run `tests/acceptance/run_attachment_eval.py --queries
  tests/fixtures/attachment_queries.json` (ocrmac has not read its new scanned
  fixture).
- **`npm audit fix` in `gui/`** for #242 (vite dev server): `npm audit` clean,
  `npm test -- --run` and `npm run check` pass, lock-only diff.

### 3. **Decide: codes next to punctuation** (yours, then a small design)
- `simple` reads `invoices/AB1234` or `AB1234.5` as one token, so the code
  alone does not match. File names are already indexed twice for this (as
  written, and split on punctuation, #426); attachment text and message bodies
  are not.
- **The cost:** the same treatment changes `attachment_chunks.fts`, so a new
  migration (`0041`) with the same table rewrite and daemon stop as `0040`.
  Message bodies (`fts_v2`) would be a much larger rewrite. Not filed as an
  issue. If it goes ahead, doing it before the Mac takes `0040` saves the Mac
  one of the two rewrites.
- **Acceptance if done:** a code in `x/AB1234` and `AB1234.5` is found on both
  sorts; `-AB1234` excludes it; the DGX sample's miss rate drops from 8%.

### 4. **Re-authorise `hherb-dmc`** (yours, browser; carried)
- **Acceptance:** no new `crashed for hherb-dmc` in `daemon.err.log` after
  the kickstart; its `max(date_received)` moves past 2026-11-03.
- `horst-gmail` also logs ~30 poll crashes a day there since 2026-11-22. Not
  looked at; check the traceback before assuming it is the same cause.

### 5. **Other candidates**
- **#285** (ruff in CI?), **#368**, **#369**, #365, #363, #459.
- `HttpError::from_reqwest` still uses bare `is_timeout()` (carried).
- `mypy` reports one error **on Linux only**: `imap_client.py:40`,
  `socket.TCP_KEEPALIVE` (a macOS-only name in typeshed). One `getattr` fixes it.
- **Tell kastellan** (yours; carried): problem+json 400s on `/v1/search`,
  `filters.lang` as a list, #419 syntax, #415 dates, `api_minor` 5, 6 and 7
  features, #373 (`'` is literal), #378.
- **From #475** (none filed): the `-word` exclusion's array is computed once
  per arm; the Postgres container runs at defaults (`shared_buffers` 128 MB,
  `jit` on, 64 MB `/dev/shm`), yours to decide; docling-parse 7.24.1 raises
  `AttributeError: take_load_error` on a PDF it cannot load;
  `tests/_attachment_corpus.py` is 511 lines.

### 6. **Carried**
- **Migrations:** the next free slot is `0041`. #318 and #320 take the next
  free one.
- **#414 watchdog:** waits for a stack dump (SIGUSR1 works on the DGX).
- **#459:** harness-lock DSN residual (helpers, rebinding).
- **`ApiKeyNotFound` still derives from bare `Exception`** (latent).
- **Dependabot #71 (accelerate):** still unfixed at 1.16.0 (read in the
  source). Check the source again before bumping; the alert's range is not
  evidence.
- **Dependabot #243 (transformers) and #245 (Pillow):** blocked; see
  CLAUDE.md's December round.
- **docling > 2.159.2:** probe the next release when it lands. 2.143 through
  2.159.2 fail `native_table` under rapidocr. Worth reporting upstream.
- **emSign G3:** re-check the trust stores after OS updates.
- **kastellan slice C:** ask whether it is still wanted.
- **Mac `failed_messages`:** one `iso2022_jp` decode failure from
  2026-07-25 (`hherb-dmc/[Gmail]/Important` uid 5263). Not investigated.
- **docling deprecations in the suite:** `force_full_page_ocr` is
  deprecated (pydantic warning, docling 2.142); check whether our
  `_ocr_the_whole_page` or docling itself sets it before the next bump.
- **Issues:** #369, #368, #365; #375; #357; #363, #285;
  robustness #226, #225/#227, #200/#211, #206, #204, #25.

## Rulings made this session

None by you. Mine, made while building:
1. An IDLE check that ends early **renews** the IDLE instead of being treated
   as a dead connection. Cost: one INBOX sync when a live connection does it.
   None was seen in a 30 s Gmail wait.
2. The stop check interval (1 s) is a **constant**, not a config key.
3. `FakeIMAPClient.idle_check` now waits out its timeout, as the real one does.
4. The code-next-to-punctuation limit is **documented, not fixed**: it needs a
   migration and a decision.

**Deferred from #477's review** (minor; not fixed, not filed):
- Arm 5 does not skip an alternative with no required term (`invoice OR
  -zzzz` matches nearly every chunk: 307 ms and zero-score votes). Arm 2
  has the same shape for bodies.
- A common excluded word is costly (`invoice -the`: 407 ms in arm 1,
  176 ms in arm 5), because the exclusion's array is computed per arm.
- A query of fifty common words that hundreds of documents all hold costs
  1 s on the date page and 3.6 s in arm 1. Nothing caps query length.
- `0040`'s `DELETE` can leave `failed_embeddings` rows for deleted chunks
  (no FK); harmless, visible in `list-failed-embeddings`.
- Arm 5 orders a document's carriers by raw `m.date_sent` (copied from
  arm 4), not `COALESCE(internal_date, date_sent)`.
- `estimate-upgrade` under-projects `0040` (about 4.7 s for the DGX copy;
  7–9 s measured).
- `searcher.py:845` still says "four arms"; two older CLAUDE.md entries
  still say `4 * candidates_per_arm` and "one `ORDER BY m.date_sent`";
  `_TS_WEIGHT_LABELS` is defined below its use; three test files re-declare
  a fake embedding class.
- Pre-existing, seen by the reviewer: `-²` (and `invoice -²`) returns
  nothing; `a OR c -b` applies `-b` to the whole message (#419's code).

## Open decisions & risks

In this list #477 is merged; on the Mac it is not deployed yet.

00000. **#477 changes how every search statement is planned**, not only
       the new ones: none is server-prepared any more and each retrieval
       transaction runs with `jit` off. Both came from measurements on the
       DGX copy. Arms 2–4 (unchanged SQL) are covered too. If a search gets
       slower on the Mac after the deploy, look there first
       (`search/retrieval_plan.py`).
0000a. **Keyword search over attachments was not measured on the Mac.** Scaling the DGX numbers by
       three suggests ~110–140 ms there for the date page with two common
       words; that is an estimate.
0000b. **Text extracted before pypdf 7 keeps its split codes** (`QX7 -KLM`),
       and keyword search is where that shows: such a code is not found as
       `QX7-KLM`. Only delete-and-re-extract repairs it (carried from 104).
0000. **PDF text extracted after #476 is spaced differently from text
      extracted before it** (pypdf 7). Old rows are not re-extracted, so
      one archive holds both (see 0000b).
000a. **About 0.15% of PDFs now cost a docling pass** (those naming a
      filter `/Fl`), where pypdf used to read them. On a host without the
      `extraction` extra they fail extraction.
000b. **`uv.lock` must be written by a current uv.** The DGX's uv 0.11.32
      restamps `revision = 5` as `3`. Use `uv tool run uv@latest lock …`
      there; `uv sync --frozen` with 0.11.32 is fine.
000. **A GUI JSON reply over 100 MiB now fails** with `TooLarge` (#473), and
     an error reply over 64 KiB shows `<error body over 65536 bytes>`
     instead of its text (it used to be read whole). A message detail whose
     JSON reply exceeds 100 MiB can no longer be opened in the GUI.
00. **A full sync now costs one SEARCH per 50,000 UIDs** (#472) where it
    cost one. On All Mail that is a handful of round trips, each bounded by
    `imap_timeout_s`. A server whose UIDNEXT is far below its real UIDs would
    still put every UID past it in the one open window; not seen on Gmail.
0a. **A stalled GUI download waits up to 300 s** (carried, #469)
    before it says `Timeout: {"seconds":300}` (was 15 s), and a dead host
    takes the OS connect timeout (~75 s on macOS) where it took 15 s. The
    GUI has no cancel button for a download in flight. A client `connect_timeout` was
    not added: it would be reported as the 300 s budget.
0b. **`write_replacing` limits**: two marked `shortcut:` (an overwritten
    file's permissions are not carried over, a symlink at the destination
    is replaced rather than followed), plus a SIGKILL or panic mid-write
    strands a hidden `.localmail-<pid>-<nanos>.part` beside it, and a
    writable file in a read-only folder can no longer be overwritten (the
    error now names the temp).
0. **Behaviour changes still worth knowing** (carried): since #438
   `localmail import` exits 1 on a failed job; #441 a contended poison-pill
   record fails the job / aborts the sync pass; #442 a final status write that
   fails 5 times (~40 s) exits 1 and leaves the row `running` until serve
   restarts; #440 a re-imported pill bumps its existing `failed_messages` row;
   #373 `'` in a search query is literal; #374 a query operator out-votes its
   `localmail search` flag; #305 a malformed `localmail search` query exits 2,
   and a missing dependency makes `--version` exit 0 with a stderr line;
   #378 an empty fixed-shape operator or non-int id in a query is a 400 /
   exit 2; #372 a page can hold fewer hits than `pool_size`
   suggested only if a message was deleted mid-search; #319 a person's id now reads "… is a person, not an API-key principal"
   in the 404 detail of all three JSON key routes (revoke, delete, grants);
   #218 a GUI download over 100 MiB without `Content-Length` fails with a
   lower-bound `size` instead of buffering first. #462
   `revoke-api-key`/`remove-api-key` on a person's username print
   `'<name>' is a person's account, not an API key`, and the panel's refusal
   branch logs one WARNING on `localmail.serve.admin`. #208 the GUI
   daemon tab's "Request accepted." clears after 5 s. #464 GUI
   download errors carry their cause; #465 a failed save leaves the chosen
   file as it was; #469 a GUI download times out after 300 s, not 15 s.
1. **Repair the pre-#431 `-0000` rows?** Mac: 2,865 of 132,320 rows are
   stored 8 h off in `date_sent` (wire `date` is right). A repair should
   re-parse `raw_bytes`. Read-only count:
   `select count(*) from messages where exists (select 1 from jsonb_array_elements_text(case when jsonb_typeof(headers->'Date')='array' then headers->'Date' else '[]' end) d where d ~ '-0000\s*(\(.*\))?\s*$')`
2. **`attachment_name` is unindexed** (~0.2 s warm at 132k). A trigram index
   would take the next free migration slot after #475's `0040`.
3. **Should a wire widening bump `api_minor`?** Still open.
4. **3,194 rows keep a skewed `internal_date`** (Mac 2,720, DGX 474). Not
   decided.
5. **THIS FILE IS NOT THE AUTHORITY; `git` and `gh` are.** After a squash
   merge `main..origin/<branch>` is non-empty by construction; compare with
   `git diff main origin/<branch> --stat` (empty = landed; errors once the
   branch is deleted).
6. **Never run two localmail pytest sessions against one test DB** (port
   5532, the same cluster as the live archive).
7. **Restore a mutation from a file copy, never with `git checkout`.**
8. **Always sync with `--extra mcp --extra extraction`.** On the DGX use
   `~/.local/bin/uv`. `uv sync --dry-run` is not read-only.
9. **No ROADMAP.md.** That `/nextsession` step is a no-op.
10. **Load on the Mac was ~42 in sessions 100–101 and ~97 in 102, ~19 in 103; the DGX was ~2 in 104 and 0.5–3 in 105**
    (drugref and consensus pytest runs, not localmail). Check `uptime` before trusting any timing.

## Exact commands to resume

```bash
cd /Users/hherb/src/localmail            # Mac. On the DGX: see below.
git fetch --prune origin                 # ALWAYS first
git switch main && git pull --ff-only
git log --oneline -1 origin/main         # THE authority
gh pr list --state all --limit 4
gh pr checks 478
gh api 'repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100' --jq '.[].number'
gh issue list --limit 200 --json number --jq length

# Deploy — Mac (the repo is the install); migrate, then restart BOTH
unset VIRTUAL_ENV && uv sync --frozen --extra mcp --extra extraction
uv run localmail init-db
launchctl kickstart -k gui/$(id -u)/com.localmail.serve
launchctl kickstart -k gui/$(id -u)/com.localmail.daemon
curl -sk https://127.0.0.1:8443/v1/version     # build_hash = merge SHA

# Deploy — DGX (from the Mac; on the DGX itself drop the ssh wrapper)
ssh 10.0.0.3 'cd ~/src/localmail && git pull --ff-only && ~/.local/bin/uv sync --frozen --extra mcp --extra extraction && ~/.local/bin/uv run localmail init-db && systemctl --user restart localmail-daemon localmail-serve && systemctl --user is-active localmail-daemon localmail-serve'
ssh 10.0.0.3 'curl -sk https://10.0.0.3:8443/v1/version'

# Working ON the DGX: ~/src/localmail is the deployment tree. Never sync or
# switch branches there. Use a worktree with its own venv:
git -C ~/src/localmail fetch --prune origin
git -C ~/src/localmail worktree add ~/src/localmail-wt/<name> -b <branch> origin/main
cd ~/src/localmail-wt/<name> && unset VIRTUAL_ENV && ~/.local/bin/uv sync --frozen --extra mcp --extra extraction
~/.local/bin/uv tool run uv@latest lock -P <package>     # never lock with 0.11.32
# The DGX has no Node and no webkit/gtk dev libraries: no npm, no GUI build.
# The test database is localmail_test in the localmail-pg container (port 5532).

# Load before trusting any timing; no other LOCALMAIL pytest may be running.
uptime; pgrep -fl pytest

# Suites.
unset VIRTUAL_ENV && uv run pytest -q              # DGX with #478: 4960 + 2 skipped (session 106); Mac 4784 (session 102)
# Faster (2:13 against ~5 min): split tests/test_*.py into 4 lists and run 4
# pytest processes at once, each with its OWN database in LOCALMAIL_TEST_DSN
# (create database localmail_shard_N; drop them afterwards). Never two on one.
uvx mypy --python-executable .venv/bin/python src/localmail   # Mac: Success. Linux: 1 error (imap_client.py:40), 174 files with #478
# The attachment eval (takes the test-DB lock; ~1.5 min; needs the extraction extra):
PYTHONPATH=src:. uv run python tests/acceptance/run_attachment_eval.py --queries tests/fixtures/attachment_queries.json --k 20
cd gui && npm test -- --run && npm run check   # 540, session 99
cd gui/src-tauri && cargo test --lib && cargo clippy --all-targets -- -D warnings   # 159, session 103
```

The latest migration on `main` is **`0040_attachment_chunks_fts.sql`**; the
next free slot is `0041_*.sql`. On the Mac `0040` is still to come: use the
stop-first order in "What's next" 2, not the one-line deploy above.
