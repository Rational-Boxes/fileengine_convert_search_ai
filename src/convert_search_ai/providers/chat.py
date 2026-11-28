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

"""Chat provider implementations (lazy external imports)."""
from __future__ import annotations

import importlib
import json
import os
from typing import Iterator, List, Optional

from ..usage_record import model_call
from .base import ChatProvider


# Token semantics in the usage record, the same for every provider:
#   input_tokens        = ALL input tokens the request was charged for, cached included
#   cached_input_tokens = the part of input_tokens served from the provider's cache
#   output_tokens       = generated tokens
# OpenAI-compatible APIs already count cached tokens inside prompt_tokens
# (prompt_tokens_details.cached_tokens is a subset). Anthropic reports them apart
# (input_tokens excludes cache reads and writes), so they are added back here.

def _anthropic_usage(call, usage) -> None:
    if usage is None:
        return
    base = getattr(usage, "input_tokens", 0) or 0
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    call.usage(base + read + write, getattr(usage, "output_tokens", 0) or 0, read)


def _anthropic_final(call, message) -> None:
    _anthropic_usage(call, getattr(message, "usage", None))


def _anthropic_snapshot(call, stream) -> None:
    """A stream the consumer stopped reading: Anthropic's message snapshot has the
    input tokens from the first event and the output so far."""
    try:
        snap = getattr(stream, "current_message_snapshot", None)
    except Exception:  # noqa: BLE001 - no snapshot yet
        snap = None
    _anthropic_usage(call, getattr(snap, "usage", None))


def _openai_usage(call, usage) -> None:
    if usage is None:
        return
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", 0) if details is not None else 0) or 0
    call.usage(getattr(usage, "prompt_tokens", 0) or 0,
               getattr(usage, "completion_tokens", 0) or 0, cached)


def _import(module: str, extra: str, *, is_default: bool = False):
    """Import a provider SDK with an actionable error if it's not installed."""
    try:
        return importlib.import_module(module)
    except ImportError as e:
        msg = (f"chat provider needs the {module!r} package — "
               f"pip install 'convert-search-ai[{extra}]'.")
        if is_default:
            msg += (" Note: this is the DEFAULT provider, so you may be hitting it "
                    "because your .env wasn't loaded (CSAI_CHAT_PROVIDER unset). "
                    "Launch via `convert-search-ai` or app:create_app, and set "
                    "CSAI_CHAT_PROVIDER (e.g. openai-compatible for DeepInfra).")
        raise RuntimeError(msg) from e


def _last_user(messages: List[dict]) -> str:
    for m in reversed(messages or []):
        if m.get("role") == "user":
            c = m.get("content", "")
            return c if isinstance(c, str) else ""
    return ""


class AnthropicChatProvider(ChatProvider):
    """Claude (Anthropic) — the ecosystem default and reference implementation."""

    supports_tools = True

    def __init__(self, model: str = "claude-sonnet-4-6", api_key: str | None = None,
                 max_tokens: int = 1024):
        self.model_id = model
        self.max_tokens = max_tokens
        self._key = api_key or os.environ.get("ANTHROPIC_API_KEY")

    def stream(self, messages: List[dict], *, system: Optional[str] = None) -> Iterator[str]:
        anthropic = _import('anthropic', 'anthropic', is_default=True)
        client = anthropic.Anthropic(api_key=self._key)
        kwargs = dict(model=self.model_id, max_tokens=self.max_tokens, messages=messages)
        if system:
            kwargs["system"] = system
        with model_call(self, messages=messages, system=system) as call:
            with client.messages.stream(**kwargs) as stream:
                try:
                    for text in stream.text_stream:
                        call.output(text)
                        yield text
                except GeneratorExit:
                    _anthropic_snapshot(call, stream)
                    raise
                _anthropic_final(call, stream.get_final_message())

    def complete_json(self, messages: List[dict], *, system: Optional[str] = None) -> str:
        anthropic = _import('anthropic', 'anthropic', is_default=True)
        client = anthropic.Anthropic(api_key=self._key)
        kwargs = dict(model=self.model_id, max_tokens=self.max_tokens, messages=messages)
        if system:
            kwargs["system"] = system
        with model_call(self, messages=messages, system=system) as call:
            msg = client.messages.create(**kwargs)
            _anthropic_final(call, msg)
            text = "".join(getattr(b, "text", "") for b in msg.content)
            call.output(text)
        return text

    def run_tools(self, messages, *, system=None, tools=None, execute=None,
                  max_iterations=4) -> Iterator[dict]:
        anthropic = _import('anthropic', 'anthropic', is_default=True)
        client = anthropic.Anthropic(api_key=self._key)
        anth_tools = [{"name": t["name"], "description": t["description"],
                       "input_schema": t["schema"]} for t in (tools or [])]
        msgs = list(messages)
        for _ in range(max(1, max_iterations)):
            kwargs = dict(model=self.model_id, max_tokens=self.max_tokens,
                          messages=msgs, tools=anth_tools)
            if system:
                kwargs["system"] = system
            with model_call(self, messages=msgs, system=system) as call:
                with client.messages.stream(**kwargs) as stream:
                    try:
                        for text in stream.text_stream:
                            call.output(text)
                            yield {"type": "text", "text": text}
                    except GeneratorExit:
                        _anthropic_snapshot(call, stream)
                        raise
                    final = stream.get_final_message()
                _anthropic_final(call, final)
            tool_uses = [b for b in final.content if getattr(b, "type", None) == "tool_use"]
            if not tool_uses:
                return
            msgs.append({"role": "assistant", "content": final.content})
            results = []
            for tu in tool_uses:
                yield {"type": "tool_call", "name": tu.name, "args": tu.input}
                text = execute(tu.name, tu.input) if execute else ""
                yield {"type": "tool_result", "name": tu.name}
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": text})
            msgs.append({"role": "user", "content": results})
        # Iterations exhausted — force a final, tool-free answer.
        kwargs = dict(model=self.model_id, max_tokens=self.max_tokens, messages=msgs)
        if system:
            kwargs["system"] = system
        with model_call(self, messages=msgs, system=system) as call:
            with client.messages.stream(**kwargs) as stream:
                try:
                    for text in stream.text_stream:
                        call.output(text)
                        yield {"type": "text", "text": text}
                except GeneratorExit:
                    _anthropic_snapshot(call, stream)
                    raise
                _anthropic_final(call, stream.get_final_message())


