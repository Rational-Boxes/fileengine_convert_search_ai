"""AI usage record (PLAN_usage_accounting_api.md §5.3, §8 "AI usage").

One row per model call, in public.llm_usage, with the provider, exact model and
hosting; input, cached input and output tokens kept apart; cancelled and failed
calls recorded with their outcome; an unmetered call recorded with character
counts and NO invented tokens; a call with no attribution recorded as
``unattributed``; a failed insert never failing the call.

The guard tests at the end drive every entry point that spends tokens with
recording fake providers and fail on any unattributed row, so a new code path
that forgets to set the attribution fails here rather than going unbilled."""
import ast
import datetime as dt
import json
import pathlib
from types import SimpleNamespace as NS

import pytest

from convert_search_ai import usage_record as ur
from convert_search_ai.config import Config
from convert_search_ai.ldap_auth import Identity
from convert_search_ai.providers import chat as chatmod
from convert_search_ai.providers.base import ChatProvider, EmbeddingProvider, collect_usage
from convert_search_ai.providers.chat import (AnthropicChatProvider, EchoChatProvider,
                                              OpenAICompatibleChatProvider)
from convert_search_ai.providers.embeddings import (HashEmbeddingProvider,
                                                    OpenAIEmbeddingProvider)
from convert_search_ai.providers.factory import make_chat_provider, make_embedding_provider

from test_headless_routes import env  # noqa: F401 - the headless app fixture


@pytest.fixture
def rec():
    m = ur.MemoryRecorder()
    old = ur.recorder()
    ur.configure(m)
    yield m
    ur.configure(old)


def attributed(feature="chat", tenant="acme", **kw):
    return ur.attribute(tenant=tenant, feature=feature, **kw)


# ------------------------------------------------------------ OpenAI-compatible fakes

def chunk(text=None, usage=None):
    choices = [NS(delta=NS(content=text, tool_calls=None))] if text is not None else []
    return NS(choices=choices, usage=usage)


def oa_usage(p, c, cached=None):
    return NS(prompt_tokens=p, completion_tokens=c,
              prompt_tokens_details=NS(cached_tokens=cached) if cached is not None else None)


class Stream:
    def __init__(self, chunks, fail_after=False):
        self.chunks, self.closed, self.fail_after = chunks, False, fail_after

    def __iter__(self):
        yield from self.chunks
        if self.fail_after:
            raise RuntimeError("connection reset after the usage chunk")

    def close(self):
        self.closed = True


class Completions:
    def __init__(self, chunks=None, reply="{}", usage=None, fail_after=False):
        self.chunks = chunks if chunks is not None else [
            chunk("Hel"), chunk("lo"), chunk(usage=oa_usage(11, 3, cached=4))]
        self.reply, self.usage, self.fail_after = reply, usage, fail_after
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        if kw.get("stream"):
            return Stream(list(self.chunks), self.fail_after)
        return NS(choices=[NS(message=NS(content=self.reply))],
                  usage=self.usage or oa_usage(40, 8, cached=10))


def oa_provider(comp=None, **kw):
    p = OpenAICompatibleChatProvider(model="deepseek-ai/DeepSeek-V4-Flash", **kw)
    p.usage_provider, p.usage_hosting = "deepinfra", "external"
    comp = comp or Completions()
    p._client = lambda: NS(chat=NS(completions=comp))
    return p, comp


def test_openai_stream_records_one_row_with_split_tokens(rec):
    p, _ = oa_provider()
    with attributed(request_id="conv1"):
        assert "".join(p.stream([{"role": "user", "content": "hi"}], system="sys")) == "Hello"
    assert len(rec.rows) == 1
    r = rec.rows[0]
    assert (r["service"], r["tenant_id"], r["feature"], r["origin"]) == ("csai", "acme", "chat",
                                                                         "tenant")
    assert (r["provider"], r["model"], r["hosting"]) == ("deepinfra",
                                                         "deepseek-ai/DeepSeek-V4-Flash",
                                                         "external")
    assert (r["input_tokens"], r["cached_input_tokens"], r["output_tokens"]) == (11, 4, 3)
    assert r["metered"] is True and r["outcome"] == "ok" and r["request_id"] == "conv1"
    assert r["input_chars"] == len("sys") + len("hi") and r["output_chars"] == len("Hello")


