# NEXT_SESSION.md — localmail handoff

> **Status as of 2026-12-26 (session 105).** `main` is **`7318807`** (#476
> merged: December Dependabot round and the #475 spec; #474 merged before it).
>
> **One open PR: #477** on `feat/475-attachment-keyword-search`, based on
> `main` at `7318807`: keyword search over attachment text (#475), **and this
> handoff**. It takes migration `0040` and moves `api_minor` to 7.
>
> **Session 105 ran on the DGX.** Work was done in a worktree with its own
> venv (`~/src/localmail-wt/attachment-fts`).
>
> **The DGX is deployed at `7318807`** (this session: `uv sync`, `init-db`
> "already up to date", both services restarted; `/v1/version` reports
> `build_hash 7318807`, pypdf 7.4.2). **The Mac is not**: it still needs the
> #476 deploy and the OCR probe (the Mac is not reachable from the DGX).
>
> **#477 needs the daemon stopped before `init-db`** on each host
> (migration `0040` rewrites `attachment_chunks` and rebuilds its vector
> index under an exclusive lock). See "What's next" 1.
>
> **Open issues: 21.** **Open Dependabot alerts: 4** (#71, #242, #243,
> #245), each left open for a reason recorded in CLAUDE.md's December round.
> The stale rustls four are gone.
>
> **`hherb-dmc`'s Gmail refresh token is expired on the Mac** (carried, not
> re-checked). Fix (yours, needs a browser): `localmail oauth-login
> hherb-dmc`, then `launchctl kickstart -k gui/$(id -u)/com.localmail.daemon`.
>
> **Leftover worktrees:** `.claude/worktrees/bottie-bearer-token-dbc203` on
> the Mac (carried; ask before removing), and
> `~/src/localmail-wt/attachment-fts` on the DGX (this session's; remove it
> once #477 is merged: `git worktree remove ~/src/localmail-wt/attachment-fts`).
> Session 104's `dependabot-dec` worktree and branch were removed.
>
> **The shared test database `localmail_test` has migration `0040`
> applied** (this branch's tests ran against it). Harmless for `main`'s
> suite: the column is generated and nothing on `main` names it.

## Project context (1-minute version)

`localmail` mirrors IMAP accounts (Gmail OAuth or password) into Postgres, and
is **strictly read-only w.r.t. IMAP**. The database is canonical for accounts.

- **Daemon** (IDLE + poll per account), **web admin UI** (HTMX).
- **Hybrid search**, the HTTPS `/v1` server, a remote **MCP server**, and the
  opt-in `--smart` rewriter.
- **Tauri 2 + Svelte 5 GUI** under `gui/`.
- **kastellan** consumes `/v1` over REST with an API key.

## What we shipped this session

### DGX deploy of `7318807` (#476)

`uv sync --frozen --extra mcp --extra extraction` (pypdf 6.21.4 → 7.4.2,
filelock → 4.7.0, sqlparse → 0.6.1), `init-db` (no migration), both
services restarted and active. One WARNING at the old daemon's stop:
`shutdown grace of 30.0s was exhausted; some worker threads may not have
finished`. The new process started cleanly. Not investigated.

### PR #477 on `feat/475-attachment-keyword-search` (#475)

| SHA | What |
|---|---|
| `533986b` | The implementation plan; the spec approved with rulings 4 and 5 |
| `21077ab` | `query.term_groups`: the free text's AND / OR / NOT as Postgres reads it |
| `b2f3567` | Migration `0040` (`attachment_chunks.fts` + GIN; re-chunk cut documents); no chunking limit by default; `search-status: attachment_texts_unchunked`; `estimate-upgrade` and the runbook |
| `4f2e582` | `search/attachment_text_match.py`: which documents a query matches |
| `118ba02` | The date walk and `-word` read attachment text |
| `ec04480` | Arm 1's attachment half and the new arm 5 |
| `a40309f` | A date-sorted attachment-only hit carries a snippet; `api_minor` 7 |
| `6c6794d` | Eval Gate C (exact codes); a scanned fixture rapidocr can read |
| `1c16630` | Retrieval statements are never prepared |
| `b7605e9` | Per-term index scans; documents drive the join; no JIT; positive exclusion |
| `2c0d983` | README, CLAUDE.md, manual, MCP description; measurements in the spec |
| `2239f44` | Review: a later word reads only the documents still matching; longest word first |
| `57acf3e` | Review: `0040` gives the vector-index rebuild 1 GB, builds serially, locks first; doc corrections |
| `dabb5f4` | this handoff |
| next | Final review: a query of about 720 words or more no longer fails (see below) |

- **What it does:** a word, code or number that occurs only inside an
  attachment's text now finds its message by keyword, on `sort=date` and in
  the ranked search (two lexical votes: arm 1 and arm 5). `-word` excludes
  on attachment text. A date-sorted hit found only through an attachment
  has a snippet. Documents are chunked whole.
- **Verification (DGX):** full suite `4922 passed, 2 skipped` (4:55; 140
  new tests; `4939` after the final review, below); mypy shows only the known `imap_client.py:40`; the attachment
  eval exits 0 (Gate A 13/13, Gate B recall 1.000 / MRR 0.942, Gate C
  pass). Mutation checks: 16 of 16 on the match, walk and arms (before the
  restructure), 8 of 8 on the unprepared-statement sites.
- **Measured on a scratch copy of the DGX archive** (dropped afterwards);
  the tables are in the spec's "Measured as built". In short, against
  `main`: date page 38 ms for `invoice` (11), 37–46 ms for two common words
  (3), 53 ms for `the invoice` (12), 34 ms for a ten-word question; arm 1
  50 ms (25), 51–65 ms (6–7), 94 ms (26); arm 5 1–24 ms; migration 7 s
  (28 s with the table tripled).
- **An independent review of the whole branch** found no correctness or
  ACL defect and two things to fix, both fixed: a query's cost grew with
  its length (411 ms for a ten-word question, 34 ms now), and `0040`
  rebuilt the vector index at a memory setting too small for the Mac.
- **The final review (`/finalcheck`) found one defect, fixed:** a query
  of about 720 or more required words was an unhandled 500 on both sorts
  (`memory exhausted`: one nested subquery per word), where `main` answers
  it. Only the 32 longest words are now chained and the rest are tested in
  one pass; a group's excluded words are one `NOT EXISTS` (nested, 1,500
  of them took 15 s to plan); past 2,000 terms attachment text is not
  searched by keyword, and an exclusion that long is still applied without
  the index. Old against new on a scratch copy of the DGX chunks (dropped
  afterwards): the same documents at every length, as fast or faster
  (600 pasted words: 194 ms and 35 ms). Nine mutations each fail a test.
  Full suite after it: `4939 passed, 2 skipped`.
  - Its second finding was left as ruled: with no chunking limit, one
    emailed attachment's cost is bounded only by `extractor_max_blob_bytes`
    (50 MB). That is ruling 3; the setting is the way back.
  - **A plan test failed on the shared test database for a reason of its
    own:** autoanalyze visited `attachment_chunks` during the run, and
    with statistics the planner walked `attachment_chunks_blob_idx` where
    the test expects the GIN index. The two index-eligibility tests now
    turn index scans off too. `tests/test_arm_attachment_text.py`'s
    `test_arm_5_can_use_the_fts_index` has the same shape and passed in
    both states; if it ever fails, this is why.
- **Measuring found four defects the tests could not see**, all fixed in
  `1c16630` and `b7605e9`: a prepared statement's generic plan (the date
  page went from 150 ms to **7 s** at its eleventh run on a connection); a
  one-scan aggregate that put arm 1 over its budget; a join the planner
  could turn inside out (arm 1: **3.1 s** for `qantas`); and 158 ms of JIT
  for a 22 ms statement.
- **Not run:** anything on the Mac (about three times the archive); a
  whole ranked search on real data (the scratch copy held no message
  chunks, so arms 2–4 and the embedding were not timed together with the
  new arms); the GUI (untouched).

## What's next

### 1. **Review and merge #477** (yours), then deploy both hosts
- **Acceptance:** `gh pr checks 477` pass; merged.
- **Deploy order matters this time. Stop the daemon first**, then migrate:
  - DGX: `systemctl --user stop localmail-daemon`, pull, `uv sync --frozen
    --extra mcp --extra extraction`, `uv run localmail estimate-upgrade`,
    `uv run localmail init-db` (applies `0040`; 7 s on the scratch copy),
    then start the daemon and restart serve.
  - Mac: `launchctl bootout` (or stop) `com.localmail.daemon` first; the
    Mac archive is about three times the DGX's. The tripled scratch table
    took 28 s, but its vectors were copies, so a real vector index of that
    size will take longer. `estimate-upgrade` under-projects it.
- **After it:** `uv run localmail search-status` shows
  `attachment_texts_unchunked` above zero (the documents the old limit cut:
  3 on the DGX) until the embed worker has re-chunked them; then 0.
  `/v1/version` reports `api_minor` 7.
- **Check on each host:** `localmail search "<a code you know is only in a
  PDF>"` returns its message first.
- **On the Mac, time it:** the date page and a ranked search for one common
  word and for two (`invoice`, `invoice total`). Nothing was measured there.

### 2. **Deploy #476 on the Mac and run the OCR probe there** (carried)
- If #477 merges first, one deploy covers both.
- `uv run --extra extraction python tests/acceptance/probe_docling_ocr.py
  --engine auto --engine ocrmac` exits 0. Also run
  `tests/acceptance/run_attachment_eval.py --queries
  tests/fixtures/attachment_queries.json`: this session redrew its scanned
  fixture at 24 px for rapidocr, and ocrmac has not read the new one.

### 3. **Re-authorise `hherb-dmc`** (yours, browser; carried)
- **Acceptance:** no new `crashed for hherb-dmc` in `daemon.err.log` after
  the kickstart; its `max(date_received)` moves past 2026-11-03.
- Note: `horst-gmail` also logs ~30 poll crashes a day since 2026-11-22.
  Not looked at; check the traceback before assuming it is the same cause.

### 3a. **On the Mac: `npm audit fix` in `gui/`** for #242 (vite dev server)
- **Acceptance:** `npm audit` clean, `npm test -- --run` and `npm run check`
  pass, lock-only diff.

### 3b. **Other candidates**
- **#285** (ruff in CI?), **#368**, **#369**, #365, #363, #459.
- `HttpError::from_reqwest` still uses bare `is_timeout()` (carried).
- `mypy` reports one error **on Linux only**:
  `imap_client.py:40`, `socket.TCP_KEEPALIVE` (a macOS-only name in
  typeshed). It runs correctly; `main` has it too. One `getattr` fixes it.
- **Tell kastellan** (yours; carried): problem+json 400s on `/v1/search`,
  `filters.lang` as a list, #419 syntax, #415 dates, `api_minor` 5, 6 and
  **7** features (keyword hits from attachment text; a snippet on
  date-sorted attachment-only hits), #373 (`'` is literal), #378.
- **Follow-ups from #475** (none filed as issues yet):
  - The `-word` exclusion's array is computed once per arm (five times in
    a ranked search). Compute it once per search if it shows up.
  - A word in most documents (`the`) costs 174 ms on the date page and
    441 ms in arm 1 on the DGX.
  - The Postgres container runs at defaults (`shared_buffers` 128 MB,
    `work_mem` 4 MB, `random_page_cost` 4, `jit` on, 64 MB `/dev/shm`).
    Tuning it is yours to decide; it would help every query.
  - docling-parse 7.24.1 raises `AttributeError: take_load_error` while
    reporting a PDF it cannot load; the stored failure message is
    misleading. Worth reporting upstream.
  - `tests/_attachment_corpus.py` is 511 lines (the house limit is 500).

### 4. **Carried**
- **Migrations:** `0040` is taken by #477. #318 and #320 take the next
  free one after it.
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

Yours:
1. **#475: per document stays.** Words split between the body and an
   attachment, or between two attachments, do not match.
2. **#475: a date-sorted attachment-only hit gets a snippet**, in this PR.
3. **Plan and build #475 this session**, one PR.
4. **Deploy the DGX at `7318807` now.**

Mine, made while building (each is in the PR description with its cost):
1. Arm 5 casts **one hit per message** (its best chunk), not one per chunk.
   Cost: many matching chunks earn a message no extra weight.
2. **`api_minor` is 7** (the draft spec said it would stay 6).
3. Only an **attachment-only** hit gets the date-walk snippet; a hit whose
   subject, body or file names also matched has none.
4. Arm 5 reuses **`arm4_fanout_cap`** under its current name. Cost: tuning
   arm 4's cap moves arm 5's.
5. Arm 1 scores a message's attachment half by its **best matching
   document**, summed with the message half, no limit on either half.
6. The snippet lookup is **two statements**, so a malformed stored hash
   cannot raise in SQL. Cost: one more round trip on a page with a candidate.
7. **No retrieval statement is server-prepared**, the three older arms
   included. Cost: each search re-plans its statements (~3 ms each).
8. The per-document match is a **chain of index lookups, longest word
   first** (not the spec's single scan with `GROUP BY … HAVING`). Same
   matches. Cost: a long common word ahead of a short rare one reads the
   common word's whole posting list.
9. Documents are joined to their messages with **`CROSS JOIN LATERAL (…
   OFFSET 0)`**. Cost: the planner can never pick another strategy there.
   Arm 4's older join was left as it is.
10. **`jit` is off inside a retrieval transaction**, the older arms
    included. Cost: a statement JIT did speed up no longer gets it.
11. The **`-word` exclusion is a positive tsquery**, not `!!…`.
12. A group of several terms needs **at least one with a lexeme**; a group
    of only lexeme-less terms (`² ½`) matches nothing.
13. The eval's **scanned fixture is drawn at 24 px** (Gate A was failing on
    Linux before this branch). Cost: ocrmac has not read the new fixture.
14. Migration `0040` sets **`maintenance_work_mem = 1GB` and builds the
    vector index serially**, and takes the table lock before its `DELETE`.
    Cost: on a host with little free memory the build could use up to 1 GB.
15. Smaller ones: `config.example.toml` left alone (it does not name the
    chunking setting); the walk's match clause and arm 5's statement are
    exposed as pure functions so the plan tests explain production SQL; a
    synonym test's fixture was corrected (`plainto_tsquery('e-mail')` needs
    the compound); the stale CLAUDE.md claims the review listed were
    corrected in place.

