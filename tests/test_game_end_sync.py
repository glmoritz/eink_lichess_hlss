"""A Lichess game that ends while LLSS polls: the poll finds the final state,
rebuilds the position and draws the game-over screen."""

import chess
import pytest

from hlss.models import Game, GameColor, GameStatus, Instance, LichessAccount, ScreenType
from hlss.routers import instances
from hlss.services import input_processor

BEFORE = "f2f3 e7e5 g2g4"
MATE = BEFORE + " d8h4"


def fen_after(moves):
    board = chess.Board()
    for uci in moves.split():
        board.push_uci(uci)
    return board.fen()


@pytest.fixture
def poll(db_session, monkeypatch):
    """Poll a game last seen after BEFORE; Lichess now says it ended."""
    final = {}

    class FakeLichess:
        def __init__(self, token=None):
            pass

        def get_ongoing_games(self, *_, **__):
            return []

        def get_challenges(self):
            return {}

        def get_game_stream(self, game_id):
            # As Lichess sends it: the moves, but no FEN or last move.
            yield {"type": "gameFull", "initialFen": "startpos",
                   "state": {"type": "gameState", **final}}

    monkeypatch.setattr(input_processor, "LichessService", FakeLichess)
    drawn = []

    async def submit(instance, frame, session):
        drawn.append(frame.id)
        frame.llss_frame_id = f"frame_{len(drawn)}"
        session.commit()
        return frame.llss_frame_id

    monkeypatch.setattr(instances, "_submit_frame", submit)

    acc = LichessAccount(username="augusto_x", api_token="tok", is_enabled=True)
    db_session.add(acc)
    db_session.flush()
    game = Game(lichess_game_id="GAME0001abcd", account_id=acc.id, player_color=GameColor.WHITE,
                opponent_username="glmoritz", status=GameStatus.STARTED, is_my_turn=False,
                fen=fen_after(BEFORE), initial_fen=chess.STARTING_FEN, moves=BEFORE,
                last_move="g2g4")
    db_session.add(game)
    db_session.flush()
    inst = Instance(name="Augusto", llss_instance_id="inst_aug", linked_account_id=acc.id,
                    needs_configuration=False, current_screen=ScreenType.PLAY,
                    current_game_id=game.id)
    db_session.add(inst)
    db_session.commit()

    def run(moves, status):
        final.update(moves=moves, status=status)
        return instances.get_frame_metadata("inst_aug", db_session, {})

    return run, game, drawn


def test_mate_by_the_opponent_is_drawn_once(poll):
    run, game, drawn = poll
    assert run(MATE, "mate").frame_id == "frame_1"
    assert game.status == GameStatus.MATE
    assert game.fen == fen_after(MATE) and chess.Board(game.fen).is_checkmate()
    assert game.last_move == "d8h4" and game.is_my_turn is False
    assert run(MATE, "mate").frame_id == "frame_1" and len(drawn) == 1


def test_resignation_without_a_move_is_drawn(poll):
    run, game, drawn = poll
    run(BEFORE, "resign")
    assert game.status == GameStatus.RESIGN and game.fen == fen_after(BEFORE)
    assert len(drawn) == 1
