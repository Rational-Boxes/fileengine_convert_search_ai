# Copyright (C) 2026 James Hickman
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Hostile-but-parseable JSON stays a 4xx (fix/hardening-findings).

The 422 refusal used to crash into a 500 when it echoed NaN/Infinity/deep
nesting; a lone surrogate was accepted and failed later; a prompt set with a
non-finite bound was stored and every read of it was a 500."""
import json

import pytest

from test_fuzz_known_bugs import _deep_schema, _post, raw_client  # noqa: F401 (fixture)


# ------------------------------------------------- validation-error handler

@pytest.mark.parametrize("path,body", [
    ("/v1/research", '{"message": "q", "k": NaN}'),
    ("/v1/research", '{"message": "q", "k": 1e400}'),
    ("/v1/research", '{"message": "q", "k": -Infinity}'),
    ("/v1/extract", '{"files": NaN, "schema": {}}'),
    ("/search", "[" * 900 + "]" * 900),
    ("/v1/extract", "[" * 900 + "]" * 900),
])
def test_a_refusal_that_echoes_unserialisable_input_is_422_not_500(raw_client, path, body):
    client, auth = raw_client
    r = _post(client, path, auth, body)
    assert r.status_code == 422, (r.status_code, r.text[:200])
    detail = r.json()["detail"]
    assert isinstance(detail, list) and detail and "type" in detail[0] and "loc" in detail[0]
    json.dumps(r.json(), allow_nan=False)          # strict JSON, whatever was sent


def test_a_too_deep_body_is_a_clean_4xx(raw_client):
    client, auth = raw_client
    for path in ("/search", "/v1/extract"):
        r = _post(client, path, auth, "[" * 3000 + "]" * 3000)
        assert 400 <= r.status_code < 500, (path, r.status_code)


def test_ordinary_validation_errors_keep_their_shape(raw_client):
    client, auth = raw_client
    r = _post(client, "/v1/research", auth, '{"message": "q", "k": "many"}')
    assert r.status_code == 422
    err = r.json()["detail"][0]
    assert err["loc"] == ["body", "k"] and err["input"] == "many" and err["type"] == "int_parsing"


def test_json_safe_errors_unit():
    from convert_search_ai.request_safety import json_safe_errors
    deep = []
    cur = deep
    for _ in range(5000):
        cur.append([])
        cur = cur[0]
    out = json_safe_errors([
        {"type": "t", "loc": ("body", 0), "msg": "m", "input": float("nan"),
         "ctx": {"error": ValueError("x"), "limit": float("inf")}},
        {"type": "t", "loc": ("body",), "msg": "m", "input": "a\ud800b"},
        {"type": "t", "loc": ("body",), "msg": "m", "input": deep},
        {"type": "t", "loc": ("body",), "msg": "m", "input": "y" * 10_000},
        {"type": "t", "loc": ("body",), "msg": "m", "input": {"ok": [1, 2]}},
    ])
    text = json.dumps(out, allow_nan=False)
    text.encode("utf-8")
    assert out[0]["input"] == "nan" and out[0]["ctx"]["limit"] == "inf"
    assert len(out[3]["input"]) <= 203
    assert out[4]["input"] == {"ok": [1, 2]}       # a JSON-safe input is echoed as sent


# ------------------------------------------------------------ surrogates

def test_a_surrogate_pair_is_still_accepted(raw_client):
    client, auth = raw_client
    r = _post(client, "/search", auth, '{"query": "door \\ud83d\\ude00"}')
    assert r.status_code == 200, r.text
    assert r.json()["query"] == "door \U0001F600"


def test_an_escaped_backslash_before_u_is_not_a_surrogate(raw_client):
    client, auth = raw_client
    r = _post(client, "/search", auth, '{"query": "door \\\\ud800"}')
    assert r.status_code == 200, r.text
    assert r.json()["query"] == "door \\ud800"


def test_a_lone_surrogate_in_a_key_or_deep_value_is_refused(raw_client):
    client, auth = raw_client
    for body in ('{"query": "door", "\\udc00": 1}',
                 '{"query": "door", "folder_uids": [' + '{"a": [' * 50 + '"\\udbff"' + ']}' * 50 + ']}'):
        r = _post(client, "/search", auth, body)
        assert r.status_code == 422, (body[:60], r.status_code)


def test_non_json_content_types_pass_through_untouched(raw_client):
    client, auth = raw_client
    r = client.post("/search", headers={**auth, "Content-Type": "text/plain"},
                    content=b'{"query": "\\ud800"}')
    assert r.status_code != 500


# --------------------------------------------------------- /search inputs

def test_search_accepts_numeric_strings_and_null_query_as_before(raw_client):
    client, auth = raw_client
    assert _post(client, "/search", auth, '{"query": "door", "limit": "5", "offset": 2}').status_code == 200
    r = _post(client, "/search", auth, '{"query": null}')
    assert r.status_code == 200, r.text          # fake search: the real one refuses an empty query (400)


def test_check_query_refuses_a_non_string():
    from convert_search_ai.guards import GuardError, check_query
    for q in (["door"], {"q": 1}, 42, 1.5, True):
        with pytest.raises(GuardError):
            check_query(q, 100)
    assert check_query("  door ", 100) == "door"


def test_internal_search_bad_limit_and_query_are_422(raw_client):
    client, _ = raw_client
    client.app.state.config.internal_secret = "it"
    headers = {"X-Internal-Auth": "it"}
    for body in ('{"user": "u", "tenant": "default", "query": "d", "limit": 1e400}',
                 '{"user": "u", "tenant": "default", "query": "d", "limit": "x"}',
                 '{"user": "u", "tenant": "default", "query": ["d"]}'):
        r = _post(client, "/internal/search", headers, body)
        assert r.status_code == 422, (body, r.status_code)
    r = _post(client, "/internal/search", headers, '{"user": "u", "tenant": "default", "query": "d"}')
    assert r.status_code == 200, r.text


# ------------------------------------------------------ /v1/extract depth

def test_a_moderately_nested_schema_is_still_accepted():
    from convert_search_ai.headless.extract import parse_request

    class Cfg:
        headless_max_input_chars = 10 ** 7

    req = parse_request({"files": ["d1"], "schema": _deep_schema(20)}, Cfg())
    assert req.schema["properties"]["a"]


def _schema_of_depth(levels: int) -> dict:
    """An object schema whose JSON nesting depth is exactly ``levels`` (odd)."""
    leaf = {"type": "string"}
    cur = leaf
    depth = 1
    while depth + 2 <= levels - 2:
        cur = {"type": "object", "properties": {"a": cur}}
        depth += 2
    return {"type": "object", "properties": {"a": cur}}


def test_schema_depth_cap_is_enforced_at_the_limit():
    """The cap itself refuses, not only the RecursionError fallback: one level
    past MAX_SCHEMA_DEPTH is far too shallow to overflow jsonschema."""
    from convert_search_ai.headless.extract import (MAX_SCHEMA_DEPTH, ExtractRequestError,
                                                    _depth, parse_request)

    class Cfg:
        headless_max_input_chars = 10 ** 7

    ok = _schema_of_depth(MAX_SCHEMA_DEPTH - 1)
    assert _depth(ok) <= MAX_SCHEMA_DEPTH
    parse_request({"files": ["d1"], "schema": ok}, Cfg())
    too = {"type": "object", "properties": {"a": _schema_of_depth(MAX_SCHEMA_DEPTH - 1)}}
    assert _depth(too) > MAX_SCHEMA_DEPTH
    with pytest.raises(ExtractRequestError, match="nested more than"):
        parse_request({"files": ["d1"], "schema": too}, Cfg())


def test_schema_depth_bound_is_exact():
    from convert_search_ai.headless.extract import MAX_SCHEMA_DEPTH, _depth
    nest = {}
    cur = nest
    for _ in range(MAX_SCHEMA_DEPTH - 1):
        cur["x"] = {}
        cur = cur["x"]
    assert _depth(nest) == MAX_SCHEMA_DEPTH
    cur["x"] = []
    assert _depth(nest) == MAX_SCHEMA_DEPTH + 1
    assert _depth(5) == 0 and _depth([]) == 1


# ---------------------------------------------- prompt sets: finite bounds

def _field_with(bound_text):
    return '{"name": "n", "fields": [{"name": "w", "type": "number", "maximum": %s}]}' % bound_text


@pytest.mark.parametrize("bound", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
def test_prompt_set_create_refuses_non_finite_bounds(raw_client, bound):
    from test_promptset_routes import _editor_headers
    client, _ = raw_client
    r = _post(client, "/v1/prompt-sets", _editor_headers(), _field_with(bound))
    assert r.status_code == 400, (bound, r.status_code, r.text[:200])
    assert "finite" in r.text


def test_prompt_set_finite_bounds_still_work(raw_client):
    from test_promptset_routes import _editor_headers
    client, _ = raw_client
    ed = _editor_headers()
    r = _post(client, "/v1/prompt-sets", ed, _field_with("1e300"))
    assert r.status_code == 201, r.text
    got = client.get(f"/v1/prompt-sets/{r.json()['id']}", headers=ed)
    assert got.status_code == 200 and "1e+300" in got.text


@pytest.mark.parametrize("ctype,body", [
    ("application/yaml", "format: fileengine.prompt_set.v1\ntype: extraction_prompt_set\n"
                         "name: Door\nfields:\n  - {name: w, type: number, minimum: .nan}\n"),
    ("application/yaml", "format: fileengine.prompt_set.v1\ntype: extraction_prompt_set\n"
                         "name: Door\nfields:\n  - {name: w, type: number, maximum: .inf}\n"),
    ("application/yaml", "format: fileengine.prompt_set.v1\ntype: extraction_prompt_set\n"
                         "name: Door\nfields:\n  - {name: w, type: number, maximum: -.Inf}\n"),
    ("application/json", '{"format": "fileengine.prompt_set.v1", "type": "extraction_prompt_set", '
                         '"name": "Door", "fields": [{"name": "w", "type": "number", "minimum": 1.0e+400}]}'),
])
def test_prompt_set_import_refuses_non_finite_bounds(raw_client, ctype, body):
    from test_promptset_routes import _editor_headers
    client, _ = raw_client
    ed = _editor_headers()
    r = client.post("/v1/prompt-sets/import", headers={**ed, "Content-Type": ctype},
                    content=body.encode())
    assert 400 <= r.status_code < 500, (r.status_code, r.text[:200])
    assert "finite" in r.text
    assert client.get("/v1/prompt-sets", headers=ed).json()["prompt_sets"] == []


def test_a_stored_non_finite_bound_does_not_make_reads_500(raw_client):
    """A set stored before the check (bypassing normalise) reads back, lists,
    exports and compiles; the non-finite bound is dropped, a finite one kept."""
    from test_promptset_routes import _editor_headers
    client, auth = raw_client
    ed = _editor_headers()
    r = _post(client, "/v1/prompt-sets", ed, '{"name": "n", "fields": ['
              '{"name": "w", "type": "number", "minimum": 1, "maximum": 5}, '
              '{"name": "h", "type": "number", "minimum": 2}]}')
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert client.post(f"/v1/prompt-sets/{sid}/publish", headers=ed).status_code == 200
    store = client.app.state.promptset_store
    rev = store.revs["default"][(sid, 1)]
    rev["body"]["fields"][0]["maximum"] = float("nan")
    rev["body"]["fields"][1]["minimum"] = float("inf")

    got = client.get(f"/v1/prompt-sets/{sid}", headers=ed)
    assert got.status_code == 200, got.status_code
    assert "NaN" not in got.text and "Infinity" not in got.text
    fields = {f["name"]: f for f in got.json()["fields"]}
    assert fields["w"].get("minimum") == 1 and "maximum" not in fields["w"]
    assert "minimum" not in fields["h"]
    schema = json.dumps(got.json()["schema"], allow_nan=False)      # compiles, strict JSON
    assert '"minimum": 1' in schema
    for path in (f"/v1/prompt-sets/{sid}/revisions", f"/v1/prompt-sets/{sid}/revisions/1",
                 "/v1/prompt-sets", f"/v1/prompt-sets/{sid}/export",
                 f"/v1/prompt-sets/export?ids={sid}"):
        resp = client.get(path, headers=ed)
        assert resp.status_code == 200, (path, resp.status_code)
        assert ".nan" not in resp.text.lower() and ".inf" not in resp.text.lower(), path
        assert "NaN" not in resp.text and "Infinity" not in resp.text, path
    # the stored record itself is unchanged: reads repair, they do not write
    assert rev["body"]["fields"][1]["minimum"] == float("inf")


def test_drop_non_finite_bounds_unit():
    from convert_search_ai.headless.promptsets import drop_non_finite_bounds
    body = {"fields": [{"name": "a", "minimum": float("nan"), "maximum": 3},
                       {"name": "b", "minimum": -1e308, "maximum": float("-inf")},
                       "junk", {"name": "c"}]}
    assert drop_non_finite_bounds(body) is body
    assert body["fields"][0] == {"name": "a", "maximum": 3}
    assert body["fields"][1] == {"name": "b", "minimum": -1e308}
    for odd in (None, [], "x", {"fields": "x"}, {"fields": None}):
        assert drop_non_finite_bounds(odd) == odd


# ------------------------------------- prompt sets: surrogates through YAML

_YAML_SURROGATE = ('format: fileengine.prompt_set.v1\ntype: extraction_prompt_set\n'
                   'name: "a\\ud800"\nfields:\n  - {name: w}\n')


def test_a_lone_surrogate_through_yaml_is_400_not_500(raw_client):
    """The JSON guard cannot see inside YAML: double-quoted "\\ud800" decodes to a
    lone surrogate too. Import and the application publish both refuse it."""
    from test_promptset_routes import _editor_headers
    client, auth = raw_client
    ed = _editor_headers()
    for method, path, headers in (("POST", "/v1/prompt-sets/import", ed),
                                  ("PUT", "/v1/prompt-sets/slug/reviera.door", auth)):
        r = client.request(method, path, headers={**headers, "Content-Type": "application/yaml"},
                           content=_YAML_SURROGATE.encode())
        assert r.status_code == 400, (path, r.status_code)
        assert "Unicode" in r.text
    for body in (_YAML_SURROGATE.replace('name: "a\\ud800"', 'name: ok\nmodel: "m\\udfff"'),
                 _YAML_SURROGATE.replace('name: "a\\ud800"', 'name: ok\ndescription: "\\ud800"')):
        r = client.post("/v1/prompt-sets/import", headers={**ed, "Content-Type": "application/yaml"},
                        content=body.encode())
        assert r.status_code == 400, (body, r.status_code)


def test_parse_import_refuses_a_surrogate_str():
    from convert_search_ai.headless import promptsets as ps
    with pytest.raises(ps.DefinitionError):
        ps.parse_import("name: a\ud800")
