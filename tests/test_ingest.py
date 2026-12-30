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

"""Unit tests for the ingest worker's event→action mapping (fakes)."""
from conftest import live_db
from convert_search_ai.config import Config
from convert_search_ai.ingest import Ingestor
from fakes import FakeStore


class RecordingPipeline:
    def __init__(self):
        self.converted = []

    def convert(self, uid, tenant, max_bytes=None):
        self.converted.append((uid, tenant))
        from convert_search_ai.pipeline import ConvertOutcome
        return ConvertOutcome(uid, "converted", [])


class FakeSource:
    def __init__(self, batch):
        self.batch = list(batch)
        self.acked = []
        self.pending = []   # delivered-but-unacked (the consumer's PEL)

    def read(self, count=32, block_ms=5000):
        b, self.batch = self.batch, []
        self.pending.extend(b)   # delivered -> pending until acked
        return b

    def read_pending(self, count=32):
        return list(self.pending)

    def ack(self, ids):
        self.acked.extend(ids)
        self.pending = [(mid, ev) for (mid, ev) in self.pending if mid not in ids]

    def ensure_group(self):
        pass


class RecordingEmitter:
    def __init__(self):
        self.emitted = []

    def emit_conversion(self, event, outcome):
        self.emitted.append((event.get("file_uid"), outcome.status))


def _ingestor(batch=None):
    """Hermetic: tenant provisioning is pre-marked done and the conversion
    events are captured. (Hardening: these tests used to provision schemas
    "default"/"t2" in whatever CSAI_PG_* named — the shared dev DB — and so were
    gated @live_db; and test_run_once_acks_every_message passed with the DB DOWN
    only because the provisioning error was swallowed and the event acked.)"""
    pipe = RecordingPipeline()
    store = FakeStore()
    src = FakeSource(batch or [])
    ing = Ingestor(Config(), pipe, store, src, emitter=RecordingEmitter())
    ing._provisioned.update({"default", "t2"})
    return ing, pipe, store, src


def test_file_created_and_updated_trigger_convert():
    ing, pipe, _, _ = _ingestor()
    ing.handle({"type": "file.created", "file_uid": "a", "tenant": "default"})
    ing.handle({"type": "file.updated", "file_uid": "b", "tenant": "t2"})
    assert pipe.converted == [("a", "default"), ("b", "t2")]
    assert ing.emitter.emitted == [("a", "converted"), ("b", "converted")]


def test_rendition_events_are_ignored():
    ing, pipe, _, _ = _ingestor()
    ing.handle({"type": "file.created", "file_uid": "r", "tenant": "default", "is_rendition": True})
    assert pipe.converted == []


def test_delete_drops_document_rows():
    ing, pipe, store, _ = _ingestor()
    ing.handle({"type": "file.deleted", "file_uid": "x", "tenant": "default"})
    assert store.deleted == [("default", "x")]
    assert pipe.converted == []


def test_dir_and_governance_events_ignored_by_conversion():
    ing, pipe, store, _ = _ingestor()
    for t in ("dir.created", "dir.deleted", "acl.changed", "role.assigned"):
        ing.handle({"type": t, "file_uid": "z", "tenant": "default"})
    assert pipe.converted == [] and store.deleted == []


def test_run_once_acks_every_message():
    batch = [("1-0", {"type": "file.created", "file_uid": "a", "tenant": "default"}),
             ("2-0", {"type": "file.deleted", "file_uid": "b", "tenant": "default"})]
    ing, pipe, store, src = _ingestor(batch)
    n = ing.run_once()
    assert n == 2
    assert src.acked == ["1-0", "2-0"]
    # ...and both were actually HANDLED, not acked after an error.
    assert pipe.converted == [("a", "default")]
    assert store.deleted == [("default", "b")]


def test_bad_event_is_acked_and_does_not_stall():
    # An event that makes handle raise must still be acked (idempotent + reconcile backstop).
    class Boom(RecordingPipeline):
        def convert(self, uid, tenant, max_bytes=None):
            raise RuntimeError("boom")

    src = FakeSource([("9-0", {"type": "file.created", "file_uid": "a", "tenant": "default"})])
    ing = Ingestor(Config(), Boom(), FakeStore(), src)
    ing._provisioned.add("default")
    assert ing.run_once() == 1
    assert src.acked == ["9-0"]


