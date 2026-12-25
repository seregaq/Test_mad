"""Install the change feed, reconciliation audit and payment failure handling."""

from pathlib import Path

from alembic import op

from app.db import schema

revision = "0002"
down_revision = "0001"


def upgrade():
    # Keep the standalone psql scripts and the Alembic upgrade on the same DDL.
    ddl = (Path(__file__).resolve().parents[2] / "sql" / f"{schema}.sql").read_text()
    ddl = ddl.split("-- revision: 0002", 1)[1].rsplit("COMMIT;", 1)[0]
    op.get_bind().exec_driver_sql(ddl, execution_options={"no_parameters": True})


def downgrade():
    raise RuntimeError("Cannot discard payment decisions and reconciliation history")
