"""One usage period per user and month

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-27

Two first requests of a month could each create a usage period. Every
later lookup for that user then failed until the month ended. Existing
duplicates are merged (usage added up) before the constraint is created.
See helvetra/backend#161.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d0e1f2a3b4c5"
down_revision: Union[str, Sequence[str], None] = "c9d0e1f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Merge duplicates into the oldest row of each group, then forbid them."""
    op.execute(
        """
        WITH groups AS (
            SELECT user_id, period_start,
                   (array_agg(id ORDER BY created_at, id))[1] AS keep_id,
                   sum(characters_used) AS used,
                   (array_agg(characters_limit ORDER BY created_at DESC, id DESC))[1] AS lim,
                   bool_or(alert_80_sent) AS a80,
                   bool_or(alert_100_sent) AS a100
            FROM usage_periods
            GROUP BY user_id, period_start
            HAVING count(*) > 1
        ),
        merged AS (
            UPDATE usage_periods u
            SET characters_used = g.used, characters_limit = g.lim,
                alert_80_sent = g.a80, alert_100_sent = g.a100
            FROM groups g
            WHERE u.id = g.keep_id
            RETURNING u.id
        )
        DELETE FROM usage_periods u
        USING groups g
        WHERE u.user_id = g.user_id AND u.period_start = g.period_start
          AND u.id <> g.keep_id
        """
    )
    op.create_index(
        "ux_usage_periods_user_period_start",
        "usage_periods",
        ["user_id", "period_start"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_usage_periods_user_period_start", table_name="usage_periods")
