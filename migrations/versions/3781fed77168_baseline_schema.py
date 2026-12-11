"""baseline schema

Revision ID: 3781fed77168
Revises: 
Create Date: 2026-12-11 17:46:06.067624

"""
from collections.abc import Sequence
from pathlib import Path

# import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3781fed77168'
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    schema_path = Path(__file__).resolve().parents[2] / "schema.sql"
    sql_content = schema_path.read_text(encoding="utf-8")

    statements = [stmt.strip() for stmt in sql_content.split(";") if stmt.strip()]

    for statement in statements:
        op.execute(statement)

#def downgrade() -> None:
#    """Downgrade schema."""
#    pass
