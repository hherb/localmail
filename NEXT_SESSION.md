# NEXT_SESSION.md — localmail handoff

> **Status as of 2026-12-27 (session 109).** `main` is **`cad745d`** (#486
> merged: images nested beside the HTML body are stored, #484; the GUI keeps
> embedded images behind a toggle; `npm audit` is clean).
>
> **One open PR:** this handoff, on `docs/handoff-109-deployed` (documents
> only).
>
> **The DGX runs `cad745d`** (`api_minor` 8) and both one-off backfills have
> run there (`backfill-embedded-attachments`, then
> `backfill-nested-attachments`). **Do not run
> `backfill-embedded-attachments` there again until #487 is fixed**: it would
> make 15 messages count as having attachments. **The Mac runs none of it**:
> it still needs #476, #477, #478, #481, #483 and #486 together, and it is not
> reachable from the DGX.
>
> **Session 109 ran on the DGX**, in a worktree with its own venv. **Every GUI
> check runs there now**: Node and npm are installed, and you installed the
> webkit/gtk libraries the Rust half needs. The GUI app itself was not
> started (no display), so the toggle has not been seen in a running window.
>
> **Open issues: 22** (#485 and #487 are new; #484 is closed). **Open
> Dependabot alerts: 3** (#71, #243, #245), each left open for a reason
> recorded in CLAUDE.md's December round. #242 closed with #486.
>
> **`hherb-dmc`'s Gmail refresh token is expired on the Mac** (carried, not
> re-checked). Fix (yours, needs a browser): `localmail oauth-login
> hherb-dmc`, then `launchctl kickstart -k gui/$(id -u)/com.localmail.daemon`.
>
> **Leftover worktrees:** `.claude/worktrees/bottie-bearer-token-dbc203` on
> the Mac (carried; ask before removing), and
> `~/src/localmail-wt/handoff-109` on the DGX (this handoff's; remove it once
> its PR is merged: `git worktree remove ~/src/localmail-wt/handoff-109`).

## Project context (1-minute version)

`localmail` mirrors IMAP accounts (Gmail OAuth or password) into Postgres, and
is **strictly read-only w.r.t. IMAP**. The database is canonical for accounts.

- **Daemon** (IDLE + poll per account), **web admin UI** (HTMX).
- **Hybrid search**, the HTTPS `/v1` server, a remote **MCP server**, and the
  opt-in `--smart` rewriter.
- **Tauri 2 + Svelte 5 GUI** under `gui/`.
- **kastellan** consumes `/v1` over REST with an API key.

## What we shipped this session

### #483 deployed on the DGX, and its backfill run

- Both services run `d1dbfc4`; the restart took 1.7 s with no warning.
- `backfill-embedded-attachments`: the dry run and the real run both reported
  2,604 of 7,686 messages, 2,506 with no other attachment, 4 too large to
  check. A second run changed 0.
- Messages that count as having attachments: 7,686 before, 5,180 after.
  Three live searches (`has:attachment` by date and by rank,
  `has:no-attachment`) returned no logo-only mail and consistent flags.

### PR #486, merged as `cad745d`

| SHA | What |
|---|---|
| `f65f32e` | mypy passes on Linux (`imap_client.py`, both keepalive names by `getattr`) |
| `00539dd` | #484: the rule, the parser, the backfill command, the docs |
| `8aeb49b` | what the review found, below |
| `73ee9ad` | `npm audit fix` in `gui/`, and jsdom 25 → 31 |
| `54b32d5` | the GUI keeps embedded images behind a toggle |
| others | this handoff |

- **What changed:** the parser also stores each part beside the HTML body in
  every `multipart/related` between the top level and the body. They come
  after the mail's other parts, so no stored attachment changes its index.
- **`localmail backfill-nested-attachments [--dry-run]`** does the same for
  stored mail by re-reading `raw_bytes`. Until it runs, old messages are as
  they were.
- **Dry run on the live DGX archive** (three times, last with the final
  code): 7,122 parts on 2,122 of 40,278 messages; 649 new blobs, 87,769,429
  bytes; 22 messages newly counting as having attachments; about 2½ minutes.
- **What it does not recover:** of 5,287 messages whose body shows a `cid:`
  image, 753 still miss one. 726 name an image that is in no part of the
  mail; 27 have it in a nested `multipart/mixed` (#485).
- **The live dry run found one defect the tests had not:** 15 messages carry
  a nameless nested PNG whose bytes the archive first met as `text/plain`,
  and judged by the blob row they would have started counting as
  attachments. Parts are now judged by their own type.
- **The review reproduced four more, all fixed:** a nested part with an
  unreadable `Content-Disposition` failed the whole message; an existing
  entry could lose its `embedded` mark; a nested part identical to a
  top-level one was never appended; the two backfills could overwrite each
  other if run together (both now lock the rows they rewrite).
- **Verification (DGX):** full suite 5,169 passed, 2 skipped; mypy no issues
  in 178 files; 48 mutations, 47 caught (the survivor is an older type check
  in `_html_part` that cannot change a result).

### Also in #486: the GUI and its dependencies

- **Embedded images in the attachment strip.** The strip lists the files; a
  "Show N embedded images" button reveals the logos and signature images,
  and it is collapsed again for each message. Against a `serve` older than
  `api_minor` 8 everything is listed, as before.
- **A mail that uses one image twice no longer breaks the strip.** Its two
  entries share a hash, which the list used as its key; Svelte refuses a
  duplicate key. The test for it failed before the change.
- **`npm audit` reports 0 vulnerabilities** (4 before: vite's dev server,
  rolldown, ws, and parse5 through jsdom). vite 8.3.4 → 8.4.6 and ws are
  lock-only; jsdom is a major (25 → 31) and needed one test file changed.
- **Verification (DGX):** vitest 554 passed, `npm run check` 0 errors,
  `npm run build` succeeds, `cargo test --locked` 162 passed, clippy clean
  with and without `--all-targets`; 11 mutations of the GUI change, each
  caught. **Not done:** the app was never started, so the toggle was checked
  in jsdom only.

### #486 deployed on the DGX, and its backfill run

- Both services run `cad745d`; no warning in either journal.
- `backfill-nested-attachments`: the dry run and the real run both reported
  7,122 parts on 2,122 of 40,280 messages, 649 new blobs (87,769,429 bytes)
  and 22 messages newly counting as having attachments. A second run stored
  0. Each run took about 2¾ minutes. No message was unparsable.
- **Checked afterwards, read-only:**
  - blob rows 7,248 → 7,897 and their bytes up by exactly 87,769,429;
  - attachment entries 19,205 → 26,327 (+7,122);
  - all 649 new blob files are on disk at their recorded size;
  - messages with attachments 5,180 → 5,202;
  - of the 5,287 messages whose body shows a `cid:` image, 753 still miss
    one, the number predicted;
  - the extract worker had given all 649 new blobs a row within minutes
    (`blobs_claimable` back to 0).
- **Not checked:** a newsletter opened in the GUI or a browser. Only the
  database and the blob tree were read.

### Filed: #487

- Run after the nested backfill, `backfill-embedded-attachments --dry-run`
  says it would rewrite 15 messages. It would drop the `embedded` mark from
  23 nameless nested images whose bytes the archive first stored as
  `text/plain`, and all 15 messages would start counting as having
  attachments. It reads the blob row's type where the writer and the nested
  backfill read the part's own. Nothing is wrong until it is run again.

### Filed: #485

- A mail attached to a mail, and a multipart nested in `multipart/mixed`, are
  each stored as one attachment of zero bytes. 264 DGX messages; the
  containers hold 149 MB that no attachment entry leads to. Not fixed.

## What's next

### 1. **Deploy the Mac** (#476, #477, #478, #481, #483, #486)
- **Stop the daemon first**: `0040` rewrites `attachment_chunks` and rebuilds
  its vector index under an exclusive lock. `launchctl bootout` (or stop)
  `com.localmail.daemon`, pull, sync, `estimate-upgrade` (it under-projects
  this one), `init-db`, start the daemon, restart serve, then
  `backfill-embedded-attachments` (#365's issue counted 3,356 of 16,819 with
  no other attachment, before the 1 MB limit; a very different number needs
  explaining) and `backfill-nested-attachments` (expect roughly three times
  the DGX's 7,122 parts on 2,122 messages, and 8 minutes). Dry-run each
  first, run them in that order, and do not re-run the first afterwards
  (#487). A second `backfill-nested-attachments` should store 0.
- **Acceptance:** `/v1/version` reports `api_minor` 8; `search-status` shows
  `attachment_texts_unchunked` falling to 0.
- **Time it:** the date page and a ranked search for `invoice` and `invoice
  total`. Nothing was measured there.
- **OCR probe:** `uv run --extra extraction python
  tests/acceptance/probe_docling_ocr.py --engine auto --engine ocrmac` exits
  0. Also run `tests/acceptance/run_attachment_eval.py --queries
  tests/fixtures/attachment_queries.json` (ocrmac has not read its new scanned
  fixture).
- **Check the Mac's Node before `npm test`:** jsdom 31 needs Node 22.22.2+,
  24.15+ or 26+ (`node --version`). `npm ci` first; the lock changed.
- **Was mail lost to the renumbering bug #481 fixed?** `grep "uidvalidity
  changed"` in the Mac's daemon logs. The DGX journal has none. For a folder it
  names, set `mailboxes.uidnext` to 1 with the daemon stopped and sync.

### 2. **Look at the embedded-images toggle in the running GUI** (Mac, 5 minutes)
- Open a mail with a logo in its body and a real attachment (step 10 of the
  manual QA script in `gui/README.md`).
- **Acceptance:** only the attachment is listed; "Show 1 embedded image"
  reveals the logo with working Preview and Download; "Hide" removes it;
  another message opens collapsed; a mail with only logos shows just the
  button. Against the DGX, a newsletter that used to show broken images
  shows them.

### 3. **Re-authorise `hherb-dmc`** (yours, browser; carried)
- **Acceptance:** no new `crashed for hherb-dmc` in `daemon.err.log` after
  the kickstart; its `max(date_received)` moves past 2026-11-03.
- `horst-gmail` also logs ~30 poll crashes a day there since 2026-11-22. Not
  looked at; check the traceback before assuming it is the same cause.

### 4. **Other candidates**
- **#487** (the embedded backfill reads the blob row's type; three options
  in the issue). Small if it re-reads `raw_bytes` like the nested backfill.
- **#485** (attached mails and nested `mixed` parts are stored empty; needs a
  decision on entry order, then a re-parse like #484's).
- **#369** (refuse conflicting filters; decide first), **#368**, **#285** (ruff
  in CI?), #363, #459, #482.
- `HttpError::from_reqwest` still uses bare `is_timeout()` (carried).
- **One test shard is always slow** (99–132 s against 30–45 s for the rest).
  Not the docling files: alone they take 14 s. The shard takes 40 s when run
  by itself, 14 s of it the teardown of
  `test_version_startup_report.py::test_a_startup_path_reports_before_its_config_gate[run]`.
  Cause not found.
- **Tell kastellan** (yours; carried): problem+json 400s on `/v1/search`,
  `filters.lang` as a list, #419 syntax, #415 dates, `api_minor` 5 to 8
  features (8: `has_attachment` skips embedded images, #365), #373 (`'` is
  literal), #378. After #486's backfill a message's `attachments` list grows
  at the end; existing indexes do not move.
- **From #475** (none filed): the `-word` exclusion's array is computed once
  per arm; the Postgres container runs at defaults (`shared_buffers` 128 MB,
  `jit` on, 64 MB `/dev/shm`), yours to decide; docling-parse 7.24.1 raises
  `AttributeError: take_load_error` on a PDF it cannot load;
  `tests/_attachment_corpus.py` is 511 lines.

### 5. **Carried**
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
- **Issues:** #369, #368; #375; #357; #363, #285;
  robustness #226, #225/#227, #200/#211, #206, #204, #25.

## Rulings made this session

Yours:
1. **#484 was the issue to build.**
2. **Do both in this PR:** `npm audit fix`, and show `embedded` in the GUI.

Mine, made while building:
1. Nested parts are stored **after** the mail's other parts, and the
   `{attachments only}` placeholder still reads the top-level parts alone, so
   a backfilled message and a new one are stored alike.
2. Only a `multipart/related` on the way to the HTML body is read. A part in
   a nested `multipart/mixed` is #485's.
3. A part whose file name the stdlib cannot read is stored as `attachment`.
   This also applies to a top-level part of a `multipart/related` mail, which
   used to fail the message.
4. Both backfill commands lock the rows they rewrite; a dry run locks nothing.
5. Embedded images are hidden behind a toggle, not listed in a second group,
   and the toggle closes when another message is opened.
6. jsdom went to 31 (a major) because `npm audit fix` cannot clear the parse5
   advisory without it.

Carried from session 108 (yours): codes next to punctuation are left alone
(#482); photos in the body still count as attachments (1 MB limit).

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
- `searcher.py:846` still says "four arms"; two older CLAUDE.md entries
  still say `4 * candidates_per_arm` and "one `ORDER BY m.date_sent`";
  `_TS_WEIGHT_LABELS` is defined below its use; three test files re-declare
  a fake embedding class.
- Pre-existing, seen by the reviewer: `-²` (and `invoice -²`) returns
  nothing; `a OR c -b` applies `-b` to the whole message (#419's code).

## Open decisions & risks

In this list #477 is merged; on the Mac it is not deployed yet.

0000000a. **`serve` parses a hostile mail's HTML without a bound when someone
          opens it** (carried from 108, needs your decision; not filed
          because the repository is public). #483 bounded the parse that
          runs when mail arrives, not this one.
0000000b. **The GUI toggle was tested in jsdom, not in a window** (item 2).
          Its styling in particular is unseen. A GUI built before #486
          still lists every logo, more of them once the backfill has run.
0000000b2. **jsdom 31 raises the Node floor for the GUI tests** to 22.22.2
          (or 24.15, or 26). CI's Node 22 and the DGX's 22.24.0 pass. The
          Mac's version was not checked.
0000000c. **Four DGX messages newly count as having attachments through a
          PNG sent as `application/octet-stream` with no file name** (#486).
          The #365 rule reads type and name, never the bytes. Reading the
          first bytes would mark them; not done.
0000000d. **A nameless part is stored as `attachment`**, so after #486's
          backfill 313 more DGX messages match the one-word query
          `attachment` through the file-name index (184 did before).
0000000e. **Re-running `backfill-embedded-attachments` after the nested
          backfill flips 15 DGX messages to "has attachments"** (#487). It
          is the documented step after changing the 1 MB limit, so fix #487
          before changing that limit.

000000. **A photo shrunk below 1 MB is still taken for decoration (#483).**
        On the DGX 181 messages with nothing else hold a shown image between
        200 KB and 1 MB; few of those look like photos by name. Lowering the
        limit is a one-line change plus a backfill re-run. `attachment_name:`
        finds such mail today.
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
10. **Load on the Mac was ~42 in sessions 100–101 and ~97 in 102, ~19 in 103; the DGX was ~2 in 104, 0.5–3 in 105, 1–2.5 in 107, 1–5 in 108 and 0.6–2 in 109**
    (drugref and consensus pytest runs, not localmail). Check `uptime` before trusting any timing.

## Exact commands to resume

```bash
cd /Users/hherb/src/localmail            # Mac. On the DGX: see below.
git fetch --prune origin                 # ALWAYS first
git switch main && git pull --ff-only
git log --oneline -1 origin/main         # THE authority
gh pr list --state all --limit 4
gh pr list                               # the handoff PR, if still open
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
# The DGX has Node 22.24.0 and npm 10.9.9 since session 109 (official arm64
# build under ~/.local/share/node, linked into ~/.local/bin), and the
# webkit/gtk dev libraries. In a worktree:
#   cd gui && npm ci && npm run check && npm test -- --run
#   cd gui/src-tauri && cargo test --locked && cargo clippy --locked --all-targets -- -D warnings
# The first cargo build there takes about 40 s. The app itself needs a display.
# The test database is localmail_test in the localmail-pg container (port 5532).

# Load before trusting any timing; no other LOCALMAIL pytest may be running.
uptime; pgrep -fl pytest

# Suites.
unset VIRTUAL_ENV && uv run pytest -q              # DGX: 5169 passed, 2 skipped (session 109); Mac 4784 (session 102)
# Faster (2:10 on the DGX with 8; one shard takes ~2 min whatever is in the
# others, see "Other candidates"):
# split tests/test_*.py into 8 lists and run 8 pytest processes at once, each
# with its OWN database in LOCALMAIL_TEST_DSN (create database
# localmail_shard_N; drop them afterwards). Never two on one.
uvx mypy --python-executable .venv/bin/python src/localmail   # Success on both (178 files)
# The attachment eval (takes the test-DB lock; ~1.5 min; needs the extraction extra):
PYTHONPATH=src:. uv run python tests/acceptance/run_attachment_eval.py --queries tests/fixtures/attachment_queries.json --k 20
cd gui && npm ci && npm test -- --run && npm run check && npm audit   # 554 passed, 0 errors, 0 vulnerabilities (DGX, session 109)
cd gui/src-tauri && cargo test --locked && cargo clippy --locked --all-targets -- -D warnings   # 162 (DGX, session 109)
```

The latest migration on `main` is **`0040_attachment_chunks_fts.sql`**; the
next free slot is `0041_*.sql`. On the Mac `0040` is still to come: use the
stop-first order in "What's next" 1, not the one-line deploy above.