def test_openai_complete_json_records_and_still_feeds_the_headless_sink(rec):
    p, _ = oa_provider()
    seen = []
    with attributed("extract"), collect_usage(lambda i, o: seen.append((i, o))):
        p.complete_json([{"role": "user", "content": "x"}])
    assert seen == [(40, 8)]
    assert [(r["feature"], r["input_tokens"], r["cached_input_tokens"], r["output_tokens"])
            for r in rec.rows] == [("extract", 40, 10, 8)]


def test_a_server_repeating_cumulative_usage_is_not_summed(rec):
    comp = Completions([chunk("a", usage=oa_usage(5, 1)), chunk("b", usage=oa_usage(5, 2)),
                        chunk(usage=oa_usage(5, 2))])
    p, _ = oa_provider(comp)
    with attributed():
        "".join(p.stream([{"role": "user", "content": "q"}]))
    assert [(r["input_tokens"], r["output_tokens"]) for r in rec.rows] == [(5, 2)]


def test_tool_loop_records_one_row_per_model_request(rec):
    tool_chunk = NS(choices=[NS(delta=NS(content=None, tool_calls=[NS(
        index=0, id="t1", function=NS(name="web_search", arguments='{"query":"x"}'))]))],
        usage=None)
    first = [tool_chunk, chunk(usage=oa_usage(20, 5))]
    second = [chunk("done"), chunk(usage=oa_usage(30, 4))]

    class TwoTurns(Completions):
        def create(self, **kw):
            self.calls.append(kw)
            return Stream(first if len(self.calls) == 1 else second)
    p, _ = oa_provider(TwoTurns())
    with attributed("research"):
        list(p.run_tools([{"role": "user", "content": "hi"}],
                         tools=[{"name": "web_search", "description": "d", "schema": {}}],
                         execute=lambda n, a: "result"))
    assert [(r["input_tokens"], r["output_tokens"], r["outcome"]) for r in rec.rows] == [
        (20, 5, "ok"), (30, 4, "ok")]


def test_a_stream_closed_early_is_cancelled_and_unmetered_with_no_invented_tokens(rec):
    p, comp = oa_provider()
    with attributed():
        gen = p.stream([{"role": "user", "content": "hello there"}])
        assert next(gen) == "Hel"
        gen.close()
    assert len(rec.rows) == 1
    r = rec.rows[0]
    assert r["outcome"] == "cancelled" and r["metered"] is False
    assert (r["input_tokens"], r["cached_input_tokens"], r["output_tokens"]) == (0, 0, 0)
    assert r["input_chars"] == len("hello there") and r["output_chars"] == len("Hel")


def test_a_cancelled_stream_keeps_usage_it_had_already_seen(rec):
    comp = Completions([chunk("a", usage=oa_usage(9, 1)), chunk("b"), chunk("c")])
    p, _ = oa_provider(comp)
    with attributed():
        gen = p.stream([{"role": "user", "content": "q"}])
        next(gen)
        gen.close()
    assert [(r["outcome"], r["metered"], r["input_tokens"]) for r in rec.rows] == [
        ("cancelled", True, 9)]


def test_an_error_after_usage_still_records_the_tokens(rec):
    p, _ = oa_provider(Completions(fail_after=True))
    with attributed(), pytest.raises(RuntimeError):
        "".join(p.stream([{"role": "user", "content": "q"}]))
    assert [(r["outcome"], r["input_tokens"], r["output_tokens"]) for r in rec.rows] == [
        ("error", 11, 3)]


# ------------------------------------------------------------ Anthropic fakes

class AStream:
    def __init__(self, texts, final_usage, snapshot_usage=None):
        self.text_stream = iter(texts)
        self._final = final_usage
        self.current_message_snapshot = NS(usage=snapshot_usage)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return NS(usage=self._final, content=[])


def anthropic_module(stream=None, create_usage=None):
    messages = NS(stream=lambda **kw: stream,
                  create=lambda **kw: NS(usage=create_usage, content=[NS(text='{"a":1}')]))
    return NS(Anthropic=lambda api_key=None: NS(messages=messages))


def a_usage(i, o, read=0, write=0):
    return NS(input_tokens=i, output_tokens=o, cache_read_input_tokens=read,
              cache_creation_input_tokens=write)


