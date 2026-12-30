"""Seeded, bounded random-input fuzzing of csai's input boundaries.

Every target mixes ordinary inputs with deliberately out-of-range ones (negative
and huge numbers, NaN/Infinity, empty and 100k-char strings, NUL bytes, invalid
UTF-8 and lone surrogates, path traversal, wrong types, deep nesting, unicode
homoglyphs) and asserts a PROPERTY, not merely "did not throw".

    FUZZ_ITERATIONS   iterations per target (default 200; slow targets use a
                      fraction of it, never fewer than 10)
    FUZZ_SEED         base seed (default 20261230); every failure message names
                      the seed and the iteration, so it reproduces exactly

No new dependencies: ``random.Random`` only. Nothing here touches Postgres,
Redis, LDAP, the core or any model endpoint — the routes run on the in-memory
fakes of test_headless_routes / test_promptset_routes.

Lone surrogates and NaN/Infinity used to crash the product and were kept out
of the random mix while they were pinned as strict xfails in
test_fuzz_known_bugs.py. Those bugs are fixed (fix/hardening-findings), so the
inputs are now part of the default mix; FUZZ_INCLUDE_KNOWN_BUGS=0 leaves them
out again, should a regression need bisecting.
"""
from __future__ import annotations

import json
import math
import os
import random
import string
import sys
import types
from collections import Counter

import pytest

ITER = max(1, int(os.environ.get("FUZZ_ITERATIONS", "200")))
SEED = int(os.environ.get("FUZZ_SEED", "20261230"))
INCLUDE_KNOWN = os.environ.get("FUZZ_INCLUDE_KNOWN_BUGS", "1") != "0"


def _iters(fraction: float = 1.0) -> int:
    return max(10, int(ITER * fraction)) if ITER >= 10 else ITER


def _rng(target: str) -> random.Random:
    return random.Random(f"{SEED}:{target}")


def _where(i, case) -> str:
    text = repr(case)
    if len(text) > 300:
        text = text[:300] + "...(truncated)"
    return f"[FUZZ_SEED={SEED} iteration={i}] case={text}"


# ------------------------------------------------------------ input catalogue

HOMOGLYPHS = ["ѕystem_admin",          # Cyrillic dze for 's'
              "ＳＹＳＴＥＭ",  # fullwidth SYSTEM
              "admın",                  # dotless i
              "‮gnp.exe",               # RTL override
              "﻿bom", "é"]        # BOM, combining accent
TRAVERSAL = ["../../etc/passwd", "/etc/passwd", "..\\..\\win.ini", "%2e%2e%2f%2e%2e%2f",
             "....//....//", "a/../../b", "\\\\server\\share", "file:///etc/passwd"]
ODD_STRINGS = ["", " ", "\t\n", "\x00", "a\x00b", "x" * 100_000, "\r\n\r\n",
               "*)(uid=*", "😀" * 50, " ", "null", "NaN"] + HOMOGLYPHS + TRAVERSAL
# Lone surrogates used to crash several routes (now refused with a 422).
SURROGATES = ["\ud800", "a\udfffb"]
NUMBERS = [-1, 0, 1, 2 ** 31, 2 ** 63, 2 ** 64, -(2 ** 63) - 1, 1e308, -0.0, 0.5]
NONFINITE = [float("nan"), float("inf"), float("-inf")]
WRONG_TYPES = [None, [], {}, [""], {"a": 1}, True, False, 0, 1.5, [[["deep"]]]]


def deep(n: int, leaf=0, kind="list"):
    out = leaf
    for _ in range(n):
        out = [out] if kind == "list" else {"a": out}
    return out


def rand_text(r: random.Random, max_len: int = 200) -> str:
    alphabet = string.ascii_letters + string.digits + " \n\t|-*#_.,:;/\\()[]{}<>\"'"
    pick = r.random()
    if pick < 0.6:
        return "".join(r.choice(alphabet) for _ in range(r.randint(0, max_len)))
    if pick < 0.8:
        return "".join(chr(r.randint(0x20, 0x2FFF)) for _ in range(r.randint(0, max_len)))
    return r.choice(ODD_STRINGS + (SURROGATES if INCLUDE_KNOWN else []))


def rand_value(r: random.Random, depth: int = 0):
    """Any JSON-ish value, biased towards the out-of-range catalogue."""
    pick = r.random()
    if pick < 0.25:
        return rand_text(r, 40)
    if pick < 0.45:
        return r.choice(NUMBERS + (NONFINITE if INCLUDE_KNOWN else []))
    if pick < 0.65:
        return r.choice(WRONG_TYPES)
    if pick < 0.8 and depth < 3:
        return [rand_value(r, depth + 1) for _ in range(r.randint(0, 4))]
    if depth < 3:
        return {rand_text(r, 8): rand_value(r, depth + 1) for _ in range(r.randint(0, 4))}
    return r.choice(["x", 1, None])


def rand_bytes(r: random.Random) -> bytes:
    pick = r.random()
    if pick < 0.3:
        return bytes(r.randint(0, 255) for _ in range(r.randint(0, 512)))
    if pick < 0.5:
        return b"\xff\xfe\xc3\x28\xa0\xa1\xe2\x28\xa1\xf0\x28\x8c\xbc" * r.randint(0, 50)  # invalid UTF-8
    if pick < 0.6:
        return b"\x00" * r.randint(0, 2048)
    if pick < 0.7:
        return b"A" * r.choice([100_000, 70_000])
    return rand_text(r, 300).encode("utf-8", "surrogatepass")


# ================================================================ 1. MIME routing

def _magic_sigs():
    from convert_search_ai import mime
    # RIFF is refined by its sub-header and ZIP by its members; both checked
    # elsewhere. Every other signature is a definitive content verdict.
    return [(off, sig, m) for off, sig, m in mime._MAGIC if sig != b"RIFF"]


