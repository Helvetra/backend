"""One payment reference per subscription

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-21

A purchase (App Store original transaction, Stripe subscription) may back
only one subscription row, so one payment cannot unlock several accounts.
See helvetra/backend#94.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9d0e1f2a3b4"
down_revision: Union[str, Sequence[str], None] = "b8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Rows without a payment reference stay unconstrained."""
    op.create_index(
        "ux_subscriptions_source_external_id",
        "subscriptions",
        ["source", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ux_subscriptions_source_external_id", table_name="subscriptions")
