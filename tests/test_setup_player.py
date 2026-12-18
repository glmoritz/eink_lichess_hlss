"""scripts/setup_player.py: one command sets up a player's instance from a token."""
import importlib.util
import sys
from pathlib import Path

from hlss.models import Adversary, Instance, LichessAccount, ScreenType

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "setup_player.py"

FOLLOWS: dict[str, set[str]] = {}         # fake Lichess: who follows whom
TOKENS = {"tok-aug": "Augusto_X", "tok-gui": "glmoritz", "tok-pai": "gui_pai"}


class FakeLichess:
    def __init__(self, token):
        self.user = TOKENS[token]
        me = self.user

        class Rel:
            def follow(self, other):
                FOLLOWS.setdefault(me, set()).add(other)

        self.client = type("C", (), {"relations": Rel()})()

    def get_account(self):
        return {"username": self.user}

    def get_friends(self):
        return [{"username": u} for u in sorted(FOLLOWS.get(self.user, ()))]


def _run(monkeypatch, db_session, token, *args):
    spec = importlib.util.spec_from_file_location("setup_player", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from hlss.routers import configure
    monkeypatch.setattr(mod, "LichessService", FakeLichess)
    monkeypatch.setattr(configure, "LichessService", FakeLichess)
    monkeypatch.setattr(mod, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setenv("LICHESS_TOKEN", token)
    monkeypatch.setattr(sys, "argv", ["setup_player.py", *args])
    return mod.main()


def test_setup_player_links_follows_and_names(monkeypatch, db_session):
    FOLLOWS.clear()
    me = LichessAccount(username="glmoritz", api_token="tok-gui", is_enabled=True, is_default=True)
    inst = Instance(llss_instance_id="inst_aug", name="Augusto", current_screen=ScreenType.SETUP,
                    needs_configuration=True)
    db_session.add_all([me, inst])
    db_session.commit()

    rc = _run(monkeypatch, db_session, "tok-aug", "--instance", inst.id, "--follow", "glmoritz",
              "--mutual", "--alias", "glmoritz=Tio Gui")
    assert rc == 0
    db_session.expire_all()
    inst = db_session.get(Instance, inst.id)
    aug = db_session.query(LichessAccount).filter_by(username="Augusto_X").one()
    assert inst.linked_account_id == aug.id and inst.current_screen == ScreenType.NEW_MATCH
    assert not aug.is_default                                  # glmoritz stays the default
    assert FOLLOWS == {"Augusto_X": {"glmoritz"}, "glmoritz": {"Augusto_X"}}
    names = {a.lichess_username: a.friendly_name
             for a in db_session.query(Adversary).filter_by(account_id=aug.id)}
    assert names == {"glmoritz": "Tio Gui"}
    assert _run(monkeypatch, db_session, "tok-aug", "--instance", inst.id,
                "--alias", "glmoritz=Tio Gui") == 0              # idempotent


def test_setup_player_rejects_a_bad_alias(monkeypatch, db_session):
    assert _run(monkeypatch, db_session, "tok-aug", "--instance", "x", "--alias", "nope") == 2


def test_setup_player_reuses_a_stored_token(monkeypatch, db_session):
    FOLLOWS.clear()
    FOLLOWS["glmoritz"] = {"glmoritz2"}
    TOKENS["tok-gui"] = "glmoritz"
    me = LichessAccount(username="glmoritz", api_token="tok-gui", is_enabled=True, is_default=True)
    inst = Instance(llss_instance_id="inst_aug", name="Augusto", current_screen=ScreenType.SETUP,
                    needs_configuration=True)
    db_session.add_all([me, inst])
    db_session.commit()

    rc = _run(monkeypatch, db_session, "", "--instance", inst.id, "--account", "GLMoritz",
              "--alias", "glmoritz2=Tio Gui")
    assert rc == 0
    db_session.expire_all()
    inst = db_session.get(Instance, inst.id)
    assert inst.linked_account_id == me.id and inst.current_screen == ScreenType.NEW_MATCH
    assert db_session.query(LichessAccount).one().api_token == "tok-gui"
    names = {a.lichess_username: a.friendly_name
             for a in db_session.query(Adversary).filter_by(account_id=me.id)}
    assert names == {"glmoritz2": "Tio Gui"}
    assert _run(monkeypatch, db_session, "", "--instance", inst.id, "--account", "nobody") == 1
    assert _run(monkeypatch, db_session, "", "--instance", inst.id) == 2