def _names(r: random.Random) -> str:
    exts = ["pdf", "md", "MD", "markdown", "mkd", "ifc", "ifcxml", "step", "obj", "stl",
            "exe", "png", "jpg", "docx", "city.json", "json", "txt", "py", "yaml", "", "."]
    stem = r.choice(["report", "a", "", "x" * 300] + TRAVERSAL + HOMOGLYPHS + ["a\x00b"])
    pick = r.random()
    if pick < 0.7:
        return f"{stem}.{r.choice(exts)}"
    if pick < 0.85:
        return stem
    return rand_text(r, 80)


def test_fuzz_mime_detect_content_beats_name():
    """detect() always answers a type; a magic signature wins over any name."""
    from convert_search_ai import mime
    r = _rng("mime.detect")
    sigs = _magic_sigs()
    for i in range(_iters()):
        name = _names(r)
        if r.random() < 0.5:
            off, sig, want = r.choice(sigs)
            data = b"\x00" * off + sig + rand_bytes(r)
        else:
            data, want = rand_bytes(r), None
        case = (data[:64], name)
        got = mime.detect(data, name)
        assert isinstance(got, str) and "/" in got and got.strip() == got, _where(i, case)
        assert mime.detect(data, name) == got, "not deterministic " + _where(i, case)
        if want is not None:
            assert got == want, f"name overrode content: {got} != {want} " + _where(i, case)


def test_fuzz_mime_name_never_promotes_text_across_the_binary_boundary(monkeypatch):
    """With libmagic answering text/plain, no name — traversal, homoglyph, NUL,
    invoice.pdf, setup.exe — can turn it into a binary type; with libmagic
    answering a SPECIFIC binary type, no name can change it at all."""
    from convert_search_ai import mime
    curated = set(mime._EXT_3D.values()) | set(mime._EXT_TEXT.values())
    verdict = {"v": "text/plain"}
    monkeypatch.setitem(sys.modules, "magic", types.SimpleNamespace(
        from_buffer=lambda data, mime=True: verdict["v"]))
    r = _rng("mime.refine")
    for i in range(_iters()):
        name = _names(r)
        # Lower-case letters and newlines only: no built-in signature can match,
        # so the stubbed libmagic verdict is what reaches _refine.
        data = "".join(r.choice(string.ascii_lowercase + "\n") for _ in range(r.randint(1, 400)))
        data = data.encode()
        assert mime._sniff(data) is None, "precondition: bytes must not self-identify"
        verdict["v"] = r.choice(["text/plain", "application/json", "application/javascript",
                                 "text/x-c++", "application/pdf", "image/png",
                                 "application/x-dosexec"])
        got = mime.detect(data, name)
        case = (verdict["v"], name)
        if verdict["v"] in ("application/pdf", "image/png", "application/x-dosexec"):
            assert got == verdict["v"], f"name overrode a specific verdict: {got} " + _where(i, case)
        else:
            assert mime.is_textual(got) or got in curated, (
                f"text promoted to {got} by its name " + _where(i, case))


def test_fuzz_plugin_dispatch_is_total_and_consistent():
    """for_mime never raises, whatever the mime/name; the plugin it returns
    claims the pair; and the Markdown spellings route to Markdown whenever the
    verdict is refinable, never when the bytes said PDF/PNG."""
    from convert_search_ai import mime
    from convert_search_ai.plugins.registry import default_registry
    reg = default_registry()
    r = _rng("registry.for_mime")
    md_exts = [".md", ".markdown", ".mdown", ".mkd", ".mdwn", ".mkdn"]
    mimes = ["text/plain", "application/octet-stream", "application/javascript", "text/x-c++",
             "application/pdf", "image/png", "model/stl", "", "text/", "/", "a" * 10_000,
             "TEXT/PLAIN", "text/plain; charset=utf-8", "\x00", "application/x-ifc"]
    checked_md = 0
    for i in range(_iters()):
        m = r.choice(mimes + [rand_text(r, 30)])
        if r.random() < 0.3:
            stem = r.choice(["readme", "../../x", "ѕ", "a" * 200])
            ext = "".join(c.upper() if r.random() < 0.5 else c for c in r.choice(md_exts))
            name = stem + ext
        else:
            name = _names(r)
        p = reg.for_mime(m, name)
        case = (m, name)
        if p is not None:
            assert p.claims(m, name), "dispatched to a plugin that does not claim it " + _where(i, case)
        if name.lower().endswith(tuple(md_exts)) and m in ("text/plain", "application/octet-stream",
                                                           "application/javascript", "text/x-c++"):
            checked_md += 1
            assert p is not None and p.name == "markdown", _where(i, case)
        if m == "application/pdf":
            assert p is not None and p.name == "pdf", _where(i, case)
    assert reg.for_mime(None, None) is None          # wrong types: no plugin, no crash
    assert checked_md > 0 or ITER < 10, "the Markdown property was never exercised"


# ============================================================= 2. chunking/bounds

def _rand_markdown(r: random.Random, max_line: int) -> str:
    blocks = []
    for _ in range(r.randint(0, 30)):
        kind = r.random()
        if kind < 0.35:
            blocks.append(" ".join(rand_text(r, 12).replace("\n", " ") for _ in range(r.randint(1, 60))))
        elif kind < 0.55:
            rows = ["| a | b |", "|---|---|"] + [f"| {j} | {rand_text(r, 20)!s:.20} |"
                                                  for j in range(r.randint(1, 80))]
            blocks.append("\n".join(x.replace("\n", " ") for x in rows))
        elif kind < 0.7:
            blocks.append("x" * r.randint(1, max_line))     # one unsplittable line
        elif kind < 0.8:
            blocks.append(r.choice(["\x00" * 50, "\r\n\r\n", "   ", " " * 3, "# heading"]))
        else:
            blocks.append(rand_text(r, 400))
    sep = r.choice(["\n\n", "\n\n\n", "\n \n", "\r\n\r\n"])
    return sep.join(blocks)


