"""A challenge sent from the device: waiting dialog, no second challenge,
and the game opens (or a notice shows) when the opponent answers."""

import io
import json
from datetime import datetime

import pytest
from PIL import Image

from hlss import buttons
from hlss.models import (
    Adversary,
    ButtonType,
    Game,
    GameColor,
    GameStatus,
    Instance,
    LichessAccount,
    ScreenType,
)
from hlss.services import input_processor, outgoing_challenge, refresh_state
from hlss.services.input_processor import InputProcessorService
from hlss.services.new_match_state import load_new_match_state, serialize_new_match_state

B = ButtonType


class FakeLichess:
    """Lichess as seen by one test: challenges sent, their status, cancels."""
    created: list[dict] = []
    status: dict[str, str | None] = {}
    cancelled: list[str] = []

    def __init__(self, token=None):
        self.token = token

    def create_challenge(self, username=None, color="random", **_):
        cid = f"CH{len(self.created) + 1:06d}"
        self.created.append({"id": cid, "username": username, "color": color})
        self.status[cid] = "created"
        return {"id": cid, "status": "created"}

    def get_challenge(self, cid):
        st = self.status.get(cid)
        return None if st is None else {"id": cid, "status": st}

    def cancel_challenge(self, cid):
        self.cancelled.append(cid)
        self.status[cid] = "canceled"
        return True


@pytest.fixture
def world(db_session, monkeypatch):
    FakeLichess.created, FakeLichess.status, FakeLichess.cancelled = [], {}, []
    monkeypatch.setattr(input_processor, "LichessService", FakeLichess)
    monkeypatch.setattr(outgoing_challenge, "LichessService", FakeLichess)

    acc = LichessAccount(username="augusto_x", api_token="tok", is_enabled=True)
    db_session.add(acc)
    db_session.flush()
    adv = Adversary(account_id=acc.id, lichess_username="glmoritz", friendly_name="Tio Gui",
                    updated_at=datetime.utcnow())
    inst = Instance(name="Augusto", linked_account_id=acc.id, needs_configuration=False,
                    current_screen=ScreenType.NEW_MATCH)
    db_session.add_all([adv, inst])
    db_session.flush()
    inst.new_match_state = serialize_new_match_state({"adversary_id": adv.id, "color": "black"})
    db_session.commit()

    def accept(cid):
        """The opponent accepts: Lichess lists the game (id = challenge id)."""
        FakeLichess.status[cid] = "accepted"

        def sync(self, account_id):
            if not db_session.query(Game).filter(Game.lichess_game_id.like(f"{cid}%")).first():
                db_session.add(Game(lichess_game_id=cid + "abcd", account_id=account_id,
                                    player_color=GameColor.BLACK, opponent_username="glmoritz",
                                    status=GameStatus.STARTED, is_my_turn=False))
                db_session.commit()
            return 1
        monkeypatch.setattr(InputProcessorService, "sync_active_games_for_account", sync)

    yield db_session, inst, accept
    outgoing_challenge._last_check.pop(inst.id, None)
    refresh_state.consume(inst.id)


def press(db, inst, button):
    return InputProcessorService(db).process_button(inst, button)


def _pure_bw(png):
    return set(Image.open(io.BytesIO(png)).convert("L").getdata()) <= {0, 255}


def test_create_shows_waiting_and_sends_only_one_challenge(world):
    db, inst, _ = world
    ok, msg = press(db, inst, B.BTN_5)
    assert ok and msg == "Desafio enviado a Tio Gui"
    assert FakeLichess.created == [{"id": "CH000001", "username": "glmoritz", "color": "black"}]
    pending = load_new_match_state(inst)["pending"]
    assert pending == {"id": "CH000001", "username": "glmoritz", "name": "Tio Gui",
                       "color": "black"}
    for key in (B.BTN_5, B.BTN_1, B.BTN_8, buttons.ACCEPT):
        assert press(db, inst, key) == (False, None)
    assert len(FakeLichess.created) == 1
    assert inst.current_screen == ScreenType.NEW_MATCH


