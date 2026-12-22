"""Per-instance "Jogos" menu state (in-memory, not persisted).

The games menu is the app's counterpart of the device chevron: BTN_11
opens it over whatever screen is showing (PLAY or NEW_MATCH), the same key
closes it again. While it is open it owns every app key:

    BTN_1..BTN_5  open the game listed on that key (current page)
    BTN_6         "Problemas": Lichess puzzles (services/puzzles.py)
    BTN_7         "Novo jogo": go to the new-game screen
    BTN_8         "Fechar": close the menu
    BTN_11        close the menu
    BTN_12/BTN_13 previous/next page, when there is more than one

Like view_state, a restart simply closes every menu; that is the safe
default, so no migration is worth it.
"""

GAMES_PER_PAGE = 5

_open_page: dict[str, int] = {}


def is_open(instance_id: str) -> bool:
    return instance_id in _open_page


def page(instance_id: str) -> int:
    return _open_page.get(instance_id, 0)


def open_menu(instance_id: str, start_page: int = 0) -> None:
    _open_page[instance_id] = max(0, start_page)


def close(instance_id: str) -> None:
    _open_page.pop(instance_id, None)


def set_page(instance_id: str, new_page: int) -> None:
    if instance_id in _open_page:
        _open_page[instance_id] = max(0, new_page)


def page_count(n_games: int) -> int:
    return max(1, -(-n_games // GAMES_PER_PAGE))


def page_of(index: int) -> int:
    return index // GAMES_PER_PAGE
