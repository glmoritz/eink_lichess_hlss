"""Which game the device shows when something happens in one it isn't showing.

While LLSS polls, ``jump`` looks at every game of the instance's account and
opens the one with news: the opponent moved, a new game waits for our first
move, or a game ended. The rules:

  - The game on screen stays if it is our turn there. A puzzle only stays for
    ``LONG_HOLD_S`` after the last key press: it can be resumed from the menu.
  - With news in several games, the one that has waited longest opens first.
  - News counts once. Drawing a game marks it as seen, so looking around with
    ◀/▶ never bounces back to a move the player has already looked at.
  - Nothing moves right after a frame was drawn (``HOLD_S``), so a key press or
    the player's own move stays on screen for a moment. An open menu and a
    finished game stay longer (``LONG_HOLD_S``).

``Game.seen_state`` holds the position last drawn and ``Game.news_at`` when
unseen news was first noticed; both are stored so that a restart loses nothing.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from hlss.models import Frame, Game, GameStatus, Instance, ScreenType
from hlss.services import games_menu, refresh_state
from hlss.services.backends import BACKEND_PUZZLE, is_puzzle

HOLD_S = 30
LONG_HOLD_S = 300
SYNC_EVERY_S = 10.0  # Lichess sync while no game is on screen

_last_sync: dict[str, float] = {}


def sync_due(instance_id: str) -> bool:
    """Throttle for the Lichess sync on the new-game screen."""
    now = time.monotonic()
    last = _last_sync.get(instance_id)
    if last is not None and now - last < SYNC_EVERY_S:
        return False
    _last_sync[instance_id] = now
    return True


def _state(game: Game) -> str:
    # Status and piece placement. The rest of the FEN is left out: its counters
    # depend on whether Lichess or python-chess wrote it.
    return f"{game.status.name}:{(game.fen or '').split(' ')[0]}"


def mark_seen(game: Game) -> None:
    game.seen_state = _state(game)
    game.news_at = None


def _has_move(game: Game) -> bool:
    return game.status == GameStatus.STARTED and bool(game.is_my_turn)


def _is_news(game: Game) -> bool:
    ended = game.status not in (GameStatus.CREATED, GameStatus.STARTED)
    return (ended or _has_move(game)) and game.seen_state != _state(game)


def _seconds_left(game: Game) -> float:
    """Our clock, when Lichess gives one: of two moves noticed in the same
    poll, the one with less time left has been waiting longer."""
    try:
        return float(json.loads(game.raw_json or "{}").get("secondsLeft"))
    except (TypeError, ValueError, AttributeError):
        return float("inf")


def _held(db: Session, instance: Instance, current: Optional[Game]) -> bool:
    frame = db.get(Frame, instance.last_frame_id) if instance.last_frame_id else None
    if frame is None or frame.created_at is None:
        return False
    finished = current is not None and current.status not in (
        GameStatus.CREATED, GameStatus.STARTED)
    long = finished or games_menu.is_open(instance.id) or (
        current is not None and is_puzzle(current))
    hold = LONG_HOLD_S if long else HOLD_S
    return (datetime.utcnow() - frame.created_at).total_seconds() < hold


def jump(db: Session, instance: Instance) -> bool:
    """Open the game with the oldest news; True when the screen changed."""
    if not instance.linked_account_id or instance.current_screen not in (
        ScreenType.PLAY, ScreenType.NEW_MATCH
    ):
        return False

    news = [
        g for g in db.query(Game).filter(
            Game.account_id == instance.linked_account_id,
            Game.backend != BACKEND_PUZZLE,
            # A local match belongs to one device, not to the whole account.
            (Game.instance_id.is_(None)) | (Game.instance_id == instance.id),
        ) if _is_news(g)
    ]
    # Note when each one arrived even if nothing opens now: that is the order.
    now = datetime.utcnow()
    for game in news:
        if game.news_at is None:
            game.news_at = now
    db.commit()

    current = None
    if instance.current_screen == ScreenType.PLAY and instance.current_game_id:
        current = db.get(Game, instance.current_game_id)
    waiting = [g for g in news if g is not current]
    if not waiting:
        return False
    if current is not None and _has_move(current) and not is_puzzle(current):
        return False
    if _held(db, instance, current):
        return False

    game = min(waiting, key=lambda g: (g.news_at, _seconds_left(g), g.created_at))
    from hlss.services import outgoing_challenge

    outgoing_challenge.forget_if_opened(db, instance, game)
    games_menu.close(instance.id)
    instance.current_screen = ScreenType.PLAY
    instance.current_game_id = game.id
    db.commit()
    refresh_state.mark(instance.id)  # another board: a partial refresh would ghost
    return True
