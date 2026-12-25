from alembic import context

from app.db import engine

with engine.connect() as conn:
    context.configure(connection=conn, version_table_schema="public")
    with context.begin_transaction():
        context.run_migrations()