def _nonspace(s: str) -> Counter:
    return Counter(c for c in s if not c.isspace())


def test_fuzz_chunk_markdown_bounds_and_no_loss():
    """In range: every chunk <= target_chars. Always (also for zero, negative
    and inverted target/overlap): ordinals are 0..n-1, no chunk is blank, and
    no non-space character of the input is lost. (Inner chunks may keep a
    leading space from a hard cut; only the last is stripped. Harmless.)"""
    from convert_search_ai.chunking import chunk_markdown
    r = _rng("chunk_markdown")
    for i in range(_iters(0.5)):
        in_range = r.random() < 0.6
        if in_range:
            overlap = r.choice([0, 1, r.randint(0, 300)])
            target = r.randint(overlap + 3, 3000)
            md = _rand_markdown(r, 20_000)
        else:
            target = r.choice([0, -1, 1, 2, 3, -(2 ** 63), 2 ** 63, 2 ** 64])
            overlap = r.choice([-1, -(2 ** 63), 0, 2 ** 63, target, target + 1, 150])
            md = _rand_markdown(r, 300)[:3000]      # tiny limits: keep inputs small
        if r.random() < 0.1:
            md = r.choice(["", "   ", "\n\n\n", "\x00"])
        case = (target, overlap, md[:80], len(md))
        chunks = chunk_markdown(md, target_chars=target, overlap_chars=overlap)
        assert [c.ordinal for c in chunks] == list(range(len(chunks))), _where(i, case)
        for c in chunks:
            assert c.text.strip(), "a blank chunk " + _where(i, case)
            if in_range:
                assert len(c.text) <= target, f"chunk of {len(c.text)} > {target} " + _where(i, case)
        have = _nonspace("".join(c.text for c in chunks))
        lost = _nonspace(md) - have
        assert not lost, f"lost {dict(list(lost.items())[:5])} " + _where(i, case)


