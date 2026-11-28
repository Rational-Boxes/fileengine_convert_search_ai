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

"""Embedding + chat + web-search provider interfaces."""
from __future__ import annotations

import contextlib
import contextvars
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional


# Token accounting for the headless per-key budget. A provider reports what each
# completion cost by calling report_usage(); whoever is counting wraps the call
# in collect_usage(sink). A context variable rather than a parameter, so no
# provider signature (or test double) changes, and concurrent requests sharing
# one provider instance never see each other's numbers.
_usage_sink: "contextvars.ContextVar[Optional[Callable[[int, int], None]]]" = \
    contextvars.ContextVar("csai_usage_sink", default=None)


def _feed_sinks(input_tokens: int, output_tokens: int) -> None:
    """Hand a usage report to the enclosing :func:`collect_usage` sink, if any.
    The headless per-key daily budget is one such listener."""
    sink = _usage_sink.get()
    if sink is not None:
        sink(int(input_tokens or 0), int(output_tokens or 0))


def _register_listener() -> None:
    from .. import usage_record
    usage_record.set_usage_listener(_feed_sinks)


_register_listener()


def report_usage(input_tokens: int, output_tokens: int, cached_input_tokens: int = 0) -> None:
    """Report usage from a provider that does not use
    :func:`~convert_search_ai.usage_record.model_call`.

    It always records: the sinks see it, and so does the AI usage record
    (PLAN_usage_accounting_api.md §5.3) as a call of its own, so a provider that
    only knows this function is still counted. The built-in providers report
    through ``model_call`` instead, which records once per request with the
    provider, model and outcome."""
    _feed_sinks(input_tokens, output_tokens)
    from ..usage_record import record_standalone
    record_standalone(input_tokens, output_tokens, cached_input_tokens)


@contextlib.contextmanager
def collect_usage(sink: Callable[[int, int], None]):
    """Route report_usage() calls made inside the block to ``sink``."""
    token = _usage_sink.set(sink)
    try:
        yield
    finally:
        _usage_sink.reset(token)


class EmbeddingProvider(ABC):
    model_id: str = "embedding"
    dimension: int = 1024
    # Who bills for this provider and where it runs, for the AI usage record.
    # Set by the factory from configuration (CSAI_EMBEDDING_PROVIDER_NAME /
    # CSAI_EMBEDDING_HOSTING).
    usage_provider: str = ""
    usage_hosting: str = "external"

    @abstractmethod
    def embed(self, texts: List[str]) -> List[List[float]]:
        """Embed a batch of texts into vectors of length ``dimension``."""

    def embed_query(self, text: str) -> List[float]:
        return self.embed([text])[0]


class ChatProvider(ABC):
    model_id: str = "chat"
    # As on EmbeddingProvider: set by the factory (CSAI_CHAT_PROVIDER_NAME /
    # CSAI_CHAT_HOSTING, or the extraction overlay's CSAI_EXTRACT_*).
    usage_provider: str = ""
    usage_hosting: str = "external"
    # Whether this provider can drive the tool-calling loop (``run_tools``). When
    # False, the chat service uses ``stream`` and never offers tools.
    supports_tools: bool = False

    @abstractmethod
    def stream(self, messages: List[dict], *, system: Optional[str] = None) -> Iterator[str]:
        """Stream a completion as text deltas. ``messages`` are ``{role, content}``
        (user/assistant); ``system`` is the system prompt."""

    def run_tools(self, messages: List[dict], *, system: Optional[str] = None,
                  tools: Optional[List[dict]] = None, execute=None,
                  max_iterations: int = 4) -> Iterator[dict]:
        """Drive one agentic answer, optionally calling tools (WEB_SEARCH_TOOL_PLAN
        §4). Yields event dicts: ``{"type":"text","text":…}`` deltas,
        ``{"type":"tool_call","name","args"}``, and ``{"type":"tool_result","name"}``.

        ``tools`` are provider-agnostic specs ``{name, description, schema}``;
        ``execute(name, args) -> str`` runs a tool and returns the result text the
        model sees. The default (for providers without native tool support) ignores
        tools and just streams text."""
        for delta in self.stream(messages, system=system):
            yield {"type": "text", "text": delta}

    def complete_json(self, messages: List[dict], *, system: Optional[str] = None) -> str:
        """One whole completion that should be a JSON object (headless extraction).
        Providers with a JSON mode use it; the default asks by prompt alone and
        collects the stream. The caller parses and validates either way."""
        return "".join(self.stream(messages, system=system))


@dataclass
class WebSearchResult:
    """One public web result. ``snippet`` is the search engine's excerpt; no page
    content is fetched in P1 (snippets only)."""
    title: str
    url: str
    snippet: str
    published: str = ""


class WebSearchProvider(ABC):
    """Pluggable internet search backend for the chat ``web_search`` tool
    (WEB_SEARCH_TOOL_PLAN §5). Implementations are selected by config; the default
    is DuckDuckGo. Results are public, so unlike document retrieval they need no
    permission gating — but the query is sent to a third party (see §9)."""

    provider_id: str = "websearch"

    @abstractmethod
    def search(self, query: str, *, k: int) -> List[WebSearchResult]:
        """Return up to ``k`` results for ``query`` (fewer if the engine returns
        fewer). Implementations must degrade gracefully (return ``[]``) rather than
        raise on a transient backend error."""
