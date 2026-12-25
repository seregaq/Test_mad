"""Install the approved DDL for the selected database."""

from pathlib import Path

from alembic import op

from app.db import schema

revision = "0001"
down_revision = None


def upgrade():
    ddl = (Path(__file__).resolve().parents[2] / "sql" / f"{schema}.sql").read_text()
    # Alembic owns the transaction. Preserve schema-local search_path in the original SQL.
    ddl = ddl.split("BEGIN;", 1)[1].split("-- revision: 0002", 1)[0]
    op.get_bind().exec_driver_sql(ddl, execution_options={"no_parameters": True})


def downgrade():
    raise RuntimeError("Initial financial schema is intentionally irreversible")
