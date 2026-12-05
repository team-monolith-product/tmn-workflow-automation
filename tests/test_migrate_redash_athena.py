import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from scripts import migrate_redash_athena
from scripts.migrate_redash_athena import rewrite

TABLES = {
    ("jce_prd", "user_users"): ("prd_apne2_user", "public_users"),
    ("jce_prd", "user_aidt_users"): ("prd_apne2_user_aidt", "public_users"),
    ("datadb_prd_uk", "public_users"): ("prd_euw2_user", "public_users"),
    ("datadb_prd_uk", "public_sessions"): ("prd_euw2_ai_prd", "public_sessions"),
}


def test_rewrites_only_target_identifiers():
    query = """-- jce_prd.user_users
SELECT 'jce_prd.user_users', u.id FROM AwsDataCatalog."jce_prd"."user_users" u
JOIN jce_prd.class_profiles p ON u.id = p.user_id
JOIN other_catalog.jce_prd.user_users v ON u.id = v.id"""
    assert rewrite(query, TABLES) == """-- jce_prd.user_users
SELECT 'jce_prd.user_users', u.id FROM AwsDataCatalog.prd_apne2_user.public_users u
JOIN jce_prd.class_profiles p ON u.id = p.user_id
JOIN other_catalog.jce_prd.user_users v ON u.id = v.id"""


def test_distinguishes_london_ai_and_user():
    before = "SELECT * FROM datadb_prd_uk.public_users, datadb_prd_uk.public_sessions"
    after = rewrite(before, TABLES)
    assert (
        after
        == "SELECT * FROM prd_euw2_user.public_users, prd_euw2_ai_prd.public_sessions"
    )
    assert rewrite(after, TABLES) == after
    assert rewrite("SELECT * FROM jce_prd.user_aidt_users", TABLES) == (
        "SELECT * FROM prd_apne2_user_aidt.public_users"
    )


def test_missing_catalog_table_stops_rewrite():
    with pytest.raises(ValueError, match="jce_prd.user_aidt_keris_credentials"):
        rewrite("SELECT * FROM jce_prd.user_aidt_keris_credentials", TABLES)


def test_validate_uses_redash_compatible_explain(monkeypatch):
    execute = AsyncMock(return_value={"query_result": {}})
    monkeypatch.setattr(migrate_redash_athena, "create_query_result", execute)

    asyncio.run(
        migrate_redash_athena.validate({"after": "SELECT 1", "data_source_id": 2})
    )

    execute.assert_awaited_once_with("EXPLAIN (TYPE LOGICAL)\nSELECT 1", 2)


def test_prepare_requires_explicitly_skipped_query_to_be_a_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate_redash_athena, "replacement_tables", lambda: TABLES)
    monkeypatch.setattr(
        migrate_redash_athena, "list_data_sources", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        migrate_redash_athena, "search_queries", AsyncMock(return_value={"results": []})
    )
    monkeypatch.setattr(
        migrate_redash_athena, "get_query", AsyncMock(return_value={"is_draft": False})
    )

    with pytest.raises(ValueError, match="Redash #848 is published"):
        asyncio.run(migrate_redash_athena.prepare(tmp_path / "plan.json", [], [848]))


def test_apply_requires_every_query_to_pass_validation(tmp_path, monkeypatch):
    before = "SELECT * FROM jce_prd.user_users"
    after = "SELECT * FROM prd_apne2_user.public_users"
    entries = [
        dict(id=query_id, before=before, after=after, version=1, data_source_id=2)
        for query_id in range(2)
    ]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(dict(queries=entries, unresolved=[])))
    current = dict(
        query=before, version=1, data_source_id=2, can_edit=True, is_archived=False
    )
    update = AsyncMock()
    monkeypatch.setattr(
        migrate_redash_athena, "get_query", AsyncMock(return_value=current)
    )
    monkeypatch.setattr(migrate_redash_athena, "update_query_sql", update)
    monkeypatch.setattr(
        migrate_redash_athena,
        "validate",
        AsyncMock(side_effect=[None, RuntimeError("incompatible type")]),
    )
    with pytest.raises(RuntimeError, match="incompatible type"):
        asyncio.run(migrate_redash_athena.apply(path))
    update.assert_not_awaited()
