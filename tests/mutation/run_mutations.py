#!/usr/bin/env python3
"""Curated mutation harness for convert_search_ai.

Applies ONE mutant at a time to a source file in the working tree, runs only the
tests expected to catch it, records killed/survived, and ALWAYS restores the
original bytes (try/finally, plus a signal handler). Refuses to start if any
target file has uncommitted changes, so a crash can never mix a mutant into
real work.

    python3 tests/mutation/run_mutations.py            # all cases
    python3 tests/mutation/run_mutations.py M05 M09    # some cases
    python3 tests/mutation/run_mutations.py --list

Exit status: 0 when every mutant was killed, 1 if any survived, 2 on a harness
error (a replacement text not found exactly once, a selector that collects
nothing, a dirty target, a restore that did not verify).

FUZZ_ITERATIONS is lowered to 60 for the selected tests unless set, which
keeps a full run to a few minutes; the fuzz seed is the fixed default.
"""
from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PKG = "src/convert_search_ai/"


@dataclass(frozen=True)
class Case:
    id: str
    file: str            # relative to REPO
    old: str             # must occur exactly once
    new: str
    tests: tuple         # pytest selectors expected to FAIL on the mutant
    what: str


F = "tests/test_fuzz_inputs.py::"
K = "tests/test_fuzz_known_bugs.py::"
R = "tests/test_request_safety.py::"
T = "tests/test_tenant_name_rule.py::"

