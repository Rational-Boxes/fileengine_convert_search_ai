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

"""Config-driven provider selection (DEVELOPMENT_PLAN §7).

The ``openai`` / ``ollama`` / ``openai-compatible`` providers all speak the OpenAI
API, so any OpenAI-compatible endpoint works by setting ``*_BASE_URL`` (``ollama``
just defaults the base URL to a local Ollama)."""
from __future__ import annotations

from .base import ChatProvider, EmbeddingProvider, WebSearchProvider

_OPENAI_COMPATIBLE = ("openai", "ollama", "openai-compatible")
_OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434/v1"


def _usage_identity(provider, kind: str, name: str = "", hosting: str = ""):
    """Label ``provider`` for the AI usage record (PLAN_usage_accounting_api.md
    §5.3): who bills for it and whether it is self-hosted. From configuration,
    never guessed from a URL — ``openai-compatible`` says how csai talks to a
    provider, not who bills for it. Defaults: the provider kind as the name, and
    ``self`` for Ollama, ``external`` for everything else."""
    provider.usage_provider = (name or "").strip() or kind
    h = (hosting or "").strip().lower()
    provider.usage_hosting = h if h in ("self", "external") else (
        "self" if kind == "ollama" else "external")
    return provider


def make_embedding_provider(config) -> EmbeddingProvider:
    p = _make_embedding_provider(config)
    kind = (getattr(config, "embedding_provider", "") or "hash").lower()
    return _usage_identity(p, kind, getattr(config, "embedding_provider_name", ""),
                           getattr(config, "embedding_hosting", ""))


def _make_embedding_provider(config) -> EmbeddingProvider:
    name = (getattr(config, "embedding_provider", "") or "hash").lower()
    dim = getattr(config, "embedding_dimension", 1024)
    model = getattr(config, "embedding_model", "") or None
    if name in ("", "hash", "local"):
        from .embeddings import HashEmbeddingProvider
        return HashEmbeddingProvider(dimension=dim)
    if name == "voyage":
        from .embeddings import VoyageEmbeddingProvider
        return VoyageEmbeddingProvider(model=model or "voyage-3", dimension=dim)
    if name in _OPENAI_COMPATIBLE:
        from .embeddings import OpenAIEmbeddingProvider
        base_url = getattr(config, "embedding_base_url", "") or (
            _OLLAMA_DEFAULT_BASE_URL if name == "ollama" else None)
        return OpenAIEmbeddingProvider(
            model=model or "text-embedding-3-small", dimension=dim,
            api_key=getattr(config, "embedding_api_key", "") or None, base_url=base_url,
            send_dimensions=getattr(config, "embedding_send_dimensions", False))
    raise ValueError(f"unknown embedding provider: {name!r}")


def make_chat_provider(config) -> ChatProvider:
    p = _make_chat_provider(config)
    kind = (getattr(config, "chat_provider", "") or "anthropic").lower()
    return _usage_identity(p, kind, getattr(config, "chat_provider_name", ""),
                           getattr(config, "chat_hosting", ""))


def _make_chat_provider(config) -> ChatProvider:
    name = (getattr(config, "chat_provider", "") or "anthropic").lower()
    model = getattr(config, "chat_model", "") or "claude-sonnet-4-6"
    max_tokens = int(getattr(config, "chat_max_tokens", 8192))
    if name == "anthropic":
        from .chat import AnthropicChatProvider
        # An extraction model entry may carry its own key (api_key_env); without
        # one the provider reads ANTHROPIC_API_KEY as before. Not chat_api_key:
        # that falls back to OPENAI_API_KEY, which is never an Anthropic key.
        return AnthropicChatProvider(model=model, max_tokens=max_tokens,
                                     api_key=getattr(config, "anthropic_api_key_override",
                                                     "") or None)
    if name in _OPENAI_COMPATIBLE:
        from .chat import OpenAICompatibleChatProvider
        base_url = getattr(config, "chat_base_url", "") or (
            _OLLAMA_DEFAULT_BASE_URL if name == "ollama" else None)
        return OpenAICompatibleChatProvider(
            model=model, base_url=base_url,
            api_key=getattr(config, "chat_api_key", "") or None, max_tokens=max_tokens,
            stream_usage=bool(getattr(config, "chat_stream_usage", True)),
            json_mode=bool(getattr(config, "chat_json_mode", True)))
    if name in ("echo", "fake"):
        from .chat import EchoChatProvider
        return EchoChatProvider()
    if name in ("echo-tools", "fake-tools"):
        from .chat import ToolEchoChatProvider
        return ToolEchoChatProvider()
    raise ValueError(f"unknown chat provider: {name!r}")


def make_web_search_provider(config) -> WebSearchProvider:
    """Select the chat ``web_search`` backend (WEB_SEARCH_TOOL_PLAN §5). Defaults to
    DuckDuckGo. This only chooses the *backend*; whether the tool is offered to the
    model is gated separately by ``web_search_enabled`` (off by default)."""
    name = (getattr(config, "web_search_provider", "") or "duckduckgo").lower()
    if name in ("duckduckgo", "ddg", "ddgs"):
        from .websearch import DuckDuckGoSearchProvider
        return DuckDuckGoSearchProvider(
            region=getattr(config, "web_region", "wt-wt"),
            safesearch=getattr(config, "web_safesearch", "moderate"),
            timelimit=getattr(config, "web_timelimit", ""),
            timeout_ms=getattr(config, "web_timeout_ms", 4000))
    if name in ("fake", "echo"):
        from .websearch import FakeWebSearchProvider
        return FakeWebSearchProvider()
    if name in ("none", "null", ""):
        from .websearch import NullWebSearchProvider
        return NullWebSearchProvider()
    raise ValueError(f"unknown web search provider: {name!r}")
