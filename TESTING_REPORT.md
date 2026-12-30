# convert_search_ai — testing report (2026-12-30)

Branch `test/hardening-mutation-fuzz` (from local `master` 1ff570e). Only tests,
test helpers and this report changed; no product source file is modified.

## Scope and how to run

| What | Command |
|---|---|
| Whole suite (unit + gated live) | `python3 -m pytest tests -q` |
| Fuzz only | `python3 -m pytest tests/test_fuzz_inputs.py -q` |
| Pinned product bugs | `python3 -m pytest tests/test_fuzz_known_bugs.py -q -rxX` |
| Mutation harness (all 27) | `python3 tests/mutation/run_mutations.py` (`--list`, or ids such as `M05 M09`) |

Fuzz knobs: `FUZZ_ITERATIONS` (default 200 per target; slow targets run 1/2 or 1/4 of
that, never fewer than 10), `FUZZ_SEED` (default 20261230; every failure message
prints the seed and iteration). `FUZZ_INCLUDE_KNOWN_BUGS=1` mixes the inputs that
crash the product today (lone surrogates, NaN/Infinity) back into the random mix; it
fails until the bugs below are fixed.

The mutation harness applies one mutant at a time, runs only that case's tests
(`FUZZ_ITERATIONS=60` unless set), and restores the original bytes in `finally`
(it checks the restore with a hash). It will not start if a target file has
uncommitted changes, and it exits 2 if a target still differs from HEAD at the end.

Environment for this run: Postgres :5434, Redis :6379, OpenLDAP :1389 and MinIO
:9000 were **not running**. No `postgres-db-1` container existed; the containers
that were up belong to another project and listen on other ports. Nothing was
started. The tests therefore ran without any database. No throwaway database was
created, and nothing was written to a shared one.

## Baseline vs after

| | passed | failed | skipped | xfailed |
|---|---|---|---|---|
| Baseline (master) | 1027 | **1** | 56 | 0 |
| After | 1067 | 0 | 54 | 15 (strict, product bugs) |

The baseline failure was `test_headless_routes.py::test_rate_limit_is_429...`. It
reached the real Postgres through `/search` (first finding below). Two tests in
`test_ingest.py` used to skip. They are now hermetic and pass.

Tests still skipped (not run here) and what each needs:

| Suite | Count | Needs |
|---|---|---|
| test_media_publish_live | 10 | `CSAI_MEDIA_LIVE_E2E=1`, the stack, a throwaway `CSAI_PG_DATABASE` |
| test_media_jobs_live | 8 | `CSAI_MEDIA_LIVE_PG=1`, a throwaway DB |
| test_e2e_live, test_live_smoke, test_auth_coordination_live, test_m1_live | 14 | `FILEENGINE_CSAI_USER/PASSWORD` + LDAP + core (the dev `.env` leaves the password empty because workers use the service token) |
| test_promptset_store_live, test_headless_runs_live, test_mcp_store, test_conversations (1), test_api_m3 (1) | 14 | Postgres on CSAI_PG_* (down here) |
| test_mcp_e2e_live | 4 | `CSAI_MCP_E2E=1` + an external MCP server |
| test_onlyoffice_e2e | 3 | `CSAI_ONLYOFFICE_E2E=1` + a Document Server |
| test_linearize (1) | 1 | `qpdf` binary |
| test_e2e_headless.sh / test_e2e_desktop.sh | — | `FE_USER/FE_PASS` and the stack. Without them they print `SKIP` and exit 0. |

All skip reasons were checked and match the actual cause in this environment.

## Short-circuit findings