CASES = [
    Case("M01", PKG + "mime.py",
         "    # archive, and they already answered.\n    return guess\n",
         "    # archive, and they already answered.\n    return refined\n",
         ("tests/test_mime.py", F + "test_fuzz_mime_name_never_promotes_text_across_the_binary_boundary"),
         "a name may promote text/plain to a binary type (invoice.pdf)"),
    Case("M02", PKG + "mime.py",
         "        sniffed = _sniff(data)\n        if sniffed:\n",
         "        sniffed = _sniff(data)\n        if sniffed and not name:\n",
         ("tests/test_mime.py", F + "test_fuzz_mime_detect_content_beats_name"),
         "content sniffing ignored whenever a name is given"),
    Case("M03", PKG + "mime.py",
         "    return mime in GENERIC_TYPES or is_textual(mime)\n",
         "    return True\n",
         ("tests/test_mime.py", "tests/test_markdown_preview.py", "tests/test_reconcile_sweep.py",
          F + "test_fuzz_plugin_dispatch_is_total_and_consistent"),
         "every verdict refinable: a PDF called notes.md routes to Markdown"),
    Case("M04", PKG + "plugins/source_preview.py",
         "        if is_markdown_name(name):\n            return False\n",
         "        if False:\n            return False\n",
         ("tests/test_boundary_cases.py", "tests/test_markdown_preview.py", "tests/test_source_preview.py", "tests/test_conversion_formats.py",
          F + "test_fuzz_plugin_dispatch_is_total_and_consistent"),
         "the source plugin stops declining Markdown names (1.9.32 bug)"),
    Case("M05", PKG + "chunking.py",
         "    block_limit = max(1, target_chars - overlap_chars - _SEP_LEN)\n",
         "    block_limit = max(1, target_chars - _SEP_LEN)\n",
         ("tests/test_chunking.py", F + "test_fuzz_chunk_markdown_bounds_and_no_loss"),
         "block budget forgets the overlap: chunks exceed target_chars"),
    Case("M06", PKG + "chunking.py",
         "            if tail and \"\\n\" in tail:\n                tail = tail.split(\"\\n\", 1)[1]\n",
         "            if False:\n                tail = tail.split(\"\\n\", 1)[1]\n",
         ("tests/test_chunking.py",),
         "the carried-over tail is no longer snapped to a row boundary"),
    Case("M07", PKG + "chunking.py",
         "    if buf.strip():\n        pieces.append(buf)\n    return [p for p in pieces if p.strip()]\n",
         "    return [p for p in pieces if p.strip()]\n",
         ("tests/test_chunking.py", F + "test_fuzz_chunk_markdown_bounds_and_no_loss"),
         "the last piece of an oversized block is dropped (silent text loss)"),
    Case("M08", PKG + "indexing.py",
         "    return len(set(text) - set(\" \\t\\r\\n\")) <= _DEGENERATE_MAX_DISTINCT\n",
         "    return len(set(text) - set(\" \\t\\r\\n\")) < _DEGENERATE_MAX_DISTINCT\n",
         ("tests/test_boundary_cases.py", "tests/test_indexing.py",),
         "degenerate threshold off by one (4 distinct chars no longer skipped)"),
    Case("M09", PKG + "indexing.py",
         "            kept = kept[:cap]\n",
         "            kept = kept[-cap:]\n",
         ("tests/test_indexing.py", F + "test_fuzz_indexer_bounds_keep_the_start_and_drop_only_degenerate_text"),
         "CSAI_INDEX_MAX_CHUNKS keeps the END of the document"),
    Case("M10", PKG + "headless/extract.py",
         "        if len(ordered) > max_files > 0:\n",
         "        if len(ordered) > max_files + 1 > 0:\n",
         ("tests/test_headless_extract.py", F + "test_fuzz_parse_request_accepts_only_valid_and_refuses_cleanly"),
         "files-per-run limit off by one"),
    Case("M11", PKG + "headless/extract.py",
         "    if len(props) > limit:\n",
         "    if len(props) > limit + 1:\n",
         ("tests/test_boundary_cases.py", "tests/test_headless_extract.py", F + "test_fuzz_parse_request_accepts_only_valid_and_refuses_cleanly"),
         "schema field limit off by one"),
    Case("M12", PKG + "headless/extract.py",
         "        offset = locate(quote, text)\n        if offset is None:\n",
         "        offset = locate(quote, text) or 0\n        if offset is None:\n",
         ("tests/test_headless_extract.py", F + "test_fuzz_locate_and_check_never_accept_a_quote_that_is_not_there"),
         "a value whose evidence quote is NOT in the document is kept"),
    Case("M13", PKG + "headless/extract.py",
         "        start = max(end - overlap, start + 1)\n",
         "        start = max(end, start + 1)\n",
         ("tests/test_boundary_cases.py", "tests/test_headless_extract.py", F + "test_fuzz_extract_windows_cover_the_text_within_size"),
         "extraction windows lose their overlap (a value at a cut is missed)"),
    Case("M14", PKG + "headless/promptsets.py",
         "    if \"minimum\" in out and \"maximum\" in out and out[\"minimum\"] > out[\"maximum\"]:\n",
         "    if \"minimum\" in out and \"maximum\" in out and out[\"minimum\"] > out[\"maximum\"] + 1:\n",
         ("tests/test_boundary_cases.py", "tests/test_promptsets.py", F + "test_fuzz_prompt_set_normalise_is_total_and_its_output_is_valid"),
         "minimum > maximum accepted when they differ by <= 1"),
    Case("M15", PKG + "headless/promptsets.py",
         "        if nf[\"name\"] in seen:\n",
         "        if False:\n",
         ("tests/test_promptsets.py", F + "test_fuzz_prompt_set_normalise_is_total_and_its_output_is_valid"),
         "duplicate field names accepted"),
    Case("M16", PKG + "headless/promptsets.py",
         "        if k not in seen:\n            raise DefinitionError(f\"markup colour for unknown field",
         "        if False:\n            raise DefinitionError(f\"markup colour for unknown field",
         ("tests/test_promptsets.py", F + "test_fuzz_prompt_set_normalise_is_total_and_its_output_is_valid"),
         "markup colour for a field that does not exist accepted"),
    Case("M17", PKG + "guards.py",
         "        if kept and total + len(c.text) > max_chars:\n",
         "        if total + len(c.text) > max_chars:\n",
         ("tests/test_guards.py",),
         "trim_context may drop the first chunk (chat with no context)"),
    Case("M18", PKG + "guards.py",
         "    if len(raw) <= max_bytes:\n",
         "    if len(raw) < max_bytes:\n",
         ("tests/test_boundary_cases.py", "tests/test_guards.py", F + "test_fuzz_guards_caps_hold_for_out_of_range_numbers"),
         "text of exactly max_bytes reported as truncated"),
    Case("M19", PKG + "permissions.py",
         "            return bool(mf.entity_exists(file_uid))\n",
         "            return True\n",
         ("tests/test_permissions.py", "tests/test_permission_gate_security.py",
          F + "test_fuzz_permission_gate_fails_closed_and_isolates_tenants"),
         "existence check dropped: deleted files released from the index (fail-open uid)"),
    Case("M20", PKG + "permissions.py",
         "        key = (identity.tenant, identity.user, file_uid)\n        now = time.time()\n",
         "        key = (identity.user, file_uid)\n        now = time.time()\n",
         ("tests/test_permissions.py", "tests/test_permission_gate_security.py",
          F + "test_fuzz_permission_gate_fails_closed_and_isolates_tenants"),
         "permission cache key without the tenant: cross-tenant decision reuse"),
    Case("M21", PKG + "permissions.py",
         "        except Exception:\n            return False  # fail-closed\n",
         "        except Exception:\n            return True  # fail-closed\n",
         ("tests/test_permissions.py", "tests/test_permission_gate_security.py",
          F + "test_fuzz_permission_gate_fails_closed_and_isolates_tenants"),
         "permission gate fails OPEN when the core errors"),
    Case("M22", PKG + "tenant_access.py",
         "        if active not in roles_map:\n            return None\n",
         "        if False:\n            return None\n",
         ("tests/test_tenant_membership_invariant.py", "tests/test_bridge_auth.py",
          F + "test_fuzz_scope_claims_never_confers_a_reserved_role_or_another_tenant"),
         "a token for tenant A admitted to tenant B"),
    Case("M23", PKG + "tenant_access.py",
         "    return bool(n) and (n.startswith(RESERVED_ROLE_PREFIX) or n in CORE_ONLY_ROLES)\n",
         "    return bool(n) and n in CORE_ONLY_ROLES\n",
         ("tests/test_reserved_role_policy.py",
          F + "test_fuzz_scope_claims_never_confers_a_reserved_role_or_another_tenant"),
         "system_* roles from a tenant's directory honoured (S1 self-grant)"),
    Case("M24", PKG + "tenant_access.py",
         "if ch in \"\\\\*()\\x00\" else ch",
         "if ch in \"\\\\*(\" else ch",
         ("tests/test_ldap_filter_escaping.py", F + "test_fuzz_ldap_filter_escaping_leaves_no_filter_syntax"),
         "')' and NUL no longer escaped in LDAP filter values"),
    Case("M25", PKG + "headless/usage.py",
         "        if n > self.limits.requests_per_minute > 0:\n",
         "        if n > self.limits.requests_per_minute + 1 > 0:\n",
         ("tests/test_headless_usage.py", F + "test_fuzz_usage_meter_never_admits_past_a_positive_limit"),
         "requests-per-minute limit off by one"),
    Case("M26", PKG + "headless/usage.py",
         "            try:\n                self.backend.decr(key)\n            except UsageUnavailable:\n",
         "            try:\n                pass\n            except UsageUnavailable:\n",
         ("tests/test_headless_usage.py", F + "test_fuzz_usage_meter_never_admits_past_a_positive_limit"),
         "a finished run never releases its concurrency slot"),
    Case("M27", PKG + "pipeline.py",
         "and prior.status in (\"converted\", \"indexed\"))",
         "and prior.status in (\"indexed\",))",
         ("tests/test_pipeline.py",),
         "a converted text-less document is re-converted on every pass"),
    # ---- fix/hardening-findings regressions
    Case("M28", PKG + "chunking.py",
         "                start += limit\n",
         "                start += limit - 1\n",
         ("tests/test_chunking_equivalence.py",),
         "linear hard cut steps one short (pieces repeat a character; output changes)"),
    Case("M29", PKG + "chunking.py",
         "            line = line[start:]\n",
         "            line = line[start + 1:]\n",
         ("tests/test_chunking_equivalence.py", "tests/test_chunking.py"),
         "linear hard cut drops a character at the seam"),
    Case("M30", PKG + "api.py",
         "    except (TypeError, ValueError, OverflowError):\n        # OverflowError",
         "    except (TypeError, ValueError):\n        # OverflowError",
         (K + "test_search_with_an_infinite_number_is_422_not_500",),
         "/search no longer catches int(inf) OverflowError (500)"),
    Case("M31", PKG + "api.py",
         "    query = body.get(\"query\", \"\")\n    if query is not None and not isinstance(query, str):\n",
         "    query = body.get(\"query\", \"\")\n    if False:\n",
         (K + "test_search_with_a_non_string_query_is_422_not_500",),
         "/search hands a non-string query on (GuardError 400, not the 422)"),
    Case("M32", PKG + "request_safety.py",
         "    app.add_middleware(LoneSurrogateGuard)\n",
         "    pass\n",
         (K + "test_a_lone_surrogate_in_a_json_body_is_a_clean_4xx",
          R + "test_a_lone_surrogate_in_a_key_or_deep_value_is_refused"),
         "lone-surrogate guard not installed"),
    Case("M33", PKG + "request_safety.py",
         "        if \"input\" in e:\n            e[\"input\"] = _safe(e[\"input\"])\n",
         "        pass\n",
         (R + "test_a_refusal_that_echoes_unserialisable_input_is_422_not_500",
          R + "test_json_safe_errors_unit"),
         "validation handler echoes the raw input (NaN/deep nesting -> 500)"),
    Case("M34", PKG + "headless/extract.py",
         "    if _depth(schema) > MAX_SCHEMA_DEPTH:\n",
         "    if _depth(schema) > MAX_SCHEMA_DEPTH * 100:\n",
         (K + "test_a_deeply_nested_schema_is_refused_as_a_bad_request",
          K + "test_a_deeply_nested_schema_is_400_at_the_door",
          R + "test_schema_depth_cap_is_enforced_at_the_limit"),
         "schema depth cap effectively removed (RecursionError path)"),
    Case("M35", PKG + "headless/promptsets.py",
         "    if isinstance(v, float) and not math.isfinite(v):\n        raise",
         "    if False:\n        raise",
         (K + "test_normalise_refuses_a_non_finite_bound",
          R + "test_prompt_set_create_refuses_non_finite_bounds",
          R + "test_prompt_set_import_refuses_non_finite_bounds"),
         "prompt-set bounds accept NaN/Infinity again"),
    Case("M36", PKG + "headless/promptset_store.py",
         "        r = copy.deepcopy(r)\n        drop_non_finite_bounds(r.get(\"body\"))\n",
         "        r = copy.deepcopy(r)\n",
         (R + "test_a_stored_non_finite_bound_does_not_make_reads_500",),
         "stored non-finite bound read back raw (every read a 500)"),
    # decision 1 (2026-12-30): the tenant name rule
    Case("M37", PKG + "tenant_access.py",
         'return name if TENANT_NAME.fullmatch(name) else ""',
         'return name if TENANT_NAME.match(name) else ""',
         (T + "test_a_value_that_is_not_a_tenant_name_is_refused",
          F + "test_fuzz_valid_tenant_name_matches_the_oracle"),
         "tenant name rule uses match (prefix) not fullmatch"),
    Case("M38", PKG + "tenant_access.py",
         "if not isinstance(value, str) or not value.isascii():",
         "if not isinstance(value, str):",
         (T + "test_a_value_that_is_not_a_tenant_name_is_refused",
          F + "test_fuzz_valid_tenant_name_matches_the_oracle"),
         "non-ASCII accepted before lower-casing (KELVIN SIGN -> k)"),
    Case("M39", PKG + "http_auth.py",
         "        return valid_tenant_name(explicit)\n",
         "        return valid_tenant_name(explicit) or explicit\n",
         (T + "test_an_unusable_x_tenant_is_refused_not_passed_through",
          F + "test_fuzz_extract_tenant_never_passes_an_unusable_name_through"),
         "unusable X-Tenant passed through verbatim again"),
    Case("M40", PKG + "http_auth.py",
         "            return valid_tenant_name(raw) or default\n",
         "            return first\n",
         (T + "test_an_unusable_host_label_is_no_tenant",
          F + "test_fuzz_extract_tenant_never_passes_an_unusable_name_through"),
         "unusable Host label passed through"),
    Case("M40b", PKG + "http_auth.py",
         "            return valid_tenant_name(raw) or default\n",
         "            return valid_tenant_name(first) or default\n",
         (T + "test_a_non_ascii_host_label_is_no_tenant_even_if_it_lowercases_to_ascii",
          T + "test_fuzz_host_label_is_validated_before_lower_casing"),
         "Host label validated after lower-casing (KELVIN SIGN -> 'k')"),
    Case("M41", PKG + "api.py",
         '    tenant = extract_tenant(headers, headers.get("host", ""), config.tenant)\n'
         '    if not tenant:     # an X-Tenant that is not a tenant name: refused, never passed on\n'
         '        raise HTTPException(status_code=400, detail="invalid X-Tenant")\n'
         '    try:\n',
         '    tenant = extract_tenant(headers, headers.get("host", ""), config.tenant)\n'
         '    try:\n',
         (T + "test_every_http_door_answers_400_to_an_unusable_x_tenant",),
         "api._identity no longer refuses an unusable X-Tenant"),
    Case("M42", PKG + "routers/capabilities.py",
         '    if not tenant:     # an X-Tenant that is not a tenant name: refused, never passed on\n',
         '    if False:\n',
         (T + "test_every_http_door_answers_400_to_an_unusable_x_tenant",),
         "capabilities door no longer refuses an unusable X-Tenant"),
    Case("M43", PKG + "routers/mcp_admin.py",
         '    if not tenant:     # an X-Tenant that is not a tenant name: refused, never passed on\n',
         '    if False:\n',
         (T + "test_every_http_door_answers_400_to_an_unusable_x_tenant",),
         "mcp-admin door no longer refuses an unusable X-Tenant"),
    Case("M44", PKG + "routers/onlyoffice.py",
         '    if not tenant:     # an X-Tenant that is not a tenant name: refused, never passed on\n',
         '    if False:\n',
         (T + "test_every_http_door_answers_400_to_an_unusable_x_tenant",),
         "onlyoffice door no longer refuses an unusable X-Tenant"),
    Case("M45", PKG + "api.py",
         "    tenant = (valid_tenant_name(raw_tenant) if raw_tenant\n",
         "    tenant = (raw_tenant if raw_tenant\n",
         (T + "test_the_chat_socket_refuses_an_unusable_tenant_query",),
         "/chat ?tenant= passed through verbatim again"),
    Case("M46", PKG + "api.py",
         '    user, tenant = b.get("user") or "", valid_tenant_name(b.get("tenant") or "")\n',
         '    user, tenant = b.get("user") or "", b.get("tenant") or ""\n',
         (T + "test_an_internal_media_publish_tenant_that_is_not_a_tenant_name_is_400",),
         "internal media publish body tenant passed through"),
    Case("M47", PKG + "api.py",
         "        if not named:\n            raise HTTPException(status_code=400, detail=\"invalid tenant\")\n",
         "",
         (T + "test_reconcile_refuses_an_unusable_tenant_query",),
         "reconcile ?tenant= no longer refuses an unusable name"),
    Case("M48", PKG + "schema.py",
         '        raise ValueError(f"not a tenant name: {t!r}")\n    return "tenant_" + name\n',
         '        return "tenant_" + __import__("re").sub(r"[^A-Za-z0-9_]", "_", t)\n    return "tenant_" + name\n',
         ("tests/test_schema.py::test_a_name_that_is_not_a_tenant_name_is_refused",
          F + "test_fuzz_schema_name_is_a_tenant_name_or_refused"),
         "schema_name folds an unusable name onto '_' again (shared schemas)"),
    Case("M49", PKG + "db.py",
         "    name = schema_name(tenant)          # refuses an unusable name before connecting\n"
         "    conn = connect(config, readonly=readonly)\n",
         "    conn = connect(config, readonly=readonly)\n    name = schema_name(tenant)\n",
         (T + "test_connect_for_tenant_refuses_before_opening_a_connection",),
         "connection opened (and leaked) before the schema name is refused"),
    Case("M50", PKG + "media_worker.py",
         "            except Exception:\n                log.exception(\"media job claim failed for %s\", tenant)\n                continue\n",
         "            except Exception:\n                raise\n",
         (T + "test_one_tenants_failing_claim_does_not_starve_the_others",),
         "one tenant's failing claim starves every tenant after it"),
    Case("M51", PKG + "media_jobs.py",
         "            if valid_tenant_name(t) == t:\n",
         "            if True:\n",
         (T + "test_media_jobs_skip_a_schema_whose_suffix_is_not_a_tenant_name",),
         "a schema suffix that is not a tenant name is re-routed by schema_name"),
    Case("M52", PKG + "headless/jobs.py",
         "        except redis.exceptions.TimeoutError:\n            # No new job within the block.",
         "        except KeyError:\n            # No new job within the block.",
         ("tests/test_extract_jobs_redis_timeout.py",),
         "an idle-stream read timeout aborts the job step again"),
    Case("M53", PKG + "headless/jobs.py",
         "                                      socket_timeout=READ_SOCKET_TIMEOUT_S)\n",
         "                                      )\n",
         ("tests/test_extract_jobs_redis_timeout.py::test_the_client_reads_with_headroom_over_the_block",),
         "the job queue client falls back to redis-py's 5 s socket timeout"),
]