def test_waiting_dialog_renders_with_cancel_key(world):
    from hlss.routers.instances import _render_frame
    from hlss.services.renderer import RendererService

    db, inst, _ = world
    press(db, inst, B.BTN_5)
    frame = _render_frame(inst, db)
    assert frame.screen_type == ScreenType.NEW_MATCH
    rs = RendererService()
    png = rs.render_new_match_screen("waiting", "Desafio enviado", "Tio Gui",
                                     "Você joga de pretas  •  3 dias por lance", "",
                                     "Cancelar", "O jogo abre sozinho", [" "] * 8)
    assert _pure_bw(png)
    keys = rs.engine.new_match_top_keys("", "Cancelar")
    assert keys[7] == "Cancelar" and 6 not in keys


def test_poll_waits_then_opens_the_accepted_game(world):
    db, inst, accept = world
    press(db, inst, B.BTN_5)
    assert outgoing_challenge.poll(db, inst) is False           # just sent: throttled
    assert outgoing_challenge.poll(db, inst, force=True) is False  # still "created"
    accept("CH000001")
    assert outgoing_challenge.poll(db, inst, force=True) is True
    game = db.get(Game, inst.current_game_id)
    assert inst.current_screen == ScreenType.PLAY and game.lichess_game_id == "CH000001abcd"
    assert "pending" not in load_new_match_state(inst)
    assert refresh_state.consume(inst.id)                        # full refresh into the board


def test_declined_challenge_leaves_a_notice_until_the_next_key(world):
    db, inst, _ = world
    press(db, inst, B.BTN_5)
    FakeLichess.status["CH000001"] = "declined"
    assert outgoing_challenge.poll(db, inst, force=True) is True
    state = load_new_match_state(inst)
    assert "pending" not in state and state["notice"] == "Tio Gui recusou o desafio"
    assert inst.current_screen == ScreenType.NEW_MATCH
    assert press(db, inst, B.BTN_2) == (True, None)               # any key clears it
    assert "notice" not in load_new_match_state(inst)
    assert press(db, inst, B.BTN_5)[0] and len(FakeLichess.created) == 2  # can challenge again


def test_expired_challenge(world):
    db, inst, _ = world
    press(db, inst, B.BTN_5)
    del FakeLichess.status["CH000001"]                            # Lichess: 404
    assert outgoing_challenge.poll(db, inst, force=True) is True
    assert load_new_match_state(inst)["notice"] == "O desafio a Tio Gui expirou"


def test_cancel_key_withdraws_the_challenge(world):
    db, inst, _ = world
    press(db, inst, B.BTN_5)
    assert press(db, inst, buttons.DECLINE) == (True, "Desafio cancelado")
    assert FakeLichess.cancelled == ["CH000001"]
    state = load_new_match_state(inst)
    assert "pending" not in state and state["notice"] == "Desafio cancelado"
    assert json.loads(inst.new_match_state)["new_match"]["color"] == "black"  # selection kept


def test_poll_ignores_other_screens(world):
    db, inst, accept = world
    press(db, inst, B.BTN_5)
    accept("CH000001")
    inst.current_screen = ScreenType.PLAY
    assert outgoing_challenge.poll(db, inst, force=True) is False
    assert load_new_match_state(inst)["pending"]["id"] == "CH000001"


def test_fresh_frame_reaches_llss_before_the_poll_answer(world, monkeypatch):
    """A change found while LLSS polls is submitted first, so the answer
    carries LLSS's frame id and the device fetches it on the same check-in."""
    from hlss.routers import instances

    db, inst, _ = world
    inst.llss_instance_id = "inst_aug"
    db.commit()
    sent = []

    async def submit(instance, frame, session):
        frame.llss_frame_id = f"frame_llss_{len(sent)}"
        sent.append(frame.id)
        return frame.llss_frame_id

    monkeypatch.setattr(instances, "_submit_frame", submit)
    meta = instances._fresh_frame_metadata(inst, db)
    assert sent and meta.frame_id == "frame_llss_0" and meta.instance_id == "inst_aug"

    async def broken(instance, frame, session):
        raise RuntimeError("LLSS down")

    monkeypatch.setattr(instances, "_submit_frame", broken)
    meta = instances._fresh_frame_metadata(inst, db)
    assert meta.frame_id and not meta.frame_id.startswith("frame_llss")  # HLSS id: LLSS pulls it