| file:line (before) | Problem | Fix |
|---|---|---|
| tests/test_pipeline.py:260 `test_a_document_with_no_text_stays_converted_and_is_not_retried` | The file `photo.bin` goes through the default registry and comes back **`unsupported`**. Every assertion sat behind `if first.status == "converted"`, so the test measured nothing. Shown: with the "converted is not up to date" mutant (M27) applied, the original test still passes. | A thumbnail-only plugin (renders, extracts no text) now really reaches `converted`. The test asserts no index attempt, the `skipped/up-to-date` second pass and the stored status. M27 is now killed. |
| tests/test_headless_routes.py:197 `test_rate_limit_is_429...` | `/search` fell through to the real `SearchService`. It opened a connection to CSAI_PG_* (the shared dev DB), failed outright with the DB down, and the response was never checked. | The `env` fixture now installs a fake search. The test asserts `/search` returns 200 and that both searches reached the fake. |
| tests/test_headless_routes.py `env` fixture | Extraction events were published to a **real Redis** (`fileengine:events`). They were refused only because the dev Redis wants a password the test config lacks. With `CSAI_REDIS_PASSWORD` exported, unit tests would have pushed fake `extraction.*` events to folder_actions. | Events are now captured in `app.state.published_events`. |
| tests/test_ingest.py:62,76 (`@live_db`) and :90 `test_run_once_acks_every_message` | Two tests provisioned schemas `default`/`t2` in the shared DB and were dark without it. The `run_once` test passed with the DB **down**: provisioning raised, the error was swallowed, and the event was acked. It never checked that anything was handled. | `_ingestor()` marks provisioning done and injects a capturing emitter. The `live_db` gates are gone. `run_once` now asserts the convert and the delete actually happened, and the two tests also assert the emitted conversion outcome. |
| tests/test_conversion_formats.py:29 | The loop ran over `conversion_formats(reg)`. An empty list passed. | Asserts at least 20 listed extensions (verified it fails with an empty list). |
| tests/test_reconcile_sweep.py:47 | The loop ran over `RETRY_STATUSES`. An empty tuple passed. | Asserts the four statuses are present (verified it can fail). |
| tests/test_media_encode.py:70 | The loop ran over `PROFILE_OUTPUT`. An empty map passed. | Asserts at least 3 profiles (verified it can fail). |
| tests/test_renditions.py:153 | The loop ran over `_emitted_fmts()`. An empty scan passed (a sibling test covers it, but this test alone did not). | Asserts at least 6 formats (verified it can fail). |

Method: an AST scan of every test function (tests with no assert, and asserts only
inside `if`/`for`/`while`), greps for `except: pass`, skips, `or True`, permissive
status sets and self-comparisons, then a read of each hit. Every test file was
scanned. The 17.5k lines were **not** all read line by line. Reviewed and judged fine:
the `try/except: pass` blocks in test_headless_contract, test_ldap_filter_escaping
and test_mcp_e2e_live (assertions follow them), and `test_readyz_reports_checks`
(`in (200, 503)`, but it checks consistency against `ready`).

## Mutation results (final run: 27/27 killed)

| id | file | mutation | killing test(s) | result |
|---|---|---|---|---|
| M01 | mime.py | a name may promote text/plain to a binary type | test_mime, fuzz refine | KILLED |
| M02 | mime.py | content sniffing ignored whenever a name is given | test_mime, fuzz detect | KILLED |
| M03 | mime.py | every verdict refinable (PDF called notes.md -> Markdown) | test_mime, fuzz dispatch | KILLED |
| M04 | plugins/source_preview.py | source plugin stops declining Markdown names | **test_boundary_cases** (added) | KILLED (survived first run) |
| M05 | chunking.py | block budget forgets the overlap | test_chunking, fuzz chunking | KILLED |
| M06 | chunking.py | carried-over tail not snapped to a row | test_chunking | KILLED |
| M07 | chunking.py | last piece of an oversized block dropped | test_chunking, fuzz chunking (no-loss) | KILLED |
| M08 | indexing.py | degenerate threshold `<=` -> `<` | **test_boundary_cases** (added) | KILLED (survived first run) |
| M09 | indexing.py | chunk cap keeps the END | test_indexing, fuzz indexer | KILLED |
| M10 | headless/extract.py | files-per-run off by one | test_headless_extract, fuzz parse_request | KILLED |
| M11 | headless/extract.py | schema field limit off by one | **test_boundary_cases** (added) | KILLED (survived first run) |
| M12 | headless/extract.py | value kept without its evidence quote | test_headless_extract, fuzz check | KILLED |
| M13 | headless/extract.py | extraction windows lose their overlap | **test_boundary_cases** + fuzz windows overlap property (added) | KILLED (survived first run) |
| M14 | headless/promptsets.py | min > max accepted within 1 | **test_boundary_cases** (added) | KILLED (survived first run) |
| M15 | headless/promptsets.py | duplicate field names accepted | test_promptsets, fuzz normalise | KILLED |
| M16 | headless/promptsets.py | colour for an unknown field accepted | test_promptsets, fuzz normalise | KILLED |
| M17 | guards.py | trim_context may drop the first chunk | test_guards | KILLED |
| M18 | guards.py | exactly max_bytes reported truncated | **test_boundary_cases** (added) | KILLED (survived first run) |
| M19 | permissions.py | existence check dropped (fail-open uid) | test_permissions, test_permission_gate_security, fuzz gate | KILLED |
| M20 | permissions.py | cache key without tenant | test_permission_gate_security, fuzz gate | KILLED |
| M21 | permissions.py | gate fails OPEN on core error | test_permissions, fuzz gate | KILLED |
| M22 | tenant_access.py | token for tenant A admitted to B | test_tenant_membership_invariant, fuzz scope | KILLED |
| M23 | tenant_access.py | `system_*` from a tenant directory honoured | test_reserved_role_policy, fuzz scope | KILLED |
| M24 | tenant_access.py | `)` and NUL not escaped in LDAP filters | test_ldap_filter_escaping, fuzz escape | KILLED |
| M25 | headless/usage.py | requests/minute off by one | test_headless_usage, fuzz meter | KILLED |
| M26 | headless/usage.py | run never releases its concurrency slot | test_headless_usage, fuzz meter | KILLED |
| M27 | pipeline.py | converted text-less doc re-converted every pass | test_pipeline (rewritten; the original was vacuous) | KILLED |

