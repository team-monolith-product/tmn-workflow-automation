import os
from pathlib import Path

import pytest

from service.db import connect


@pytest.fixture
def knowledge_db():
    dsn = os.environ.get("KNOWLEDGE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("KNOWLEDGE_TEST_DATABASE_URL")
    with connect(dsn) as conn:
        source = Path("migrations/knowledge/001_init.sql").read_text(encoding="utf8")
        for name in ("data_source", "item"):
            definition = source.split(f"CREATE TABLE {name} (")[1].split("\n);")[0]
            conn.execute(f"CREATE TEMP TABLE {name} ({definition}\n)")
        migration = Path("migrations/knowledge/009_file_items.sql").read_text(
            encoding="utf8"
        )
        conn.execute(migration.split("CREATE INDEX item_title_lower_bigm")[0])
        yield conn
