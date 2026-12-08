import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

PG = os.environ.get("SAFET_TEST_PG")  # e.g. postgresql://postgres@localhost:55432/postgres


@pytest.fixture
def pg_dsn():
    """A throwaway database, or skip when no Postgres is configured for tests."""
    if not PG:
        pytest.skip("set SAFET_TEST_PG to a Postgres DSN to run the SQL tests")
    import psycopg

    name = "safet_" + uuid.uuid4().hex[:8]
    with psycopg.connect(PG, autocommit=True) as c:
        c.execute(f"create database {name}")
    dsn = psycopg.conninfo.make_conninfo(PG, dbname=name)
    yield dsn
    with psycopg.connect(PG, autocommit=True) as c:
        c.execute(f"drop database {name} with (force)")
