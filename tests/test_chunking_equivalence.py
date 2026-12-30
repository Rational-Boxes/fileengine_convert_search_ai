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

"""The linear hard-cut in chunking._split_oversized must chunk exactly as the
old quadratic one did. Changing chunk boundaries would silently re-shape every
re-indexed document, so the old implementation is frozen here verbatim and
both are run over ordinary documents (the repo's own Markdown plus generated
prose, tables, lists, code and long run-on lines)."""
import random
from pathlib import Path
from typing import List

import pytest

from convert_search_ai import chunking
from convert_search_ai.chunking import chunk_markdown

ROOT = Path(__file__).resolve().parent.parent


def _old_split_oversized(block: str, limit: int) -> List[str]:
    """chunking._split_oversized as of master 395861e (re-slices the remainder)."""
    if len(block) <= limit:
        return [block]
    pieces: List[str] = []
    buf = ""
    for line in block.split("\n"):
        while len(line) > limit:
            if buf:
                pieces.append(buf)
                buf = ""
            pieces.append(line[:limit])
            line = line[limit:]
        candidate = (buf + "\n" + line) if buf else line
        if buf and len(candidate) > limit:
            pieces.append(buf)
            buf = line
        else:
            buf = candidate
    if buf.strip():
        pieces.append(buf)
    return [p for p in pieces if p.strip()]


def _old_chunks(md, monkeypatch, **kw):
    with monkeypatch.context() as m:
        m.setattr(chunking, "_split_oversized", _old_split_oversized)
        return [(c.ordinal, c.text) for c in chunk_markdown(md, **kw)]


def _generated_docs(seed: int, n: int):
    r = random.Random(seed)
    words = ("door fire rating steel frame hinge lock panel glazing EI30 EI60 "
             "acoustic threshold seal leaf width height Ω über naïve").split()

    def sentence():
        return " ".join(r.choice(words) for _ in range(r.randint(3, 25))) + "."

    for _ in range(n):
        parts = []
        for _ in range(r.randint(1, 40)):
            kind = r.random()
            if kind < 0.35:
                parts.append(" ".join(sentence() for _ in range(r.randint(1, 30))))
            elif kind < 0.5:
                rows = ["| id | name | rating |", "|---|---|---|"]
                rows += [f"| {i} | {r.choice(words)} | {r.choice(words)} |"
                         for i in range(r.randint(1, 80))]
                parts.append("\n".join(rows))
            elif kind < 0.6:
                parts.append("\n".join(f"- {sentence()}" for _ in range(r.randint(1, 30))))
            elif kind < 0.7:
                parts.append(f"{'#' * r.randint(1, 4)} {sentence()}")
            elif kind < 0.8:
                parts.append("```\n" + "\n".join(sentence() for _ in range(r.randint(1, 20))) + "\n```")
            else:
                # one run-on line, the case the hard cut handles; lengths around
                # and well past the block limit, including exact multiples
                size = r.choice([1048, 1049, 2096, 2097, r.randint(1, 40_000)])
                parts.append((sentence() * (size // 10 + 1))[:size])
        yield ("\n\n" if r.random() < 0.8 else "\n \n").join(parts)


PARAMS = [{}, {"target_chars": 500, "overlap_chars": 50}, {"target_chars": 1200, "overlap_chars": 0},
          {"target_chars": 64, "overlap_chars": 60}, {"target_chars": 3000, "overlap_chars": 400}]


@pytest.mark.parametrize("kw", PARAMS)
def test_repo_markdown_chunks_identically(kw, monkeypatch):
    docs = sorted(p for p in ROOT.rglob("*.md") if ".git" not in p.parts)
    assert len(docs) >= 5, docs
    for p in docs:
        md = p.read_text(encoding="utf-8", errors="replace")
        new = [(c.ordinal, c.text) for c in chunk_markdown(md, **kw)]
        assert new == _old_chunks(md, monkeypatch, **kw), p


@pytest.mark.parametrize("kw", PARAMS)
def test_generated_documents_chunk_identically(kw, monkeypatch):
    checked_long = 0
    for md in _generated_docs(seed=20261230, n=60):
        new = [(c.ordinal, c.text) for c in chunk_markdown(md, **kw)]
        assert new == _old_chunks(md, monkeypatch, **kw)
        checked_long += any(len(line) > 1200 for line in md.split("\n"))
    assert checked_long > 10, "the generator never produced a line that needs a hard cut"


@pytest.mark.parametrize("limit", [1, 2, 7, 100])
@pytest.mark.parametrize("length", [0, 1, 99, 100, 101, 200, 201, 1000])
def test_split_oversized_matches_on_exact_boundaries(limit, length):
    for block in ("x" * length, "head\n" + "y" * length + "\ntail", "a\n" * 3 + "z" * length):
        assert chunking._split_oversized(block, limit) == _old_split_oversized(block, limit)
