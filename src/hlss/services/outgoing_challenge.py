"""The challenge this device sent, while it waits for the opponent to answer.

"Criar" against a person sends a Lichess correspondence challenge; no game
exists until the opponent accepts. Until then the new-game screen shows a
waiting dialog ("Desafio enviado / esperando Tio Gui aceitar") instead of the
selection, and the challenge is kept in the instance's new-match state under
"pending" (see services/new_match_state.py), so it survives a restart.

While the instance is on that screen, every frame poll from LLSS calls
``poll``, which asks Lichess about the challenge at most once per
``CHECK_EVERY_S`` seconds and then:

  accepted            -> sync the new game and open it on the PLAY screen
  declined / canceled -> back to the selection, with a notice naming who said no
  gone (404)          -> back to the selection, "o desafio expirou"
  created / offline   -> keep waiting

``cancel`` withdraws the challenge (BTN_16 on the waiting dialog).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from sqlalchemy.orm import Session

from hlss.models import Instance, LichessAccount, ScreenType
from hlss.services.lichess import LichessService
from hlss.services.new_match_state import load_new_match_state, serialize_new_match_state

logger = logging.getLogger(__name__)

CHECK_EVERY_S = 10.0
_last_check: dict[str, float] = {}


def pending(instance: Instance) -> Optional[dict[str, Any]]:
    return load_new_match_state(instance).get("pending")


def remember(db: Session, instance: Instance, challenge_id: str, username: str,
             name: str, color: str) -> None:
    """Record a challenge this device just sent and show the waiting dialog."""
    state = load_new_match_state(instance)
    state.pop("notice", None)
    state["pending"] = {"id": challenge_id, "username": username, "name": name,
                        "color": color}
    instance.new_match_state = serialize_new_match_state(state)
    instance.current_screen = ScreenType.NEW_MATCH
    instance.current_game_id = None
    _last_check[instance.id] = time.monotonic()  # Lichess just answered; no need to ask
    db.commit()


def _finish(db: Session, instance: Instance, notice: Optional[str]) -> None:
    state = load_new_match_state(instance)
    state.pop("pending", None)
    if notice:
        state["notice"] = notice
    else:
        state.pop("notice", None)
    instance.new_match_state = serialize_new_match_state(state)
    db.commit()


def forget_if_opened(db: Session, instance: Instance, game: Any) -> None:
    """Drop the pending challenge when `game` is the one it became."""
    p = pending(instance)
    if p and (game.lichess_game_id or "").startswith(p["id"]):
        _finish(db, instance, None)


def cancel(db: Session, instance: Instance) -> tuple[bool, Optional[str]]:
    """Withdraw the pending challenge."""
    p = pending(instance)
    if not p:
        return False, None
    account = db.get(LichessAccount, instance.linked_account_id) if instance.linked_account_id else None
    if account and account.api_token:
        if not LichessService(account.api_token).cancel_challenge(p["id"]):
            return False, "Falha ao cancelar o desafio"
    _finish(db, instance, "Desafio cancelado")
    return True, "Desafio cancelado"


def poll(db: Session, instance: Instance, force: bool = False) -> bool:
    """Check the pending challenge; True when the screen has to be redrawn."""
    if instance.current_screen != ScreenType.NEW_MATCH:
        return False
    p = pending(instance)
    if not p:
        return False
    now = time.monotonic()
    if not force and now - _last_check.get(instance.id, 0.0) < CHECK_EVERY_S:
        return False
    _last_check[instance.id] = now

    account = db.get(LichessAccount, instance.linked_account_id) if instance.linked_account_id else None
    if account is None or not account.api_token:
        _finish(db, instance, None)
        return True
    try:
        info = LichessService(account.api_token).get_challenge(p["id"])
    except Exception as exc:  # noqa: BLE001 - offline: keep waiting, ask again later
        logger.warning("challenge %s: %r", p["id"], exc)
        return False

    name = p.get("name") or p.get("username") or "O adversário"
    if info is None:
        _finish(db, instance, f"O desafio a {name} expirou")
        return True
    status = info.get("status")
    if status == "accepted":
        return _open_game(db, instance, account, p, name)
    if status in ("declined", "canceled"):
        _finish(db, instance, f"{name} recusou o desafio" if status == "declined"
                else "Desafio cancelado")
        return True
    return False


def _open_game(db: Session, instance: Instance, account: LichessAccount,
               p: dict[str, Any], name: str) -> bool:
    from hlss.services import refresh_state
    from hlss.services.input_processor import InputProcessorService

    processor = InputProcessorService(db)
    try:
        processor.sync_active_games_for_account(account.id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sync after accept of %s: %r", p["id"], exc)
    game = processor._find_local_game(account.id, p["id"])
    if game is None or not (game.lichess_game_id or "").startswith(p["id"]):
        return False  # Lichess has not listed it yet; the next poll tries again
    _finish(db, instance, None)
    instance.current_screen = ScreenType.PLAY
    instance.current_game_id = game.id
    db.commit()
    refresh_state.mark(instance.id)
    return True