def test_read_only_failover_pauses_polls_and_recovers():
    """When the core is read-only (WriteUnavailableError), the worker leaves the
    event un-acked, sleeps, and retries from the pending list until it recovers —
    never dropping it."""
    from convert_search_ai._client import WriteUnavailableError
    from convert_search_ai.pipeline import ConvertOutcome

    class Flaky:
        def __init__(self):
            self.calls = 0

        def convert(self, uid, tenant, max_bytes=None):
            self.calls += 1
            if self.calls <= 2:          # core read-only for the first two tries
                raise WriteUnavailableError("read-only mode", operation="put", uid=uid)
            return ConvertOutcome(uid, "converted", [])

    src = FakeSource([("5-0", {"type": "file.created", "file_uid": "a", "tenant": "default"})])
    ing = Ingestor(Config(), Flaky(), FakeStore(), src)
    ing._provisioned.add("default")      # skip DB provisioning in this unit test
    sleeps: list = []
    ing._sleep = lambda s: sleeps.append(s)

    # 1st pass: new event, write rejected -> degraded, un-acked, slept once.
    assert ing.run_once() == 0
    assert ing.degraded is True
    assert src.acked == []
    assert len(sleeps) == 1

    # 2nd pass: still read-only -> retries the *pending* event, slept again, still un-acked.
    assert ing.run_once() == 0
    assert ing.degraded is True
    assert src.acked == []
    assert len(sleeps) == 2

    # 3rd pass: primary recovered -> pending event converts and is finally acked.
    assert ing.run_once() == 1
    assert src.acked == ["5-0"]

    # 4th pass: pending drained -> degraded cleared, back to normal reads.
    assert ing.run_once() == 0
    assert ing.degraded is False
    # The event was processed exactly once successfully (idempotent retries before).
    assert ing.pipeline.calls == 3


# --- PEL recovery on startup ------------------------------------------------
#
# XREADGROUP ">" returns only entries never delivered to the group, so anything
# in flight when the worker stopped is invisible to run_once and stays pending
# forever. read_pending existed but only the read-only sleep/poll mode used it,
# so an ordinary restart mid-conversion stranded events permanently.

class _PendingSource:
    """A source with entries sitting in this consumer's PEL."""

    def __init__(self, pending, new=None, fail_pending=False):
        self._pending = list(pending)
        self._new = list(new or [])
        self.fail_pending = fail_pending
        self.acked = []
        self.grouped = False

    def ensure_group(self):
        self.grouped = True

    def read_pending(self, count=32):
        if self.fail_pending:
            raise RuntimeError("redis unavailable")
        batch, self._pending = self._pending[:count], self._pending[count:]
        return batch

    def read(self, count=32, block_ms=5000):
        batch, self._new = self._new[:count], []
        return batch

    def ack(self, ids):
        self.acked.extend(ids)


def _ingestor_with(source, max_bytes=0):
    from convert_search_ai.ingest import Ingestor
    ing = Ingestor.__new__(Ingestor)
    ing.source = source
    # drain_pending reads the size limit off the config and passes it to handle:
    # the replay is a startup path, and an un-acked entry is often un-acked
    # BECAUSE a large document killed the worker mid-conversion.
    ing.config = type("C", (), {"reconcile_max_bytes": max_bytes})()
    ing.handled = []
    ing.limits = []
    def _handle(ev, max_bytes=None):
        ing.handled.append(ev)
        ing.limits.append(max_bytes)
    ing.handle = _handle
    return ing


def test_startup_recovers_events_stranded_by_a_restart():
    src = _PendingSource(pending=[("1-0", {"file_uid": "a"}), ("2-0", {"file_uid": "b"})])
    ing = _ingestor_with(src)

    assert ing.drain_pending() == 2
    assert [e["file_uid"] for e in ing.handled] == ["a", "b"]
    assert src.acked == ["1-0", "2-0"]          # and they leave the PEL


def test_the_replay_carries_the_size_limit():
    """An entry is pending because the worker stopped mid-conversion — which is
    what a large document killing it looks like. Replaying it unguarded on every
    start is a loop that runs before the sweep and never reaches it."""
    src = _PendingSource(pending=[("1-0", {"file_uid": "a"})])
    ing = _ingestor_with(src, max_bytes=12 * 1024 * 1024)

    ing.drain_pending()

    assert ing.limits == [12 * 1024 * 1024]


def test_a_poison_pending_entry_is_acked_rather_than_replayed_forever():
    src = _PendingSource(pending=[("1-0", {"file_uid": "bad"})])
    ing = _ingestor_with(src)

    def boom(_ev):
        raise RuntimeError("cannot parse")

    ing.handle = boom
    assert ing.drain_pending() == 1
    assert src.acked == ["1-0"]


def test_recovery_failure_never_stops_the_worker_starting():
    """New events matter more than old ones: a Redis hiccup during recovery must
    not keep the worker down."""
    src = _PendingSource(pending=[], fail_pending=True)
    ing = _ingestor_with(src)
    ing.run_once = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt)
    ing.config = type("C", (), {"events_stream": "s", "events_group": "g"})()

    try:
        ing.run_forever()
    except KeyboardInterrupt:
        pass
    assert src.grouped is True                  # got past recovery to the loop
