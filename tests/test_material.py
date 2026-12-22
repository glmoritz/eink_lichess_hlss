"""Material next to the players: only what each side has more of, like Lichess."""

import chess
import pytest

from hlss.services.renderer import RendererService

diff = RendererService._material_diff


@pytest.mark.parametrize("fen, white, black, lead", [
    (chess.STARTING_FEN, "", "", 0),
    # glmoritz's mate: nine white pieces taken, but the difference is a rook
    ("2r3k1/p4pPp/8/8/8/1p1PP2P/6qr/3Q1RK1 w - - 4 32", "", "R", -5),
    # both sides ahead in something: a queen against rook, bishop and pawn
    ("4k3/8/8/8/8/8/P7/RB2K2q w - - 0 1", "RBP", "Q", 0),
    # a promoted pawn counts as the queen it became
    ("4k3/pppppppp/8/8/8/8/PPPPPPP1/QQ2K3 w - - 0 1", "QQ", "P", 17),
])
def test_material_diff(fen, white, black, lead):
    board = chess.Board(fen)
    assert diff(board, chess.WHITE) == (list(white), list(black), lead)
    assert diff(board, chess.BLACK) == (list(black), list(white), -lead)
