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

"""Per-request credential resolution for the HTTP surface.

Ported from the FileEngine MCP server. Two credential paths, both ending at the
same LDAP-derived identity (mirroring the bridges):
  * ``Authorization: Basic <user:pass>``  → a live LDAP bind every request.
  * ``Authorization: Bearer <token>``     → a token from ``/auth/token`` (one
    bind, cached), resolved against the TokenStore.

The tenant is per-session: ``X-Tenant`` header or a Host subdomain label, else
the configured default — independent of the user's LDAP entry, so one account can
act across tenants."""
import base64
import os
from dataclasses import replace
from typing import Optional, Tuple

from .ldap_auth import Identity, authenticate
from .tenant_access import valid_tenant_name
from .token_store import TokenStore


def decode_basic(header_value: str) -> Optional[Tuple[str, str]]:
    """Decode an ``Authorization: Basic`` header into ``(user, password)``."""
    if not header_value.startswith("Basic "):
        return None
    try:
        raw = base64.b64decode(header_value[len("Basic "):]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if ":" not in raw:
        return None
    user, password = raw.split(":", 1)
    return user, password


def _reserved_labels() -> frozenset:
    """Host labels that are never a tenant, matching the bridge's
    ``isReservedTenantLabel``. ``login`` (or ``LOGIN_SUBDOMAIN``) is the shared
    sign-in origin, which also serves the workspace when a tenant's own
    subdomain is unreachable; resolving it as a tenant would let a request that
    carries no X-Tenant reach the core as tenant "login", which the core
    auto-registers. Read per call so a test or a restart picks up the setting."""
    login = (os.environ.get("LOGIN_SUBDOMAIN") or "login").strip().lower()
    return frozenset({"www", "api", "localhost", login})


def extract_tenant(headers: dict, host: str, default: str) -> str:
    """Resolve the request tenant: explicit ``X-Tenant`` wins, else the tenant from a
    Host subdomain label, else the configured default. Tenant identifiers contain no
    hyphen, so an ``<tenant>-<interface>`` label (e.g. ``acme-drive``) resolves to the
    tenant — the first hyphen-delimited segment — matching the bridge/WebDAV/SPA rule."""
    reserved = _reserved_labels()
    # Only HTTP's optional whitespace is trimmed: any other byte (a newline,
    # say) is part of the value and fails the tenant-name rule below.
    explicit = (headers.get("x-tenant") or "").strip(" \t")
    # A reserved name in X-Tenant is ignored, not obeyed — as the bridge's
    # resolveTenant does — so the header cannot name the sign-in origin either.
    if explicit and explicit.lower() not in reserved:
        # Any other explicit name must be a tenant name ([a-z0-9_]+ after
        # lower-casing). One that is not is refused (""), never passed through
        # verbatim and never swapped for the Host's tenant: the caller asked for
        # a tenant that cannot exist, so the door answers 400.
        return valid_tenant_name(explicit)
    host = (host or "").split(":", 1)[0]
    labels = host.split(".")
    if len(labels) >= 3:
        # Tenant ids contain no hyphen; <tenant>-<interface> resolves to the tenant.
        raw = labels[0].strip().split("-", 1)[0]
        first = raw.lower()
        if first and first not in reserved:
            # A label that is not a tenant name is "no tenant": the default.
            # Validated BEFORE lower-casing: str.lower folds some non-ASCII
            # letters onto ASCII ones (KELVIN SIGN -> 'k').
            return valid_tenant_name(raw) or default
    return default


class GeneratedKeyPresented(Exception):
    """A generated ``fesk_…`` key was sent here as Basic credentials. Keys sign in
    at the REST door only (POST /api/v1/auth/token) and csai accepts the session
    bearer that returns — the same credential, the same session, one place that
    checks the key. Raised so the caller can say so instead of answering as if a
    password were wrong."""


def resolve_identity(auth_header: str, tenant: str, config, store: TokenStore,
                     bridge=None) -> Optional[Identity]:
    """Resolve an Authorization header to an authenticated Identity scoped to
    ``tenant``, or ``None`` if authentication fails / no credentials are given.

    ``bridge`` (optional ``BridgeTokenVerifier``) enables auth coordination: a
    bearer token this service didn't issue is validated against the http_bridge,
    so one bridge login (LDAP or OAuth) works here too."""
    if not auth_header:
        return None
    if auth_header.startswith("Bearer "):
        token = auth_header[len("Bearer "):].strip()
        identity = store.resolve(token)
        if identity is not None:
            # The token was issued for one tenant, with roles resolved there.
            # Honour that binding instead of re-stamping the header's tenant,
            # or a token minted for A serves requests against B.
            if tenant and identity.tenant and tenant != identity.tenant:
                return None
            return identity
        # Not one of our tokens — try the bridge as the upstream token authority.
        # Its introspected identity is already tenant-scoped, so use it as-is.
        if bridge is not None:
            return bridge.verify(token, tenant)
        return None
    basic = decode_basic(auth_header)
    if basic is None:
        return None
    if basic[0].startswith("fesk_"):
        raise GeneratedKeyPresented()
    # Resolve roles FOR the requested tenant rather than stamping the tenant on
    # afterwards: `replace(identity, tenant=tenant)` kept whatever roles the bind
    # found across the whole directory, so an administrator of one tenant became
    # an administrator of the tenant named in the header.
    identity = authenticate(config, basic[0], basic[1], tenant)
    if not identity.authenticated:
        return None
    return identity


def resolve_identity_or_none(*args, **kwargs) -> Optional[Identity]:
    """:func:`resolve_identity`, with a generated key presented here treated as no
    credential — for the surfaces that answer a plain 401 (the routers, the chat
    socket). The main API says where keys sign in instead."""
    try:
        return resolve_identity(*args, **kwargs)
    except GeneratedKeyPresented:
        return None