def test_fuzz_extract_windows_cover_the_text_within_size():
    """windows(): each window <= size, consecutive windows overlap or touch, the
    first starts at 0 and the last ends at the end; size <= 0 means one window."""
    from convert_search_ai.headless.extract import windows
    r = _rng("extract.windows")
    for i in range(_iters(0.5)):
        # Distinct characters (CJK block) with random line breaks, so every
        # window's position in the text is unambiguous.
        n = r.choice([10, 1000, 50_000])
        text = "".join("\n" if r.random() < 0.02 else chr(0x4E00 + k % 20000) for k in range(n))
        size = r.choice([-(2 ** 63), -1, 0, 1, 2, 7, r.randint(1, 5000), 2 ** 64, len(text),
                         len(text) - 1, len(text) + 1])
        case = (size, len(text))
        out = windows(text, size)
        assert out, _where(i, case)
        if size <= 0 or len(text) <= size:
            assert out == [text], _where(i, case)
            continue
        pos, overlap = 0, min(2000, size // 10)
        for w in out:
            assert 0 < len(w) <= size, f"window of {len(w)} > {size} " + _where(i, case)
            start = text.find(w, max(0, pos - overlap))
            assert 0 <= start <= pos, "gap between windows " + _where(i, case)
            if pos and overlap and len(text) - pos > overlap:
                assert start < pos, "consecutive windows do not overlap " + _where(i, case)
            pos = start + len(w)
        assert out[0] == text[:len(out[0])] and pos == len(text), _where(i, case)


def test_fuzz_guards_caps_hold_for_out_of_range_numbers():
    """cap_limit/cap_k: a result in [1, max] (or >= 1 when uncapped) for any
    integer; non-integers raise ValueError/TypeError/OverflowError (the /search
    route turns all three into 422)
    cap_text_bytes: never more than max bytes, always valid UTF-8, a prefix."""
    from convert_search_ai import guards
    r = _rng("guards")
    for i in range(_iters()):
        req = r.choice(NUMBERS + NONFINITE + [r.randint(-10 ** 6, 10 ** 6), "7", "x", None, [1]])
        mx = r.choice([0, 1, 20, 2 ** 63, r.randint(1, 500)])
        case = (req, mx)
        for fn in (guards.cap_limit, guards.cap_k):
            try:
                got = fn(req, mx)
            except (ValueError, TypeError, OverflowError):
                assert not isinstance(req, int) or isinstance(req, bool), _where(i, case)
                continue
            assert isinstance(got, int) and got >= 1, _where(i, case)
            if mx:
                assert got <= mx, _where(i, case)
        text = rand_text(r, 3000)
        if "\ud800" in text or "\udfff" in text:
            continue
        limit = r.choice([0, 1, 2, 3, 5, r.randint(1, 4000), 2 ** 64])
        capped, trunc = guards.cap_text_bytes(text, limit)
        raw = capped.encode("utf-8")
        if limit:
            assert len(raw) <= limit, _where(i, (limit, text[:40]))
        assert text.startswith(capped), _where(i, (limit, text[:40]))
        assert trunc == (capped != text), _where(i, (limit, text[:40]))


def test_fuzz_check_query():
    """check_query: blank or over-cap is GuardError; otherwise the trimmed text,
    within the cap. Non-strings are never silently accepted as a query."""
    from convert_search_ai.guards import GuardError, check_query
    r = _rng("check_query")
    for i in range(_iters()):
        q = rand_text(r, 600) if r.random() < 0.8 else r.choice(WRONG_TYPES + NUMBERS)
        cap = r.choice([0, 1, 10, 500, 2 ** 63])
        case = (q, cap)
        try:
            out = check_query(q, cap)
        except GuardError:
            s = q.strip() if isinstance(q, str) else ""
            assert not s or (cap and len(s) > cap) or not isinstance(q, str), _where(i, case)
            continue
        assert isinstance(q, str) and out == q.strip() and out, _where(i, case)
        assert not cap or len(out) <= cap, _where(i, case)


# =========================================================== 3. queue bounds

def test_fuzz_indexer_bounds_keep_the_start_and_drop_only_degenerate_text():
    """_bounded(): never more than CSAI_INDEX_MAX_CHUNKS when the cap is > 0
    (0 = no cap); the result is the in-order PREFIX of the non-degenerate
    chunks; a chunk shorter than 200 characters is never dropped."""
    from types import SimpleNamespace as NS

    from convert_search_ai.chunking import Chunk
    from convert_search_ai.indexing import Indexer, _is_degenerate
    r = _rng("indexer.bounded")
    for i in range(_iters()):
        cap = r.choice([0, 1, 2, 5, 4000, r.randint(0, 50), 2 ** 63])
        idx = Indexer(NS(index_max_chunks=cap), embedder=object(), chunk_store=object())
        chunks = []
        for o in range(r.randint(0, 120)):
            kind = r.random()
            if kind < 0.3:
                t = r.choice("ab") * r.randint(1, 900)             # degenerate when >= 200
            elif kind < 0.4:
                t = "| a | b |\n|---|---|\n" * r.randint(1, 30)     # a table, not degenerate
            else:
                t = rand_text(r, 400) or "x"
            chunks.append(Chunk(o, t))
        case = (cap, [len(c.text) for c in chunks][:20])
        out = idx._bounded("f", chunks)
        good = [c for c in chunks if not _is_degenerate(c.text)]
        assert out == good[: cap] if cap else out == good, _where(i, case)
        for c in chunks:
            if len(c.text) < 200:
                assert c in good, "a short chunk was dropped " + _where(i, (c.text[:40],))


def test_fuzz_usage_meter_never_admits_past_a_positive_limit():
    """Random interleavings of requests and runs across keys and tenants: a
    subject is never admitted more than requests_per_minute times in one minute
    nor holds more than concurrent_runs slots; a limit <= 0 means unlimited;
    one tenant's traffic never spends another tenant's budget; slots return."""
    import contextlib

    from convert_search_ai.headless import usage as u
    from convert_search_ai.ldap_auth import Identity
    r = _rng("usage.meter")
    for i in range(_iters(0.25)):
        rpm = r.choice([-1, 0, 1, 2, 3, 10, 2 ** 63])
        conc = r.choice([-5, 0, 1, 2, 3, 2 ** 31])
        clock = [1_798_000_000.0]
        meter = u.UsageMeter(u.Limits(rpm, 0, conc, 200), u.MemoryBackend(lambda: clock[0]),
                             clock=lambda: clock[0])
        ids = [Identity(user=f"u{k}", tenant=t, client_key_id=key)
               for k, (t, key) in enumerate([("a", "k1"), ("b", "k1"), ("a", ""), ("a", "k2")])]
        admitted, held = Counter(), Counter()
        stack = contextlib.ExitStack()
        for step in range(r.randint(1, 40)):
            ident = r.choice(ids)
            subj = (ident.tenant, u.UsageMeter.subject(ident))
            if r.random() < 0.7:
                try:
                    meter.admit(ident, spends_tokens=False)
                    admitted[subj] += 1
                except u.RateLimited as e:
                    assert e.limit == "requests" and rpm > 0, _where(i, (rpm, step))
                    assert admitted[subj] >= rpm, "refused below the limit " + _where(i, (rpm, step))
                if rpm > 0:
                    assert admitted[subj] <= rpm, _where(i, (rpm, subj, step))
            else:
                try:
                    stack.enter_context(meter.run(ident))
                    held[subj] += 1
                except u.RateLimited:
                    assert conc > 0 and held[subj] >= conc, _where(i, (conc, step))
                if conc > 0:
                    assert held[subj] <= conc, _where(i, (conc, subj, step))
        stack.close()
        for ident in ids:
            assert meter.status(ident)["limits"]["concurrent"]["used"] == 0, _where(i, "slots leaked")


# ================================================ 4. extract request validation

class _Cfg:
    headless_files_per_run = 5
    headless_max_input_chars = 2000
    headless_max_schema_fields = 4


def _rand_schema(r: random.Random):
    pick = r.random()
    if pick < 0.5:
        props = {}
        for _ in range(r.randint(0, 6)):
            name = r.choice(["fire_rating", "a", "_x", "a.b", "a-b", "9bad", "", "a b", "x" * 64,
                             "x" * 65, "ѕ", "a\x00", "../x", "a\n"])
            props[name] = r.choice([{"type": "string"}, {"type": "number", "minimum": 0},
                                    {"type": "bogus"}, {}, {"enum": []}, 5, None])
        return {"type": r.choice(["object", "array", None, 1]), "properties": props}
    return rand_value(r)


VALID_SCHEMA = {"type": "object", "properties": {"fire_rating": {"type": "string"}}}


def _rand_extract_body(r: random.Random):
    if r.random() < 0.3:                  # a valid request with one perturbation
        body = {"files": ["d1"], "schema": json.loads(json.dumps(VALID_SCHEMA))}
        k = r.choice(["instructions", "recursive", "cache", "match", "none"])
        body[k] = r.choice(["use", "", "x" * 50, True, {"extensions": [".pdf"]}])
        if k in ("recursive", "none"):
            body.pop(k, None)
        return body
    body = {}
    if r.random() < 0.5:
        body["files"] = r.choice([["d1"], ["d1", " d1 ", "d2"], [], [""], ["  "], "d1", None, [1],
                                  [f"f{k}" for k in range(r.randint(0, 9))], TRAVERSAL,
                                  ["x" * 100_000]])
    if r.random() < 0.6:
        body["folder_uid"] = r.choice(["", "proj", None, 5, [], "../..", "\x00"])
    body["schema"] = _rand_schema(r)
    if r.random() < 0.4:
        body["instructions"] = r.choice(["", "x" * 2500, None, 5, "use door", ["a"]])
    if r.random() < 0.4:
        body["match"] = r.choice([{}, {"extensions": ["pdf", ".DOCX"]}, {"name": "*.pdf"},
                                  [], "x", None, {"extensions": []}])
    if r.random() < 0.3:
        body["cache"] = r.choice(["use", "refresh", "USE", "", None, 1])
    if r.random() < 0.05:
        body = r.choice(WRONG_TYPES)
    return body


def test_fuzz_parse_request_accepts_only_valid_and_refuses_cleanly():
    """parse_request: either a request that satisfies every documented bound,
    or ExtractRequestError — never another exception type (a 500 at the door)."""
    from convert_search_ai.headless.extract import ExtractRequest, ExtractRequestError, parse_request
    r = _rng("parse_request")
    import re
    for i in range(_iters()):
        body = _rand_extract_body(r)
        try:
            req = parse_request(body, _Cfg)
        except ExtractRequestError:
            continue
        assert isinstance(req, ExtractRequest), _where(i, body)
        assert (req.folder_uid is None) != (not req.files), "exactly one target " + _where(i, body)
        if req.files:
            assert len(req.files) <= _Cfg.headless_files_per_run, _where(i, body)
            assert len(set(req.files)) == len(req.files), _where(i, body)
            assert all(f == f.strip() and f for f in req.files), _where(i, body)
        props = req.schema["properties"]
        assert req.schema["type"] == "object" and 0 < len(props) <= _Cfg.headless_max_schema_fields
        assert all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\-]{0,63}", n) for n in props), _where(i, body)
        assert len(req.instructions) + len(json.dumps(req.schema)) <= _Cfg.headless_max_input_chars
        assert req.cache in ("use", "refresh"), _where(i, body)
        assert all(e.startswith(".") and e == e.lower() for e in req.extensions), _where(i, body)