def test_anthropic_counts_cache_reads_inside_input_and_apart(rec, monkeypatch):
    s = AStream(["Hi", "!"], a_usage(100, 7, read=900, write=50))
    monkeypatch.setattr(chatmod, "_import", lambda *a, **k: anthropic_module(stream=s))
    p = AnthropicChatProvider(model="claude-x", api_key="k")
    p.usage_provider = "anthropic"
    with attributed():
        assert "".join(p.stream([{"role": "user", "content": "q"}])) == "Hi!"
    r = rec.rows[0]
    assert (r["input_tokens"], r["cached_input_tokens"], r["output_tokens"]) == (1050, 900, 7)
    assert r["model"] == "claude-x" and r["outcome"] == "ok"


def test_anthropic_cancelled_stream_reads_the_message_snapshot(rec, monkeypatch):
    s = AStream(["a", "b", "c"], a_usage(1, 1), snapshot_usage=a_usage(300, 2))
    monkeypatch.setattr(chatmod, "_import", lambda *a, **k: anthropic_module(stream=s))
    p = AnthropicChatProvider(model="claude-x", api_key="k")
    with attributed():
        gen = p.stream([{"role": "user", "content": "q"}])
        next(gen)
        gen.close()
    assert [(r["outcome"], r["metered"], r["input_tokens"], r["output_tokens"])
            for r in rec.rows] == [("cancelled", True, 300, 2)]


def test_anthropic_complete_json(rec, monkeypatch):
    monkeypatch.setattr(chatmod, "_import",
                        lambda *a, **k: anthropic_module(create_usage=a_usage(10, 3)))
    p = AnthropicChatProvider(model="claude-x", api_key="k")
    with attributed("extract"):
        assert p.complete_json([{"role": "user", "content": "q"}]) == '{"a":1}'
    assert [(r["feature"], r["input_tokens"], r["output_tokens"], r["output_chars"])
            for r in rec.rows] == [("extract", 10, 3, len('{"a":1}'))]


# ------------------------------------------------------------ embeddings

def test_openai_compatible_embeddings_record_input_tokens(rec):
    p = OpenAIEmbeddingProvider(model="BAAI/bge-base-en-v1.5", dimension=2)
    p.usage_provider = "deepinfra"
    resp = NS(data=[NS(embedding=[0.0, 1.0]), NS(embedding=[1.0, 0.0])],
              usage=NS(prompt_tokens=17, total_tokens=17))
    import openai
    orig = openai.OpenAI
    openai.OpenAI = lambda **kw: NS(embeddings=NS(create=lambda **k: resp))
    try:
        with attributed("index"):
            assert len(p.embed(["one", "two"])) == 2
    finally:
        openai.OpenAI = orig
    assert [(r["feature"], r["model"], r["input_tokens"], r["output_tokens"], r["input_chars"])
            for r in rec.rows] == [("index", "BAAI/bge-base-en-v1.5", 17, 0, 6)]


def test_the_hash_embedder_and_echo_chat_are_not_models_and_record_nothing(rec):
    with attributed("index"):
        HashEmbeddingProvider(dimension=8).embed(["a b c"])
        "".join(EchoChatProvider().stream([{"role": "user", "content": "x"}]))
    assert rec.rows == []


# ------------------------------------------------------------ attribution + recorder

def test_a_call_with_no_attribution_is_recorded_as_unattributed_and_counted(rec):
    before = ur.COUNTERS.unattributed
    p, _ = oa_provider()
    "".join(p.stream([{"role": "user", "content": "q"}]))
    assert [(r["tenant_id"], r["feature"]) for r in rec.rows] == [("", "unattributed")]
    assert ur.COUNTERS.unattributed == before + 1


def test_inner_attribution_narrows_and_inherits():
    with ur.attribute(tenant="acme", feature="chat", request_id="r1"):
        with ur.attribute(feature="query") as a:
            assert (a.tenant, a.feature, a.origin, a.request_id) == ("acme", "query", "tenant", "r1")
    with ur.attribute(tenant="acme", feature="index", origin="platform"):
        with ur.attribute(tenant="acme", feature="index") as a:
            assert a.origin == "platform"
    with pytest.raises(ValueError):
        with ur.attribute(feature="bogus"):
            pass
    with pytest.raises(ValueError):
        with ur.attribute(feature="chat", origin="nobody"):
            pass


