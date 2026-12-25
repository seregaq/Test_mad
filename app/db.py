"""One engine per process. The operator and the store have separate databases and roles."""

import os

from sqlalchemy import create_engine, text

schema = os.getenv("DB_SCHEMA", "store")
if schema not in ("store", "provider"):
    raise ValueError("DB_SCHEMA")
engine = create_engine(
    os.environ["DATABASE_URL"],
    pool_pre_ping=True,
    hide_parameters=True,
    connect_args={
        "options": f"-c search_path={schema},pg_catalog -c timezone=UTC -c lock_timeout=5000 -c statement_timeout=30000",
        "connect_timeout": 5,
    },
    isolation_level="READ COMMITTED",
)


def execute(db, statement, **args):
    return db.execute(text(statement), args)


def one(db, statement, **args):
    return execute(db, statement, **args).mappings().one_or_none()