The first run killed 21 of 27. All 6 survivors were real gaps; none was an
equivalent mutant. Closing them took new exact-boundary tests in
`tests/test_boundary_cases.py` and an overlap property in the windows fuzz. After
the run, `git diff -- src` is empty.

## Fuzz targets (`tests/test_fuzz_inputs.py`, 20 targets, about 8 s at default)

| Target | Iter. | Out-of-range classes | Property | Result |
|---|---|---|---|---|
| `mime.detect` | 200 | random/invalid-UTF-8/NUL/100k bytes; traversal, homoglyph, NUL, 300-char names | always a type; deterministic; a magic signature beats any name | pass |
| `mime` refine (stubbed libmagic) | 200 | names `invoice.pdf`, `.exe`, traversal, RTL override | text never promoted to a binary type; a specific verdict is never renamed | pass |
| `PluginRegistry.for_mime` | 200 | junk/empty/10k MIME, `None`, mixed-case `.MD` | total; the returned plugin claims the pair; Markdown names -> markdown; PDF stays pdf | pass |
| `chunk_markdown` | 100 | target/overlap 0, -1, ±2^63, 2^64, overlap >= target; NUL, CRLF, U+2028, 20k-char lines | in range: every chunk <= target; always: ordinals 0..n-1, no blank chunk, no character lost | pass |
| `extract.windows` | 100 | size -2^63, -1, 0, 1, 2^64, len±1 | each window <= size; no gaps; overlap kept; whole text covered | pass |
| `guards.cap_limit/cap_k/cap_text_bytes` | 200 | NaN, ±inf, 2^63, 2^64, negative, str, None, list | result in [1, max]; non-integers raise a documented type; bytes cap holds; prefix; flag exact | pass |
| `guards.check_query` | 200 | empty, 100k, NUL, wrong types, cap 0/2^63 | GuardError or trimmed text within cap | pass (non-string -> AttributeError: pinned bug) |
| `Indexer._bounded` (queue bound) | 200 | cap 0, 1, 2^63; degenerate runs; tables | prefix of the non-degenerate chunks, <= cap; short chunks never dropped | pass |
| `UsageMeter` admit/run | 50 | limits -5, 0, 2^31, 2^63; cross-tenant keys | never admits past a positive limit; <= 0 is unlimited; tenants isolated; slots return to 0 | pass |
| `extract.parse_request` | 200 | wrong types, empty/blank/duplicate/100k/traversal ids, bad field names (`9bad`, NUL, homoglyph, 65 chars), oversize | ExtractRequestError, or a request satisfying every bound | pass |
| `extract.check` / `locate` | 200 | odd quotes, wrong-type evidence/value/unit | a value is kept only if its quote is in the text at the reported offset, and it matches the schema | pass |
| `promptsets.normalise` | 200 | wrong types everywhere, over-long name/label/unit, 101 enums, 61 fields, bad slug/colour, 10k model id | DefinitionError, or an idempotent strict-JSON body within limits that compiles to a valid schema | pass |
| `promptsets.parse_import` | 100 | alias bomb, `!!python` tag, 5000-deep, oversize, NUL, 51 sets | DefinitionError, or 1..50 dicts without envelope keys | pass |
| `scope_claims_to_tenant` | 200 | homoglyph/empty/300-char tenants, `SYSTEM_ADMIN`, NBSP | never another tenant's roles; never a reserved role; no roles map -> no roles | pass |
| `escape_filter_value` | 200 | `*)(uid=*`, NUL, numbers, None | no filter specials remain; well-formed escapes; decodes back | pass |
| `PermissionGate` | 100 | core raises/returns falsy, traversal/NUL uids, TTL 0 | fail-closed; no cross-tenant/user cache reuse | pass |
| `POST /v1/extract` | 100 | all of the above over HTTP | 200 / 400 / 422, never 500 | pass (surrogates excluded: pinned bug) |
| `POST /search` | 100 | limit/offset 2^64, -1, strings, lists; bad folder_uids | 200 / 400 / 422, never 500 | pass (`1e400` and non-string query: pinned bugs) |
| `POST /v1/prompt-sets` (+ GET back) | 100 | random definitions | 201 / 400 / 409 / 422, and a created set reads back 200 | pass (NaN bounds, surrogates: pinned bugs) |
| `POST /v1/prompt-sets/import`, `PUT /slug/{slug}` | 50×2 | invalid UTF-8, NUL, oversize, YAML tags, 3000-deep, bad slugs | < 500 | pass |