def test_a_failed_insert_never_fails_the_model_call(rec):
    class Broken:
        def write(self, row):
            raise OSError("database gone")
    ur.configure(Broken())
    before = ur.COUNTERS.write_failures
    p, _ = oa_provider()
    with attributed():
        assert "".join(p.stream([{"role": "user", "content": "q"}])) == "Hello"
    assert ur.COUNTERS.write_failures == before + 1


def test_report_usage_outside_a_model_call_is_recorded_not_dropped(rec):
    from convert_search_ai.providers.base import report_usage
    with attributed("extract"):
        report_usage(7, 2)
    assert [(r["feature"], r["input_tokens"], r["output_tokens"], r["model"]) for r in rec.rows] == [
        ("extract", 7, 2, "unknown")]


def test_metrics_collector_reports_the_counters():
    from convert_search_ai.metrics import render
    out = render("convert_search_ai", [ur.metrics_collector])
    assert "csai_llm_usage_write_failures_total" in out
    assert "csai_llm_usage_unattributed_total" in out


class FakeCursor:
    def __init__(self, log):
        self.log, self.rowcount = log, 3

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))


class FakeConn:
    def __init__(self):
        self.log, self.commits, self.closed, self.autocommit = [], 0, False, False

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def test_pg_recorder_inserts_every_column():
    conn = FakeConn()
    r = ur.PgRecorder(lambda: conn)
    with attributed():
        call = ur.ModelCall("deepinfra", "m", "external")
    call.usage(5, 1, 2)
    r.write(call.row("ok"))
    sql, params = conn.log[-1]
    assert sql.startswith("INSERT INTO public.llm_usage (service, tenant_id, feature, origin, "
                          "provider, model, hosting, input_tokens, cached_input_tokens, "
                          "output_tokens, metered, input_chars, output_chars, outcome, request_id)")
    assert params == ["csai", "acme", "chat", "tenant", "deepinfra", "m", "external", 5, 2, 1,
                      True, 0, 0, "ok", None]
    assert conn.autocommit is True


def test_schema_ddl_is_serialised_by_an_advisory_lock_and_matches_the_plan():
    conn = FakeConn()
    ur.ensure_schema(conn)
    assert conn.log[0][0].startswith("SELECT pg_advisory_xact_lock")
    ddl = conn.log[1][0]
    for col in ("tenant_id", "cached_input_tokens", "metered", "input_chars", "outcome",
                "request_id"):
        assert col in ddl
    assert "idx_llm_usage_tenant_ts ON public.llm_usage (tenant_id, ts)" in ddl
    assert conn.commits == 1


def test_retention_cuts_at_a_calendar_month_boundary():
    conn = FakeConn()
    n = ur.purge(conn, 25, now=dt.datetime(2026, 11, 28, 15, tzinfo=dt.timezone.utc))
    assert n == 3
    assert conn.log[0][1] == (dt.datetime(2024, 10, 1, tzinfo=dt.timezone.utc),)
    assert ur.purge(FakeConn(), 0) == 0


# ------------------------------------------------------------ provider labels

def test_factory_labels_provider_and_hosting_from_configuration():
    c = Config()
    c.chat_provider, c.chat_model, c.chat_base_url = "openai-compatible", "m", "https://x/v1"
    c.chat_provider_name = "deepinfra"
    p = make_chat_provider(c)
    assert (p.usage_provider, p.usage_hosting) == ("deepinfra", "external")
    c.embedding_provider, c.embedding_model = "ollama", "nomic-embed-text"
    e = make_embedding_provider(c)
    assert (e.usage_provider, e.usage_hosting) == ("ollama", "self")
    c.embedding_hosting = "external"
    assert make_embedding_provider(c).usage_hosting == "external"