def test_fuzz_locate_and_check_never_accept_a_quote_that_is_not_there():
    """check(): a value is kept only with a quote locate() finds in the text, and
    the reported offset points at text that starts like the quote."""
    from convert_search_ai.headless.extract import ExtractRequest, check, locate
    r = _rng("extract.check")
    for i in range(_iters()):
        text = _rand_markdown(r, 400)[:4000] or "x"
        if r.random() < 0.5 and len(text) > 5:
            a = r.randint(0, len(text) - 2)
            quote = text[a:a + r.randint(1, 60)]
        else:
            quote = r.choice(ODD_STRINGS[:12] + [rand_text(r, 40)])
        req = ExtractRequest(schema={"type": "object", "properties": {"v": {"type": "string"}}})
        raw = {"v": {"found": r.random() < 0.9, "value": r.choice(["EI 60", 5, None, ["x"]]),
                     "unit": rand_value(r), "evidence": r.choice([{"quote": quote}, None, quote, {}])}}
        if r.random() < 0.1:
            raw["extra"] = 1
        case = (quote[:60], raw["v"]["value"])
        data, dropped, problems = check(raw, req, text)
        v = data["v"]
        if v["found"]:
            q = v["evidence"]["quote"]
            off = locate(q, text)
            assert off is not None and off == v["evidence"]["offset"], _where(i, case)
            assert isinstance(v["value"], str), "schema-invalid value kept " + _where(i, case)
            assert v["unit"] is None or (isinstance(v["unit"], str) and v["unit"].strip())
        if "extra" in raw:
            assert any("unexpected" in p for p in problems), _where(i, case)


# ======================================================= 5. prompt-set validation

def _rand_field(r: random.Random):
    if r.random() < 0.1:
        return r.choice(WRONG_TYPES)
    f = {"name": r.choice(["fire_rating", "w", "a.b", "", "9x", "x" * 65, "ѕ", "a\x00",
                           None, 5, "../x"]),
         "type": r.choice(["string", "text", "number", "integer", "boolean", "date", "enum", "list",
                           "", None, "NUMBER", ["string"], {"a": 1}, 7])}
    for k, choices in (("label", ["Fire", "", "x" * 121, None, 5, True, ["l"]]),
                       ("unit", ["mm", "", "x" * 33, None, 3]),
                       ("enum", [["a", "b"], [], ["a"] * 101, [""], ["a", "a"], "a", None, [1, 2.5]]),
                       ("minimum", NUMBERS + ["", None, "1", True]),
                       ("maximum", NUMBERS + ["", None, "1", False]),
                       ("required", [True, False, "yes", None])):
        if r.random() < 0.3:
            f[k] = r.choice(choices)
    return f


