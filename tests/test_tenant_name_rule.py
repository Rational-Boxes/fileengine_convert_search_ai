"""Decision 1 (2026-12-30): a tenant name taken from a request is only a tenant
if it FULLY matches ``[a-z0-9_]+`` (the console's tenant-id rule, as
webdav_bridge's ``extractTenantFromHostname`` applies it). A case variant is
lower-cased first; anything else fails closed and is never passed through.

This service's fail-closed answers:
  * a Host label that is not a tenant name is "no tenant" (the configured default);
  * an explicit ``X-Tenant`` that is not one is a 400 on every HTTP door
    (api, capabilities, mcp-admin, onlyoffice), before credentials are looked at;
  * the /chat WebSocket's ``?tenant=`` / X-Tenant: an error frame, close 4400;
  * the internal routes' body ``tenant``: the existing 400 "user and tenant are
    required"; ``/ingest/reconcile?tenant=``: 400;
  * ``schema_name``: ValueError instead of folding the name onto '_'.
"""
import logging

import pytest
from fastapi.testclient import TestClient

import convert_search_ai.api as api
from convert_search_ai import http_auth
from convert_search_ai.app import build_app
from convert_search_ai.config import Config
from convert_search_ai.ldap_auth import Identity
from convert_search_ai.schema import schema_name
from convert_search_ai.tenant_access import valid_tenant_name

BAD = ["", " ", "acme\n", "acme,ou=x", "ac me", "a-b", "a.b", "a=b", "a+b", "a\\b",
       "a\x00b", "*", "é", "日本", "Kcme",   # KELVIN SIGN lower()s to ASCII 'k'
       "İ", "аcme", "acme ", None, 1, b"acme", ["acme"]]
UNUSABLE_HEADER = ["acme,ou=evil", "a-b", "acme\n", "a b", "Kcme", "é", "a.b"]


@pytest.fixture(autouse=True)
def _no_login_override(monkeypatch):
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)


# ── the rule ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", BAD)
def test_a_value_that_is_not_a_tenant_name_is_refused(value):
    assert valid_tenant_name(value) == ""


@pytest.mark.parametrize("value,expected", [
    ("acme", "acme"), ("ACME", "acme"), ("AcMe_2", "acme_2"), ("t_1", "t_1"),
    ("default", "default"), ("0", "0"), ("_", "_")])
def test_a_tenant_name_is_accepted_lower_cased(value, expected):
    assert valid_tenant_name(value) == expected


# ── extract_tenant ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("explicit", UNUSABLE_HEADER)
def test_an_unusable_x_tenant_is_refused_not_passed_through(explicit):
    # Not the raw value, and not the Host's tenant either.
    assert http_auth.extract_tenant({"x-tenant": explicit}, "beta.example.com", "d") == ""


def test_a_case_variant_x_tenant_is_lower_cased():
    assert http_auth.extract_tenant({"x-tenant": "ACME"}, "beta.example.com", "d") == "acme"
    assert http_auth.extract_tenant({"x-tenant": " acme\t"}, "beta.example.com", "d") == "acme"


def test_a_reserved_x_tenant_keeps_its_handling():
    assert http_auth.extract_tenant({"x-tenant": "LOGIN"}, "beta.example.com", "d") == "beta"


@pytest.mark.parametrize("host", ["a=b.example.com", "a+b-drive.example.com",
                                  "ac%2cme.example.com", "é.example.com", "a\\b.example.com"])
def test_an_unusable_host_label_is_no_tenant(host):
    assert http_auth.extract_tenant({}, host, "default") == "default"


def test_a_host_label_keeps_the_interface_split_and_lower_casing():
    assert http_auth.extract_tenant({}, "ACME_1-drive.example.com:443", "d") == "acme_1"


# ── the HTTP doors ────────────────────────────────────────────────────────────

def _app(monkeypatch):
    seen = []
    for mod in ("api", "routers.capabilities", "routers.mcp_admin", "routers.onlyoffice"):
        m = __import__(f"convert_search_ai.{mod}", fromlist=["x"])
        name = "resolve_identity" if mod == "api" else "resolve_identity_or_none"
        monkeypatch.setattr(m, name, lambda *a, **k: seen.append(a) or None)
    cfg = Config()
    cfg.onlyoffice_enabled = True
    cfg.onlyoffice_docserver_url = "http://docs.invalid"
    app = build_app(cfg)
    return TestClient(app, raise_server_exceptions=False), seen


@pytest.mark.parametrize("method,path", [
    ("post", "/search"),                                   # api._identity
    ("get", "/v1/capabilities"),                           # capabilities
    ("get", "/v1/admin/mcp-integrations"),                 # mcp_admin
    ("get", "/v1/onlyoffice/config/f1"),                   # onlyoffice
])
@pytest.mark.parametrize("explicit", ["acme,ou=evil", "a-b"])
def test_every_http_door_answers_400_to_an_unusable_x_tenant(monkeypatch, method, path, explicit):
    client, seen = _app(monkeypatch)
    kw = {"json": {"q": "x"}} if method == "post" else {}
    r = getattr(client, method)(path, headers={"X-Tenant": explicit,
                                               "Authorization": "Bearer x"}, **kw)
    assert r.status_code == 400, (path, r.status_code, r.text)
    assert r.json()["detail"] == "invalid X-Tenant"
    assert seen == []               # never reached credential resolution


