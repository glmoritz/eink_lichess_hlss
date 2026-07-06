import chess

from hlss.models import Game, GameColor, GameStatus
from hlss.services.renderer import RendererService


def _build_game(player_color: GameColor) -> Game:
    return Game(
        lichess_game_id=f"test-{player_color.value}",
        account_id="test-account",
        player_color=player_color,
        opponent_username="opponent",
        status=GameStatus.STARTED,
        moves="",
        move_state=None,
    )


def _square_map(view: dict) -> dict[tuple[int, int], bool]:
    return {(dc, dr): dark for dc, dr, _symbol, dark in view["squares"]}


def test_a1_is_dark_for_white_orientation():
    renderer = RendererService()

    view = renderer._build_play_view(_build_game(GameColor.WHITE), "player", db=None)

    assert view is not None
    square_map = _square_map(view)
    assert square_map[(0, 7)] is True
    assert square_map[(7, 7)] is False


def test_a1_is_dark_for_black_orientation():
    renderer = RendererService()

    view = renderer._build_play_view(_build_game(GameColor.BLACK), "player", db=None)

    assert view is not None
    square_map = _square_map(view)
    assert square_map[(7, 0)] is True
    assert square_map[(0, 0)] is False