def _rand_prompt_set(r: random.Random):
    if r.random() < 0.3:                  # a valid definition with one perturbation
        f = {"name": "width", "type": "number"}
        f[r.choice(["unit", "minimum", "maximum", "label"])] = r.choice(["mm", 0, 2 ** 64, -1, "W"])
        return {"name": r.choice(["Door", "x" * 120, "\u0455et"]), "fields": [f]}
    if r.random() < 0.05:
        return r.choice(WRONG_TYPES)
    body = {"name": r.choice(["Door datasheet", "", "  ", "x" * 121, None, 5, ["n"]]),
            "fields": r.choice([[_rand_field(r) for _ in range(r.randint(0, 6))], [], None, "f",
                                [{"name": "a"}] * 61])}
    for k, choices in (("slug", ["reviera.door", "ab", "AB.c", "a" * 65, "", None, 5, "../etc"]),
                       ("model", ["", None, "qwen3", 5, ["m"], "m" * 10_000]),
                       ("instructions", ["", "x" * 20_001, None, 5]),
                       ("description", ["d", "x" * 2001, None]),
                       ("applies_to", [{}, {"labels": ["a", "", "a"]}, {"labels": "a"}, [], "x",
                                       {"classifier_set": 5}]),
                       ("markup", [{}, {"colours": {"fire_rating": "#AABBCC"}},
                                   {"colours": {"nope": "#000000"}}, {"colours": {"w": "red"}},
                                   {"colours": []}, "x"])):
        if r.random() < 0.4:
            body[k] = r.choice(choices)
    return body


def test_fuzz_prompt_set_normalise_is_total_and_its_output_is_valid():
    """normalise(): DefinitionError, or a body that is idempotent under
    normalise, strict JSON, within every documented limit, and that compiles to
    a valid JSON Schema."""
    from jsonschema import Draft202012Validator

    from convert_search_ai.headless import promptsets as ps
    r = _rng("promptsets.normalise")
    for i in range(_iters()):
        raw = _rand_prompt_set(r)
        try:
            body = ps.normalise(raw, max_fields=8, max_chars=5000)
        except ps.DefinitionError:
            continue
        case = raw
        json.dumps(body, allow_nan=False)            # strict JSON (JSONB and the wire)
        assert ps.normalise(body, max_fields=8, max_chars=5000) == body, "not idempotent " + _where(i, case)
        assert 0 < len(body["fields"]) <= 8, _where(i, case)
        names = [f["name"] for f in body["fields"]]
        assert len(set(names)) == len(names), _where(i, case)
        for f in body["fields"]:
            assert f["type"] in ps.FIELD_TYPES, _where(i, case)
            assert len(f["label"]) <= ps.MAX_LABEL, _where(i, case)
            if "minimum" in f and "maximum" in f:
                assert f["minimum"] <= f["maximum"], _where(i, case)
            if "unit" in f:
                assert f["type"] in ("number", "integer"), _where(i, case)
        assert set(body["markup"]["colours"]) <= set(names), _where(i, case)
        assert 0 < len(body["name"]) <= ps.MAX_NAME, _where(i, case)
        Draft202012Validator.check_schema(ps.compile_schema(body))


def test_fuzz_prompt_set_import_refuses_cleanly():
    """parse_import(): random YAML/JSON text (incl. a billion-laughs alias bomb,
    deep nesting, binary junk, oversize) is a list of dicts or DefinitionError."""
    from convert_search_ai.headless import promptsets as ps
    r = _rng("promptsets.parse_import")
    bomb = "a: &a [x,x,x,x,x,x,x,x,x]\n" + "".join(
        f"{c}: &{c} [*{p},*{p},*{p},*{p},*{p},*{p},*{p},*{p},*{p}]\n"
        for p, c in zip("abcdefgh", "bcdefghi"))
    fixed = ["", "---", "[]", "{}", "null", "- 1\n- 2", "type: extractor\nprompt: x\nfields: [1, {name: a}]",
             "format: other.v9\nname: x", "sets: []\ntype: extraction_prompt_sets",
             "[" * 5000 + "]" * 5000, "x" * (ps.MAX_FILE_BYTES + 1), bomb, "\x00\x01\x02",
             "name: !!python/object:os.system x", "type: extraction_prompt_sets\nsets: " +
             json.dumps([{"name": "n"}] * (ps.MAX_SETS_PER_FILE + 1))]
    for i in range(_iters(0.5)):
        text = r.choice(fixed) if r.random() < 0.5 else json.dumps(_rand_prompt_set(r)) \
            if r.random() < 0.5 else rand_text(r, 400)
        try:
            out = ps.parse_import(text)
        except ps.DefinitionError:
            continue
        assert isinstance(out, list) and 0 < len(out) <= ps.MAX_SETS_PER_FILE, _where(i, text[:80])
        for raw, warnings in out:
            assert isinstance(raw, dict) and isinstance(warnings, list), _where(i, text[:80])
            assert not {"format", "type", "exported", "status"} & set(raw), _where(i, text[:80])


# =================================================== 6. tenant/permission checks

def test_fuzz_scope_claims_never_confers_a_reserved_role_or_another_tenant():
    from convert_search_ai.tenant_access import (is_reserved_role_name, scope_claims_to_tenant)
    r = _rng("tenant_access.scope")
    reserved = ["system_admin", "SYSTEM_ADMIN", " system_admin ", "System_Anything", "tenant_admin",
                "Tenant_Admin", "erasure_admin", "accountability_reader", "tenant admin"]
    for i in range(_iters()):
        tenants = [r.choice(["default", "acme", "", "a" * 300] + HOMOGLYPHS) for _ in range(3)]
        roles_map = {t: [r.choice(reserved + ["users", "administrators", "erasure_admins",
                                              rand_text(r, 20)]) for _ in range(r.randint(0, 5))]
                     for t in tenants}
        claims = {"sub": r.choice(["alice", "", None, "bob@x"]), "tenant": r.choice(tenants)}
        if r.random() < 0.9:
            claims["roles"] = roles_map
        asked = r.choice(tenants + ["other", "", "DEFAULT"])
        case = (claims, asked)
        out = scope_claims_to_tenant(claims, asked)
        if not claims["sub"]:
            assert out is None, _where(i, case)
            continue
        if "roles" not in claims:
            assert out == (claims["sub"], []), _where(i, case)
            continue
        active = asked or claims.get("tenant") or "default"
        if active not in roles_map:
            assert out is None, "membership not attested but admitted " + _where(i, case)
            continue
        user, roles = out
        assert user == claims["sub"], _where(i, case)
        assert not any(is_reserved_role_name(x) for x in roles), _where(i, case)
        assert set(roles) <= set(roles_map[active]), "a role from elsewhere " + _where(i, case)


