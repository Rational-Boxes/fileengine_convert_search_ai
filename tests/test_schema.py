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

"""Unit tests for per-tenant schema isolation — run anywhere (no DB needed)."""
from convert_search_ai.schema import schema_name, tenant_ddl


def test_default_tenant_maps_to_tenant_default():
    # Mirrors the core's get_schema_prefix: empty/unset -> tenant_default.
    assert schema_name("") == "tenant_default"
    assert schema_name(None) == "tenant_default"
    assert schema_name("default") == "tenant_default"


def test_named_tenant_is_prefixed():
    assert schema_name("acme") == "tenant_acme"


def test_a_name_that_is_not_a_tenant_name_is_refused():
    # Decision 1 (2026-12-30). These used to be folded onto '_' -- so "a-b",
    # "a.b" and "a b" all shared the schema tenant_a_b. Now each is refused.
    import pytest
    for bad in ("tenant-a", "a.b c", "we;ird", "a-b", "a.b", "a b", "acme\n",
                'x"y', "é", "\u212acme", 7, ["acme"]):
        with pytest.raises(ValueError):
            schema_name(bad)


def test_a_case_variant_is_lower_cased_onto_the_same_schema():
    assert schema_name("ACME") == schema_name("acme") == "tenant_acme"
    assert schema_name(" acme ") == "tenant_acme"      # surrounding space, as before


def test_tenant_ddl_targets_the_tenant_schema():
    ddl = tenant_ddl("acme")
    # Tables are created inside the tenant schema (no tenant column).
    assert 'CREATE SCHEMA IF NOT EXISTS "tenant_acme"' in ddl
    assert '"tenant_acme".documents' in ddl
    assert '"tenant_acme".chunks' in ddl
    assert "vector(1024)" in ddl                 # default embedding width
    assert "tenant_default" not in ddl  # isolated to the requested tenant


def test_tenant_ddl_embedding_dimension_is_configurable():
    # The pgvector column width follows CSAI_EMBEDDING_DIMENSION so any model
    # works (e.g. 768 for nomic-embed-text, 1536 for text-embedding-3-small).
    assert "vector(768)" in tenant_ddl("acme", dimension=768)
    assert "vector(1536)" in tenant_ddl("acme", 1536)
    assert "vector(1024)" not in tenant_ddl("acme", 768)