def test_a_usable_x_tenant_still_reaches_credential_resolution(monkeypatch):
    client, seen = _app(monkeypatch)
    r = client.get("/v1/capabilities", headers={"X-Tenant": "ACME", "Authorization": "Bearer x"})
    assert r.status_code == 401
    assert seen and seen[0][1] == "acme"


# ── /chat WebSocket ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("query", ["acme,ou=evil", "a-b", "%C3%A9", "acme%0A"])
def test_the_chat_socket_refuses_an_unusable_tenant_query(monkeypatch, query):
    seen = []
    monkeypatch.setattr(api, "resolve_identity_or_none", lambda *a, **k: seen.append(a))
    c = TestClient(build_app(Config()))
    with c.websocket_connect(f"/chat?tenant={query}&token=x") as ws:
        assert ws.receive_json() == {"type": "error", "error": "invalid tenant"}
    assert seen == []


def test_the_chat_socket_refuses_an_unusable_x_tenant(monkeypatch):
    seen = []
    monkeypatch.setattr(api, "resolve_identity_or_none", lambda *a, **k: seen.append(a))
    c = TestClient(build_app(Config()))
    with c.websocket_connect("/chat?token=x", headers={"X-Tenant": "a-b"}) as ws:
        assert ws.receive_json() == {"type": "error", "error": "invalid tenant"}
    assert seen == []


def test_the_chat_socket_lower_cases_a_tenant_query(monkeypatch):
    seen = []
    monkeypatch.setattr(api, "resolve_identity_or_none", lambda *a, **k: seen.append(a))
    c = TestClient(build_app(Config()))
    with c.websocket_connect("/chat?tenant=ACME&token=x") as ws:
        assert ws.receive_json()["error"] == "authentication required"
    assert seen[0][1] == "acme"


# ── internal routes: body tenant ──────────────────────────────────────────────

SECRET = "shared-internal-secret"


class _Search:
    def __init__(self):
        self.asked = []

    def get_text(self, identity, file_uid):
        self.asked.append(identity.tenant)
        return "x", False

    def search(self, identity, query, *, limit=20, fuzzy=True):
        self.asked.append(identity.tenant)
        return []


def _internal():
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(api.router)
    cfg = Config()
    cfg.internal_secret = SECRET
    app.state.config = cfg
    app.state.search = _Search()
    return TestClient(app, raise_server_exceptions=False), app.state.search


@pytest.mark.parametrize("path", ["/internal/documents/f1/text", "/internal/search"])
@pytest.mark.parametrize("tenant", ["a-b", "acme,ou=x", "é", 7, ["acme"], {"a": 1}])
def test_an_internal_body_tenant_that_is_not_a_tenant_name_is_400(path, tenant):
    client, search = _internal()
    r = client.post(path, json={"user": "jo", "roles": [], "tenant": tenant, "query": "q"},
                    headers={"X-Internal-Auth": SECRET})
    assert r.status_code == 400, r.text
    assert search.asked == []


def test_an_internal_media_publish_tenant_that_is_not_a_tenant_name_is_400():
    client, _ = _internal()
    r = client.post("/internal/documents/f1/media", json={"user": "jo", "tenant": "a-b"},
                    headers={"X-Internal-Auth": SECRET})
    assert r.status_code == 400, r.text


@pytest.mark.parametrize("path", ["/internal/documents/f1/text", "/internal/search"])
def test_an_internal_body_tenant_is_lower_cased(path):
    client, search = _internal()
    r = client.post(path, json={"user": "jo", "roles": [], "tenant": "ACME", "query": "q"},
                    headers={"X-Internal-Auth": SECRET})
    assert r.status_code == 200, r.text
    assert search.asked == ["acme"]


# ── /ingest/reconcile?tenant= ─────────────────────────────────────────────────

def _reconcile(monkeypatch):
    import convert_search_ai.reconcile as reconcile_mod
    monkeypatch.setattr(api, "_check_core", lambda config: True)
    monkeypatch.setattr(reconcile_mod, "sweep", lambda *a, **k: {"examined": 0})
    app = build_app(Config())
    tok = app.state.token_store.issue(
        Identity(user="alice", roles=["administrators"], tenant="default", authenticated=True))
    return TestClient(app), {"Authorization": f"Bearer {tok}"}


def test_reconcile_refuses_an_unusable_tenant_query(monkeypatch):
    c, h = _reconcile(monkeypatch)
    assert c.post("/ingest/reconcile?tenant=a-b", headers=h).status_code == 400
    assert c.post("/ingest/reconcile?tenant=someco", headers=h).status_code == 403