Also run with `FUZZ_ITERATIONS=1000` (45 s) and with `FUZZ_SEED` set to 1, 2 and 3: all pass.

## Product bugs found (pinned strict-xfail in `tests/test_fuzz_known_bugs.py`)

1. **`/search` with `limit` or `offset` = `1e400` returns 500.** JSON gives `inf`, and `int(inf)` raises OverflowError, which the route does not catch (it catches only TypeError and ValueError).
2. **`/search` with a non-string `query`** (list, object or number) returns 500: `check_query` calls `.strip()` on it.
3. **A lone surrogate escape (`"\ud800"`) in any JSON body returns 500.** Pinned at `/search`, `/v1/extract` `files` and `/v1/prompt-sets` `name`. The value is accepted and later fails to encode as UTF-8.
4. **A deeply nested `schema` (400 levels) returns 500 at `/v1/extract`.** jsonschema's `check_schema` raises RecursionError, which is not turned into ExtractRequestError.
5. **Prompt-set bounds accept NaN, Infinity and `1e400`.** The set is created (201) but is not valid JSON or JSONB, and every read of it then returns 500, so the set is poisoned. On Postgres the insert itself would likely fail; that was not verifiable here.
6. **`chunk_markdown` is quadratic on a long single line.** `_split_oversized` does `line = line[limit:]` for every piece. A 12 MiB one-line text takes about 9 s (16 MB about 24 s), against about 5 ms for a linear walk. The single ingest worker waits behind it, and the degenerate-chunk filter runs only after chunking. This is the same shape as the `render_code_pdf` wrap fixed in 1.9.70.

## Resolved (fix/hardening-findings)

Branch `fix/hardening-findings` from `master` 395861e. Every strict xfail in
`tests/test_fuzz_known_bugs.py` now passes and is an ordinary regression test (none
deleted). The fuzz generators now include lone surrogates and NaN/Infinity by default
(`FUZZ_INCLUDE_KNOWN_BUGS=0` leaves them out).