def test_two_extraction_models_are_recorded_per_model(rec, monkeypatch):
    from convert_search_ai.headless.models import ModelRegistry
    c = Config()
    c.chat_provider, c.chat_model = "openai-compatible", "chat-model"
    c.chat_provider_name = "deepinfra"
    c.extract_models = json.dumps([
        {"id": "fast", "label": "Fast", "model": "small-model", "provider": "openai-compatible",
         "base_url": "https://a/v1", "provider_name": "provider-a"},
        {"id": "big", "label": "Big", "model": "large-model", "provider": "openai-compatible",
         "base_url": "https://b/v1", "hosting": "self"}])
    c.extract_provider_name = "provider-b"
    reg = ModelRegistry.from_config(c)
    comp = Completions()
    for mid in ("fast", "big"):
        entry, _ = reg.resolve(mid)
        p = reg.provider(entry, None)
        p._client = lambda comp=comp: NS(chat=NS(completions=comp))
        with attributed("extract"):
            p.complete_json([{"role": "user", "content": "x"}])
    assert [(r["provider"], r["model"], r["hosting"]) for r in rec.rows] == [
        ("provider-a", "small-model", "external"), ("provider-b", "large-model", "self")]


# ------------------------------------------------------------ guard: every entry point attributes

class RecChat(ChatProvider):
    """A recording fake model: every request opens a model_call, like a real one."""
    model_id = "rec-chat"
    usage_provider = "fakeprov"

    def __init__(self, reply="{}"):
        self.reply = reply

    def stream(self, messages, *, system=None):
        with ur.model_call(self, messages=messages, system=system) as call:
            call.usage(10, 2)
            call.output("answer")
            yield "answer"

    def complete_json(self, messages, *, system=None):
        with ur.model_call(self, messages=messages, system=system) as call:
            call.usage(100, 20)
            r = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
            call.output(r)
            return r


class RecEmbed(EmbeddingProvider):
    model_id = "rec-embed"
    usage_provider = "fakeprov"
    dimension = 4

    def embed(self, texts):
        with ur.model_call(self, texts=texts) as call:
            call.usage(len(texts), 0)
            return [[0.0] * 4 for _ in texts]


def _no_unattributed(rec):
    bad = [r for r in rec.rows if r["feature"] == ur.UNATTRIBUTED or not r["tenant_id"]]
    assert not bad, f"unattributed model calls: {bad}"


def _retriever():
    from convert_search_ai.permissions import PermissionGate
    from convert_search_ai.retrieval import Retriever

    from test_indexing_retrieval import FakeChunkStore, FakeMF
    return Retriever(Config(), embedder=RecEmbed(), chunk_store=FakeChunkStore([]),
                     gate=PermissionGate(300), client_factory=lambda i: FakeMF(set()))


def test_guard_chat_websocket(rec):
    from fastapi.testclient import TestClient

    from convert_search_ai.app import build_app
    from convert_search_ai.chat import ChatService
    cfg = Config()
    app = build_app(cfg, chat=ChatService(cfg, retriever=_retriever(), chat=RecChat()))
    app.state.conversations = None          # persistence is best-effort; keep it offline
    tok = app.state.token_store.issue(
        Identity(user="alice", roles=["users"], tenant="acme", authenticated=True))
    with TestClient(app).websocket_connect(f"/chat?token={tok}&tenant=acme") as ws:
        ws.send_json({"message": "what is x?"})
        while ws.receive_json()["type"] != "done":
            pass
    _no_unattributed(rec)
    assert sorted((r["feature"], r["tenant_id"], r["origin"]) for r in rec.rows) == [
        ("chat", "acme", "tenant"), ("query", "acme", "tenant")]


def test_guard_research_route(rec, env):
    from convert_search_ai.chat import ChatService
    client, app, auth, _ = env
    app.state.chat = ChatService(app.state.config, retriever=_retriever(), chat=RecChat())
    r = client.post("/v1/research", headers=auth, json={"message": "fire rating?"})
    assert r.status_code == 200
    _no_unattributed(rec)
    assert sorted({(r["feature"], r["tenant_id"]) for r in rec.rows}) == [
        ("query", "default"), ("research", "default")]
    assert {r["request_id"] for r in rec.rows} == {"run1"}


def test_guard_extract_route(rec, env):
    from test_headless_extract import SCHEMA, good_reply
    client, app, auth, _ = env
    app.state.chat.chat = RecChat(good_reply())
    r = client.post("/v1/extract", headers={**auth, "Accept": "application/json"},
                    json={"files": ["d1"], "schema": SCHEMA})
    assert r.status_code == 200, r.text
    _no_unattributed(rec)
    assert {(x["feature"], x["tenant_id"], x["request_id"]) for x in rec.rows} == {
        ("extract", "default", "run1")}


