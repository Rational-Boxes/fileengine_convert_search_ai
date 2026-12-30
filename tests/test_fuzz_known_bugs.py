"""Product bugs found by the 2026-12-30 fuzzing pass, pinned as STRICT xfails.

Each test states the correct behaviour. It fails today (so it is reported as
xfail); the moment the product is fixed it passes, and ``strict=True`` turns
that XPASS into a failure so the marker is removed and the test becomes an
ordinary regression test. See TESTING_REPORT.md, "Product bugs found".

None of these touch Postgres, Redis, LDAP, the core or a model.
"""
import json
import time

import pytest

VALID_SCHEMA = {"type": "object", "properties": {"fire_rating": {"type": "string"}}}


@pytest.fixture
def raw_client():
    import test_headless_routes as T
    from fastapi.testclient import TestClient

    from convert_search_ai.headless.promptset_store import MemoryPromptSetStore
    client, app, auth, model = T.env.__wrapped__()
    app.state.promptset_store = MemoryPromptSetStore()
    app.state.promptsets = None
    return TestClient(app, raise_server_exceptions=False), auth


def _post(client, path, headers, text):
    return client.post(path, headers={**headers, "Content-Type": "application/json",
                                      "Accept": "application/json"}, content=text)


def _deep_schema(levels: int) -> dict:
    root = {"type": "object", "properties": {"a": {}}}
    cur = root["properties"]
    for _ in range(levels):
        nxt = {"type": "object", "properties": {"a": {}}}
        cur["a"] = nxt
        cur = nxt["properties"]
    return root


# --------------------------------------------------------------- /search

@pytest.mark.xfail(strict=True, reason=(
    "BUG: /search does int(body['limit'|'offset']) and catches only TypeError/ValueError; "
    "JSON 1e400 parses to float('inf') and int(inf) raises OverflowError -> 500"))
@pytest.mark.parametrize("field", ["limit", "offset"])
def test_search_with_an_infinite_number_is_400_not_500(raw_client, field):
    client, auth = raw_client
    r = _post(client, "/search", auth, '{"query": "door", "%s": 1e400}' % field)
    assert r.status_code == 400, r.status_code


@pytest.mark.xfail(strict=True, reason=(
    "BUG: a non-string 'query' (list/object/number) reaches guards.check_query, "
    "which calls .strip() on it -> AttributeError -> 500"))
@pytest.mark.parametrize("query", ['["door"]', '{"q": 1}', "42"])
def test_search_with_a_non_string_query_is_400_not_500(raw_client, query):
    client, auth = raw_client
    r = _post(client, "/search", auth, '{"query": %s}' % query)
    assert r.status_code in (400, 422), r.status_code


# ------------------------------------------------------- lone surrogates

@pytest.mark.xfail(strict=True, reason=(
    "BUG: JSON '\\ud800' escapes decode to a lone surrogate that is accepted and "
    "later fails to encode as UTF-8 (response body, hashing) -> 500"))
@pytest.mark.parametrize("path,body", [
    ("/search", '{"query": "door \\ud800"}'),
    ("/v1/extract", '{"files": ["\\ud800"], "schema": %s}' % json.dumps(VALID_SCHEMA)),
    ("/v1/prompt-sets", '{"name": "\\ud800", "fields": [{"name": "w"}]}'),
])
def test_a_lone_surrogate_in_a_json_body_is_a_clean_4xx(raw_client, path, body):
    from test_promptset_routes import _editor_headers
    client, auth = raw_client
    headers = _editor_headers() if path == "/v1/prompt-sets" else auth
    r = _post(client, path, headers, body)
    assert 400 <= r.status_code < 500, r.status_code


# --------------------------------------------------- extract: deep schema

@pytest.mark.xfail(strict=True, reason=(
    "BUG: parse_request hands a deeply nested schema to jsonschema's check_schema, "
    "which raises RecursionError (not ExtractRequestError) -> 500 at /v1/extract"))
def test_a_deeply_nested_schema_is_refused_as_a_bad_request():
    from convert_search_ai.headless.extract import ExtractRequestError, parse_request

    class Cfg:
        headless_max_input_chars = 10 ** 7

    with pytest.raises(ExtractRequestError):
        parse_request({"files": ["d1"], "schema": _deep_schema(400)}, Cfg())


@pytest.mark.xfail(strict=True, reason="BUG: same RecursionError, seen at the HTTP door as a 500")
def test_a_deeply_nested_schema_is_400_at_the_door(raw_client):
    client, auth = raw_client
    r = _post(client, "/v1/extract", auth,
              json.dumps({"files": ["d1"], "schema": _deep_schema(400)}))
    assert r.status_code == 400, r.status_code


# ------------------------------------------- prompt sets: non-finite bounds

@pytest.mark.xfail(strict=True, reason=(
    "BUG: promptsets._number accepts NaN/Infinity (Python's json parses NaN, "
    "Infinity and 1e400); the set is stored, is not valid JSON/JSONB, and every "
    "later read of it is a 500 (JSONResponse refuses non-finite floats)"))
@pytest.mark.parametrize("bound", [float("nan"), float("inf"), float("-inf")])
def test_normalise_refuses_a_non_finite_bound(bound):
    from convert_search_ai.headless import promptsets as ps
    with pytest.raises(ps.DefinitionError):
        ps.normalise({"name": "n", "fields": [{"name": "w", "type": "number",
                                               "minimum": bound}]})


@pytest.mark.xfail(strict=True, reason="BUG: the NaN set above, seen over HTTP: created 201, read back 500")
def test_a_prompt_set_with_a_nan_bound_is_refused_at_create(raw_client):
    from test_promptset_routes import _editor_headers
    client, _ = raw_client
    editor = _editor_headers()
    r = _post(client, "/v1/prompt-sets", editor,
              '{"name": "n", "fields": [{"name": "w", "type": "number", "minimum": NaN}]}')
    if r.status_code == 201:
        got = client.get(f"/v1/prompt-sets/{r.json()['id']}", headers=editor)
        assert got.status_code == 200, f"stored but unreadable: GET -> {got.status_code}"
    assert r.status_code == 400, r.status_code


# ------------------------------------------------- chunking: quadratic cut

@pytest.mark.xfail(strict=True, reason=(
    "BUG: chunking._split_oversized hard-cuts a long line with `line = line[limit:]`, "
    "re-copying the remainder every piece: quadratic. A 12 MiB one-line text (the "
    "share live test's doc.txt) takes ~9 s in chunk_markdown on the dev machine vs "
    "~5 ms for a linear walk, and the single ingest worker waits behind it — the "
    "same shape as the render_code_pdf wrap fixed in 1.9.70"))
def test_chunking_one_long_line_is_linear_time():
    from convert_search_ai.chunking import chunk_markdown
    text = "ab" * (6 * 1024 * 1024)                  # 12 MiB, one line, not degenerate-filtered here
    t0 = time.perf_counter()
    chunks = chunk_markdown(text)
    elapsed = time.perf_counter() - t0
    assert sum(len(c.text) for c in chunks) >= len(text)
    assert elapsed < 2.0, f"chunk_markdown took {elapsed:.1f}s for one 12 MiB line"
