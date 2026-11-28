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

"""AI usage records: one row per model call (PLAN_usage_accounting_api.md §5.3).

The deployment console reads ``public.llm_usage`` to report each tenant's model
tokens, per provider, model and feature, so AI service costs can be passed on.
This module is the whole write side:

* **Attribution** — a context variable carrying ``tenant``, ``feature``,
  ``origin`` and ``request_id``. Entry points (the chat socket, the headless
  routes, the extractor, the indexer, retrieval) set it once with
  :func:`attribute`; no call between them changes. A call made with no
  attribution is still recorded, as tenant ``''`` / feature ``unattributed``, and
  counted — a missing context is a bug, and dropping its tokens would hide it.
* **Model calls** — :func:`model_call` wraps ONE request to a provider. The
  provider feeds it the usage the model reported (input, cached input, output)
  and the characters sent and received. On exit it writes exactly one row whose
  ``outcome`` is ``ok``, ``error`` (an exception, including one raised after
  usage arrived — the provider charged for it) or ``cancelled`` (the consumer
  stopped reading: ``GeneratorExit``). A call the provider reported no usage for
  is written ``metered = false`` with the character counts and ZERO tokens: an
  estimate is never stored as a measurement.
* **The recorder** — a best-effort synchronous insert. A failed insert never
  fails the model call; it is logged and counted
  (``<service>_llm_usage_write_failures_total``), so a lost record is visible.

The same module is copied into discussion_threaded_communication (``SERVICE``
differs), the way ``metrics.py`` is shared verbatim across the estate.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as _dt
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional

# The two lines that differ between the copies of this module.
SERVICE = "csai"
log = logging.getLogger("convert_search_ai.usage_record")

# The fixed list of features. Kept in code, reviewed like data: a new feature
# that spends tokens is added here deliberately.
FEATURES = frozenset({
    "chat",            # the in-app chat (WebSocket)
    "research",        # headless research / report runs
    "extract",         # headless extraction, prompt-set tests, folder-action jobs
    "prompt_builder",  # model calls made while building a prompt set
    "index",           # embedding a document's chunks
    "query",           # embedding a search query
    "comment_index",   # discussion: embedding comments
})
UNATTRIBUTED = "unattributed"
ORIGINS = frozenset({"tenant", "platform"})
OUTCOMES = frozenset({"ok", "error", "cancelled"})

DDL = """
CREATE TABLE IF NOT EXISTS public.llm_usage (
  id                  BIGSERIAL PRIMARY KEY,
  ts                  TIMESTAMPTZ NOT NULL DEFAULT now(),
  service             TEXT        NOT NULL,
  tenant_id           TEXT        NOT NULL,
  feature             TEXT        NOT NULL,
  origin              TEXT        NOT NULL,
  provider            TEXT        NOT NULL,
  model               TEXT        NOT NULL,
  hosting             TEXT        NOT NULL,
  input_tokens        BIGINT      NOT NULL DEFAULT 0,
  cached_input_tokens BIGINT      NOT NULL DEFAULT 0,
  output_tokens       BIGINT      NOT NULL DEFAULT 0,
  metered             BOOLEAN     NOT NULL,
  input_chars         BIGINT      NOT NULL DEFAULT 0,
  output_chars        BIGINT      NOT NULL DEFAULT 0,
  outcome             TEXT        NOT NULL,
  request_id          TEXT);
