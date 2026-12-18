"""Several players on one server: /init never links an instance to someone's account."""
from hlss.models import Instance, LichessAccount, ScreenType
from hlss.security import create_llss_token


def _auth():
    return {"Authorization": f"Bearer {create_llss_token('llss_admin', 'llss')}"}


def _init(client, llss_id):
    return client.post("/api/instances/init", headers=_auth(), json={
        "instance_id": llss_id,
        "callbacks": {"frames": "http://llss/f", "inputs": "http://llss/i", "notify": "http://llss/n"},
        "display": {"width": 800, "height": 480, "bit_depth": 1},
    })


def test_new_instance_starts_on_setup_even_with_accounts(client, db_session):
    db_session.add(LichessAccount(username="glmoritz", api_token="t", is_enabled=True, is_default=True))
    db_session.commit()
    r = _init(client, "inst_new")
    assert r.status_code == 200, r.text
    db_session.expire_all()
    inst = db_session.query(Instance).filter_by(llss_instance_id="inst_new").one()
    assert inst.linked_account_id is None
    assert inst.current_screen == ScreenType.SETUP and inst.needs_configuration


def test_reinit_keeps_the_instances_own_account_and_screen(client, db_session):
    me = LichessAccount(username="glmoritz", api_token="t", is_enabled=True, is_default=True)
    kid = LichessAccount(username="augusto", api_token="t2", is_enabled=True, is_default=False)
    db_session.add_all([me, kid])
    db_session.commit()
    assert _init(client, "inst_kid").status_code == 200
    db_session.expire_all()
    inst = db_session.query(Instance).filter_by(llss_instance_id="inst_kid").one()
    inst.linked_account_id, inst.current_screen = kid.id, ScreenType.PLAY
    inst.needs_configuration = False
    db_session.commit()

    assert _init(client, "inst_kid").status_code == 200
    db_session.expire_all()
    inst = db_session.query(Instance).filter_by(llss_instance_id="inst_kid").one()
    assert inst.linked_account_id == kid.id
    assert inst.current_screen == ScreenType.PLAY


def test_friend_sync_keeps_names_set_by_hand(db_session, monkeypatch):
    from hlss.models import Adversary
    from hlss.routers import configure

    kid = LichessAccount(username="augusto", api_token="t", is_enabled=True)
    db_session.add(kid)
    db_session.commit()
    friends = [{"username": "glmoritz", "name": "glmoritz"}, {"username": "gui_pai"}]

    class FakeLichess:
        def __init__(self, token):
            pass

        def get_friends(self):
            return friends

    monkeypatch.setattr(configure, "LichessService", FakeLichess)
    configure._sync_account_adversaries(db_session, kid)
    names = {a.lichess_username: a for a in db_session.query(Adversary).all()}
    assert set(names) == {"glmoritz", "gui_pai"}
    names["glmoritz"].friendly_name, names["gui_pai"].friendly_name = "Tio Gui", "Pai"
    db_session.commit()

    configure._sync_account_adversaries(db_session, kid)        # a minute later
    db_session.expire_all()
    got = {a.lichess_username: a.friendly_name for a in db_session.query(Adversary).all()}
    assert got == {"glmoritz": "Tio Gui", "gui_pai": "Pai"}

    friends.pop()                                                # unfollowed: gone
    configure._sync_account_adversaries(db_session, kid)
    db_session.expire_all()
    assert [a.lichess_username for a in db_session.query(Adversary).all()] == ["glmoritz"]
