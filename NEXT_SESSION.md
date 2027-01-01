# NEXT_SESSION.md — localmail handoff

> **Status as of 2027-01-01 (session 116: two mails with one Message-Id are
> both kept).** `main` is **`38adaf9`** (#502 merged). **PR #507**
> (`fix/503-keep-both`) is open, with this handoff: code `4bd4e8a`, migration
> **`0042`**. It contains **PR #505** (also open) and replaces its warning, so
> merging #507 alone is enough.
>
> **The DGX runs `38adaf9`** (`api_minor` 11, migration `0041`), deployed
> 2026-12-31 09:26 AEDT and checked this session. **The Mac was not checked**
> (not reachable from the DGX); it was last reported on `2906c47`
> (`api_minor` 10, migration 0040).
>
> **Open issues: 25** (#504 and #506 are new; #507 closes #503).
> **Open Dependabot alerts: 3** (#71, #243, #245), each left open for a
> reason recorded in `docs/dev/search.md`, "The December 2026 round".
>
> **Leftover worktrees:** `.claude/worktrees/bottie-bearer-token-dbc203` on
> the Mac (carried; ask before removing), and there
> `../localmail-extra-senders` (#502's, merged). On the DGX only
> `~/src/localmail-wt/msgid-collision` (#505's) and
> `~/src/localmail-wt/keep-both` (#507's); remove both once merged.

## Project context (1-minute version)

`localmail` mirrors IMAP accounts (Gmail OAuth or password) into Postgres, and
is **strictly read-only w.r.t. IMAP**. The database is canonical for accounts.

- **Daemon** (IDLE + poll per account), **web admin UI** (HTMX).
- **Hybrid search**, the HTTPS `/v1` server, a remote **MCP server**, and the
  opt-in `--smart` rewriter.
- **Tauri 2 + Svelte 5 GUI** under `gui/`.
- **kastellan** consumes `/v1` over REST with an API key.

## What we shipped this session (116)

### PR #507 (open): both of two different mails under one Message-Id are kept

- **Your ruling on #503: losing mail is not acceptable.** Two mails are one
  message only when sender, recipients, subject, date and body are equal.
- **Migration `0042`** puts the raw hash into the unique index (0.07 s for
  40,000 rows). **Run it before restarting**: the new code on the old index
  sends a second mail to `failed_messages`.
- **`localmail recover-dropped-messages [--dry-run]`** fetches what was dropped
  before. The dry run on the live DGX archive (read-only, 333 s, 93,316 folder
  entries) finds **four mails**. Two differ from the stored one in the subject,
  one only in date and body, one only in the date.
- **Verification (DGX):** 5,727 passed, 2 skipped, plus one test added after;
  mypy no issues in 183 files; 21 mutations, each caught. **The recovery has not
  written to a real archive yet.** The GUI is untouched and was not run.
- Two sessions worked on this branch's worktree at once this morning; mine had
  uncommitted edits under the other's tests. Both suites named here ran apart.

### PR #505 (open, contained in #507)

- `a90b9d7`, `e976a5c`: a warning for each dropped mail. Superseded the same day.

### #506 filed: a supervised daemon's log is only 200 lines in memory

- With `supervise_daemon = true` (the default) every daemon WARNING is lost
  after 200 lines or a restart. The DGX is not affected (own unit).

### #504 filed: stored Message-Ids with a leading space

- 1,811 DGX rows, all stored in July 2026. Dedup does not match them, so a
  mail seen again is stored twice; two such pairs exist (an old mail filed
  under a new Gmail label). Not fixed.

### The DGX deploy of #499, #501 and #502, checked

- `/v1/version`: `38adaf9`, `api_minor` 11. `invoice -from_me:true` exits 2
  and names `from_me:false`; the 20 hits of `-from:gmail` hold no gmail
  sender; the Sent-folder check prints 0 unmarked of 3,380.
- One ERROR in 23 hours: a `horst-gmail` poll pass, `socket error: EOF`
  while Gmail was greeting. The loop retried; nothing to fix.

## What we shipped in sessions 114 and 115

- **#499** (`2906c47`, #496 and #498): `-has:`, `-from_me:`, `-after:` and
  so on are refused; `-from:`, `-to:`, `-label:` and so on exclude;
  `not_from` and the others over HTTP and MCP (`api_minor` 10). `%`, `_` and
  `\` are literal in `from`, `to`, `subject`, `label`.
- **#501** (`4446b92`): `~` works in `fastembed_cache_dir` and `runtime_dir`;
  the reranker uses the model cache.
- **#502** (`38adaf9`): `accounts.other_addresses` (migration `0041`), counted
  by `from_me`, edited in `/admin` and the admin API. Not in the TOML seed or
  the desktop client's account form.
- Details: the handoffs of 2026-12-30 in `docs/handoffs/`.

## What's next

### 0. **Merge #507** (yours)
- Check CI first. #505 then shows as merged too; if not, close it. On the DGX
  remove both worktrees (`git worktree remove …`) and the local branches.

### 0a. **Deploy, on each host: migrate, restart, recover**
- On the Mac **first** `grep -E 'fastembed_cache_dir|runtime_dir'
  ~/.config/localmail/config.toml`. If a value starts with `~`, follow
  README's "Upgrading with a `~` in this setting" before restarting. (The DGX
  has a full path.)
- Pull, sync, `localmail init-db`, restart both services: "Exact commands".
  Take a `pg_dump` first; the recovery is the first run on real data.
- `localmail recover-dropped-messages --dry-run`, then without `--dry-run`.
  **Acceptance on the DGX:** 4 found, 4 stored, exit 0; a second run stores 0;
  no new row in `list-failed`; the message count grows by 4 (apart from new
  mail). On the Mac the number is not known; the delivery notice of 2009 and the
  message it hid must both be there afterwards.
- **On the Mac too:** list the other addresses under each account in `/admin`
  and run the Sent-folder check. **Acceptance:** 0 unmarked, `api_minor` 11.
- Archive accounts have no server: import their sources again if you still have
  them.

### 0b. **Tell kastellan** (yours)
- It can raise its minimum `api_minor` to 9, pass `from_me` through, read the
  served field and drop its own `/v1/accounts` request (hherb/kastellan PR
  1149's workaround). At 10 it can send `not_from` and the others; it must
  check `api_minor` first, since an older server reads `-from:alice` as
  requiring the word. A query with `-has:`, `-from_me:`, `-after:` and so on
  is a 400 now.

### 0c. **#504: repair the stored Message-Ids** (the best next code task)
- A command with `--dry-run` that rewrites them to what
  `normalize_message_id` returns, and merges the pairs that exist. Also strip
  `In-Reply-To` in `parse_message`.
- **Decide first:** what happens to the removed row's chunks and
  `/v1/changes` entries, and when both rows of a pair are in one folder.
- **Acceptance:** on a copy of the DGX archive the two counting queries in
  #504 give 0 and no rows afterwards; both labels of a merged pair sit on the older row;
  a second run changes nothing; a mail filed under a new label after the
  repair adds no row.
- Run the counting queries on the Mac too: its number is unknown.

### 1. **What is left on the Mac after the deploy**
- **Time it:** the date page and a ranked search for `invoice` and `invoice
  total`. Nothing was measured there.
- **OCR probe:** `uv run --extra extraction python
  tests/acceptance/probe_docling_ocr.py --engine auto --engine ocrmac` exits
  0. Also run `tests/acceptance/run_attachment_eval.py --queries
  tests/fixtures/attachment_queries.json` (ocrmac has not read its new scanned
  fixture).
- **Check the Mac's Node before `npm test`:** jsdom 31 needs Node 22.22.2+,
  24.15+ or 26+ (`node --version`). `npm ci` first; the lock changed.
- **Sent mail `from_me` misses:** 80 messages of `hherb-dmc` and 8,473 of
  `List-subscriptions`. Settled by item 0a.

### 2. **Look at the embedded-images toggle in the running GUI** (Mac, 5 minutes)
- Open a mail with a logo in its body and a real attachment (step 10 of the
  manual QA script in `gui/README.md`).
- **Acceptance:** only the attachment is listed; "Show 1 embedded image"
  reveals the logo with working Preview and Download; "Hide" removes it;
  another message opens collapsed; a mail with only logos shows just the
  button. Against the DGX, a newsletter that used to show broken images
  shows them.

### 3. **`horst-gmail` poll crashes on the Mac** (carried, not looked at)
- On the DGX the same line is Google closing a connection now and then (six
  poll passes since 26 December; the five tracebacks read say so, four from
  IMAP and one from the token request). The Mac's cause is not known.
- It logged ~30 poll crashes a day from 2026-11-22; three since the 27
  December restart. Check the traceback before assuming a cause.
- `hherb-dmc` needs no re-authorising: it syncs again.
- `uidvalidity changed` never appears in the Mac's daemon log, so the
  renumbering bug #481 fixed did not strike there.

### 4. **Other candidates**
- **From #498, none filed:** excluding by folder *id* (`-folder_id:` is
  refused; `-folder:NAME` works); a chip or a form field for exclusions in
  the desktop GUI (typed into the box they work); a `localmail search` flag.
- **From #493, none filed:** an index for `from_me:true` if 55 ms on 40k
  messages for an archive with no sent mail matters (on
  `sender_identity.SENDER_KEY_SQL`, next free migration);
  a Sent-folder check from `mailboxes.flags`.
- **#485** (attached mails and nested `mixed` parts are stored empty; needs a
  decision on entry order, then a re-parse like #484's).
- **#369** (refuse conflicting filters; decide first), **#368**, **#285** (ruff
  in CI?), #363, #459, #482.
- `HttpError::from_reqwest` still uses bare `is_timeout()` (carried).
- **A mutation harness or shard runner that drops its scratch databases
  waits for the same checkpoint the slow shard did** (up to 90 s). Drop them
  after the results are printed, in the background.
- **Tell kastellan** (yours; carried): problem+json 400s on `/v1/search`,
  `filters.lang` as a list, #419 syntax, #415 dates, `api_minor` 5 to 9
  features (8: `has_attachment` skips embedded images, #365; 9: `from_me`,
  #493), #373 (`'` is
  literal), #378. After #486's backfill a message's `attachments` list grows
  at the end; existing indexes do not move.
- **From #475** (none filed): the `-word` exclusion's array is computed once
  per arm; the Postgres container runs at defaults (`shared_buffers` 128 MB,
  `jit` on, 64 MB `/dev/shm`), yours to decide; docling-parse 7.24.1 raises
  `AttributeError: take_load_error` on a PDF it cannot load;
  `tests/_attachment_corpus.py` is 511 lines.

### 5. **Carried**
- **Migrations:** the next free slot is `0043`. #318 and #320 take the next
  free one.
- **#414 watchdog:** waits for a stack dump (SIGUSR1 works on the DGX).
- **#459:** harness-lock DSN residual (helpers, rebinding).
- **`ApiKeyNotFound` still derives from bare `Exception`** (latent).
- **Dependabot #71 (accelerate):** still unfixed at 1.16.0 (read in the
  source). Check the source again before bumping; the alert's range is not
  evidence.
- **Dependabot #243 (transformers) and #245 (Pillow):** blocked; see
  `docs/dev/search.md`, "The December 2026 round".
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

Yours (session 116): both mails are kept; data loss is not acceptable (#503).

Mine (session 116; say if you want any changed):
- **In doubt two mails are different.** A copy that a mailing list returned with a
  footer is a second message, and so is one a relay re-encoded.
- **The `Date` header counts**: a notice that repeats word for word under one ID
  is a new message each time.
- **A new mail is compared with at most 20 stored ones of its ID**, so an ID
  reused for ever costs no more each time. A copy of an older one is stored
  again.
- **#507 is based on `main`** and holds #505's commits; it is not stacked on it.
- **#504 was filed, not fixed here**: merging rows deletes data and needs
  the decisions above.

## Rulings of earlier sessions

Yours (session 114): #498 is honoured, not refused (option 2).

Mine (session 114; say if you want any changed):
- **#496: refused, not honoured.** Reading `-from_me:true` as
  `from_me:false` stays possible later; a refusal can become an answer
  without breaking a caller, but not the reverse.
- **`not_` as the prefix, the same name over HTTP and MCP** (`not_from`,
  although MCP's positive filter is `from_addr`).
- **Unknown is kept by an exclusion**: `-lang:de` keeps mail with no detected
  language.
- **Two dashes are refused**, an empty value too (query and `not_…` filter),
  a language that is no two-letter code, an `OR` next to an exclusion, and
  more than 100 exclusions in one query.
- **`-account:`, `-folder:` or `-label:` with a name nothing has excludes
  nothing** and logs a warning; a refusal would tell an API user which names
  exist.
- **`%` and `_` stopped being wildcards in the positive filters too**
  (undocumented; a `label:%Trash%` you type finds nothing now).
- **#498 went into #499**, not into a second PR on top of it.
- **I removed the `claude-md-split` worktree and both merged local
  branches** after checking they were clean and fully on `main`.

Carried from session 113 (yours): "me" is all accounts belonging to the same
localmail user, i.e. the accounts the caller is granted.

Carried from session 113 (mine): `/v1/changes` rows carry `from_me` too; it
is on every search hit by default; a non-boolean `from_me` is refused, while
`has_attachment` still accepts `"yes"`; no index and no CLI flag.

Carried from session 112 (mine): the product limit for scanning an HTML
body is 10^10.

Carried from sessions 110 and 111 (mine):
- A message whose mail cannot name a deciding part's type is left as stored,
  and a part with no blob row stays "of unknown size" (it counts).
- The lock tests' scratch database is kept between runs
  (`localmail_test_lockprobe` on the DGX, next to the live archive).
- `/finalcheck`'s review skill, `pr-review-toolkit:review-pr`, is installed
  on the DGX now (session 114); before that it ran the built-in one.

Carried from session 109 (mine): nested parts are stored after the mail's
other parts; only a `multipart/related` on the way to the HTML body is read
(#485 is the rest); both backfills lock the rows they rewrite; embedded
images sit behind a toggle in the GUI.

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
- `searcher.py`'s pool code still says "four arms"; two older entries still say
  `4 * candidates_per_arm` (`docs/dev/gui-server.md`) and "one `ORDER BY
  m.date_sent`" (`docs/dev/schema.md`);
  `_TS_WEIGHT_LABELS` is defined below its use; three test files re-declare
  a fake embedding class.
- Pre-existing, seen by the reviewer: `-²` (and `invoice -²`) returns
  nothing; `a OR c -b` applies `-b` to the whole message (#419's code).

## Open decisions & risks

In this list #477 is merged and deployed on both hosts.

0000000000a. **`messages.message_id` is no longer unique per account** (#507).
          Nothing in this repository relies on it. Whether kastellan or another
          reader of the database does was not checked.
0000000000a2. **More rows for mail that lists return changed** (#507). None on
          the DGX; the Mac, which holds many list mails, was not measured.
0000000000a3. **A dropped mail with the stored one's size and date is found
          only when both are in one folder** (#507).
0000000000b. **A mail stored in July 2026 can be stored a second time** when
          it is filed under a new label or imported again (#504).

000000000a. **#499 changes the answer to existing queries.** `-has:…` and
          the like become errors, and `-from:…` now excludes. Whether
          kastellan or a saved query sends either was not checked. How the
          error looks in the desktop GUI's window was not checked.
000000000b. **`from:`, `to:`, `subject:` and `label:` no longer take `%` and
          `_` as wildcards.** Whether kastellan or a saved query relied on
          that was not checked.
000000000c. **On the command line an argument starting with a dash needs `--`**
          (`localmail search -- "-from:x"`). True for `-word` before too;
          documented now.
00000000a. **A default search hit has one more key, `from_me`** (#494). A
          client that refuses unknown keys in a hit would fail. The desktop
          GUI ignores them; kastellan was not checked.
00000000b. **`from_me:true` with no query text reads the whole archive
          when nothing matches**: 55 ms on the DGX. With your sent mail
          marked it takes 3.5 ms. The Mac was not measured.
00000000c. **The Sent-folder check on the Mac found unmarked mail**
          (item 1). The fix is to list the other addresses under the account
          in `/admin`.
00000000d. **Mail sent under an address not listed on the account is not
          marked** (`other_addresses`, since `0041`), and only Gmail's own spellings (dots, `+suffix`,
          `googlemail.com`) are folded. And the flag repeats the `From:`
          header, so forged mail is marked.
00000000e. **`localmail search --format json` now prints every account's
          address** under `query.filters.my_addresses`. Operator-only.
00000000f. **Each `/v1/messages` and `/v1/changes` page and each message
          detail runs one more small query** (the accounts' addresses).
0000000a. **`serve` parses a hostile mail's HTML without a bound when someone
          opens it** (carried from 108, needs your decision; not filed
          because the repository is public). #483 and #491 bounded the
          parse that runs when mail arrives, not this one. More pressing
          since #491, whose public text describes the slow shape.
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
0000000e. **`backfill-embedded-attachments` is safe to re-run on both hosts**
          (#489 is deployed on both).
0000000e2. **A hostile mail can still hold up the thread storing it for
          about 8 s** (#491), and a sender can send many. Other threads keep
          running. Before #491 it was the same, only recorded wrongly.
0000000f. **`backfill-embedded-attachments` parses stored mail since #489**
          for the messages where a type decides (369 on the DGX). A message
          whose mail no longer parses, or does not hold the part, is left
          as stored and reported; none was on the DGX. On the Mac, which
          runs another Python build, that count is unknown until the
          command runs there. Left unmarked, such a message goes on
          counting as having attachments.
0000000g. **The test suite now leaves a database behind**
          (`<test database>_lockprobe`). Dropping it by hand is harmless;
          the next run makes it again.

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
gh pr list                               # this handoff's PR, if still open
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

# Sent-folder check (#493, read-only): mail in a \Sent-flagged folder that
# from_me does not mark, per account. Expect 0 everywhere (DGX: 0 of 3,380 on
# 2026-12-30 and 2027-01-01). Run it where the code is #494 or later.
uv run --no-sync python - <<'PY'
import pathlib, tomllib, psycopg
from localmail.search.sender_identity import FROM_ME_SQL, fetch_my_addresses
dsn = tomllib.loads((pathlib.Path.home() / ".config/localmail/config.toml").read_text())["database"]["dsn"]
in_sent = ("EXISTS (SELECT 1 FROM message_labels ml JOIN mailboxes mb ON mb.id = ml.mailbox_id"
           " WHERE ml.message_id = m.id AND '\\Sent' = ANY(mb.flags))")
with psycopg.connect(dsn, options="-c default_transaction_read_only=on") as c:
    mine = list(fetch_my_addresses(c, allowed_account_ids=None))
    for row in c.execute(f"SELECT a.name, count(*) FILTER (WHERE {in_sent}), count(*) FILTER (WHERE {FROM_ME_SQL}),"
                         f" count(*) FILTER (WHERE {in_sent} AND NOT {FROM_ME_SQL})"
                         " FROM messages m JOIN accounts a ON a.id = m.account_id GROUP BY a.name", [mine, mine]):
        print("account, in Sent, from_me, in Sent but unmarked:", row)
PY

# Load before trusting any timing; no other LOCALMAIL pytest may be running.
uptime; pgrep -fl pytest

# Suites.
unset VIRTUAL_ENV && uv run pytest -q              # DGX: 5727 passed, 2 skipped (session 116, on #507, in shards); 3:55 in one process (session 110); Mac 4784 (session 102)
# Faster (0:41 on the DGX with 12, on #499, 1:55 with the GUI tests beside it; 0:46 with 8 on #494 at load 1.5, 1:17 to 1:36 at load 2.5 to 6):
# split tests/test_*.py into 12 lists and run 12 pytest processes at once, each
# with its OWN database in LOCALMAIL_TEST_DSN (create database
# localmail_shard_N). Write it as a postgresql:// URL: test_db_session_lock.py
# and test_lock_probe_db.py error on the key=value form. Never two on one. Drop the databases and their
# _lockprobe siblings AFTER the results are printed, in the background: the
# first DROP DATABASE waits ~90 s for a checkpoint.
# A stuck test: add  -o faulthandler_timeout=4  to get its stack.
uvx mypy --python-executable .venv/bin/python src/localmail   # Success on both (183 files on #507)
# The attachment eval (takes the test-DB lock; ~1.5 min; needs the extraction extra):
PYTHONPATH=src:. uv run python tests/acceptance/run_attachment_eval.py --queries tests/fixtures/attachment_queries.json --k 20
cd gui && npm ci && npm test -- --run && npm run check && npm audit   # 557 passed, 0 errors (DGX, session 114); npm audit last run in session 109
cd gui/src-tauri && cargo test --locked && cargo clippy --locked --all-targets -- -D warnings   # 162 (DGX, session 109)
```

The latest migration is
**`0042_messages_same_id_kept_apart.sql`** (with #507); the next free slot is `0043_*.sql`.
The DGX has `0041`; the Mac has `0040`.