| Bug | Priority | Fix |
|---|---|---|
| 6. quadratic `chunk_markdown` on a long line | P1 | `chunking.py` `_split_oversized`: walks an index and slices once per piece instead of `line = line[limit:]`. 12 MiB one-line text: about 9 s before, 0.06 s after. The output is identical: `tests/test_chunking_equivalence.py` runs a frozen copy of the old code against the new on the repo's Markdown files plus 60 generated documents (prose, tables, lists, code, run-on lines at exact multiples of the limit) at 5 target/overlap settings, and on exact boundary cases. |
| 1. `/search` `limit`/`offset` = `1e400` -> 500 | P1 | `api.py` `search`: catches `OverflowError` as well. A non-integer `limit`/`offset` is now **422** (it was 400 for `"x"` and 500 for inf). The same fix is in `/internal/search`. |
| 2. `/search` non-string `query` -> 500 | P1 | `api.py` (`/search`, `/internal/search`): returns 422 `query must be a string`. `guards.check_query` also raises `GuardError` on a non-string, for other callers. |
| 3. lone surrogate in a JSON body -> 500 | P1 | New `request_safety.LoneSurrogateGuard` ASGI middleware. A JSON body that decodes to a lone surrogate gets 422 `json_invalid`, the same shape as FastAPI's other invalid-JSON errors. Bodies without a `\uD8xx`-`\uDFxx` escape skip the parse, and surrogate pairs are untouched. YAML can produce surrogates the same way (double-quoted `"\ud800"`), which gave a 500 at import and `PUT /slug/{slug}`. `promptsets._text`/`model` and `parse_import` now refuse them with a 400. |
| 4. deep `schema` -> RecursionError 500 at `/v1/extract` | P1 | `headless/extract.py` `_check_schema`: an iterative depth check, `MAX_SCHEMA_DEPTH = 64` JSON levels (about 30 nested objects), runs before jsonschema, and `RecursionError` is caught as a fallback. Both give 400. |
| 5. prompt-set bounds accept NaN/Infinity/1e400 | P1 | `headless/promptsets.py` `_number` refuses non-finite floats at create, save, import (YAML `.nan`/`.inf`, JSON `NaN`/`1e400`) and app publish. On read, `drop_non_finite_bounds` runs in both stores' revision reads (`promptset_store.py`) and drops a non-finite `minimum`/`maximum` (no bound) without writing to the store, so GET, list, revisions and export of a stored set return 200 instead of 500. Postgres `jsonb` rejects `NaN`/`Infinity` (checked against the dev PG). A Postgres-backed deployment therefore cannot hold such a record: its create was a 500 and is now a 400. The read repair matters for the memory store and for any record written outside `normalise`. |
| cross-cutting: 422 handler echoing non-JSON-safe input | P1 | `request_safety.validation_error_handler`, installed in `app.build_app`. It keeps `{"detail": [...]}`, keeps `input` when it is short strict JSON, and otherwise replaces it with a truncated `repr`; `ctx` gets the same treatment. Examples that were 500 and are now 422: `/v1/research` `k: NaN` or `1e400`, `/v1/extract` `files: NaN`, a 3000-deep array to `/search`. |

Also fixed: `tests/test_mcp_store.py` never dropped its `tenant_mcptest_*` schemas. The
shared dev DB had collected hundreds of them. The fixture now drops its own schema. The
old ones were left alone, since this run did not create them.

New mutants (`tests/mutation/run_mutations.py`):

| id | mutation | killed by |
|---|---|---|
| M28 | linear hard cut steps one short | test_chunking_equivalence |
| M29 | linear hard cut drops a char at the seam | test_chunking_equivalence, test_chunking |
| M30 | `/search` stops catching OverflowError | known_bugs infinite-number test |
| M31 | `/search` non-string query check removed | known_bugs non-string-query test |
| M32 | surrogate guard not installed | known_bugs surrogate test, request_safety |
| M33 | 422 handler echoes the raw input | request_safety |
| M34 | schema depth cap x100 (only the RecursionError fallback left) | request_safety `test_schema_depth_cap_is_enforced_at_the_limit` (added after it survived the first run) |
| M35 | non-finite bound check removed | known_bugs, request_safety create + import |
| M36 | memory store read repair removed | request_safety stored-record test |

M28 was first `>` -> `>=` in the cut loop. That mutant was **equivalent**: a full last
piece is emitted either way. It was replaced with a non-equivalent one.

### Results after the fixes (2026-12-30)

| Run | Result |
|---|---|
| `python3 -m pytest tests -q` (infra up, `CSAI_MEDIA_LIVE_PG=1`) | **1179 passed, 0 failed, 32 skipped** |
| Fuzz, `FUZZ_ITERATIONS=1000`, seeds 20261230, 1, 7 (+ known_bugs) | 35/35 each |
| Fuzz with `FUZZ_INCLUDE_KNOWN_BUGS=0` | 20/20 |
| Mutation harness, all 36 | **36/36 killed**; `git diff -- src` clean afterwards |

### Integration run (dev infra up: Postgres :5434, Redis :6379, LDAP :1389, MinIO :9000)

Normal `.env`/conftest settings were used (`CSAI_PG_DATABASE=fileengine` on :5434), with
uuid-named tenant schemas (`ps*`, `hl*`, `mj*`, `mcptest_*`). Every schema this run
created was dropped. A before/after `pg_namespace` diff was empty for this repo's prefixes.

