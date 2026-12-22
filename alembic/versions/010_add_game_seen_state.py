"""Remember which position of each game the player has seen

Lets the device open a game with a new move by itself, once per move
(see src/hlss/services/focus.py). Existing games start as seen, so the
first poll after the upgrade does not jump to an old, abandoned game.

Revision ID: 010_add_game_seen_state
Revises: 009_add_top_row_buttons
Create Date: 2026-12-22

"""

import sqlalchemy as sa
from alembic import op


revision = "010_add_game_seen_state"
down_revision = "009_add_top_row_buttons"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().opts.get("schema", "lichess")
    op.add_column("games", sa.Column("seen_state", sa.String(128), nullable=True), schema=schema)
    op.add_column("games", sa.Column("news_at", sa.DateTime(), nullable=True), schema=schema)
    # Same text as focus._state(): status name and piece placement. updated_at
    # is left alone: the games menu lists what changed in the last two days.
    op.execute(
        f"UPDATE {schema}.games SET seen_state = "
        "CAST(status AS VARCHAR) || ':' || split_part(coalesce(fen, ''), ' ', 1)"
    )


def downgrade() -> None:
    schema = op.get_context().opts.get("schema", "lichess")
    op.drop_column("games", "news_at", schema=schema)
    op.drop_column("games", "seen_state", schema=schema)