def _git_dirty(path: str) -> bool:
    out = subprocess.run(["git", "status", "--porcelain", "--", path], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout
    return bool(out.strip())


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def run_case(case: Case, env: dict) -> tuple[str, float, str]:
    path = os.path.join(REPO, case.file)
    with open(path, "rb") as fh:
        original = fh.read()
    text = original.decode("utf-8")
    n = text.count(case.old)
    if n != 1:
        return "ERROR", 0.0, f"replacement text occurs {n} times in {case.file}"
    mutated = text.replace(case.old, case.new).encode("utf-8")
    t0 = time.time()
    try:
        with open(path, "wb") as fh:
            fh.write(mutated)
        proc = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider",
                               "-W", "ignore", *case.tests], cwd=REPO, env=env,
                              capture_output=True, text=True, timeout=900)
    finally:
        with open(path, "wb") as fh:
            fh.write(original)
        with open(path, "rb") as fh:
            if _sha(fh.read()) != _sha(original):
                raise SystemExit(f"FATAL: {case.file} did not restore; fix by hand (git checkout)")
    took = time.time() - t0
    tail = (proc.stdout.strip().splitlines() or [""])[-1]
    if proc.returncode == 0:
        return "SURVIVED", took, tail
    if proc.returncode in (1,):
        return "KILLED", took, tail
    return "ERROR", took, f"pytest exit {proc.returncode}: {tail}"


