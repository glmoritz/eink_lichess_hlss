"""The device opens a game with news by itself (services/focus.py)."""

import json
from datetime import datetime, timedelta

import chess
import pytest

from hlss.models import (
    ButtonType,
    Frame,
    Game,
    GameColor,
    GameStatus,
    Instance,
    LichessAccount,
    ScreenType,
)
from hlss.routers import instances
from hlss.services import focus, games_menu, input_processor
from hlss.services.input_processor import InputProcessorService
from hlss.services.new_match_state import load_new_match_state, serialize_new_match_state


@pytest.fixture
def w(db_session):
    db = db_session
    acc = LichessAccount(username="augusto_x", api_token="tok", is_enabled=True)
    db.add(acc)
    db.flush()
    inst = Instance(name="Augusto", llss_instance_id="inst_aug", linked_account_id=acc.id,
                    needs_configuration=False, current_screen=ScreenType.NEW_MATCH)
    db.add(inst)
    db.commit()

    class W:
        pass

    w = W()
    w.db, w.acc, w.inst, n = db, acc, inst, iter(range(1, 99))

    def game(my_turn=False, **kw):
        g = Game(lichess_game_id=f"GAME{next(n):04d}abcd", account_id=acc.id,
                 player_color=GameColor.WHITE, opponent_username="glmoritz",
                 status=GameStatus.STARTED, is_my_turn=my_turn, fen=chess.STARTING_FEN,
                 initial_fen=chess.STARTING_FEN, moves="", **kw)
        focus.mark_seen(g)
        db.add(g)
        db.commit()
        return g

    def opponent_moves(g, seconds_left=None):
        board = chess.Board(g.fen)
        board.push(next(iter(board.legal_moves)))
        g.fen, g.is_my_turn = board.fen(), True
        if seconds_left is not None:
            g.raw_json = json.dumps({"secondsLeft": seconds_left})
        db.commit()

    def show(g, seconds_ago=3600):
        inst.current_screen, inst.current_game_id = ScreenType.PLAY, g.id
        frame = instances._render_frame(inst, db)
        frame.created_at = datetime.utcnow() - timedelta(seconds=seconds_ago)
        db.commit()

    w.game, w.opponent_moves, w.show = game, opponent_moves, show
    yield w
    games_menu.close(inst.id)
    focus._last_sync.pop(inst.id, None)


def test_opens_the_game_where_the_opponent_moved(w):
    a, b = w.game(), w.game()
    w.show(a)
    assert focus.jump(w.db, w.inst) is False
    w.opponent_moves(b)
    assert focus.jump(w.db, w.inst) is True
    assert w.inst.current_game_id == b.id


def test_stays_when_the_game_on_screen_has_a_move(w):
    a, b = w.game(), w.game()
    w.show(a)
    w.opponent_moves(b)
    w.opponent_moves(a)
    assert focus.jump(w.db, w.inst) is False
    a.is_my_turn = False                       # we answer: now the other one opens
    w.show(a)
    assert focus.jump(w.db, w.inst) is True and w.inst.current_game_id == b.id


def test_the_longest_waiting_move_opens_first(w):
    a, b, c = w.game(), w.game(), w.game()
    w.show(a, seconds_ago=5)                   # held: only noted
    w.opponent_moves(c)
    assert focus.jump(w.db, w.inst) is False and c.news_at
    w.opponent_moves(b)
    w.show(a)
    assert focus.jump(w.db, w.inst) is True and w.inst.current_game_id == c.id


def test_moves_found_together_are_ordered_by_the_clock(w):
    a, b, c = w.game(), w.game(), w.game()
    w.show(a)
    w.opponent_moves(b, seconds_left=250000)
    w.opponent_moves(c, seconds_left=100000)
    assert focus.jump(w.db, w.inst) is True and w.inst.current_game_id == c.id


def test_a_move_already_seen_does_not_pull_the_player_back(w):
    a, b = w.game(), w.game()
    w.opponent_moves(b)
    w.show(b)
    w.show(a)
    assert focus.jump(w.db, w.inst) is False


def test_an_ended_game_is_news_and_is_held_longer(w):
    a, b = w.game(), w.game()
    w.show(a)
    b.status = GameStatus.RESIGN
    w.db.commit()
    assert focus.jump(w.db, w.inst) is True and w.inst.current_game_id == b.id
    w.show(b, seconds_ago=60)
    w.opponent_moves(a)
    assert focus.jump(w.db, w.inst) is False
    w.show(b, seconds_ago=301)
    assert focus.jump(w.db, w.inst) is True and w.inst.current_game_id == a.id


