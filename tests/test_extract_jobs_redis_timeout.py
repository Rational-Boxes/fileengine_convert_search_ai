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

"""The extraction-job queue on an idle stream (production, 2026-12-30).

redis-py 8 defaults socket_timeout to 5 s, the same as the XREADGROUP block,
so an idle poll raced the server's empty reply and raised TimeoutError. The
read is a generator, so the error escaped mid-step: the retry claim after it
never ran, and the loop logged a traceback and slept on most passes.
"""
from __future__ import annotations

import types

import redis

from convert_search_ai.headless.jobs import (READ_SOCKET_TIMEOUT_S, JobQueue,
                                             JobWorker)


class _IdleRedis:
    """XREADGROUP times out as on an idle stream; XAUTOCLAIM returns one job."""

    def __init__(self):
        self.claimed = 0
        self.acked = []

    def xreadgroup(self, *a, **k):
        raise redis.exceptions.TimeoutError("Timeout reading from socket")

    def xautoclaim(self, *a, **k):
        self.claimed += 1
        return [b"0-0", [(b"1-0", {b"job": b"{}"})]]

    def xack(self, stream, group, msg_id):
        self.acked.append(msg_id)


def _queue(fake):
    cfg = types.SimpleNamespace(redis_host="h", redis_port=6379, redis_password="", redis_db=0)
    return JobQueue(cfg, redis_factory=lambda: fake)


def test_an_idle_read_is_empty_not_an_error():
    assert list(_queue(_IdleRedis()).read("c", block_ms=5000)) == []


def test_an_idle_read_does_not_stop_the_retry_claim():
    fake = _IdleRedis()
    app = types.SimpleNamespace(state=types.SimpleNamespace(
        config=types.SimpleNamespace(extract_job_budget_retry_s=900)))
    worker = JobWorker(app, _queue(fake), runner=object(), consumer="c")
    assert worker.step(block_ms=5000) == 1      # the claimed job was handled
    assert fake.claimed == 1 and fake.acked == ["1-0"]


def test_the_client_reads_with_headroom_over_the_block():
    cfg = types.SimpleNamespace(redis_host="localhost", redis_port=6379,
                                redis_password="", redis_db=0)
    client = JobQueue(cfg)._redis()             # constructing does not connect
    timeout = client.connection_pool.connection_kwargs["socket_timeout"]
    assert timeout == READ_SOCKET_TIMEOUT_S and timeout > 5
