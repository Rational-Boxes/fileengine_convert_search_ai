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

"""LDAP authentication and role resolution — the auth/permission authority.

Ported from the FileEngine MCP server (which mirrors the WebDAV/HTTP bridges):
a real bind authenticates the user, roles come from group membership, and a
tenant's ``administrators`` group maps to the core's ``tenant_admin`` role (never
``system_admin``; S12). The resolved identity is forwarded to the gRPC core, which enforces ACLs."""
from dataclasses import dataclass, field
from typing import List, Optional

from ldap3 import Server, Connection, ALL, SUBTREE
from ldap3.utils.conv import escape_filter_chars
from ldap3.core.exceptions import LDAPException

from .failover import CircuitBreaker
from .tenant_access import is_service_principal, roles_in_tenant


@dataclass
class Identity:
    user: str
    roles: List[str] = field(default_factory=list)
    tenant: str = "default"
    authenticated: bool = False
    # Set when the bearer is a session minted from a generated key:secret at the
    # REST door (claims skid / skname): which key, and the name its owner gave
    # it. Headless runs are attributed to, rate-limited by and listed under it.
    client_key_id: str = ""
    client_label: str = ""


class _ServerUnreachable(Exception):
    """The directory server couldn't be reached (vs. a credential rejection) —
    signals the caller to fail over to the replica."""


# Process-wide breaker for the master directory (REPLICATION_FAILOVER.md).
_ldap_breaker: Optional[CircuitBreaker] = None


def _breaker(cfg) -> CircuitBreaker:
    global _ldap_breaker
    if _ldap_breaker is None:
        _ldap_breaker = CircuitBreaker(cooldown_s=getattr(cfg, "failover_cooldown_s", 30))
    return _ldap_breaker


def _ldap_targets(cfg):
    """Ordered (uri, is_primary) directories to try. Master first while healthy;
    replica-only while the breaker says the master is down (re-probed after the
    cooldown). No replica configured -> just the master (unchanged behavior)."""
    if not getattr(cfg, "ldap_replica_enabled", False):
        return [(cfg.ldap_uri, True)]
    if _breaker(cfg).should_try_primary():
        return [(cfg.ldap_uri, True), (cfg.ldap_uri_replica, False)]
    return [(cfg.ldap_uri_replica, False)]


def authenticate(cfg, username: str, password: str,
                 tenant: Optional[str] = None) -> Identity:
    """Bind as ``username`` to authenticate, then resolve roles from LDAP groups.

    Returns an Identity with ``authenticated=False`` if the bind fails or the
    user is not found. When a replica directory is configured, an unreachable
    master fails over to the replica (auth is read-only). The tenant is from config."""
    tenant = tenant or cfg.tenant
    ident = Identity(user=username, tenant=tenant)
    if not username or not password:
        return ident

    for uri, is_primary in _ldap_targets(cfg):
        try:
            result = _authenticate_against(uri, cfg, username, password, tenant)
            if is_primary:
                _breaker(cfg).reset()
            return result
        except _ServerUnreachable:
            if is_primary:
                _breaker(cfg).trip()
            continue  # fall over to the replica
    return ident


def _authenticate_against(uri: str, cfg, username: str, password: str,
                          tenant: str) -> Identity:
    """Run the bind + role resolution against one directory, scoped to
    ``tenant``. Raises :class:`_ServerUnreachable` if the directory can't be
    reached."""
    ident = Identity(user=username, tenant=tenant)
    server = Server(uri, get_info=ALL)
    try:
        # Service bind to look up the user's DN. A failure here is treated as the
        # server being unreachable (so the caller can fail over).
        svc = Connection(server, cfg.ldap_bind_dn, cfg.ldap_bind_password, auto_bind=True)
    except LDAPException as e:
        raise _ServerUnreachable(uri) from e

    try:
        # Match uid OR mail. The platform hands services an EMAIL as their
        # identity — FILEENGINE_CSAI_USER, FILEENGINE_DISC_USER and
        # FILEENGINE_FA_USER all come from fileengine_ldap_admin_email — so a
        # uid-only filter never matches, the search returns nothing, and the
        # caller gets a flat 401 that looks like a wrong password.
        #
        # It cost a real outage: folder_actions' sorter fetches document text
        # from csai, got 401 on every attempt, and left its events un-acked, so
        # folder actions silently stopped firing while every container looked
        # healthy. ldap_manager already filters this way; csai did not.
        # The user base first, then this service's own base. A worker's account
        # lives under ou=services so that no user-facing query can see it; that
        # makes it unresolvable here unless this path is told where to look.
        bases = [cfg.ldap_user_base]
        svc_base = getattr(cfg, "ldap_service_base", "") or ""
        if svc_base:
            bases.append(svc_base)
        for b in bases:
            svc.search(b, f"(|(uid={escape_filter_chars(username)})(mail={escape_filter_chars(username)}))",
                       search_scope=SUBTREE, attributes=["cn"])
            if svc.entries:
                break
        if not svc.entries:
            return ident
        user_dn = svc.entries[0].entry_dn

        # Authentication: bind as the user with their password.
        try:
            user_conn = Connection(server, user_dn, password, auto_bind=True)
            user_conn.unbind()
        except LDAPException:
            return ident

        # Roles from group membership (groupOfNames with member=user_dn).
        # Roles held in THIS tenant. Searching the whole tenant base returned a
        # union, so a user who was `administrators` anywhere authenticated as an
        # administrator everywhere once the caller stamped on the requested
        # tenant. Empty means not a member.
        roles = roles_in_tenant(svc, cfg, user_dn, tenant)
        if not roles and not is_service_principal(cfg, username):
            return ident          # authenticated=False: bound, but not a member

        ident.roles = roles
        ident.authenticated = True
        return ident
    finally:
        svc.unbind()
