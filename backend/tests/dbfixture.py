"""
A throw-away database for tests that need real concurrency: SQLite always, and PostgreSQL as well when CI (or you)
set TEST_POSTGRES_URL to any database on a PostgreSQL server. On PostgreSQL each test gets its own brand-new database
(created on that server and dropped afterwards), so it never touches the data of another test.
"""
import os
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.database import Base

KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL", "").strip(), reason="set TEST_POSTGRES_URL to also run this on PostgreSQL (CI does)"))]


def make_engine(kind: str, tmp_path):
    """Returns (engine, cleanup). The schema is created."""
    if kind == "sqlite":
        engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False, "timeout": 10})
        Base.metadata.create_all(bind=engine)
        return engine, engine.dispose
    server = make_url(os.environ["TEST_POSTGRES_URL"].strip())
    name = f"printq_t3_{secrets.token_hex(5)}"
    admin = create_engine(server.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(server.set(database=name), pool_size=30, max_overflow=10)
    Base.metadata.create_all(bind=engine)

    def cleanup():
        engine.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()

    return engine, cleanup