def test_an_open_menu_is_held_then_closed(w):
    a, b = w.game(), w.game()
    w.show(a, seconds_ago=60)
    games_menu.open_menu(w.inst.id)
    w.opponent_moves(b)
    assert focus.jump(w.db, w.inst) is False
    w.show(a, seconds_ago=301)
    assert focus.jump(w.db, w.inst) is True and not games_menu.is_open(w.inst.id)


def test_a_local_game_of_another_device_is_ignored(w):
    a = w.game()
    b = w.game(instance_id="some-other-device")
    w.show(a)
    w.opponent_moves(b)
    assert focus.jump(w.db, w.inst) is False


def test_poll_on_the_new_game_screen_opens_the_accepted_game(w, monkeypatch):
    synced = []
    monkeypatch.setattr(InputProcessorService, "sync_active_games_for_account",
                        lambda self, account_id: synced.append(account_id))

    async def submit(instance, frame, session):
        return None

    monkeypatch.setattr(instances, "_submit_frame", submit)
    b = w.game()
    w.inst.new_match_state = serialize_new_match_state(
        {"adversary_id": None, "color": "white", "pending": {"id": b.lichess_game_id[:8]}})
    w.db.commit()
    monkeypatch.setattr("hlss.services.outgoing_challenge.poll", lambda *a, **k: False)
    w.opponent_moves(b)
    meta = instances.get_frame_metadata("inst_aug", w.db, {})
    assert synced == [w.acc.id] and meta.screen_type == "play"
    assert w.inst.current_game_id == b.id
    assert "pending" not in load_new_match_state(w.inst)
    assert b.seen_state == focus._state(b) and b.news_at is None
    assert w.db.get(Frame, w.inst.last_frame_id) is not None


# ---- Stockfish: Lichess's for a Lichess account, ours without a token ----


@pytest.fixture
def ai(w, monkeypatch):
    calls = []

    class FakeLichess:
        def __init__(self, token=None):
            pass

        def create_ai_challenge(self, level, color):
            calls.append((level, color))
            return {"id": "AIGAME01"}

    monkeypatch.setattr(input_processor, "LichessService", FakeLichess)

    def sync(self, account_id):
        w.db.add(Game(lichess_game_id="AIGAME01wxyz", account_id=account_id,
                      player_color=GameColor.WHITE, opponent_username="Stockfish level 2",
                      status=GameStatus.STARTED, is_my_turn=True))
        w.db.commit()

    monkeypatch.setattr(InputProcessorService, "sync_active_games_for_account", sync)
    w.inst.new_match_state = serialize_new_match_state({"adversary_id": "ai-2", "color": "white"})
    w.db.commit()
    return calls


def press(w, button):
    return InputProcessorService(w.db).process_button(w.inst, button)


def test_stockfish_is_the_lichess_one(w, ai):
    assert press(w, ButtonType.BTN_5) == (True, "Stockfish nível 2: jogo iniciado")
    game = w.db.get(Game, w.inst.current_game_id)
    assert ai == [(2, "white")]
    assert game.backend == "lichess" and game.lichess_game_id == "AIGAME01wxyz"


def test_rematch_of_an_old_local_game_goes_to_lichess(w, ai):
    old = w.game(backend="local")
    old.opponent_username, old.status = "Stockfish level 1", GameStatus.MATE
    w.show(old)
    assert press(w, ButtonType.BTN_8)[0] and ai == [(1, "white")]
    assert w.db.get(Game, w.inst.current_game_id).backend == "lichess"


def test_unlisted_game_does_not_open_another_one(w, ai, monkeypatch):
    w.game(my_turn=True)
    monkeypatch.setattr(InputProcessorService, "sync_active_games_for_account",
                        lambda self, account_id: 0)
    assert press(w, ButtonType.BTN_5)[0]
    assert w.inst.current_screen == ScreenType.NEW_MATCH and w.inst.current_game_id is None
    assert load_new_match_state(w.inst)["notice"] == "Jogo criado, abrindo..."


def test_without_a_token_the_local_engine_plays(w, ai):
    w.acc.api_token = None
    w.db.commit()
    assert press(w, ButtonType.BTN_5)[0] and ai == []
    assert w.db.get(Game, w.inst.current_game_id).backend == "local"
