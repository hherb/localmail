# Layout

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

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
  unknown_names.py  # pure: unknown_names_error — wording for a refused filter
                    #   key or MCP argument (#364, #368)
  account_names.py  # pure: account_name_error — blank / length / no ':' (#217)
  account_seed.py   # init-db's TOML → DB account seed (plan_account_seed + seed_accounts)
  oauth_gmail.py    # OAuth2 desktop flow + token refresh
  imap_client.py    # open_connection() context manager (password / XOAUTH2)
  imap_dates.py     # pure: aware_internal_date — the one INTERNALDATE rule (#415)
  message_identity.py # pure: are two mails under one Message-Id the same
                    #   message? Sender, recipients, subject, date, body (#503)
  message_id_repair.py # `repair-message-ids`: strips white space an older
                    #   parser stored around ids, merges identical rows (#504)
  dropped_recovery.py # `recover-dropped-messages`: fetches what the dedup
                    #   before migration 0042 dropped (#503)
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
  reconnect.py      # the IDLE and poll workers' wait before a reconnect:
                    #   is_over_quota, ReconnectBackoff, heartbeat_slices (pure),
                    #   report_failure, wait_reconnecting (beats while it waits)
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
    filter_values.py # pure: a structured filter value as one query token,
                    #   and the not_… exclusion filters (#498)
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
                    #   strict_tools.py (refuses undeclared arguments, #368),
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
    text_filters.py # pure: the text filters' SQL, each and its exact
                    #   complement for -from: and the like (#498)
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