def _tenant_name_oracle(value) -> bool:
    """Decision 1, written independently of tenant_access.valid_tenant_name: an
    ASCII string whose lower-case form is one or more of [a-z0-9_]."""
    return (isinstance(value, str) and len(value) > 0 and value.isascii()
            and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in value.lower()))


def _tenantish(r: random.Random):
    alphabet = "abcXYZ019_-.,= +\\\x00\n\t\u00e9\u212a\u0130\u0430K*;\"'"
    pick = r.random()
    if pick < 0.5:
        return "".join(r.choice(alphabet) for _ in range(r.randint(0, 12)))
    if pick < 0.7:
        return rand_text(r, 30)
    return r.choice(WRONG_TYPES + NUMBERS + NONFINITE + ODD_STRINGS + HOMOGLYPHS
                    + ["acme\n", "ACME", "a" * 5000, "a-b", "a.b", "a b"])


def test_fuzz_valid_tenant_name_matches_the_oracle():
    from convert_search_ai.tenant_access import valid_tenant_name
    r = _rng("tenant_access.valid_tenant_name")
    for i in range(_iters()):
        value = _tenantish(r)
        out = valid_tenant_name(value)
        assert out == (value.lower() if _tenant_name_oracle(value) else ""), _where(i, value)


def test_fuzz_extract_tenant_never_passes_an_unusable_name_through(monkeypatch):
    from convert_search_ai import http_auth
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)
    reserved = {"www", "api", "localhost", "login"}
    r = _rng("http_auth.extract_tenant")
    for i in range(_iters()):
        junk = _tenantish(r)
        junk = junk if isinstance(junk, str) else str(junk)
        headers = {"x-tenant": junk} if r.random() < 0.5 else {}
        host = r.choice([f"{junk}.example.com", f"{junk}-drive.example.com", "x.y.z",
                         "localhost:8092", f"{junk}.example.com:{r.choice([0, -1, 2**64])}"])
        out = http_auth.extract_tenant(headers, host, "default")
        case = (headers, host)
        assert out in ("", "default") or (_tenant_name_oracle(out) and out == out.lower()
                                          and out not in reserved), _where(i, case)
        explicit = junk.strip(" \t")
        if headers and explicit and explicit.lower() not in reserved:
            # an explicit pin: the lower-cased name, or refused -- never the raw value
            assert out == (explicit.lower() if _tenant_name_oracle(explicit) else ""), _where(i, case)


def test_fuzz_schema_name_is_a_tenant_name_or_refused():
    from convert_search_ai.schema import schema_name
    r = _rng("schema.schema_name")
    for i in range(_iters()):
        value = _tenantish(r)
        stripped = value.strip(" \t") if isinstance(value, str) else value
        try:
            out = schema_name(value)
        except ValueError:
            assert stripped and not _tenant_name_oracle(stripped), "refused a good name " + _where(i, value)
            continue
        if not stripped:
            assert out == "tenant_default", _where(i, value)
        else:
            assert _tenant_name_oracle(stripped), "accepted a bad name " + _where(i, value)
            assert out == "tenant_" + stripped.lower(), _where(i, value)


def test_fuzz_ldap_filter_escaping_leaves_no_filter_syntax():
    from convert_search_ai.tenant_access import escape_filter_value
    r = _rng("tenant_access.escape")
    for i in range(_iters()):
        v = r.choice([rand_text(r, 60), r.choice(ODD_STRINGS), r.choice(NUMBERS), None])
        out = escape_filter_value(v)
        assert not any(ch in out for ch in "*()\x00"), _where(i, v)
        # Every backslash in the output starts a two-hex-digit escape.
        k = 0
        while (k := out.find("\\", k)) != -1:
            assert all(c in "0123456789abcdef" for c in out[k + 1:k + 3]) and len(out[k + 1:k + 3]) == 2
            k += 3
        # It decodes back to the input.
        import re
        assert re.sub(r"\\([0-9a-f]{2})", lambda m: chr(int(m.group(1), 16)), out) == str(v), _where(i, v)


def test_fuzz_permission_gate_fails_closed_and_isolates_tenants():
    """Any exception or falsy answer from the core is "not permitted"; a decision
    for one (tenant, user) is never served to another."""
    from convert_search_ai.ldap_auth import Identity
    from convert_search_ai.permissions import PermissionGate
    r = _rng("permissions.gate")
    for i in range(_iters(0.5)):
        gate = PermissionGate(ttl_seconds=r.choice([0, 1, 300]))
        truth = {}

        class MF:
            def check_permission(self, uid, perm, tenant):
                behave = truth[(tenant, uid)][0]
                if behave == "raise":
                    raise r.choice([RuntimeError("core down"), TimeoutError(), KeyError("x")])
                return behave

            def entity_exists(self, uid):
                return truth[(self.tenant, uid)][1]

        for step in range(r.randint(1, 30)):
            ident = Identity(user=r.choice(["alice", "bob"]), tenant=r.choice(["a", "b"]))
            uid = r.choice(["f1", "f2", "../f1", "\x00"])
            truth.setdefault((ident.tenant, uid), (r.choice([True, False, None, 0, 1, "raise"]),
                                                   r.choice([True, False, None])))
            mf = MF()
            mf.tenant = ident.tenant
            allowed = gate.can_read(mf, ident, uid)
            perm, exists = truth[(ident.tenant, uid)]
            want = perm not in ("raise",) and bool(perm) and bool(exists)
            assert allowed is want, _where(i, (ident, uid, perm, exists))