class OpenAICompatibleChatProvider(ChatProvider):
    """Any OpenAI-compatible chat endpoint — OpenAI, **Ollama**, vLLM, LM Studio,
    etc. — selected by ``base_url``. Requires the ``openai`` SDK (the client for
    all such endpoints). The system prompt is sent as a leading system message."""

    supports_tools = True

    def __init__(self, model: str, base_url: str | None = None, api_key: str | None = None,
                 max_tokens: int = 1024, stream_usage: bool = True, json_mode: bool = True):
        self.model_id = model
        self.base_url = base_url or None
        self.max_tokens = max_tokens
        # Ask streams to end with a usage chunk (stream_options.include_usage) —
        # the headless token budget depends on it. Off for a server that rejects
        # the option (CSAI_CHAT_STREAM_USAGE=0).
        self.stream_usage = stream_usage
        # response_format {"type": "json_object"} for complete_json; off for a
        # server that rejects it (CSAI_CHAT_JSON_MODE=0).
        self.json_mode = json_mode
        # Many local servers ignore the key but the SDK requires a non-empty one.
        self._key = api_key or os.environ.get("OPENAI_API_KEY") or "not-needed"

    def _client(self):
        OpenAI = _import('openai', 'openai').OpenAI
        return OpenAI(api_key=self._key, base_url=self.base_url)

    def stream(self, messages: List[dict], *, system: Optional[str] = None) -> Iterator[str]:
        client = self._client()
        msgs = ([{"role": "system", "content": system}] if system else []) + list(messages)
        with model_call(self, messages=msgs) as call:
            completion = client.chat.completions.create(
                model=self.model_id, messages=msgs, max_tokens=self.max_tokens, stream=True,
                **self._usage_opt())
            usage = _LastUsage(call)
            try:
                for chunk in completion:
                    usage.see(getattr(chunk, "usage", None))
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta.content
                    if delta:
                        call.output(delta)
                        yield delta
            finally:
                # Report the usage chunk (or the last one seen, if the consumer
                # stopped early). A consumer that stops reading (a headless client
                # went away) closes the generator; close the HTTP stream too, or
                # the provider keeps generating — and billing — to the end.
                usage.report()
                _close(completion)

    def _usage_opt(self) -> dict:
        return {"stream_options": {"include_usage": True}} if self.stream_usage else {}

    def complete_json(self, messages: List[dict], *, system: Optional[str] = None) -> str:
        client = self._client()
        msgs = ([{"role": "system", "content": system}] if system else []) + list(messages)
        kwargs = dict(model=self.model_id, messages=msgs, max_tokens=self.max_tokens)
        if self.json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        with model_call(self, messages=msgs) as call:
            resp = client.chat.completions.create(**kwargs)
            _openai_usage(call, getattr(resp, "usage", None))
            text = (resp.choices[0].message.content or "") if resp.choices else ""
            call.output(text)
        return text

    def run_tools(self, messages, *, system=None, tools=None, execute=None,
                  max_iterations=4) -> Iterator[dict]:
        client = self._client()
        oa_tools = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["schema"]}}
            for t in (tools or [])]
        msgs = ([{"role": "system", "content": system}] if system else []) + list(messages)
        for _ in range(max(1, max_iterations)):
            text_acc, calls = "", {}  # tc.index -> {id, name, args}
            with model_call(self, messages=msgs) as call:
                completion = client.chat.completions.create(
                    model=self.model_id, messages=msgs, tools=oa_tools,
                    max_tokens=self.max_tokens, stream=True, **self._usage_opt())
                usage = _LastUsage(call)
                try:
                    for chunk in _closing(completion):
                        usage.see(getattr(chunk, "usage", None))
                        if not chunk.choices:
                            continue
                        delta = chunk.choices[0].delta
                        if getattr(delta, "content", None):
                            text_acc += delta.content
                            call.output(delta.content)
                            yield {"type": "text", "text": delta.content}
                        for tc in (getattr(delta, "tool_calls", None) or []):
                            slot = calls.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                            if tc.id:
                                slot["id"] = tc.id
                            if tc.function and tc.function.name:
                                slot["name"] = tc.function.name
                            if tc.function and tc.function.arguments:
                                slot["args"] += tc.function.arguments
                                call.output(tc.function.arguments)
                finally:
                    usage.report()
            if not calls:
                return
            msgs.append({"role": "assistant", "content": text_acc or None, "tool_calls": [
                {"id": s["id"], "type": "function",
                 "function": {"name": s["name"], "arguments": s["args"]}}
                for s in calls.values()]})
            for s in calls.values():
                try:
                    args = json.loads(s["args"] or "{}")
                except ValueError:
                    args = {}
                yield {"type": "tool_call", "name": s["name"], "args": args}
                text = execute(s["name"], args) if execute else ""
                yield {"type": "tool_result", "name": s["name"]}
                msgs.append({"role": "tool", "tool_call_id": s["id"], "content": text})
        # Iterations exhausted — force a final, tool-free answer.
        with model_call(self, messages=msgs) as call:
            completion = client.chat.completions.create(
                model=self.model_id, messages=msgs, max_tokens=self.max_tokens, stream=True,
                **self._usage_opt())
            usage = _LastUsage(call)
            try:
                for chunk in _closing(completion):
                    usage.see(getattr(chunk, "usage", None))
                    if chunk.choices and getattr(chunk.choices[0].delta, "content", None):
                        call.output(chunk.choices[0].delta.content)
                        yield {"type": "text", "text": chunk.choices[0].delta.content}
            finally:
                usage.report()