def test_guard_extractor_entry_points_and_cache_hits(rec):
    """Extractor.run/extract_one and extract_text are also what a prompt-set test
    and a folder-action job call; they attribute themselves. A cache hit is not a
    model call and records nothing; the headless daily budget still counts."""
    import test_headless_extract as the
    from convert_search_ai.store import TextRow

    from convert_search_ai.headless import usage as u
    meter = u.UsageMeter(u.Limits.from_config(Config()), u.MemoryBackend())
    cache = the.Cache()
    e, core, store = the.build(core=the._datasheet_folder(), readable={"d1"},
                               model=RecChat(the.good_reply()), cache=cache, meter=meter)
    store.rows = {"d1": TextRow(the.DATASHEET, "v1", "indexed")}
    the.run(e, the.req(files=["d1"]))
    first = len(rec.rows)
    assert first == 1
    the.run(e, the.req(files=["d1"]))                  # served from the cache
    assert len(rec.rows) == first
    e.extract_text(the.ID, the.req(files=["d1"]), "pasted.md", the.DATASHEET)
    _no_unattributed(rec)
    assert {(r["feature"], r["tenant_id"]) for r in rec.rows} == {("extract", the.ID.tenant)}
    assert len(rec.rows) == 2
    # The headless daily budget still counts: 100 + 20 tokens for the first run
    # and for the pasted text, nothing for the cache hit.
    assert meter.status(the.ID)["limits"]["tokens"]["used"] == 240


def test_guard_indexer_and_search(rec):
    from convert_search_ai.indexing import Indexer

    from test_indexing_retrieval import FakeChunkStore
    Indexer(Config(), embedder=RecEmbed(), chunk_store=FakeChunkStore()).index(
        "acme", "f1", "# A\n\npara one\n\npara two")
    _retriever().retrieve(Identity(user="u", tenant="acme", authenticated=True), "door")
    _no_unattributed(rec)
    assert sorted({(r["feature"], r["tenant_id"], r["origin"]) for r in rec.rows}) == [
        ("index", "acme", "tenant"), ("query", "acme", "tenant")]


def test_guard_reconcile_passes_are_the_platforms(rec, monkeypatch):
    from convert_search_ai import reconcile
    from convert_search_ai.indexing import Indexer

    from test_indexing_retrieval import FakeChunkStore
    indexer = Indexer(Config(), embedder=RecEmbed(), chunk_store=FakeChunkStore())

    class Pipeline:
        registry = NS(bounds_own_memory=lambda *a: True)

        def convert(self, uid, tenant, **kw):
            indexer.index(tenant, uid, "# T\n\nsome text")
            return NS(status="converted", detail="")

    class MF:
        def dir(self, uid, tenant=None):
            return [NS(uid="f1", name="a.md", size=1, is_container=False)] if uid == "" else []
    monkeypatch.setattr("fileengine.ROOT_UID", "", raising=False)
    reconcile.reconcile_tenant(MF(), Pipeline(), "acme")

    monkeypatch.setattr(reconcile, "needs_conversion", lambda row, reg: "stale")
    store = NS(list_documents=lambda t: [NS(file_uid="f2", name="b.md")])
    reconcile.sweep_tenant(store, None, Pipeline(), "acme")
    _no_unattributed(rec)
    assert {(r["feature"], r["tenant_id"], r["origin"]) for r in rec.rows} == {
        ("index", "acme", "platform")}
    assert len(rec.rows) == 2


# The modules allowed to call a model. A new caller must set the attribution and
# get a guard case above; this test makes forgetting that a CI failure.
_MODEL_CALLERS = {"chat.py", "retrieval.py", "indexing.py", "headless/extract.py"}
_MODEL_METHODS = {"stream", "complete_json", "run_tools", "embed", "embed_query"}


def test_guard_inventory_of_modules_that_call_a_model():
    root = pathlib.Path(ur.__file__).parent
    found = set()
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if rel.startswith("providers/") or rel == "usage_record.py":
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _MODEL_METHODS):
                recv = ast.unparse(node.func.value)
                if any(w in recv for w in ("chat", "embedder", "model", "provider")):
                    found.add(rel)
    assert found == _MODEL_CALLERS, (
        f"model callers changed: {sorted(found)}. Set usage attribution in the new "
        f"caller and add a guard test, then update _MODEL_CALLERS.")