def test_reconcile_accepts_a_case_variant_of_the_callers_own_tenant(monkeypatch):
    c, h = _reconcile(monkeypatch)
    assert c.post("/ingest/reconcile?tenant=DEFAULT", headers=h).status_code == 200


# ── schema names and the workers that derive them ─────────────────────────────

@pytest.mark.parametrize("value", [v for v in BAD if v not in ("", " ", None, "acme ")])
def test_schema_name_refuses_a_value_that_is_not_a_tenant_name(value):
    with pytest.raises(ValueError):
        schema_name(value)


def test_connect_for_tenant_refuses_before_opening_a_connection(monkeypatch):
    from convert_search_ai import db
    opened = []
    monkeypatch.setattr(db, "connect", lambda *a, **k: opened.append(a))
    with pytest.raises(ValueError):
        db.connect_for_tenant(Config(), "a-b")
    assert opened == []


def test_media_jobs_skip_a_schema_whose_suffix_is_not_a_tenant_name(monkeypatch, caplog):
    from convert_search_ai import db, media_jobs

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass
        def fetchall(self):
            return [("tenant_acme",), ("tenant_ACME",), ("tenant_b_2",)]

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _Cur()
        def commit(self): pass

    monkeypatch.setattr(db, "connect", lambda *a, **k: _Conn())
    store = media_jobs.PostgresMediaJobStore(Config())
    with caplog.at_level(logging.WARNING, logger="convert_search_ai.media_jobs"):
        assert store.tenants_with_jobs() == ["acme", "b_2"]
    assert any("tenant_ACME" in r.getMessage() for r in caplog.records)


def test_one_tenants_failing_claim_does_not_starve_the_others():
    from convert_search_ai.media_worker import MediaWorker

    class _Jobs:
        def __init__(self):
            self.claimed = []
        def tenants_with_jobs(self): return ["bad", "good"]
        def requeue_stale(self, *a): return {}
        def claim(self, tenant):
            self.claimed.append(tenant)
            if tenant == "bad":
                raise ValueError("not a tenant name")
            return "job"

    w = MediaWorker.__new__(MediaWorker)
    w.jobs = _Jobs()
    w.config = Config()
    done = []
    w.process = lambda tenant, job: done.append(tenant)
    assert w.run_once() is True
    assert done == ["good"]


def test_the_erasure_sweep_logs_and_skips_an_unusable_tenant(caplog):
    from convert_search_ai.ingest import Ingestor
    ing = Ingestor.__new__(Ingestor)
    ing.config = Config()
    honoured = []

    class _Core:
        def list_pending_erasures(self, *a, **k):
            return [{"tenant": "a-b", "uid": "u1", "erasure_id": "e1"},
                    {"tenant": "acme", "uid": "u2", "erasure_id": "e2"}]
    ing._core = _Core()

    def _ensure(t):
        schema_name(t)
    ing._ensure_tenant = _ensure
    ing._honour_erasure = lambda t, uid, eid: honoured.append((t, uid))
    with caplog.at_level(logging.WARNING, logger="convert_search_ai.ingest"):
        assert ing.sweep_erasures() == 1
    assert honoured == [("acme", "u2")]
    assert any("e1" in r.getMessage() for r in caplog.records)


# ── follow-up (2026-12-30): the Host label is validated BEFORE lower-casing ──
# str.lower folds some non-ASCII letters onto ASCII (KELVIN SIGN U+212A -> 'k'),
# so validating the lower-cased label turned "Kcme" into tenant "kcme". Every
# door now validates the raw label, as discussion does.

@pytest.mark.parametrize("label", ["Kcme", "K", "ａｃｍｅ", "acmİ",
                                   "ſhare", "ß", "acmé"])
def test_a_non_ascii_host_label_is_no_tenant_even_if_it_lowercases_to_ascii(label):
    assert http_auth.extract_tenant({}, f"{label}.example.com", "default") == "default"
    assert http_auth.extract_tenant({}, f"{label}-drive.example.com:443", "default") == "default"
    assert http_auth.extract_tenant({}, "ACME-drive.example.com", "default") == "acme"


def test_fuzz_host_label_is_validated_before_lower_casing(monkeypatch):
    import os
    import random
    import re as _re
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)
    seed = os.environ.get("FUZZ_SEED", "20261230")
    r = random.Random(f"{seed}:host-label-raw")
    n = int(os.environ.get("FUZZ_ITERATIONS", "200"))
    pool = "aZ09_Kİſｋéß-"
    for i in range(n):
        label = "".join(r.choice(pool) for _ in range(r.randint(1, 8)))
        got = http_auth.extract_tenant({}, f"{label}.example.com", "default")
        seg = label.strip().split("-", 1)[0]
        ok = seg.isascii() and _re.fullmatch(r"[a-z0-9_]+", seg.lower())
        want = seg.lower() if ok else "default"
        assert got == want, f"FUZZ_SEED={seed} i={i} label={label!r} got={got!r}"
