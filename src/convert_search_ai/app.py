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

"""FastAPI application factory for convert_search_ai.

The HTTP/WebSocket surface is defined in ``api.py`` (one explicit APIRouter);
``build_app`` wires the shared services onto ``app.state`` and includes it:

  state.config           Config
  state.token_store      TokenStore (bearer tokens)
  state.permission_gate  PermissionGate (shared by search + chat retrieval)
  state.search           SearchService   (M2)
  state.chat             ChatService      (M3 RAG)
  state.invalidator      PermissionCacheInvalidator (optional, real-time eviction)
"""
from __future__ import annotations

import logging

from fastapi import FastAPI

from . import __version__, audit
from .api import router
from .chat import ChatService
from .config import Config, load_dotenv
from .conversations import ConversationStore
from .permissions import PermissionGate
from .retrieval import Retriever
from .search import SearchService
from .token_store import TokenStore

log = logging.getLogger("convert_search_ai.app")

_OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434/v1"


def _endpoint_desc(provider: str, base_url: str) -> str:
    """Human-readable endpoint for the startup banner (no secrets)."""
    p = (provider or "").lower()
    if base_url:
        return base_url
    if p == "ollama":
        return _OLLAMA_DEFAULT_BASE_URL
    if p == "anthropic":
        return "anthropic-api"
    if p == "voyage":
        return "voyage-api"
    if p in ("openai", "openai-compatible"):
        return "openai-api"
    if p in ("", "hash", "local", "echo", "fake"):
        return "local/offline"
    return "default"


def _log_ai_config(config: Config) -> None:
    """Log the resolved embedder and chat providers so operators can confirm the
    dual configuration took effect — e.g. a CPU-local embedder and an external
    chat LLM are independent and may target different providers/endpoints."""
    emb_provider = config.embedding_provider or "hash"
    chat_provider = config.chat_provider or "anthropic"
    log.info(
        "AI providers — embeddings: provider=%s model=%s dim=%s endpoint=%s | "
        "chat: provider=%s model=%s endpoint=%s",
        emb_provider, config.embedding_model or "(provider default)",
        config.embedding_dimension, _endpoint_desc(emb_provider, config.embedding_base_url),
        chat_provider, config.chat_model, _endpoint_desc(chat_provider, config.chat_base_url),
    )


