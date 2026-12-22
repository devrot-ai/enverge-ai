"""Add nullable ownership to user-scoped resources.

Revision ID: a41b2d8e6c03
Revises: c7a13e5f04b2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a41b2d8e6c03"
down_revision: str | Sequence[str] | None = "c7a13e5f04b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("worlds", "tasks", "runs", "curriculum_states", "experiments", "jobs")


def upgrade() -> None:
    connection = op.get_bind()
    for table in _TABLES:
        inspector = sa.inspect(connection)
        columns = {column["name"] for column in inspector.get_columns(table)}
        indexes = {index["name"] for index in inspector.get_indexes(table)}
        if "owner_id" not in columns:
            op.add_column(table, sa.Column("owner_id", sa.String(length=256), nullable=True))
        if f"ix_{table}_owner_id" not in indexes:
            op.create_index(f"ix_{table}_owner_id", table, ["owner_id"], unique=False)


def downgrade() -> None:
    connection = op.get_bind()
    for table in reversed(_TABLES):
        inspector = sa.inspect(connection)
        columns = {column["name"] for column in inspector.get_columns(table)}
        indexes = {index["name"] for index in inspector.get_indexes(table)}
        if f"ix_{table}_owner_id" in indexes:
            op.drop_index(f"ix_{table}_owner_id", table_name=table)
        if "owner_id" in columns:
            op.drop_column(table, "owner_id")
