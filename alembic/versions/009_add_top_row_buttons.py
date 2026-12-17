"""Add the v2 top-row keys BTN_11..BTN_16 to the buttontype enum

Key contract v2 names every key by position (see src/hlss/buttons.py).
The v1 labels ENTER/ESC/HL_LEFT/HL_RIGHT stay in the type: old rows use
them, and Postgres cannot drop an enum label anyway.

Revision ID: 009_add_top_row_buttons
Revises: 008_add_frame_full_refresh
Create Date: 2026-12-17

"""

from alembic import op


revision = "009_add_top_row_buttons"
down_revision = "008_add_frame_full_refresh"
branch_labels = None
depends_on = None

NEW_LABELS = ("BTN_11", "BTN_12", "BTN_13", "BTN_14", "BTN_15", "BTN_16")


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return  # SQLite stores the enum as VARCHAR: nothing to alter
    schema = op.get_context().opts.get("schema", "lichess")
    # Postgres 12+ allows ADD VALUE inside a transaction as long as the new
    # value is not used in it, which this migration never does. (No
    # autocommit_block: env.py's SET search_path already opened the
    # connection's transaction, so alembic has none of its own to leave.)
    for label in NEW_LABELS:
        op.execute(f"ALTER TYPE {schema}.buttontype ADD VALUE IF NOT EXISTS '{label}'")


def downgrade() -> None:
    # Postgres cannot remove a label from an enum type. The extra labels are
    # harmless to the previous revision, which simply never writes them.
    pass