| Suite | Result |
|---|---|
| test_promptset_store_live, test_headless_runs_live, test_mcp_store, test_media_jobs_live (`CSAI_MEDIA_LIVE_PG=1`), the `@live_db` tests in test_conversations / test_api_m3, test_ingest, test_db_failover | **50 passed** (included in the 1179) |
| test_e2e_live, test_live_smoke, test_auth_coordination_live, test_m1_live (14) | skipped: the agent password is empty in `.env` (workers use the service token). They also need the core, which is stopped. |
| test_media_publish_live (10) | skipped: needs `CSAI_MEDIA_LIVE_E2E=1` and the core (stopped), and it writes to the core |
| test_mcp_e2e_live (4), test_onlyoffice_e2e (3) | skipped: opt-in, need an external MCP server or a Document Server |
| test_linearize (1) | skipped: `qpdf` is not installed on the host |

None of the remaining skips depend on MinIO; no suite here talks to S3 directly.

### Deploy notes

- `POST /search` and `/internal/search` return **422** instead of 400 for a
  non-integer `limit`/`offset`, and 422 for a non-string `query`. A missing or empty
  query is still a 400. The SPA and MCP send typed values, so neither should see this.
  MCP's `csai_client` now maps 422 like 400 to BadRequest (mcp fix/hardening-findings,
  decision 4).
- Every JSON body containing a lone-surrogate escape is now refused with 422 at every route.
- `/v1/extract` refuses schemas nested more than 64 JSON levels (400).
- Prompt sets with NaN/Infinity bounds or lone-surrogate text are refused (400) at create,
  save, import and app publish.
- No env key or config default changed.

### Resolved: decision 1, the tenant name rule (2026-12-30)

