# Schema essentials

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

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
`is_service` (default FALSE — an API key's principal, never a person).
Migration `0041_accounts_other_addresses.sql` added `accounts.other_addresses`
(a JSON array, by CHECK; NULL = none), the addresses besides `email_address`
that count as the owner's for `from_me`. Migration
`0042_messages_same_id_kept_apart.sql` replaced the unique index on
`(account_id, message_id)` by one that adds `raw_sha256`. Dedup model:

- **Messages — per-account, by `Message-Id` and content**: same Message-Id in INBOX + 3
  Gmail labels produces one `messages` row + four `message_labels` rows. The
  same Message-Id on a different account is a separate `messages` row
  (provenance preserved). Two *different* messages with one Message-Id are two
  rows (#503, `docs/dev/sync.md`), so **`message_id` is not unique per account**.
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
    [src/localmail/imap_dates.py](../../src/localmail/imap_dates.py)`::aware_internal_date`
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
acceptance harness in [tests/acceptance/run_browse_explain.py](../../tests/acceptance/run_browse_explain.py)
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
[src/localmail/api/browse.py](../../src/localmail/api/browse.py) are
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