class _LastUsage:
    """The usage of a streamed OpenAI-compatible completion. With
    ``include_usage`` the server sends it once, in a final chunk; a server that
    repeats it cumulatively on every chunk would be over-counted by summing, so
    only the LAST one seen is reported, once."""

    def __init__(self, call):
        self.call, self.last, self.done = call, None, False

    def see(self, usage) -> None:
        if usage is not None:
            self.last = usage

    def report(self) -> None:
        if not self.done:
            self.done = True
            _openai_usage(self.call, self.last)


def _close(completion) -> None:
    close = getattr(completion, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _closing(completion):
    """Iterate a streamed completion, closing it if the consumer stops early."""
    try:
        yield from completion
    finally:
        _close(completion)


class EchoChatProvider(ChatProvider):
    """Offline dev/test chat: deterministic, no external calls. Echoes the last
    user message and notes whether retrieved context was supplied. No tools."""

    model_id = "echo"

    def stream(self, messages: List[dict], *, system: Optional[str] = None) -> Iterator[str]:
        last = _last_user(messages)
        has_ctx = bool(system and "context" in system.lower())
        yield f"[echo{' +context' if has_ctx else ''}] {last}"


class ToolEchoChatProvider(ChatProvider):
    """Offline, deterministic, **tool-using** chat for dev/tests. If a ``web_search``
    tool is offered, it calls it once with the last user message, then answers —
    exercising the whole ``run_tools`` loop without a real model or network."""

    model_id = "echo-tools"
    supports_tools = True

    def stream(self, messages: List[dict], *, system: Optional[str] = None) -> Iterator[str]:
        yield f"[echo-tools] {_last_user(messages)}"

    def run_tools(self, messages, *, system=None, tools=None, execute=None,
                  max_iterations=4) -> Iterator[dict]:
        last = _last_user(messages)
        names = [t["name"] for t in (tools or [])]
        if execute and "web_search" in names:
            yield {"type": "text", "text": "Searching the web. "}
            args = {"query": last}
            yield {"type": "tool_call", "name": "web_search", "args": args}
            execute("web_search", args)
            yield {"type": "tool_result", "name": "web_search"}
            yield {"type": "text", "text": f"[echo-tools+web] {last}"}
        else:
            yield {"type": "text", "text": f"[echo-tools] {last}"}
