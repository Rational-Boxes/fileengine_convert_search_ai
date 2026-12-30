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

"""Postgres access for convert_search_ai — per-tenant schema isolation.

Each tenant's data lives in its own ``tenant_<tenant>`` schema (see schema.py),
mirroring the core. Connections set ``search_path`` to the tenant's schema so the
service's queries are unqualified and naturally scoped to one tenant — the schema
is the tenant boundary.

``psycopg`` is imported lazily so the package imports without it (it is an M1+
runtime dependency; M0 only defines the layer)."""
from __future__ import annotations

import threading

from typing import Optional

from .config import Config
from .failover import CircuitBreaker, DegradedReadOnly
from .schema import ensure_tenant_schema, schema_name

# Process-wide breaker tracking the master's availability (REPLICATION_FAILOVER.md).
_breaker: Optional[CircuitBreaker] = None


def pg_safe_text(text):
    """``text`` with NUL characters removed, or ``text`` unchanged when there are
    none (and ``None`` passed straight through).

    Postgres text columns cannot hold 0x00 — psycopg raises
    ``DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes`` — and
    there is no encoding in which a NUL is meaningful *extracted text*. It arrives
    because extraction decodes unknown bytes with ``errors="replace"``: a file
    stored in a wide or mislabelled encoding decodes to text sprinkled with them.

    Measured on production during a re-conversion pass: 52 files (PHP fixtures
    named `from.<encoding>.php`) failed to store for this reason, each one
    recorded as a failed conversion with a Postgres error in the detail — a file
    the service could otherwise index perfectly well, lost to one byte.

    Dropping the NULs rather than rejecting the document is the right trade: what
    remains is the text, and the alternative is no text at all."""
    if text is None or "\x00" not in text:
        return text
    return text.replace("\x00", "")


def _get_breaker(config: Config) -> CircuitBreaker:
    global _breaker
    if _breaker is None:
        _breaker = CircuitBreaker(cooldown_s=getattr(config, "failover_cooldown_s", 30))
    return _breaker


def connect(config: Config, readonly: bool = False):
    """Open a psycopg connection to this service's database.

    With no replica configured this connects to the master (unchanged behavior).
    When a replica is configured, the master is the primary for reads + writes;
    if it is unreachable, **reads** fall back to the read-only replica and
    **writes** raise :class:`DegradedReadOnly`. A lazy circuit-breaker re-probes
    the master after a cooldown."""
    import psycopg

    if not getattr(config, "pg_replica_enabled", False):
        return psycopg.connect(config.pg_dsn)

    breaker = _get_breaker(config)
    op_error = getattr(psycopg, "OperationalError", Exception)

    if not readonly:  # WRITE — master only
        if not breaker.should_try_primary():
            raise DegradedReadOnly(
                "primary database unavailable — service is in read-only fallback mode"
            )
        try:
            conn = psycopg.connect(config.pg_dsn)
            breaker.reset()
            return conn
        except op_error as e:
            breaker.trip()
            raise DegradedReadOnly(
                "primary database unavailable — service is in read-only fallback mode"
            ) from e

    # READ — master when available, else the read-only replica.
    if breaker.should_try_primary():
        try:
            conn = psycopg.connect(config.pg_dsn)
            breaker.reset()
            return conn
        except op_error:
            breaker.trip()
    return psycopg.connect(config.pg_replica_dsn)


def provision_tenant(config: Config, tenant: str) -> str:
    """Ensure the tenant's schema + tables exist (idempotent). Call on tenant
    onboarding or first event for a tenant. Returns the schema name."""
    conn = connect(config)
    try:
        return ensure_tenant_schema(conn, tenant, config.embedding_dimension)
    finally:
        conn.close()


# Tenants whose schema has been ensured in this process. Lets read paths bootstrap
# a never-ingested tenant (no UndefinedTable / 500) without re-running the
# idempotent DDL on every single connection.
#
# That second half was not actually true until the lock below arrived: the test
# was `provision or tenant not in _provisioned`, so any caller passing
# provision=True re-ran the DDL regardless of the memo. And because the check is
# check-then-act, concurrent requests passed it together and ran the same
# CREATE/ALTER statements in separate transactions — which Postgres resolves by
# killing one with DeadlockDetected, seen as an intermittent 500 on a read that
# changes no schema. Diagnosed in discussion_threaded_communication, which
# carries this file nearly verbatim.
_provisioned: set[str] = set()
_provision_lock = threading.Lock()


def connect_for_tenant(config: Config, tenant: str, provision: bool = False, readonly: bool = False):
    """A connection whose ``search_path`` is the tenant's schema (then ``public``
    for the extensions). The schema is ensured once per tenant per process, so
    reads never hit a missing table on a tenant that hasn't been ingested yet.

    ``provision=True`` marks a caller that *requires* the tables rather than
    merely reading them; it no longer forces the DDL to re-run (see above).

    ``readonly=True`` routes reads to the replica during a master outage and **skips
    schema DDL** — a read-only standby can't run it, and replication keeps the schema
    in sync."""
    name = schema_name(tenant)          # refuses an unusable name before connecting
    conn = connect(config, readonly=readonly)
    if not readonly and tenant not in _provisioned:
        with _provision_lock:
            if tenant not in _provisioned:   # another thread may have just done it
                ensure_tenant_schema(conn, tenant, config.embedding_dimension)
                _provisioned.add(tenant)
    with conn.cursor() as cur:
        cur.execute(f'SET search_path TO "{name}", public')
        timeout = int(getattr(config, "db_statement_timeout_ms", 0) or 0)
        if timeout > 0:
            # SET does not accept bound params; timeout is an int, so inline it.
            cur.execute(f"SET statement_timeout = {timeout}")
    conn.commit()
    return conn
