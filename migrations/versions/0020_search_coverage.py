"""Снимок охвата полнотекстового поиска."""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "search_coverage",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("acts", sa.BigInteger, nullable=False),
        sa.Column("texts", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="search_coverage_singleton"),
    )


def downgrade() -> None:
    op.drop_table("search_coverage")
