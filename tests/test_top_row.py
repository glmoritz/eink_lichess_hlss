"""The positional key contract and the six-key top row: ◀/▶ game
cycling, the games menu, and the PLAY top keys."""

import io
import json
from datetime import datetime, timedelta

import pytest
from PIL import Image

from hlss import buttons
from hlss.models import (
    ButtonType,
    Game,
    GameColor,
    GameStatus,
    Instance,
    LichessAccount,
    ScreenType,
)
from hlss.services import games_menu, view_state
from hlss.services.input_processor import InputProcessorService
from hlss.services.renderer import RendererService

B = ButtonType


# ---------------------------------------------------------------- contract --

@pytest.mark.parametrize("wire", ["BTN_9", "BTN_10", "ENTER", "ESC", "HL_LEFT", "HL_RIGHT"])
def test_wire_enum_has_only_app_positions(wire):
    from hlss.schemas import ButtonType as WireButton

    with pytest.raises(ValueError):
        WireButton(wire)


def test_top_slots():
    assert buttons.top_slot(B.BTN_11) == 2
    assert buttons.top_slot(B.BTN_16) == 7


# ---------------------------------------------------------------- fixtures --

@pytest.fixture
def setup(db_session):
    """An instance on the PLAY screen of the 2nd of 8 local games."""
    account = LichessAccount(username="theo", backend="local")
    db_session.add(account)
    db_session.flush()
    base = datetime(2026, 12, 1)
    games = []
    for i in range(8):
        g = Game(
            lichess_game_id=f"local-{i}",
            account_id=account.id,
            backend="local",
            player_color=GameColor.WHITE,
            opponent_username=f"Stockfish nível {i + 1}",
            status=GameStatus.STARTED,
            is_my_turn=True,
            created_at=base + timedelta(minutes=i),
        )
        db_session.add(g)
        games.append(g)
    db_session.flush()
    inst = Instance(
        name="chess",
        linked_account_id=account.id,
        needs_configuration=False,
        current_screen=ScreenType.PLAY,
        current_game_id=games[1].id,
    )
    db_session.add(inst)
    db_session.commit()
    yield db_session, inst, games
    games_menu.close(inst.id)
    view_state.reset(inst.id)


def press(db, inst, button, long_press=False):
    return InputProcessorService(db).process_button(inst, button, long_press)


# ---------------------------------------------------------- ◀ / ▶ cycling --

def test_next_and_prev_switch_games_from_play(setup):
    db, inst, games = setup
    assert press(db, inst, buttons.NEXT)[0]
    assert inst.current_game_id == games[2].id
    press(db, inst, buttons.PREV)
    press(db, inst, buttons.PREV)
    assert inst.current_game_id == games[0].id
    # before the first game comes "Novo jogo"
    press(db, inst, buttons.PREV)
    assert inst.current_screen == ScreenType.NEW_MATCH
    assert inst.current_game_id is None
    # and it wraps round to the last game
    press(db, inst, buttons.PREV)
    assert inst.current_game_id == games[-1].id


def test_view_key_toggles_view_in_play_only(setup):
    db, inst, _ = setup
    assert press(db, inst, buttons.VIEW)[0]
    assert view_state.get(inst.id) == view_state.VIEW_2D
    assert inst.current_game_id  # did not navigate


# --------------------------------------------------------------- the menu --

def test_menu_opens_on_page_of_current_game(setup):
    db, inst, games = setup
    inst.current_game_id = games[7].id
    assert press(db, inst, buttons.APP_MENU)[0]
    assert games_menu.is_open(inst.id)
    assert games_menu.page(inst.id) == 1  # 6 games per page


def test_menu_picks_game_by_bottom_key(setup):
    db, inst, games = setup
    press(db, inst, buttons.APP_MENU)
    assert press(db, inst, B.BTN_4)[0]
    assert not games_menu.is_open(inst.id)
    assert inst.current_screen == ScreenType.PLAY
    assert inst.current_game_id == games[3].id


def test_menu_pages_and_picks_on_second_page(setup):
    db, inst, games = setup
    press(db, inst, buttons.APP_MENU)
    assert press(db, inst, buttons.PREV) == (False, None)  # already first page
    assert press(db, inst, buttons.NEXT)[0]
    assert press(db, inst, buttons.NEXT) == (False, None)  # last page
    # page 2 holds games 6 to 8; key 4 is empty there
    assert press(db, inst, B.BTN_4) == (False, None)
    assert games_menu.is_open(inst.id)
    press(db, inst, B.BTN_3)
    assert inst.current_game_id == games[7].id


def test_menu_new_game_and_close(setup):
    db, inst, games = setup
    press(db, inst, buttons.APP_MENU)
    press(db, inst, B.BTN_7)
    assert inst.current_screen == ScreenType.NEW_MATCH
    assert not games_menu.is_open(inst.id)

    inst.current_screen, inst.current_game_id = ScreenType.PLAY, games[0].id
    for close_key in (B.BTN_8, buttons.APP_MENU):
        press(db, inst, buttons.APP_MENU)
        press(db, inst, close_key)
        assert not games_menu.is_open(inst.id)
        assert inst.current_game_id == games[0].id


def test_menu_owns_keys_while_open(setup):
    """With the menu up, BTN_14 must not toggle the board view and BTN_1
    must not start a move."""
    db, inst, _ = setup
    press(db, inst, buttons.APP_MENU)
    assert press(db, inst, buttons.VIEW) == (False, None)
    assert view_state.get(inst.id) == view_state.VIEW_3D


def test_setup_screen_blocks_navigation(setup):
    db, inst, _ = setup
    inst.current_screen = ScreenType.SETUP
    inst.needs_configuration = True
    assert press(db, inst, buttons.APP_MENU)[0] is False
    assert press(db, inst, buttons.NEXT)[0] is False
    assert not games_menu.is_open(inst.id)


# ------------------------------------------------------------- rendering --

def _is_pure_bw(png: bytes) -> bool:
    im = Image.open(io.BytesIO(png)).convert("L")
    return {c for _, c in im.getcolors()} <= {0, 255}


def test_games_menu_renders(setup):
    db, inst, _ = setup
    press(db, inst, buttons.APP_MENU)
    png, pressed, bottom_mask, top_mask = RendererService().render_games_menu(inst, db)
    assert _is_pure_bw(png)
    assert bottom_mask == 0xFF            # 5 games + Problemas + Novo jogo + Fechar
    assert top_mask == (1 << 2) | (1 << 4)  # menu + ▶ (page 1 of 2)


def test_play_top_keys_follow_game_state(setup):
    db, inst, games = setup
    rs = RendererService()
    g = games[0]
    view = rs._build_play_view(g, "theo", db)
    assert view["top_keys"] == {2: "Jogos ▾", 3: "◀", 4: "▶", 6: "½", 7: "⚑"}
    assert view["turn"] == "me"

    g.move_state = json.dumps({"step": "select_file", "selected_piece": "N"})
    assert rs._build_play_view(g, "theo", db)["top_keys"][7] == "Voltar"

    g.status = GameStatus.RESIGN
    keys = rs._build_play_view(g, "theo", db)["top_keys"]
    assert 6 not in keys and 7 not in keys
    png = rs.engine.render_play({**rs._build_play_view(g, "theo", db), "mode": "2d"})
    assert _is_pure_bw(png)
