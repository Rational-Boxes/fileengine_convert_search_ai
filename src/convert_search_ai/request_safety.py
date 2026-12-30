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

"""Keep hostile-but-parseable JSON bodies a 4xx, never a 500.

Two holes, both app-wide rather than per route:

* FastAPI's default 422 handler echoes the offending ``input`` (and ``ctx``)
  back to the caller. Python's json module accepts ``NaN``, ``Infinity`` and
  ``1e400`` (-> inf), and nesting several hundred levels deep; none of those can
  be written back out by ``JSONResponse`` (``allow_nan=False``, recursion), so
  the refusal itself crashed and the caller got a 500 instead of the 422.
  :func:`validation_error_handler` returns the same ``{"detail": [...]}`` shape
  with every echoed value made JSON-safe.

* A ``"\\ud800"`` escape decodes to a lone surrogate: a str Python holds happily
  but that cannot be encoded as UTF-8. It was accepted, then failed later (the
  response body, a hash, an SSE frame) as a 500. :class:`LoneSurrogateGuard`
  refuses such a JSON body up front with the 422 ``json_invalid`` error FastAPI
  gives any other undecodable JSON. Surrogate PAIRS (``"\\ud83d\\ude00"``) decode
  to one real character and are unaffected."""
from __future__ import annotations

import json
import re
from typing import Any

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

#: Longest repr of an echoed value; the caller sent it, a prefix is enough.
_ECHO_MAX = 200

_LONE = re.compile("[\ud800-\udfff]")
#: Cheap pre-filter on the raw bytes: only a body with a \uD8xx..\uDFxx escape
#: can decode to a surrogate (raw UTF-8 cannot encode one).
_SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F]")


def _safe(value: Any) -> Any:
    """``value`` if it serialises as strict JSON (short), else a truncated repr."""
    try:
        text = json.dumps(value, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        text = None
    else:
        if len(text) <= _ECHO_MAX:
            return value
    try:
        r = repr(value)                 # repr escapes lone surrogates as text
    except RecursionError:
        return "<too deeply nested to show>"
    return r if len(r) <= _ECHO_MAX else r[:_ECHO_MAX] + "..."


def json_safe_errors(errors) -> list:
    out = []
    for err in errors:
        e = dict(err)
        if "input" in e:
            e["input"] = _safe(e["input"])
        if isinstance(e.get("ctx"), dict):
            e["ctx"] = {str(k): _safe(v) for k, v in e["ctx"].items()}
        elif "ctx" in e:
            e["ctx"] = _safe(e["ctx"])
        e["loc"] = [x if isinstance(x, (str, int)) else str(x) for x in e.get("loc", ())]
        for k in ("msg", "type"):
            if k in e:
                e[k] = _LONE.sub("�", str(e[k]))
        out.append(e)
    return out


async def validation_error_handler(request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"detail": json_safe_errors(exc.errors())})


def has_lone_surrogate(obj: Any) -> bool:
    """Iterative walk (a recursive one would itself overflow on deep nesting)."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if _LONE.search(cur):
                return True
        elif isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return False


def _is_json(headers) -> bool:
    for k, v in headers:
        if k == b"content-type":
            ct = v.split(b";", 1)[0].strip().lower()
            return ct == b"application/json" or ct.endswith(b"+json")
    return False


class LoneSurrogateGuard:
    """Pure ASGI middleware: refuse a JSON body that decodes to a lone surrogate.

    Only ``application/json`` / ``+json`` bodies are buffered, which FastAPI
    buffers whole anyway; uploads and other content types stream through
    untouched. A body that is not valid JSON is passed on as-is so the route
    reports it exactly as before."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _is_json(scope.get("headers") or ()):
            return await self.app(scope, receive, send)
        chunks, more = [], True
        while more:
            message = await receive()
            if message["type"] != "http.request":       # disconnect: hand it on
                return await self.app(scope, _replay([message], receive), send)
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        if _SURROGATE_ESCAPE.search(body):
            try:
                bad = has_lone_surrogate(json.loads(body))
            except Exception:       # not JSON / too deep: the route's own error applies
                bad = False
            if bad:
                resp = JSONResponse(status_code=422, content={"detail": [{
                    "type": "json_invalid", "loc": ["body"],
                    "msg": "JSON string contains a lone surrogate escape (\\ud800-\\udfff), "
                           "which is not valid Unicode text",
                    "input": {}}]})
                return await resp(scope, receive, send)
        replay = [{"type": "http.request", "body": body, "more_body": False}]
        return await self.app(scope, _replay(replay, receive), send)


def _replay(messages, receive):
    pending = list(messages)

    async def _receive():
        if pending:
            return pending.pop(0)
        return await receive()
    return _receive


def install(app) -> None:
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_middleware(LoneSurrogateGuard)