CREATE INDEX IF NOT EXISTS idx_llm_usage_tenant_ts ON public.llm_usage (tenant_id, ts);
"""

COLUMNS = ("service", "tenant_id", "feature", "origin", "provider", "model", "hosting",
           "input_tokens", "cached_input_tokens", "output_tokens", "metered",
           "input_chars", "output_chars", "outcome", "request_id")

# Fixed advisory-lock key for this table's DDL, so the API and the worker
# starting together cannot deadlock on idempotent-but-concurrent DDL (the
# tenant-provisioning race). Distinct from schema._PROVISION_LOCK_CLASS.
_DDL_LOCK = (0x11A5, 0x0001)


# ------------------------------------------------------------------ counters

class _Counters:
    def __init__(self):
        self._lock = threading.Lock()
        self.write_failures = 0
        self.unattributed = 0
        self.records = 0

    def bump(self, name: str, n: int = 1) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + n)


COUNTERS = _Counters()


def metrics_collector(m) -> None:
    """A ``metrics.render`` collector: the recorder's own health."""
    m.counter(f"{SERVICE}_llm_usage_write_failures_total",
              "AI usage records that could not be written", COUNTERS.write_failures)
    m.counter(f"{SERVICE}_llm_usage_unattributed_total",
              "Model calls recorded with no tenant/feature attribution", COUNTERS.unattributed)
    m.counter(f"{SERVICE}_llm_usage_records_total",
              "AI usage records written", COUNTERS.records)


# ------------------------------------------------------------------ attribution

@dataclass(frozen=True)
class Attribution:
    tenant: str
    feature: str
    origin: str = "tenant"
    request_id: Optional[str] = None


_attr: "contextvars.ContextVar[Optional[Attribution]]" = contextvars.ContextVar(
    "llm_usage_attribution", default=None)


def current_attribution() -> Optional[Attribution]:
    return _attr.get()


@contextlib.contextmanager
def attribute(tenant: Optional[str] = None, feature: Optional[str] = None,
              origin: Optional[str] = None, request_id: Optional[str] = None):
    """Attribute the model calls made inside the block.

    Each argument left ``None`` is inherited from the enclosing attribution, so an
    inner entry point narrows rather than replaces: retrieval inside a chat turn
    sets ``feature="query"`` and keeps the tenant and request id; the indexer
    inside a reconcile sweep sets ``feature="index"`` and keeps
    ``origin="platform"``. With nothing to inherit, origin defaults to ``tenant``.
    """
    outer = _attr.get()
    if feature is not None and feature not in FEATURES:
        raise ValueError(f"unknown usage feature: {feature!r}")
    if origin is not None and origin not in ORIGINS:
        raise ValueError(f"unknown usage origin: {origin!r}")
    new = Attribution(
        tenant=tenant if tenant is not None else (outer.tenant if outer else ""),
        feature=feature if feature is not None else (outer.feature if outer else UNATTRIBUTED),
        origin=origin if origin is not None else (outer.origin if outer else "tenant"),
        request_id=request_id if request_id is not None else (outer.request_id if outer else None))
    token = _attr.set(new)
    try:
        yield new
    finally:
        _attr.reset(token)


# ------------------------------------------------------------------ recorders

class MemoryRecorder:
    """Keeps rows in a list. Tests, and a single dev process with no database."""

    def __init__(self):
        self.rows: List[dict] = []
        self._lock = threading.Lock()

    def write(self, row: dict) -> None:
        with self._lock:
            self.rows.append(dict(row))


