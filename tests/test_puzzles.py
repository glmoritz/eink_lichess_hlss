"""Lichess puzzles on the PLAY screen (services/puzzles.py)."""

import io
from datetime import datetime, timedelta

import chess
import httpx
import pytest
from PIL import Image

from hlss import buttons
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
from hlss.schemas import InputEventCreate
from hlss.services import focus, games_menu, puzzles
from hlss.services.input_processor import InputProcessorService
from hlss.services.renderer import RendererService

B = ButtonType


def item(pid, pgn, solution, rating=1400):
    return {"game": {"pgn": pgn}, "puzzle": {"id": pid, "rating": rating, "solution": solution}}


# White wins a knight in two moves (contrived, but legal throughout).
TWO = item("TWO", "e4 e5 Nf3 Nc6 Bb5 a6", ["b5c6", "d7c6", "f3e5"])
# Black mates; the "solution" is Qh4#.
MATE = item("MATE", "f3 e5 g4", ["d8h4"], 900)


class FakeLichess:
    batches: list = []
    sent: list = []
    error = None

    def __init__(self, token=None):
        pass

    def get_puzzles(self, count):
        if FakeLichess.error:
            raise FakeLichess.error
        return FakeLichess.batches.pop(0)

    def solve_puzzles(self, solutions, count):
        if FakeLichess.error:
            raise FakeLichess.error
        FakeLichess.sent.append([(s["id"], s["win"], s["rated"]) for s in solutions])
        last = solutions[-1]
        return {"rounds": [{"id": last["id"], "win": last["win"],
                            "ratingDiff": 6 if last["win"] else -7}],
                "glicko": {"rating": 1361.4}, "puzzles": [TWO, MATE]}


@pytest.fixture
def w(db_session, monkeypatch):
    FakeLichess.batches, FakeLichess.sent, FakeLichess.error = [[TWO, MATE]], [], None
    monkeypatch.setattr(puzzles, "LichessService", FakeLichess)
    db = db_session
    acc = LichessAccount(username="augusto_x", api_token="tok", is_enabled=True)
    db.add(acc)
    db.flush()
    inst = Instance(name="Augusto", llss_instance_id="inst_aug", linked_account_id=acc.id,
                    needs_configuration=False, current_screen=ScreenType.NEW_MATCH)
    db.add(inst)
    db.commit()
    monkeypatch.setattr(InputProcessorService, "sync_active_games_for_account",
                        lambda self, account_id: 0)

    async def draw(instance_id):
        return instances._render_frame(inst, db).id

    monkeypatch.setattr(instances, "_render_and_submit_frame", draw)
    yield db, inst, acc
    games_menu.close(inst.id)


def press(w, button, kind="PRESS"):
    """A key press as LLSS sends it, frame included."""
    db, inst, _ = w
    return instances.receive_instance_input(
        "inst_aug", InputEventCreate(button=button.value, event_type=kind,
                                     timestamp=datetime.utcnow()), None, db, {})


def open_first(w):
    press(w, buttons.APP_MENU)
    assert press(w, B.BTN_6).status.value == "NEW_FRAME"
    return w[0].get(Game, w[1].current_game_id)


def test_menu_opens_a_puzzle_after_the_opponents_last_move(w):
    game = open_first(w)
    assert w[1].current_screen == ScreenType.PLAY and not games_menu.is_open(w[1].id)
    assert game.backend == "puzzle" and game.player_color == GameColor.WHITE
    assert game.moves == "a7a6" and chess.Board(game.fen).turn == chess.WHITE
    view = RendererService()._build_play_view(game, "augusto_x", w[0])
    assert view["title"] == "Ache o melhor lance"
    assert view["top_keys"] == {2: "Jogos ▾", 3: "◀", 4: "▶", 6: "Solução"}
    # it has its own key, so it isn't listed among the games
    assert InputProcessorService(w[0]).navigable_games(w[1], sync=False) == []


def test_solving_with_the_keys(w):
    game = open_first(w)
    press(w, B.BTN_3)                      # bishop
    press(w, B.BTN_3)                      # c-file
    press(w, B.BTN_6, "LONG_PRESS")        # c6, sent straight away
    assert game.moves == "a7a6 b5c6 d7c6"  # with the reply
    assert game.status == GameStatus.STARTED and FakeLichess.sent == []
    puzzles.submit_move(w[0], game, "f3e5")
    assert game.status == GameStatus.VARIANT_END
    assert FakeLichess.sent == [[("TWO", True, True)]]
    view = RendererService()._build_play_view(game, "augusto_x", w[0])
    assert view["title"] == "Resolvido!"
    assert view["preview_lines"] == ["Nota: 1361 (+6)", "Problema: 1400"]

    row = game.id
    press(w, B.BTN_1)                      # only "Próximo" does anything
    assert game.status == GameStatus.VARIANT_END
    press(w, B.BTN_8)
    assert game.id == row and puzzles.load(game)["id"] == "MATE"
    assert game.player_color == GameColor.BLACK and game.status == GameStatus.STARTED


