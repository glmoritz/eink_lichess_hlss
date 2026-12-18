"""Set up one player's instance from a Lichess token, with no QR code or configure page.

What /configure does, plus the steps players would otherwise do by hand on Lichess:

  1. check the token (LICHESS_TOKEN) and store the account, as /configure does;
  2. link it to the instance (HLSS instance id) and open the new-match screen;
  3. follow the given players from this account (the opponent list is the accounts it
     follows), and, with --mutual, make those players follow back, using their tokens if
     this server has them;
  4. sync the opponent list and give opponents the names this player knows them by.

Runs inside the HLSS container, against its database and settings. The token is read from
the environment, so it stays out of the command line and the shell history:

    read -rs T                      # paste the token, Enter
    ssh pfsense "docker exec -i -e LICHESS_TOKEN=$T eink-hlss python - \
        --instance cdba126a-09ed-4a2f-aa82-7e0c3418431e \
        --follow glmoritz --follow gui_lichess --mutual \
        --alias glmoritz='Tio Gui' --alias gui_lichess=Pai" < scripts/setup_player.py

To reuse a token this server already has, pass --account USERNAME instead of LICHESS_TOKEN.

Token scopes: board:play, challenge:read, challenge:write, follow:read, follow:write,
puzzle:read. Safe to run again (follows, links and names are idempotent).
"""

from __future__ import annotations

import argparse
import os
import sys

from sqlalchemy import select

from hlss.database import SessionLocal
from hlss.models import Adversary, Instance, LichessAccount, ScreenType
from hlss.routers.configure import _sync_account_adversaries
from hlss.services.lichess import LichessService


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--instance", required=True, help="HLSS instance id (lichess.instances.id)")
    p.add_argument("--account", help="use the token this server already stores for this Lichess "
                                     "username instead of LICHESS_TOKEN")
    p.add_argument("--follow", action="append", default=[], help="Lichess username to follow (repeat)")
    p.add_argument("--mutual", action="store_true",
                   help="also make each --follow player follow this account, if their token is stored")
    p.add_argument("--alias", action="append", default=[], metavar="USER=NAME",
                   help="name shown for an opponent, e.g. glmoritz='Tio Gui' (repeat)")
    a = p.parse_args()

    token = os.environ.get("LICHESS_TOKEN", "").strip()
    if a.account:
        db = SessionLocal()
        try:
            stored = db.scalar(select(LichessAccount).where(LichessAccount.username.ilike(a.account)))
            token = stored.api_token if stored else ""
        finally:
            db.close()
        if not token:
            print(f"no stored token for {a.account}", file=sys.stderr)
            return 1
    if not token:
        print("LICHESS_TOKEN is not set (or pass --account)", file=sys.stderr)
        return 2
    aliases = {}
    for item in a.alias:
        user, sep, name = item.partition("=")
        if not sep or not user or not name:
            print(f"bad --alias {item!r}: use USER=NAME", file=sys.stderr)
            return 2
        aliases[user.lower()] = name

    lichess = LichessService(token)
    username = lichess.get_account().get("username")
    if not username:
        print("token rejected by Lichess", file=sys.stderr)
        return 1
    print(f"token ok: {username}")

    db = SessionLocal()
    try:
        instance = db.get(Instance, a.instance)
        if instance is None:
            print(f"no instance {a.instance}", file=sys.stderr)
            return 1

        account = db.scalar(select(LichessAccount).where(LichessAccount.username == username))
        if account is None:
            has_default = db.scalar(select(LichessAccount).where(LichessAccount.is_default == True))  # noqa: E712
            account = LichessAccount(username=username, api_token=token, is_enabled=True,
                                     is_default=has_default is None)
            db.add(account)
        else:
            account.api_token, account.is_enabled = token, True
        db.flush()

        others = db.scalars(select(Instance).where(Instance.linked_account_id == account.id,
                                                   Instance.id != instance.id)).all()
        if others:
            print(f"note: {username} is also linked to {[o.id for o in others]}")
        if instance.linked_account_id not in (None, account.id):
            print(f"note: instance was linked to account {instance.linked_account_id}, relinking")
        instance.linked_account_id = account.id
        instance.is_ready, instance.needs_configuration = True, False
        if instance.current_screen == ScreenType.SETUP:
            instance.current_screen = ScreenType.NEW_MATCH
        db.commit()
        print(f"instance {instance.id} ({instance.llss_instance_id}) plays as {username}")

        for other in a.follow:
            if other.lower() == username.lower():
                continue
            try:
                lichess.client.relations.follow(other)
                print(f"{username} follows {other}")
            except Exception as exc:  # noqa: BLE001
                print(f"could not follow {other}: {exc}  (needs follow:write)")
            if a.mutual:
                theirs = db.scalar(select(LichessAccount).where(LichessAccount.username.ilike(other)))
                if theirs is None or not theirs.api_token:
                    print(f"  {other} must follow {username} on Lichess (no token here)")
                    continue
                try:
                    LichessService(theirs.api_token).client.relations.follow(username)
                    print(f"  {other} follows {username}")
                    _sync_account_adversaries(db, theirs)
                except Exception as exc:  # noqa: BLE001
                    print(f"  {other} could not follow {username}: {exc}  "
                          f"(their token lacks follow:write: follow on Lichess instead)")

        _sync_account_adversaries(db, account)
        for adv in db.scalars(select(Adversary).where(Adversary.account_id == account.id)).all():
            name = aliases.get(adv.lichess_username.lower())
            if name and adv.friendly_name != name:
                adv.friendly_name = name
        db.commit()
        opponents = db.scalars(select(Adversary).where(Adversary.account_id == account.id)).all()
        print("opponents:", ", ".join(f"{o.friendly_name} ({o.lichess_username})" for o in opponents) or "none")
        missing = set(aliases) - {o.lichess_username.lower() for o in opponents}
        if missing:
            print(f"not in the opponent list yet (not followed?): {', '.join(sorted(missing))}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