class PgRecorder:
    """Inserts into ``public.llm_usage`` over one long-lived autocommit connection,
    reopened after a failure. ``connect`` returns a new psycopg connection."""

    def __init__(self, connect: Callable[[], object]):
        self._connect = connect
        self._conn = None
        self._lock = threading.Lock()

    def _conn_ok(self):
        if self._conn is None or getattr(self._conn, "closed", False):
            self._conn = self._connect()
            try:
                self._conn.autocommit = True
            except Exception:  # noqa: BLE001 - a double without the attribute
                pass
        return self._conn

    def write(self, row: dict) -> None:
        sql = (f"INSERT INTO public.llm_usage ({', '.join(COLUMNS)}) "
               f"VALUES ({', '.join(['%s'] * len(COLUMNS))})")
        with self._lock:
            try:
                with self._conn_ok().cursor() as cur:
                    cur.execute(sql, [row[c] for c in COLUMNS])
            except Exception:
                self._drop()
                raise

    def _drop(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn = None


_recorder = None
_recorder_lock = threading.Lock()
# Another listener for each usage report, e.g. csai's headless per-key daily
# budget (providers.base registers its collect_usage sinks here). Optional, so
# this module stays free of service imports and can be copied verbatim.
_legacy_sink: Optional[Callable[[int, int], None]] = None


def set_usage_listener(fn: Optional[Callable[[int, int], None]]) -> None:
    global _legacy_sink
    _legacy_sink = fn
_warned_unconfigured = False


def configure(recorder) -> None:
    """Install the process's recorder (``None`` to disable writing)."""
    global _recorder
    with _recorder_lock:
        _recorder = recorder


def recorder():
    return _recorder


def write(row: dict) -> None:
    """Write one row, best-effort: never raises."""
    global _warned_unconfigured
    rec = _recorder
    if rec is None:
        if not _warned_unconfigured:
            _warned_unconfigured = True
            log.warning("AI usage recording is not configured in this process; "
                        "model calls are not being recorded")
        return
    try:
        rec.write(row)
        COUNTERS.bump("records")
    except Exception:  # noqa: BLE001 - accounting must never fail a model call
        COUNTERS.bump("write_failures")
        log.exception("could not write an AI usage record (%s/%s, %s)",
                      row.get("provider"), row.get("model"), row.get("feature"))


# ------------------------------------------------------------------ model calls

def _chars(messages: Optional[Iterable] = None, system: Optional[str] = None,
           texts: Optional[Iterable[str]] = None) -> int:
    n = len(system or "")
    for m in messages or ():
        c = m.get("content", "") if isinstance(m, dict) else ""
        if isinstance(c, str):
            n += len(c)
        elif isinstance(c, list):          # content blocks (tool results, Anthropic)
            for b in c:
                if isinstance(b, dict):
                    v = b.get("text") or b.get("content") or ""
                    n += len(v) if isinstance(v, str) else 0
                else:
                    v = getattr(b, "text", "")
                    n += len(v) if isinstance(v, str) else 0
    for t in texts or ():
        n += len(t or "")
    return n


def provider_identity(provider) -> tuple:
    """(provider name, model, hosting) for a provider instance. The factory sets
    ``usage_provider`` and ``usage_hosting`` from configuration; the model is the
    exact id sent to the provider."""
    return (getattr(provider, "usage_provider", "") or "unknown",
            getattr(provider, "model_id", "") or "unknown",
            getattr(provider, "usage_hosting", "") or "external")


class ModelCall:
    """One request to a provider. Feed it what the model reported; exiting the
    :func:`model_call` block writes the row."""

    def __init__(self, provider_name: str, model: str, hosting: str, *, input_chars: int = 0,
                 legacy_sink: bool = True):
        a = _attr.get()
        if a is None:
            COUNTERS.bump("unattributed")
            log.warning("model call with no usage attribution (%s/%s)", provider_name, model)
            a = Attribution(tenant="", feature=UNATTRIBUTED)
        self.attribution = a
        self.provider, self.model, self.hosting = provider_name, model, hosting
        self.input_tokens = self.cached_input_tokens = self.output_tokens = 0
        self.metered = False
        self.input_chars = int(input_chars)
        self.output_chars = 0
        self.cancelled = False
        self.done = False
        self._legacy = legacy_sink

    def usage(self, input_tokens=0, output_tokens=0, cached_input_tokens=0) -> None:
        """Usage the provider reported. May arrive more than once (it is summed)."""
        i, o, c = int(input_tokens or 0), int(output_tokens or 0), int(cached_input_tokens or 0)
        self.input_tokens += i
        self.output_tokens += o
        self.cached_input_tokens += c
        self.metered = True
        if self._legacy and _legacy_sink is not None:
            _legacy_sink(i, o)

    def output(self, text: Optional[str]) -> None:
        if text:
            self.output_chars += len(text)

    def row(self, outcome: str) -> dict:
        a = self.attribution
        return {
            "service": SERVICE, "tenant_id": a.tenant or "", "feature": a.feature,
            "origin": a.origin, "provider": self.provider, "model": self.model,
            "hosting": self.hosting,
            "input_tokens": self.input_tokens if self.metered else 0,
            "cached_input_tokens": self.cached_input_tokens if self.metered else 0,
            "output_tokens": self.output_tokens if self.metered else 0,
            "metered": self.metered, "input_chars": self.input_chars,
            "output_chars": self.output_chars, "outcome": outcome,
            "request_id": a.request_id,
        }

    def finish(self, outcome: str) -> None:
        if self.done:
            return
        self.done = True
        write(self.row(outcome))


@contextlib.contextmanager
def model_call(provider, *, messages=None, system=None, texts=None, on_cancel=None):
    """Wrap one provider request.

    ``on_cancel(call)`` runs when the consumer stops reading, before the row is
    written: the place to read whatever usage the provider has reported so far
    (Anthropic's message snapshot carries input tokens from the first event)."""
    name, model, hosting = provider_identity(provider)
    call = ModelCall(name, model, hosting, input_chars=_chars(messages, system, texts))
    try:
        yield call
    except GeneratorExit:
        if on_cancel is not None:
            try:
                on_cancel(call)
            except Exception:  # noqa: BLE001 - best effort
                pass
        call.finish("cancelled")
        raise
    except BaseException:
        call.finish("error")
        raise
    else:
        call.finish("cancelled" if call.cancelled else "ok")


def record_standalone(input_tokens: int, output_tokens: int, cached_input_tokens: int = 0,
                      *, provider: str = "unknown", model: str = "unknown",
                      hosting: str = "external") -> None:
    """A usage report made outside any :func:`model_call` (a provider that only
    calls ``report_usage``). Recorded as its own call rather than dropped."""
    call = ModelCall(provider, model, hosting, legacy_sink=False)
    call.input_tokens, call.output_tokens = int(input_tokens or 0), int(output_tokens or 0)
    call.cached_input_tokens = int(cached_input_tokens or 0)
    call.metered = True
    call.finish("ok")


# ------------------------------------------------------------------ schema + retention

def ensure_schema(conn) -> None:
    """Create the table and index if absent. Serialised by an advisory lock held
    for the transaction, so concurrent starts cannot deadlock. ``conn`` must not
    be autocommit."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", _DDL_LOCK)
        cur.execute(DDL)
    conn.commit()


def purge(conn, months: int, *, now: Optional[_dt.datetime] = None) -> int:
    """Delete rows older than ``months`` calendar months. Returns rows removed."""
    if months <= 0:
        return 0
    now = now or _dt.datetime.now(_dt.timezone.utc)
    y, m = now.year, now.month - months
    while m <= 0:
        m += 12
        y -= 1
    cutoff = now.replace(year=y, month=m, day=1, hour=0, minute=0, second=0, microsecond=0)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM public.llm_usage WHERE ts < %s", (cutoff,))
        n = cur.rowcount or 0
    conn.commit()
    return n


def start_retention(connect: Callable[[], object], months: int,
                    interval_s: float = 86400.0) -> Optional[threading.Thread]:
    """Run :func:`purge` now and then daily, in a daemon thread. The cutoff is a
    calendar-month boundary, so a daily check removes each month once."""
    if months <= 0:
        return None

    def loop():
        while True:
            try:
                conn = connect()
                try:
                    n = purge(conn, months)
                    if n:
                        log.info("llm_usage retention: removed %d rows older than %d months",
                                 n, months)
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001
                log.exception("llm_usage retention pass failed")
            time.sleep(interval_s)

    t = threading.Thread(target=loop, name="llm-usage-retention", daemon=True)
    t.start()
    return t


def install(config, *, retention: bool = False) -> bool:
    """Wire recording for this process from ``config``: create the table and
    install the Postgres recorder. Returns False (recording disabled, loudly) when
    the database cannot be reached at startup; the service still starts."""
    if not getattr(config, "llm_usage_enabled", True):
        log.warning("AI usage recording is DISABLED (CSAI_LLM_USAGE_ENABLED=0)")
        configure(None)
        return False
    from . import db

    def connect():
        return db.connect(config)

    try:
        conn = connect()
        try:
            ensure_schema(conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        log.exception("AI usage recording unavailable: could not create public.llm_usage")
        configure(None)
        return False
    configure(PgRecorder(connect))
    if retention:
        start_retention(connect, int(getattr(config, "llm_usage_retention_months", 25)))
    return True