# ============================================================ 7. HTTP routes

@pytest.fixture
def raw_client():
    import test_headless_routes as T
    from fastapi.testclient import TestClient

    from convert_search_ai.headless.promptset_store import MemoryPromptSetStore
    client, app, auth, model = T.env.__wrapped__()
    app.state.promptset_store = MemoryPromptSetStore()
    app.state.promptsets = None
    app.state.config.headless_requests_per_minute = 0       # fuzz volume is not abuse
    app.state.headless = None
    return TestClient(app, raise_server_exceptions=False), auth


def _post(client, path, headers, body):
    """POST any Python value as JSON; NaN/Infinity are sent as their JS
    spellings, exactly as Python's json module would parse them back."""
    text = body if isinstance(body, str) else json.dumps(body, allow_nan=True)
    return client.post(path, headers={**headers, "Content-Type": "application/json",
                                      "Accept": "application/json"}, content=text)


def test_fuzz_extract_route_is_never_a_500(raw_client):
    client, auth = raw_client
    r = _rng("route.extract")
    seen = Counter()
    for i in range(_iters(0.5)):
        body = _rand_extract_body(r)
        if not INCLUDE_KNOWN and isinstance(body, dict) and isinstance(body.get("files"), list):
            body["files"] = [f for f in body["files"] if not isinstance(f, str) or
                             not any(s in f for s in SURROGATES)]
        resp = _post(client, "/v1/extract", auth, body)
        seen[resp.status_code] += 1
        assert resp.status_code in (200, 400, 422), f"{resp.status_code} {resp.text[:200]} " + _where(i, body)
        if resp.status_code == 200:
            assert "summary" in resp.json(), _where(i, body)
    assert seen[400] + seen[422] > 0 and seen[200] > 0 or ITER < 10, seen


def test_fuzz_search_route_is_never_a_500(raw_client):
    client, auth = raw_client
    r = _rng("route.search")
    for i in range(_iters(0.5)):
        body = {"query": rand_text(r, 80) or "door"}
        for k, choices in (("limit", NUMBERS + ["5", "x", None, [], True]),
                           ("offset", NUMBERS + ["5", "x", None, {}]),
                           ("folder_uids", [[], ["a"], "a", [1], [None], TRAVERSAL, None]),
                           ("fuzzy", [True, False, "no", None, 0])):
            if r.random() < 0.5:
                body[k] = r.choice(choices)
        if not INCLUDE_KNOWN and any(s in body["query"] for s in SURROGATES):
            body["query"] = "door"
        resp = _post(client, "/search", auth, body)
        assert resp.status_code in (200, 400, 422), f"{resp.status_code} " + _where(i, body)
        if resp.status_code == 200:
            out = resp.json()
            assert out["tenant"] == "default" and isinstance(out["hits"], list), _where(i, body)


def test_fuzz_prompt_set_create_route_is_never_a_500(raw_client):
    from test_promptset_routes import _editor_headers
    client, _ = raw_client
    editor = _editor_headers()
    r = _rng("route.prompt_sets")
    created = 0
    for i in range(_iters(0.5)):
        body = _rand_prompt_set(r)
        resp = _post(client, "/v1/prompt-sets", editor, body)
        assert resp.status_code in (201, 400, 409, 422), f"{resp.status_code} {resp.text[:200]} " + _where(i, body)
        if resp.status_code == 201:
            created += 1
            sid = resp.json()["id"]
            got = client.get(f"/v1/prompt-sets/{sid}", headers=editor)
            assert got.status_code == 200, "a created set cannot be read back " + _where(i, body)
    assert created > 0 or ITER < 10, "no valid definition was ever generated"


def test_fuzz_prompt_set_import_and_app_publish_routes_are_never_a_500(raw_client):
    """Raw bodies — invalid UTF-8, NUL, oversize, YAML tags, alias bombs, deep
    nesting, JSON with the wrong shape — to the import and the application
    publish routes: 2xx or a clean 4xx."""
    from test_promptset_routes import YAML, _editor_headers
    client, auth = raw_client
    editor = _editor_headers()
    r = _rng("route.prompt_set_import")
    bodies = [b"", b"\xff\xfe\x00", b"\x00" * 10, ("x" * (256 * 1024 + 1)).encode(),
              b"name: !!python/object/apply:os.system ['true']", b"[" * 3000 + b"]" * 3000,
              YAML.encode(), YAML.replace("Door datasheet", "ѕet").encode(),
              json.dumps({"name": "n", "fields": [{"name": "w"}]}).encode(), b"[1, 2]", b"null"]
    ok = 0
    for i in range(_iters(0.25)):
        if r.random() < 0.5:
            body = r.choice(bodies)
        elif r.random() < 0.5:
            body = json.dumps(_rand_prompt_set(r)).encode()
        else:
            body = rand_bytes(r)
        ctype = r.choice(["application/yaml", "application/json", "text/plain", ""])
        slug = r.choice(["reviera.door", "ab", "../../etc", "A" * 70, "%2e%2e", "xѕx"])
        for method, path, headers in (("POST", "/v1/prompt-sets/import", editor),
                                      ("PUT", f"/v1/prompt-sets/slug/{slug}", auth)):
            resp = client.request(method, path, headers={**headers, "Content-Type": ctype},
                                  content=body)
            assert resp.status_code < 500, (f"{method} {path} -> {resp.status_code} "
                                            f"{resp.text[:200]} " + _where(i, (ctype, body[:80])))
            ok += resp.status_code < 300
    assert ok > 0 or ITER < 10, "nothing was ever accepted: the generator only tests refusal"
