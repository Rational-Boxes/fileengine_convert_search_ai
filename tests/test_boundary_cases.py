"""Exact-boundary cases added to kill mutants that survived the first mutation
run (tests/mutation/run_mutations.py, 2026-12-30). Each names the mutant it
kills; every one sits ON a documented limit, where an off-by-one lives."""
import pytest


# M04 — the source plugin must decline Markdown names on its own, not only
# because the Markdown plugin happens to be registered first.
@pytest.mark.parametrize("mime", ["text/plain", "application/javascript", "text/x-c++"])
@pytest.mark.parametrize("name", ["README.md", "notes.MARKDOWN", "a.mkd", "x.mdwn"])
def test_source_plugin_declines_markdown_names_whatever_the_order(mime, name):
    from convert_search_ai.plugins.markdown_preview import MarkdownPlugin
    from convert_search_ai.plugins.registry import PluginRegistry
    from convert_search_ai.plugins.source_preview import SourcePreviewPlugin
    src = SourcePreviewPlugin()
    assert src.supports(mime)                     # it COULD take it by MIME...
    assert src.claims(mime, name) is False        # ...and declines by name
    assert src.claims(mime, "main.py") is True
    reg = PluginRegistry([src, MarkdownPlugin()])  # source registered FIRST
    assert reg.for_mime(mime, name).name == "markdown"


# M08 — four distinct characters is degenerate, five is not (>= 200 chars).
def test_degenerate_threshold_is_exactly_four_distinct_characters():
    from convert_search_ai.indexing import _DEGENERATE_MAX_DISTINCT, _is_degenerate
    assert _DEGENERATE_MAX_DISTINCT == 4
    assert _is_degenerate("abcd" * 60) is True
    assert _is_degenerate("abcde" * 60) is False
    assert _is_degenerate(("ab cd\n" * 50)) is True          # whitespace does not count
    assert _is_degenerate("abcd" * 49) is False              # 196 chars: too short to judge


# M11 — exactly the field limit is accepted; one more is refused.
def test_schema_field_limit_is_inclusive():
    from convert_search_ai.headless.extract import ExtractRequestError, parse_request

    class Cfg:
        headless_max_schema_fields = 3

    def body(n):
        return {"files": ["d1"], "schema": {"type": "object", "properties": {
            f"f{i}": {"type": "string"} for i in range(n)}}}
    assert len(parse_request(body(3), Cfg()).fields) == 3
    with pytest.raises(ExtractRequestError, match="more than 3 fields"):
        parse_request(body(4), Cfg())


# M13 — consecutive extraction windows overlap, so a value at a cut is seen.
def test_extraction_windows_overlap():
    from convert_search_ai.headless.extract import windows
    text = "".join(chr(0x4E00 + k) for k in range(5000))     # no line breaks, all distinct
    out = windows(text, 1000)
    assert len(out) > 1
    for a, b in zip(out, out[1:]):
        assert a[-100:] == b[:100], "no 100-char overlap (size // 10) between windows"


# M14 — minimum == maximum is fine; minimum > maximum by any amount is not.
def test_prompt_set_minimum_above_maximum_is_refused_by_any_margin():
    from convert_search_ai.headless import promptsets as ps

    def field(lo, hi):
        return {"name": "n", "fields": [{"name": "w", "type": "number", "minimum": lo, "maximum": hi}]}
    assert ps.normalise(field(4, 4))["fields"][0]["minimum"] == 4
    for lo, hi in ((5, 4), (4.5, 4), (1, 0.25)):
        with pytest.raises(ps.DefinitionError, match="minimum is greater than maximum"):
            ps.normalise(field(lo, hi))


# M18 — text of exactly max_bytes is not truncated; one byte more is.
def test_cap_text_bytes_at_exactly_the_limit():
    from convert_search_ai.guards import cap_text_bytes
    assert cap_text_bytes("abcd", 4) == ("abcd", False)
    assert cap_text_bytes("abcde", 4) == ("abcd", True)
    assert cap_text_bytes("é" * 2, 4) == ("éé", False)        # 4 UTF-8 bytes
    assert cap_text_bytes("é" * 2, 3) == ("é", True)          # never half a character
