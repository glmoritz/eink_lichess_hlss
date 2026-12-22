"""Physical key contract: one positional name per key.

The device has 16 key positions, numbered the same way on every layer
(firmware, LLSS, HLSS). See docs/INTERFACE_DESIGN.md §4.

    bottom row  BTN_1 .. BTN_8    the app's
    top row     BTN_9             cell 0: no key (the battery is drawn there)
                BTN_10            cell 1: the device-menu chevron. Never
                                  forwarded to an app.
                BTN_11 .. BTN_16  cells 2..7: the app's

Roles of the top keys, shared by every screen of this app:

    BTN_11  app menu ("Jogos"): opens/closes the games list, like the chevron
    BTN_12  previous (game, or page in the games list)
    BTN_13  next
    BTN_14  PLAY: 2D/3D view
    BTN_15  PLAY: draw (long press); in a puzzle, show the solution. NEW_MATCH: accept a challenge
    BTN_16  PLAY: resign (long press), or back while composing a move.
            NEW_MATCH: decline a challenge
"""

from hlss.models import ButtonType

APP_MENU = ButtonType.BTN_11
PREV = ButtonType.BTN_12
NEXT = ButtonType.BTN_13
VIEW = ButtonType.BTN_14
DRAW = ButtonType.BTN_15
RESIGN = ButtonType.BTN_16

ACCEPT = ButtonType.BTN_15
DECLINE = ButtonType.BTN_16
BACK = ButtonType.BTN_16

# Top-strip slot (0..7) of a top key: BTN_9 is slot 0, BTN_16 slot 7.
TOP_SLOT_OFFSET = 9


def top_slot(button: ButtonType) -> int:
    """Top-strip slot 2..7 of a top app key (BTN_11..BTN_16)."""
    return int(button.value.split("_")[1]) - TOP_SLOT_OFFSET