def main(argv) -> int:
    if "--list" in argv:
        for c in CASES:
            print(f"{c.id}  {c.file:45s} {c.what}")
        return 0
    wanted = [a for a in argv if not a.startswith("-")]
    cases = [c for c in CASES if not wanted or c.id in wanted]
    dirty = sorted({c.file for c in cases if _git_dirty(c.file)})
    if dirty:
        print("refusing to start: uncommitted changes in " + ", ".join(dirty), file=sys.stderr)
        return 2
    env = dict(os.environ)
    env.setdefault("FUZZ_ITERATIONS", "60")
    # A mutant must never be left behind, even on Ctrl-C / kill.
    signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    results = []
    for c in cases:
        status, took, detail = run_case(c, env)
        results.append((c, status, took, detail))
        print(f"{c.id} {status:8s} {took:6.1f}s  {c.what}  [{detail}]", flush=True)
    print("\n| id | file | mutation | killing test(s) | result |")
    print("|---|---|---|---|---|")
    for c, status, _, _ in results:
        print(f"| {c.id} | `{c.file.replace(PKG, '')}` | {c.what} | "
              f"{', '.join('`' + t.replace('tests/', '') + '`' for t in c.tests)} | {status} |")
    killed = sum(1 for r in results if r[1] == "KILLED")
    survived = [r[0].id for r in results if r[1] == "SURVIVED"]
    errors = [r[0].id for r in results if r[1] == "ERROR"]
    print(f"\nkilled {killed}/{len(results)}; survived: {survived or 'none'}; errors: {errors or 'none'}")
    still_dirty = [c.file for c in cases if _git_dirty(c.file)]
    if still_dirty:
        print("FATAL: target files differ from HEAD after the run: " + ", ".join(still_dirty))
        return 2
    return 2 if errors else (1 if survived else 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
