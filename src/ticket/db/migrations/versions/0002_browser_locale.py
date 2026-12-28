"""keep the browser language apart from a chosen one

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("browser_locale", sa.String(length=20), nullable=True))
    # the first login stored the detected language as if it had been chosen
    op.execute("UPDATE users SET browser_locale = locale, locale = NULL")


def downgrade() -> None:
    op.execute("UPDATE users SET locale = COALESCE(locale, browser_locale)")
    op.drop_column("users", "browser_locale")