**Deferred from the review** (minor; not fixed, not filed):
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

00000. **#477 changes how every search statement is planned**, not only
       the new ones: none is server-prepared any more and each retrieval
       transaction runs with `jit` off. Both came from measurements on the
       DGX copy. Arms 2–4 (unchanged SQL) are covered too. If a search gets
       slower on the Mac after the deploy, look there first
       (`search/retrieval_plan.py`).
0000a. **Keyword search over attachments was not measured on the Mac** and
       not as a whole ranked search anywhere. Scaling the DGX numbers by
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
gh pr checks 477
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
unset VIRTUAL_ENV && uv run pytest -q              # Mac 4784 (session 102); DGX with #477: 4939 + 2 skipped (session 105; 4:55 before the final review's 17 tests)
uvx mypy --python-executable .venv/bin/python src/localmail   # Mac: Success. Linux: 1 error (imap_client.py:40), 173 files with #477
# The attachment eval (takes the test-DB lock; ~1.5 min; needs the extraction extra):
PYTHONPATH=src:. uv run python tests/acceptance/run_attachment_eval.py --queries tests/fixtures/attachment_queries.json --k 20
cd gui && npm test -- --run && npm run check   # 540, session 99
cd gui/src-tauri && cargo test --lib && cargo clippy --all-targets -- -D warnings   # 159, session 103
```

The latest migration on `main` is **`0039_drop_messages_headers_gin.sql`**;
#477 adds **`0040_attachment_chunks_fts.sql`**, after which the next free
slot is `0041_*.sql`.

For #477's deploy, replace the one-line deploy above with: stop the
daemon, pull, sync, `estimate-upgrade`, `init-db`, start the daemon,
restart serve.