The user's decision: a tenant name taken from a request is a tenant only if it fully
matches `[a-z0-9_]+` after lower-casing (the console's `TENANT_ID` rule, as
webdav_bridge's `extractTenantFromHostname` applies it). It is never passed through.

| Where | Fix |
|---|---|
| `tenant_access.py` | new `TENANT_NAME` / `valid_tenant_name` (ASCII only, `fullmatch`), shared verbatim with mcp, difference_service, folder_actions, share_service, bcf_services |
| `http_auth.extract_tenant` | X-Tenant: only HTTP OWS trimmed, unusable -> `""` (was returned verbatim); Host label: unusable -> the default. Reserved labels unchanged |
| `api._identity`, `routers/capabilities`, `routers/mcp_admin`, `routers/onlyoffice` | `""` -> **400 "invalid X-Tenant"**, before credentials are resolved |
| `/chat` WebSocket | `?tenant=` goes through the rule too; unusable (query or X-Tenant) -> `{"type":"error","error":"invalid tenant"}`, close 4400 |
| `/internal/documents/{uid}/text`, `/internal/search`, `/internal/documents/{uid}/media` | body `tenant` through the rule; unusable or non-string -> the existing 400 "user and tenant are required" |
| `/ingest/reconcile?tenant=` | unusable -> 400; a case variant of the caller's own tenant is accepted (was 403) |
| `schema.schema_name` | raises `ValueError` for an unusable non-empty name instead of folding bytes onto `_` (so `a-b`, `a.b`, `a b` no longer share `tenant_a_b`); lower-cases (`ACME` -> `tenant_acme`); empty -> `tenant_default` as before. This closes the schema-collision gap |
| `db.connect_for_tenant` | computes the schema name before opening a connection (no leaked connection on refusal) |
| `media_worker.run_once` | a tenant whose claim fails is logged and skipped, not allowed to starve every tenant after it |
| `media_jobs.tenants_with_jobs` | skips (warning) a `tenant_*` schema whose suffix is not already a tenant name, rather than re-routing it to a different schema |
| `ingest.sweep_erasures` | an unusable tenant on a pending erasure is logged and skipped (it was skipped silently) |

Tests: `tests/test_tenant_name_rule.py` (98 cases), `test_schema.py` (the old
"is sanitized" test now asserts refusal), three fuzz targets with an independent oracle
(`valid_tenant_name`, `extract_tenant`, `schema_name`; out-of-range values: non-ASCII,
KELVIN SIGN, NUL, newline, 5000 chars, wrong types, NaN). Mutants M37-M51.

Results: `CSAI_MEDIA_LIVE_PG=1 python3 -m pytest tests -q` (infra up) **1281 passed,
0 failed, 32 skipped** (same skips as above). Fuzz at `FUZZ_ITERATIONS=1000`, seeds
20261230, 1, 99: 23/23 each. Mutation harness: **51/51 killed**. The two internal routes
that share one line of code (text, search) are covered by tests but have no mutant of
their own, because the harness needs a unique match.

One run saw `test_extraction_events.py::test_a_written_entry_is_announced_without_values`
fail inside the full suite; it passed alone and in two more full runs. It does not
touch tenants. Recorded as a possible flake, not investigated.

### Deploy notes (decision 1)

- An `X-Tenant` that is not `[a-z0-9_]+` (after lower-casing) is now a **400** on every
  csai HTTP route, and `/chat` closes with 4400. It used to be used verbatim. A
  mixed-case X-Tenant now means the lower-case tenant.
- `schema_name` refuses names it used to sanitise. A tenant whose id has a hyphen or
  other byte (for example a legacy registry row like `filenginetest-drive`) can no longer
  reach its old `tenant_filenginetest_drive` schema; events and erasures for it are logged
  and skipped. Before deploying, check production for `tenant_*` schemas in the csai
  database whose suffix is not a console-valid id, and for mixed-case schema names
  (`tenant_ACME`), which the media worker now skips with a warning. No env key changed.

### Decisions needed

- None blocked a fix. One choice was made and can be reversed: a stored non-finite bound
  is **dropped on read** (treated as no bound) rather than refused or clamped. NaN/±inf
  had no usable meaning as a bound, and Postgres could not have stored one.

### Still open

- `parse_request` trusts the route's pydantic model for `match` types (unreachable today).
- `model` in a prompt set has no length limit. A cap is easy to add, but its value is a
  product choice, and a stored set over the cap would then fail on its next save.
- `test_e2e_*.sh` exit 0 with "SKIP" when credentials are missing.
- The core-backed live suites (above) are still not run: the core is stopped and the agent
  password is empty.

## Remaining gaps / recommendations

- None of the DB-backed or live suites ran (Postgres, Redis and LDAP were down). Re-run with the infra up, pointing CSAI_PG_DATABASE at a throwaway database, not the `.env`'s `fileengine`.
- `test_api_m3` and `test_conversations` `@live_db` tests use tenant `default` in the shared DB (read paths). They would be better on uuid tenants, like `test_promptset_store_live`.
- `parse_request` trusts the route's pydantic model for `match` types: `match.extensions = 5` raises TypeError and `"pdf"` becomes `['.p','.d','.f']`. It cannot be reached today because the route is its only caller, but it should be checked if the function gets a second caller (jobs, folder_actions).
- `model` in a prompt set has no length limit (10k-char ids are accepted and echoed in warnings).
- `test_e2e_*.sh` exit 0 with "SKIP" when credentials are missing, so a CI runner would count them as passes.

## Follow-up (2026-12-30): Host label validated before lower-casing

Aligned with discussion_threaded_communication so every door behaves identically.
`http_auth.extract_tenant` lower-cased the first Host label and THEN applied the
tenant-name rule; `str.lower` folds some non-ASCII letters onto ASCII (KELVIN
SIGN U+212A becomes `k`), so a label `\u212acme` resolved to tenant `kcme`. The
raw label segment is now validated (`valid_tenant_name(raw)`, which refuses
non-ASCII) and only the reserved-label check uses the lower-cased form. A real
HTTP Host header is latin-1 decoded, so U+212A cannot arrive as that character
over the wire; the fix makes the function correct for every caller anyway.

Tests (`test_tenant_name_rule.py`): KELVIN SIGN, fullwidth, dotted capital I, long
s, sharp s and accented labels (plain and `-iface`) are the default, not a
tenant; a seeded fuzz over labels mixing ASCII with those letters against an
oracle that validates the raw segment. Mutant M40b (validate the lower-cased
label again); M40 re-pointed at the changed source line.

Results: full suite 1281 passed, 40 skipped (live/opt-in suites: agent credentials, core and external services are not available); tenant-rule and fuzz tests at FUZZ_ITERATIONS=1000,
seeds 1 and 99: green; mutation harness **52/52 killed**.

### Deploy note

- A Host label containing non-ASCII letters that lower-case to ASCII now resolves
  to the default tenant instead of the folded name. No env key changed.