def test_a_wrong_move_is_a_loss_once_and_can_be_retried(w):
    game = open_first(w)
    fen = game.fen
    for uci in ("d2d3", "e1g1"):
        puzzles.submit_move(w[0], game, uci)
    assert game.fen == fen and game.status == GameStatus.STARTED
    assert FakeLichess.sent == [[("TWO", False, True)]]
    view = RendererService()._build_play_view(game, "augusto_x", w[0])
    assert view["title"] == "O-O: tente outro"
    puzzles.submit_move(w[0], game, "b5c6")
    puzzles.submit_move(w[0], game, "f3e5")
    assert game.status == GameStatus.VARIANT_END and len(FakeLichess.sent) == 1
    view = RendererService()._build_play_view(game, "augusto_x", w[0])
    assert view["title"] == "Certo, com erro"
    assert view["preview_lines"][0] == "Nota: 1361 (-7)"


def test_solution_needs_a_long_press_and_is_a_loss(w):
    game = open_first(w)
    assert press(w, B.BTN_15).notice == "Segure para ver a solucao"
    assert game.status == GameStatus.STARTED
    assert press(w, B.BTN_16, "LONG_PRESS").status.value == "NO_CHANGE"  # never resigns
    press(w, B.BTN_15, "LONG_PRESS")
    assert game.status == GameStatus.VARIANT_END
    assert game.moves == "a7a6 b5c6 d7c6 f3e5"
    assert FakeLichess.sent == [[("TWO", False, True)]]


def test_any_mate_is_accepted(w):
    # Two mates in one; Lichess lists only one of them.
    FakeLichess.batches = [[item(
        "ANY", "e4 e5 Bc4 Nc6 Qh5 Nf6", ["h5f7"])]]
    game = open_first(w)
    p = puzzles.load(game)
    p["solution"] = ["c4f7"]               # pretend another move was expected
    puzzles._save(game, p)
    puzzles.submit_move(w[0], game, "h5f7")
    assert game.status == GameStatus.VARIANT_END and FakeLichess.sent == [[("ANY", True, True)]]


def test_results_wait_while_lichess_is_unreachable(w):
    game = open_first(w)
    FakeLichess.error = httpx.ConnectError("offline")
    puzzles.submit_move(w[0], game, "d2d3")
    puzzles.show_solution(w[0], game)
    assert press(w, B.BTN_8).status.value == "NEW_FRAME"  # one was fetched ahead
    FakeLichess.error = None
    puzzles.submit_move(w[0], game, "d8h4")
    assert FakeLichess.sent == [[("TWO", False, True), ("MATE", True, True)]]
    assert puzzles.load(game)["outbox"] == []


def test_a_fetch_failure_leaves_the_menu_open(w):
    FakeLichess.error = httpx.ConnectError("offline")
    press(w, buttons.APP_MENU)
    r = press(w, B.BTN_6)
    assert (r.status.value, r.message) == ("ERROR", "Falha ao buscar problemas")
    assert games_menu.is_open(w[1].id)


def test_auto_open_waits_for_an_idle_puzzle(w):
    db, inst, acc = w
    puzzle = open_first(w)
    g = Game(lichess_game_id="GAME0001abcd", account_id=acc.id, player_color=GameColor.WHITE,
             opponent_username="glmoritz", status=GameStatus.STARTED, is_my_turn=True,
             fen=chess.STARTING_FEN, moves="")
    db.add(g)
    db.commit()
    frame = db.get(Frame, inst.last_frame_id)
    for age, jumps in ((200, False), (301, True)):
        frame.created_at = datetime.utcnow() - timedelta(seconds=age)
        db.commit()
        assert focus.jump(db, inst) is jumps
    assert inst.current_game_id == g.id
    # back to the same unfinished puzzle, without fetching another
    assert puzzles.open_puzzle(db, inst) == (True, None)
    assert inst.current_game_id == puzzle.id and puzzles.load(puzzle)["id"] == "TWO"


def test_puzzle_screens_are_pure_black_and_white(w):
    game = open_first(w)
    rs = RendererService()
    for _ in range(2):
        for mode in ("2d", "3d"):
            png = rs.render_play_screen_pil(game.id, "augusto_x", w[0], view_mode=mode)
            assert set(Image.open(io.BytesIO(png)).convert("L").getdata()) <= {0, 255}
        puzzles.show_solution(w[0], game)