def build_app(config: Config | None = None, *, search: SearchService | None = None,
              chat: ChatService | None = None, token_store: TokenStore | None = None,
              conversations: ConversationStore | None = None,
              enable_event_invalidation: bool = False,
              enable_extract_jobs: bool = False) -> FastAPI:
    config = config or Config()
    audit.configure(config.audit_log_file)
    _log_ai_config(config)
    app = FastAPI(title="convert_search_ai", version=__version__)

    # A signed session whose sign-out status cannot be checked (Redis down) is
    # refused, but as "unavailable, retry", not 401: a client that reads 401 as
    # "your session is invalid" would throw away a perfectly good credential.
    from fastapi.responses import JSONResponse
    from .bridge_auth import AuthUnavailable

    @app.exception_handler(AuthUnavailable)
    async def _auth_unavailable(request, exc):
        return JSONResponse(status_code=503, headers={"Retry-After": "5"}, content={
            "kind": "auth_unavailable",
            "detail": "the session cannot be checked right now; retry shortly"})

    # A 422 that echoes NaN/Infinity/deep nesting, or a lone-surrogate string,
    # must stay a 4xx rather than crash into a 500 (request_safety docstring).
    from . import request_safety
    request_safety.install(app)

    # Capture the caller's IP into a request-scoped contextvar so per-user core
    # calls forward it (core audit source_addr). Trusted-proxy aware (§3): honors
    # FILEENGINE_TRUSTED_PROXIES exactly like the C++ bridges.
    from .core_client import request_source_addr
    from .netutil import client_ip_from_request

    @app.middleware("http")
    async def _capture_client_ip(request, call_next):
        token = request_source_addr.set(client_ip_from_request(request))
        try:
            return await call_next(request)
        finally:
            request_source_addr.reset(token)

    # Route-scoped IP allowlist for the unauthenticated monitoring endpoints
    # (security review L2). Endpoints already bind loopback; when
    # FILEENGINE_MONITORING_ALLOW_IPS is set (comma-separated client IPs), a
    # monitoring request from a non-listed address is refused with 403.
    import os as _os
    from fastapi.responses import JSONResponse as _JSONResponse
    _monitor_allow = {ip.strip() for ip in
                      _os.environ.get("FILEENGINE_MONITORING_ALLOW_IPS", "").split(",") if ip.strip()}

    @app.middleware("http")
    async def _guard_monitoring(request, call_next):
        if _monitor_allow and request.url.path in {"/healthz", "/readyz", "/poolz", "/metrics"}:
            client = request.client.host if request.client else ""
            if client not in _monitor_allow:
                return _JSONResponse({"error": "forbidden"}, status_code=403)
        return await call_next(request)

    # Browser CORS for a SPA on another origin (off unless CSAI_CORS_ORIGINS set).
    # Explicit origins (never "*") so credentialed requests with the bearer token
    # + X-Tenant header are allowed. The /chat WebSocket isn't governed by CORS.
    if config.cors_origins:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.state.config = config
    app.state.token_store = token_store or TokenStore(ttl_seconds=config.token_ttl)
    # Auth coordination: accept http_bridge bearer tokens via introspection
    # (disabled when CSAI_BRIDGE_URL is unset). One login spans both services.
    from .bridge_auth import BridgeTokenVerifier
    app.state.bridge_verifier = BridgeTokenVerifier(
        config.bridge_url, config.bridge_introspect_ttl, jwt_secret=config.jwt_secret)
    gate = PermissionGate(config.permission_cache_ttl)
    app.state.permission_gate = gate
    app.state.search = search or SearchService(config, gate=gate)
    # Tenant-managed MCP integrations (MCP_INTEGRATIONS): the store backs the admin
    # API; the provider resolves a tenant's enabled external tools per chat turn.
    # Both are always wired; they no-op unless CSAI_MCP_ENABLED and the tenant has
    # enabled integrations. A shared provider means the admin API's cache-busting
    # (on create/edit/delete/test) is seen by chat immediately.
    from .mcp_client import McpToolProvider
    from .mcp_store import McpIntegrationStore
    app.state.mcp_store = McpIntegrationStore(config)
    app.state.mcp = McpToolProvider(config, app.state.mcp_store)
    # Chat retrieval shares the same gate, so real-time cache invalidation applies.
    # The same SearchService backs the document_search / get_document_text tools
    # (RAG + LLM-controlled direct interrogation), sharing the permission cache.
    app.state.chat = chat or ChatService(config, retriever=Retriever(config, gate=gate),
                                         search=app.state.search, mcp=app.state.mcp)
    app.state.conversations = conversations or ConversationStore(config)

    if enable_event_invalidation:
        from .cache_invalidation import PermissionCacheInvalidator
        app.state.invalidator = PermissionCacheInvalidator(config, gate)
        app.state.invalidator.start_background()

    app.include_router(router)
    from .routers.mcp_admin import router as mcp_admin_router
    app.include_router(mcp_admin_router)
    from .routers.onlyoffice import router as onlyoffice_router
    app.include_router(onlyoffice_router)
    # The headless API for desktop applications (HEADLESS_RESEARCH_API.md).
    from .headless.routes import router as headless_router
    app.include_router(headless_router)
    # Extraction prompt sets and the extraction model list
    # (EXTRACTION_PROMPT_SETS.md §4). The model list is read now so a broken
    # CSAI_EXTRACT_MODELS stops startup instead of failing the first run.
    from .headless.models import ModelRegistry
    from .headless.promptset_routes import router as promptset_router
    app.state.extract_models = ModelRegistry.from_config(config)
    app.include_router(promptset_router)
    if enable_extract_jobs and int(getattr(config, "extract_job_workers", 0)) > 0:
        # Folder automation's extraction jobs (EXTRACTION_PROMPT_SETS.md §6.1).
        from .headless.jobs import JobQueue, JobWorker
        app.state.extract_job_worker = JobWorker(app, JobQueue(config))
        app.state.extract_job_worker.start(int(config.extract_job_workers))

    # What this deployment offers, so the SPA can hide controls for features it
    # does not have rather than surfacing whichever endpoint is missing.
    from .routers.capabilities import router as capabilities_router
    app.include_router(capabilities_router)
    # Prometheus scrape endpoint, guarded by the same allowlist as the other
    # monitoring routes. Reports process and per-thread state so a stuck or
    # leaking service is visible to the same scraper that watches the core.
    from . import metrics as _fe_metrics
    from . import usage_record as _usage
    _fe_metrics.install(app, "convert_search_ai", [_usage.metrics_collector],
                        {"version": str(__version__)})

    return app


def create_app() -> FastAPI:
    """ASGI factory that loads ``./.env`` then builds the app — for launching via
    ``uvicorn convert_search_ai.app:create_app --factory``. The ``convert-search-ai``
    console script (``main``) does the same. ``build_app`` itself stays pure (no
    .env side effects) so tests are hermetic; use this when you don't go through
    ``main``, otherwise CSAI_* settings (e.g. CSAI_CHAT_PROVIDER) won't be read and
    the chat provider falls back to its ``anthropic`` default."""
    load_dotenv()
    config = Config()
    # One row per model call in public.llm_usage (PLAN_usage_accounting_api.md
    # §5.3). Here, not in build_app, so tests stay hermetic; the API process owns
    # the retention pass. A database that cannot be reached leaves recording off,
    # loudly, and the service starts anyway.
    from . import usage_record
    usage_record.install(config, retention=True)
    return build_app(config, enable_event_invalidation=True, enable_extract_jobs=True)


def main() -> None:
    import uvicorn

    # Surface our own INFO logs (the AI-providers banner, etc.) — without this the
    # root logger defaults to WARNING under uvicorn and the banner is dropped.
    logging.basicConfig(level=logging.INFO)

    app = create_app()
    cfg = app.state.config
    uvicorn.run(app, host=cfg.http_host, port=cfg.http_port)


if __name__ == "__main__":
    main()
