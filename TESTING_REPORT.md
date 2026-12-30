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

## Remaining gaps / recommendations

- None of the DB-backed or live suites ran (Postgres, Redis and LDAP were down). Re-run with the infra up, pointing CSAI_PG_DATABASE at a throwaway database, not the `.env`'s `fileengine`.
- `test_api_m3` and `test_conversations` `@live_db` tests use tenant `default` in the shared DB (read paths). They would be better on uuid tenants, like `test_promptset_store_live`.
- `parse_request` trusts the route's pydantic model for `match` types: `match.extensions = 5` raises TypeError and `"pdf"` becomes `['.p','.d','.f']`. It cannot be reached today because the route is its only caller, but it should be checked if the function gets a second caller (jobs, folder_actions).
- `model` in a prompt set has no length limit (10k-char ids are accepted and echoed in warnings).
- `test_e2e_*.sh` exit 0 with "SKIP" when credentials are missing, so a CI runner would count them as passes.
