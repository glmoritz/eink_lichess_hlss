"""Lichess puzzles, played on the PLAY screen.

A puzzle is a ``Game`` row with backend "puzzle", so entering moves, the 2D/3D
views and restarts work as in any game. Each account has one such row; the next
puzzle overwrites it. Its ``initial_fen``/``moves`` hold the opponent's last
move plus what was played since, ``status`` is STARTED while solving and
VARIANT_END afterwards, and ``raw_json`` holds the rest (see ``load``).

As on Lichess, the first wrong move (or asking for the solution) makes it a
loss, but the player can go on trying. The result is sent to Lichess at that
moment, rated, which updates the account's puzzle rating; the reply brings the
next puzzles, so moving on needs no request. A result that can't be sent waits
in "outbox" and goes with a later one.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Optional

import chess
import httpx
from sqlalchemy.orm import Session

from hlss.models import Game, GameColor, GameStatus, Instance, LichessAccount, ScreenType
from hlss.services import refresh_state
from hlss.services.backends import BACKEND_PUZZLE
from hlss.services.lichess import LichessService

logger = logging.getLogger(__name__)

BATCH = 5


def load(game: Game) -> dict[str, Any]:
    """The puzzle's own state:

    id, rating, solution (UCI list, the player's moves and the replies),
    failed, shown (the solution was asked for), wrong (SAN of the last wrong
    move), result ({"rating", "diff"} from Lichess), queue (puzzles fetched
    ahead, as Lichess sends them), outbox (results not sent yet).
    """
    try:
        data = json.loads(game.raw_json or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save(game: Game, p: dict[str, Any]) -> None:
    game.raw_json = json.dumps(p)


def _find(db: Session, account_id: str) -> Optional[Game]:
    return db.query(Game).filter(
        Game.account_id == account_id, Game.backend == BACKEND_PUZZLE
    ).order_by(Game.created_at).first()


def open_puzzle(db: Session, instance: Instance) -> tuple[bool, Optional[str]]:
    """Show the puzzle being solved, or a new one."""
    account = (db.get(LichessAccount, instance.linked_account_id)
               if instance.linked_account_id else None)
    if account is None or not account.api_token:
        return False, "Conta Lichess necessaria"
    game = _find(db, account.id)
    if game is None or game.status != GameStatus.STARTED:
        game, error = _start(db, account, game)
        if game is None:
            return False, error
    instance.current_screen = ScreenType.PLAY
    instance.current_game_id = game.id
    db.commit()
    refresh_state.mark(instance.id)
    return True, None


def _start(db: Session, account: LichessAccount,
           game: Optional[Game]) -> tuple[Optional[Game], Optional[str]]:
    old = load(game) if game is not None else {}
    queue = list(old.get("queue") or [])
    if not queue:
        try:
            queue = LichessService(account.api_token).get_puzzles(BATCH)
        except httpx.HTTPStatusError as exc:
            logger.warning("puzzles for %s: %r", account.username, exc)
            if exc.response.status_code in (401, 403):
                return None, "Conta sem permissao para problemas"
            return None, "Falha ao buscar problemas"
        except Exception as exc:  # noqa: BLE001
            logger.warning("puzzles for %s: %r", account.username, exc)
            return None, "Falha ao buscar problemas"

    while queue:
        item = queue.pop(0)
        try:
            before, last, board, solution = _position(item)
        except Exception:
            logger.exception("unusable puzzle skipped")
            continue
        if game is None:
            game = Game(account_id=account.id, backend=BACKEND_PUZZLE,
                        lichess_game_id=f"puzzle-{uuid.uuid4()}")
            db.add(game)
        game.opponent_username = "Problema"
        game.player_color = GameColor.WHITE if board.turn == chess.WHITE else GameColor.BLACK
        game.status = GameStatus.STARTED
        game.is_my_turn = True
        game.initial_fen, game.moves, game.last_move = before, last, last
        game.fen = board.fen()
        game.move_state = None
        _save(game, {"id": item["puzzle"]["id"], "rating": item["puzzle"].get("rating"),
                     "solution": solution, "queue": queue, "outbox": old.get("outbox") or []})
        db.commit()
        return game, None
    return None, "Nenhum problema disponivel"


def _position(item: dict[str, Any]) -> tuple[str, str, chess.Board, list[str]]:
    """(FEN before the opponent's last move, that move, the board to solve,
    solution). Lichess's PGN stops at the puzzle's first position."""
    board = chess.Board()
    before = board.fen()
    for san in item["game"]["pgn"].split():
        before = board.fen()
        board.push_san(san)
    check, solution = board.copy(), []
    for uci in item["puzzle"]["solution"]:
        solution.append(check.push_uci(uci).uci())  # raises if it isn't legal here
    if not solution:
        raise ValueError("puzzle without a solution")
    return before, board.peek().uci(), board, solution


def _push(game: Game, board: chess.Board, move: chess.Move) -> None:
    board.push(move)
    game.moves = f"{game.moves} {move.uci()}"
    game.last_move = move.uci()
    game.fen = board.fen()


def submit_move(db: Session, game: Game, uci: str) -> None:
    """Check the player's move against the solution and play the reply."""
    if game.status != GameStatus.STARTED:
        return
    p = load(game)
    solution = p["solution"]
    done = len(game.moves.split()) - 1  # the first one is the opponent's last move
    board = chess.Board(game.fen)
    move = chess.Move.from_uci(uci)
    if move not in board.legal_moves:
        return
    game.move_state = None
    san = board.san(move)
    after = board.copy()
    after.push(move)
    # Lichess accepts any mate, not just the one in the solution.
    mate = after.is_checkmate()
    if move.uci() != solution[done] and not mate:
        p["wrong"] = san
        _fail(game, p)
        _save(game, p)
        db.commit()
        return

    p["wrong"] = None
    _push(game, board, move)
    if mate or done + 1 >= len(solution):
        _finish(game, p)
    else:
        _push(game, board, chess.Move.from_uci(solution[done + 1]))
        if done + 2 >= len(solution):
            _finish(game, p)
    _save(game, p)
    db.commit()


def show_solution(db: Session, game: Game) -> bool:
    """Play out the rest of the solution; counts as a loss."""
    if game.status != GameStatus.STARTED:
        return False
    p = load(game)
    p["shown"], p["wrong"] = True, None
    game.move_state = None
    board = chess.Board(game.fen)
    for uci in p["solution"][len(game.moves.split()) - 1:]:
        _push(game, board, chess.Move.from_uci(uci))
    _fail(game, p)
    _finish(game, p)
    _save(game, p)
    db.commit()
    return True


def _fail(game: Game, p: dict[str, Any]) -> None:
    if not p.get("failed"):
        p["failed"] = True
        _report(game, p, win=False)


def _finish(game: Game, p: dict[str, Any]) -> None:
    game.status = GameStatus.VARIANT_END
    game.is_my_turn = False
    if not p.get("failed"):
        _report(game, p, win=True)


def _report(game: Game, p: dict[str, Any], win: bool) -> None:
    """Send the result (and any that waited); keep the puzzles in the reply."""
    outbox = [r for r in p.get("outbox") or [] if r["id"] != p["id"]]
    outbox.append({"id": p["id"], "win": win, "rated": True})
    p["outbox"] = outbox
    try:
        reply = LichessService(game.account.api_token).solve_puzzles(outbox, BATCH)
    except httpx.HTTPStatusError as exc:
        logger.warning("puzzle result: %r", exc)
        code = exc.response.status_code
        if 400 <= code < 500 and code not in (408, 429):
            p["outbox"] = []  # refused for good: sending it again won't help
        return
    except Exception as exc:  # noqa: BLE001 - offline: it goes with a later result
        logger.warning("puzzle result: %r", exc)
        return
    p["outbox"] = []
    diff = next((r.get("ratingDiff") for r in reply.get("rounds") or []
                 if r.get("id") == p["id"]), None)
    rating = (reply.get("glicko") or {}).get("rating")
    if rating is not None:
        p["result"] = {"rating": round(rating), "diff": diff}
    # Newer picks fit the new rating better than the ones fetched before.
    fresh = [i for i in reply.get("puzzles") or [] if i["puzzle"]["id"] != p["id"]]
    if fresh:
        p["queue"] = fresh


def decorate_view(view: dict, game: Game) -> None:
    """Turn the PLAY view of a puzzle's Game into the puzzle screen."""
    p = load(game)
    keys = view["top_keys"]
    composing = keys.pop(7, None) == "Voltar"
    keys.pop(6, None)
    view["puzzle"] = True
    if game.status == GameStatus.STARTED:
        keys[6] = "Solução"
        if composing:
            keys[7] = "Voltar"
        if p.get("wrong"):
            view["title"] = f"{p['wrong']}: tente outro"
        elif len(game.moves.split()) > 1:
            view["title"] = "Certo! Continue"
        else:
            view["title"] = "Ache o melhor lance"
        return

    if p.get("shown"):
        view["title"] = "Solução"
    elif p.get("failed"):
        view["title"] = "Certo, com erro"
    else:
        view["title"] = "Resolvido!"
    result = p.get("result") or {}
    lines = []
    if result.get("rating") is not None:
        diff = result.get("diff")
        lines.append(f"Nota: {result['rating']}" + (f" ({diff:+d})" if diff else ""))
    if p.get("rating"):
        lines.append(f"Problema: {p['rating']}")
    view["preview_lines"] = lines or ["Fim do problema"]
    view["preview_label"] = "Resultado:"
    view["buttons"] = [(" ", True, False)] * 10
    view["buttons"][7] = ("Próximo", True, False)
    view["loser_king"] = None
