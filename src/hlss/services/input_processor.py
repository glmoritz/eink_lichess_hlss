"""
Input processor service for handling device button events.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

import chess
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hlss import buttons
from hlss.models import (
    Adversary,
    ButtonType,
    Game,
    GameColor,
    GameStatus,
    Instance,
    LichessAccount,
    LichessChallenge,
    ScreenType,
)
from hlss.schemas import MoveState, MoveStateStep
from hlss.services import games_menu
from hlss.services.backends import (
    BACKEND_LICHESS,
    BACKEND_LOCAL,
    BACKEND_PUZZLE,
    is_local,
    is_puzzle,
    local_backend,
)
from hlss.services.lichess import LichessService
from hlss.services.move_selection import MoveSelectionHelper
from hlss.services.new_match_state import (
    AI_LEVELS,
    NEW_MATCH_COLORS,
    ai_adversary_id,
    ai_adversary_label,
    load_new_match_state,
    serialize_new_match_state,
)


# Games-menu keys: BTN_1..BTN_5 pick the game shown on that key.
MENU_GAME_KEYS: dict[ButtonType, int] = {
    ButtonType(f"BTN_{i + 1}"): i for i in range(games_menu.GAMES_PER_PAGE)
}


@dataclass
class AdversaryOption:
    """A selectable opponent on the new-match screen — a Stockfish AI level or
    a real human Adversary, unified so they share one selection cycle."""

    id: str
    lichess_username: str
    friendly_name: str
    is_ai: bool = False
    ai_level: Optional[int] = None
    # Set for a LOCAL human opponent (another local account on this HLSS); the
    # value is that account's id. Selecting it starts a local mirrored match.
    partner_account_id: Optional[str] = None


class InputProcessorService:
    """Service for processing input events and updating state."""

    # Piece selection mapping (BTN_1 through BTN_8)
    PIECE_BUTTONS = {
        ButtonType.BTN_1: "P",  # Pawn
        ButtonType.BTN_2: "N",  # Knight
        ButtonType.BTN_3: "B",  # Bishop
        ButtonType.BTN_4: "R",  # Rook
        ButtonType.BTN_5: "Q",  # Queen
        ButtonType.BTN_6: "K",  # King
        ButtonType.BTN_7: "O-O",  # Kingside castle
        ButtonType.BTN_8: "O-O-O",  # Queenside castle
    }

    # File selection mapping
    FILE_BUTTONS = {
        ButtonType.BTN_1: "a",
        ButtonType.BTN_2: "b",
        ButtonType.BTN_3: "c",
        ButtonType.BTN_4: "d",
        ButtonType.BTN_5: "e",
        ButtonType.BTN_6: "f",
        ButtonType.BTN_7: "g",
        ButtonType.BTN_8: "h",
    }

    # Rank selection mapping
    RANK_BUTTONS = {
        ButtonType.BTN_1: 1,
        ButtonType.BTN_2: 2,
        ButtonType.BTN_3: 3,
        ButtonType.BTN_4: 4,
        ButtonType.BTN_5: 5,
        ButtonType.BTN_6: 6,
        ButtonType.BTN_7: 7,
        ButtonType.BTN_8: 8,
    }

    def __init__(self, db: Session):
        self.db = db

    def process_button(
        self,
        instance: Instance,
        button: ButtonType,
        long_press: bool = False,
    ) -> tuple[bool, Optional[str]]:
        """
        Process a button press for the given instance.

        Args:
            instance: The HLSS instance
            button: The button that was pressed
            long_press: True if this was a LONG_PRESS. Only meaningful during
                PLAY-screen move composition, where a long press on the
                move-completing selection commits it straight away (skipping
                the CONFIRM step). Ignored elsewhere — a long press behaves
                like a press on every other screen.

        Returns:
            Tuple of (state_changed, error_message)
        """
        # The games menu (BTN_11) works like the device chevron: while it is
        # open it owns every app key, whatever screen it covers.
        if games_menu.is_open(instance.id):
            return self._handle_games_menu_input(instance, button)

        # Top-row roles shared by every screen (hlss.buttons):
        #   BTN_11 games menu, BTN_12/BTN_13 previous/next game.
        if button == buttons.APP_MENU:
            if not self._can_leave_setup(instance):
                return False, "Configure an account first"
            return self._open_games_menu(instance)
        if button in (buttons.PREV, buttons.NEXT):
            if not self._can_leave_setup(instance):
                return False, "Configure an account first"
            return self._navigate_screen(instance, -1 if button == buttons.PREV else 1)

        if instance.current_screen == ScreenType.PLAY and button == buttons.VIEW:
            from hlss.services import refresh_state, view_state
            view_state.toggle(instance.id)
            # 3D <-> 2D is a wholesale layout change; ghosting from a
            # partial refresh leaves obvious phantom pieces.
            refresh_state.mark(instance.id)
            return True, None

        # Handle screen-specific buttons
        if instance.current_screen == ScreenType.SETUP:
            return self._handle_setup_input(instance, button)
        elif instance.current_screen == ScreenType.NEW_MATCH:
            return self._handle_new_match_input(instance, button)
        elif instance.current_screen == ScreenType.PLAY:
            return self._handle_play_input(instance, button, long_press)

        return False, None

    @staticmethod
    def _can_leave_setup(instance: Instance) -> bool:
        return not (
            instance.current_screen == ScreenType.SETUP
            and instance.needs_configuration
        )

    def navigable_games(self, instance: Instance, sync: bool = True) -> list[Game]:
        """Games the user can switch to: the unfinished ones plus any that
        changed in the last two days, oldest first. Shared by the ◀/▶ cycle
        and the games menu, so both show the same games in the same order.

        With ``sync``, Lichess games are re-synced first (at most every 30 s).
        That is skipped while the current game is local (Stockfish AI / local
        human match): the sync hits the network (get_ongoing_games + per-game
        streams) and would add the multi-second latency local play exists to
        avoid. A tokenless local account is already a no-op inside sync.
        """
        if not instance.linked_account_id:
            return []

        cur_game = (
            self.db.get(Game, instance.current_game_id)
            if instance.current_game_id
            else None
        )
        if sync and not (cur_game and is_local(cur_game)):
            account = self.db.get(LichessAccount, instance.linked_account_id)
            if account:
                now = datetime.utcnow()
                last = getattr(account, "last_games_sync_at", None)
                if not last or (now - last).total_seconds() > 30:
                    try:
                        self.sync_active_games_for_account(account.id)
                        account.last_games_sync_at = now
                        self.db.commit()
                    except Exception:
                        # Don't block navigation on sync failures
                        pass

        cutoff = datetime.utcnow() - timedelta(days=2)
        return (
            self.db.query(Game)
            .filter(Game.account_id == instance.linked_account_id)
            .filter(Game.backend != BACKEND_PUZZLE)  # has its own menu key
            .filter(
                (Game.status.in_([GameStatus.CREATED, GameStatus.STARTED]))
                | (Game.updated_at >= cutoff)
            )
            .order_by(Game.created_at)
            .all()
        )

    def _show_new_match(self, instance: Instance) -> None:
        instance.current_screen = ScreenType.NEW_MATCH
        instance.current_game_id = None

    def _show_game(self, instance: Instance, game_id: str) -> None:
        instance.current_screen = ScreenType.PLAY
        instance.current_game_id = game_id

    def _navigate_screen(self, instance: Instance, direction: int) -> tuple[bool, Optional[str]]:
        """◀/▶: step through "Novo jogo" and every navigable game, wrapping."""
        targets: list[str] = ["new_match"] + [g.id for g in self.navigable_games(instance)]

        current_key = "new_match"
        if instance.current_screen == ScreenType.PLAY and instance.current_game_id in targets:
            current_key = instance.current_game_id
        idx = targets.index(current_key)

        new_key = targets[(idx + direction) % len(targets)]
        if new_key == "new_match":
            self._show_new_match(instance)
        else:
            self._show_game(instance, new_key)
        self.db.commit()
        return True, None

    def _open_games_menu(self, instance: Instance) -> tuple[bool, Optional[str]]:
        """Open the games menu on the page holding the current game."""
        from hlss.services import refresh_state

        games = self.navigable_games(instance)
        ids = [g.id for g in games]
        start = 0
        if instance.current_game_id in ids:
            start = games_menu.page_of(ids.index(instance.current_game_id))
        games_menu.open_menu(instance.id, start)
        # The menu replaces the whole screen: a partial refresh would ghost.
        refresh_state.mark(instance.id)
        return True, None

    def _handle_games_menu_input(
        self, instance: Instance, button: ButtonType
    ) -> tuple[bool, Optional[str]]:
        """Keys while the games menu is open (see services/games_menu.py)."""
        from hlss.services import refresh_state

        if button in (buttons.APP_MENU, ButtonType.BTN_8):
            games_menu.close(instance.id)
            refresh_state.mark(instance.id)
            return True, None

        # The list was built (and synced) when the menu opened; re-reading it
        # without a sync keeps key N pointing at the game drawn on key N.
        games = self.navigable_games(instance, sync=False)
        pages = games_menu.page_count(len(games))
        cur = min(games_menu.page(instance.id), pages - 1)

        if button in (buttons.PREV, buttons.NEXT):
            new = cur + (-1 if button == buttons.PREV else 1)
            if not 0 <= new < pages:
                return False, None
            games_menu.set_page(instance.id, new)
            return True, None

        if button == ButtonType.BTN_6:
            from hlss.services import puzzles

            opened, error = puzzles.open_puzzle(self.db, instance)
            if opened:
                games_menu.close(instance.id)
            return opened, error

        if button == ButtonType.BTN_7:
            self._show_new_match(instance)
        else:
            slot = MENU_GAME_KEYS.get(button)
            index = None if slot is None else cur * games_menu.GAMES_PER_PAGE + slot
            if index is None or index >= len(games):
                return False, None
            self._show_game(instance, games[index].id)

        games_menu.close(instance.id)
        self.db.commit()
        refresh_state.mark(instance.id)
        return True, None

    def _handle_setup_input(
        self,
        instance: Instance,
        button: ButtonType,
    ) -> tuple[bool, str | None]:
        """Handle input on the setup screen."""
        # Any button press returns to new match screen
        instance.current_screen = ScreenType.NEW_MATCH
        self.db.commit()
        return True, None

    def _handle_new_match_input(
        self,
        instance: Instance,
        button: ButtonType,
    ) -> tuple[bool, Optional[str]]:
        """Handle input on the new match screen."""
        if instance.linked_account_id:
            incoming = (
                self.db.query(LichessChallenge)
                .filter(LichessChallenge.account_id == instance.linked_account_id)
                .order_by(LichessChallenge.created_at)
                .first()
            )
        else:
            incoming = None

        if incoming:
            account = self.db.get(LichessAccount, instance.linked_account_id)
            if not account or not account.api_token:
                return False, "Account not configured"

            lichess = LichessService(account.api_token)

            if button == buttons.ACCEPT:
                success = lichess.accept_challenge(incoming.lichess_challenge_id)
                if not success:
                    return False, "Failed to accept challenge"

                self.db.delete(incoming)
                self.db.commit()
                try:
                    self.sync_active_games_for_account(account.id)
                except Exception:
                    pass
                return True, "Challenge accepted"

            if button == buttons.DECLINE:
                success = lichess.decline_challenge(incoming.lichess_challenge_id)
                if not success:
                    return False, "Failed to decline challenge"

                self.db.delete(incoming)
                self.db.commit()
                return True, "Challenge declined"

            return False, None

        # Waiting on a challenge this device sent: only "Cancelar" (BTN_16)
        # does anything, so a second "Criar" cannot send another challenge.
        from hlss.services import outgoing_challenge

        if outgoing_challenge.pending(instance):
            if button == buttons.DECLINE:
                return outgoing_challenge.cancel(self.db, instance)
            return False, None

        # BTN_1 - Previous adversary   BTN_8 - Next adversary
        # BTN_3 - Previous color       BTN_6 - Next color
        # BTN_5 - Create match (labelled "Criar" in the footer)
        state = load_new_match_state(instance)
        if state.pop("notice", None):
            # The notice ("Tio Gui recusou...") lasts until the next key press.
            self._save_new_match_state(instance, state)
            if button not in (ButtonType.BTN_1, ButtonType.BTN_8, ButtonType.BTN_3,
                              ButtonType.BTN_6, ButtonType.BTN_5):
                return True, None

        if button == ButtonType.BTN_1:
            return self._cycle_adversary(instance, state, direction=-1)

        if button == ButtonType.BTN_8:
            return self._cycle_adversary(instance, state, direction=1)

        if button == ButtonType.BTN_3:
            return self._cycle_color(instance, state, direction=-1)

        if button == ButtonType.BTN_6:
            return self._cycle_color(instance, state, direction=1)

        if button == ButtonType.BTN_5:
            return self._create_new_match(instance, state)

        return False, None

    def _ensure_account(self, instance: Instance) -> Optional[LichessAccount]:
        """Return the instance's linked account, creating a local (tokenless)
        account on first use so local play needs no Lichess setup."""
        if instance.linked_account_id:
            acc = self.db.get(LichessAccount, instance.linked_account_id)
            if acc:
                return acc
        base = (instance.name or "Jogador").strip() or "Jogador"
        username = base
        n = 1
        while self.db.query(LichessAccount).filter(
            LichessAccount.username == username
        ).first():
            n += 1
            username = f"{base} {n}"
        acc = LichessAccount(username=username, api_token=None, backend=BACKEND_LOCAL)
        self.db.add(acc)
        self.db.flush()
        instance.linked_account_id = acc.id
        self.db.commit()
        return acc

    def _create_new_match(
        self,
        instance: Instance,
        state: dict[str, Optional[str]],
    ) -> tuple[bool, Optional[str]]:
        """Start a game from the new-match selection.

        Stockfish AI -> a game starts immediately (_start_ai_game). Human -> send a correspondence
        challenge (they must accept before a game exists), and report it.
        """
        account = self._ensure_account(instance)
        if account is None:
            return False, "Sem conta"

        options = self._adversary_options(account.id)
        if not options:
            return False, "No adversary selected"
        adversary_id = state.get("adversary_id")
        selected = next((o for o in options if o.id == adversary_id), options[0])

        color = state.get("color") or NEW_MATCH_COLORS[0]
        if color not in NEW_MATCH_COLORS:
            color = NEW_MATCH_COLORS[0]

        if selected.is_ai:
            return self._start_ai_game(instance, account, selected.ai_level or 3, color)

        if selected.partner_account_id:
            # Local human match vs another local account/device on this HLSS.
            partner_acc = self.db.get(LichessAccount, selected.partner_account_id)
            partner_inst = (
                self.db.query(Instance)
                .filter(Instance.linked_account_id == selected.partner_account_id)
                .first()
                if partner_acc
                else None
            )
            if partner_acc is None or partner_inst is None:
                return False, "Oponente indisponivel"
            try:
                game = local_backend.create_human_match(
                    self.db, account, instance, partner_acc, partner_inst, color
                )
            except Exception as exc:
                return False, f"Falha ao iniciar: {str(exc)[:80]}"
            instance.current_screen = ScreenType.PLAY
            instance.current_game_id = game.id
            self.db.commit()
            return True, f"{partner_acc.username}: jogo iniciado"

        # Human adversary -> Lichess correspondence challenge (needs a token).
        if not account.api_token:
            return False, "Conta Lichess necessaria"
        lichess = LichessService(account.api_token)
        # Human adversary -> correspondence challenge (needs the opponent to accept).
        try:
            challenge = lichess.create_challenge(
                username=selected.lichess_username,
                color=color,
            )
        except Exception as exc:
            return False, f"Falha ao criar desafio: {str(exc)[:80]}"

        challenge_id = self._extract_challenge_id(challenge)
        if challenge_id:
            from hlss.services import outgoing_challenge

            outgoing_challenge.remember(self.db, instance, challenge_id,
                                        selected.lichess_username,
                                        selected.friendly_name, color)
        return True, f"Desafio enviado a {selected.friendly_name}"

    def _start_ai_game(
        self, instance: Instance, account: LichessAccount, level: int, color: str
    ) -> tuple[bool, Optional[str]]:
        """Start a game against Stockfish and open it.

        A Lichess account plays Lichess's own Stockfish, whose low levels are
        much weaker than ours at the same number. An account without a token
        plays the engine on this server.
        """
        name = ai_adversary_label(level)
        try:
            if not account.api_token:
                game = local_backend.create_ai_game(self.db, account, instance, level, color)
            else:
                created = LichessService(account.api_token).create_ai_challenge(
                    level=level, color=color
                )
                game = self._open_created_game(account, self._extract_game_id(created))
        except Exception as exc:
            return False, f"Falha ao iniciar IA: {str(exc)[:80]}"

        if game is None:
            # Created, but Lichess doesn't list it yet: it opens by itself on a
            # later poll (services/focus.py). Say so, or "Criar" gets pressed again.
            state = load_new_match_state(instance)
            state["notice"] = "Jogo criado, abrindo..."
            instance.current_screen = ScreenType.NEW_MATCH
            instance.current_game_id = None
            self._save_new_match_state(instance, state)
            return True, f"{name}: jogo criado"
        self._show_game(instance, game.id)
        self.db.commit()
        return True, f"{name}: jogo iniciado"

    def _open_created_game(
        self, account: LichessAccount, game_id: Optional[str]
    ) -> Optional[Game]:
        """The Game row of a game Lichess just created, or None if the sync
        doesn't bring it yet. Never falls back to some other game."""
        if not game_id:
            return None
        try:
            self.sync_active_games_for_account(account.id)
        except Exception:
            self.db.rollback()
        game = self._find_local_game(account.id, game_id)
        if game is None or not game.lichess_game_id.startswith(game_id[:8]):
            return None
        return game

    def _repeat_game(self, instance: Instance, game: Game) -> tuple[bool, Optional[str]]:
        """Start a fresh game vs the same opponent as the finished `game`
        ("Repetir Jogo" on the game-over screen). Stockfish AI is identified by
        the stored opponent name "Stockfish level N"; anything else is treated as
        a human re-challenge. Same player colour as before."""
        account = self._ensure_account(instance)
        if account is None:
            return False, "Sem conta"

        color = game.player_color.value if game.player_color else NEW_MATCH_COLORS[0]
        opp = (game.opponent_username or "").strip()

        ai_level: Optional[int] = None
        prefix = "Stockfish level "
        if opp.startswith(prefix):
            try:
                ai_level = int(opp[len(prefix):].strip())
            except ValueError:
                ai_level = None

        try:
            if ai_level is not None:
                return self._start_ai_game(instance, account, ai_level, color)

            # Human adversary -> correspondence challenge (needs them to accept).
            if not opp:
                return False, "Sem adversario para repetir"
            if not account.api_token:
                return False, "Conta Lichess necessaria"
            lichess = LichessService(account.api_token)
            challenge = lichess.create_challenge(username=opp, color=color)
            challenge_id = self._extract_challenge_id(challenge)
            if challenge_id:
                # Show the waiting dialog, under the name this player knows them by.
                from hlss.services import outgoing_challenge

                adv = self.db.scalar(select(Adversary).where(
                    Adversary.account_id == account.id,
                    func.lower(Adversary.lichess_username) == opp.lower()))
                name = (adv.friendly_name if adv and adv.friendly_name else opp)
                outgoing_challenge.remember(self.db, instance, challenge_id, opp, name, color)
            return True, f"Desafio enviado a {opp}"
        except Exception as exc:
            return False, f"Falha ao repetir: {str(exc)[:80]}"

    @staticmethod
    def _extract_game_id(payload: Any) -> Optional[str]:
        if isinstance(payload, dict):
            obj = payload.get("game") or payload
            if isinstance(obj, dict):
                return obj.get("fullId") or obj.get("id")
        return None

    @staticmethod
    def _extract_challenge_id(payload: Any) -> Optional[str]:
        if isinstance(payload, dict):
            obj = payload.get("challenge") or payload
            if isinstance(obj, dict):
                return obj.get("id")
        return None

    def _find_local_game(self, account_id: str, game_id: Optional[str]):
        """Locate the freshly-synced Game for this account. Lichess returns an
        8-char game id while we store the 12-char fullId, so match by prefix;
        fall back to the newest active game."""
        if game_id:
            stmt = select(Game).where(
                Game.account_id == account_id,
                (Game.lichess_game_id == game_id)
                | (Game.lichess_game_id.like(f"{game_id}%")),
            )
            game = self.db.scalar(stmt)
            if game:
                return game
        stmt = (
            select(Game)
            .where(
                Game.account_id == account_id,
                Game.status.in_([GameStatus.CREATED, GameStatus.STARTED]),
            )
            .order_by(Game.created_at.desc())
        )
        return self.db.scalar(stmt)

    def _adversary_options(self, account_id: str) -> list[AdversaryOption]:
        """Selectable opponents: Stockfish AI levels first, then human friends."""
        options: list[AdversaryOption] = [
            AdversaryOption(
                id=ai_adversary_id(level),
                lichess_username=f"AI level {level}",
                friendly_name=ai_adversary_label(level),
                is_ai=True,
                ai_level=level,
            )
            for level in AI_LEVELS
        ]
        # Local human opponents: other local accounts on this HLSS that have a
        # device (instance). Selecting one starts a local mirrored match.
        for acc in (
            self.db.query(LichessAccount)
            .filter(
                LichessAccount.backend == BACKEND_LOCAL,
                LichessAccount.id != account_id,
            )
            .all()
        ):
            inst = (
                self.db.query(Instance)
                .filter(Instance.linked_account_id == acc.id)
                .first()
            )
            if inst is None:
                continue
            options.append(
                AdversaryOption(
                    id=f"local-{acc.id}",
                    lichess_username=acc.username,
                    friendly_name=acc.username,
                    partner_account_id=acc.id,
                )
            )
        for adv in self._get_adversaries_for_account(account_id):
            options.append(
                AdversaryOption(
                    id=adv.id,
                    lichess_username=adv.lichess_username,
                    friendly_name=adv.friendly_name or adv.lichess_username,
                )
            )
        return options

    def sync_active_games_for_account(self, account_id: str) -> int:
        """Fetch ongoing Lichess games for the account and persist them. Also update games that are no longer ongoing."""
        account = self.db.get(LichessAccount, account_id)
        if not account or not account.api_token:
            return 0

        lichess = LichessService(account.api_token)
        ongoing = lichess.get_ongoing_games()
        sync_count = 0

        # Track ongoing lichess_game_ids
        ongoing_ids = set()
        for game_data in ongoing:
            lichess_id = game_data.get("fullId")
            if not lichess_id:
                continue
            ongoing_ids.add(lichess_id)

            stmt = select(Game).where(Game.lichess_game_id == lichess_id)
            existing_game = self.db.scalar(stmt)

            player_color = self._determine_player_color(account.username, game_data)
            opponent_username = self._determine_opponent_username(account.username, game_data)
            status = self._map_game_status(game_data["status"]["name"])
            is_my_turn = bool(game_data.get("isMyTurn"))
            # Prefer the realtime stream to get the latest moves/fen
            fen = game_data.get("fen", "")
            last_move = game_data.get("lastMove")
            moves = game_data.get("moves")

            incoming_initial_fen = None
            try:
                stream = lichess.get_game_stream(lichess_id)
                # The stream yields the current game state as the first item
                try:
                    state = next(stream)
                except StopIteration:
                    state = None
                if isinstance(state, dict):
                    # common keys may be at top-level or under 'state'
                    moves = state["state"]["moves"]
                    incoming_initial_fen = state.get("initialFen")
                    # lastMove may be provided; otherwise derive from moves
                    if not last_move and moves:
                        parts = moves.split()
                        last_move = parts[-1] if parts else ""
            except Exception:
                # If stream fails, fall back to provided game_data
                pass

            if existing_game:
                existing_game.account_id = account.id
                existing_game.player_color = player_color
                existing_game.opponent_username = opponent_username or "Unknown"
                existing_game.status = status
                existing_game.is_my_turn = is_my_turn
                existing_game.fen = fen
                existing_game.last_move = last_move

                # Merge moves / initial fen intelligently. If the incoming moves overlap
                # with the stored moves, keep the stored initial_fen and merge the moves.
                # Otherwise, adopt the incoming initial_fen and moves.
                try:
                    if incoming_initial_fen:
                        new_initial, new_moves = self._merge_moves_and_initial_fen(
                            existing_game.initial_fen,
                            existing_game.moves or "",
                            incoming_initial_fen,
                            moves or "",
                        )
                    else:
                        new_initial = fen
                        new_moves = moves
                except Exception:
                    # On any failure, fall back to replacing with incoming values
                    new_initial, new_moves = incoming_initial_fen, moves

                # Only update initial_fen if _merge_ decided to change it
                existing_game.initial_fen = new_initial
                existing_game.moves = new_moves
                # Save full raw JSON for inspection
                try:
                    existing_game.raw_json = json.dumps(game_data)
                except Exception:
                    existing_game.raw_json = None
            else:
                new_game = Game(
                    lichess_game_id=lichess_id,
                    account_id=account.id,
                    player_color=player_color,
                    opponent_username=opponent_username,
                    status=status,
                    is_my_turn=is_my_turn,
                    fen=fen,
                    initial_fen=(
                        incoming_initial_fen
                        if incoming_initial_fen != "startpos"
                        else chess.STARTING_FEN
                    ),
                    last_move=last_move,
                    moves=moves,
                    raw_json=(json.dumps(game_data) if isinstance(game_data, dict) else None),
                )
                self.db.add(new_game)

            sync_count += 1

        # Now, find all *Lichess* games in DB for this account with status STARTED
        # that are no longer ongoing. Local-backend games (Stockfish AI / local
        # human matches) have synthetic "local-..." ids that are never in
        # ongoing_ids; they are not Lichess games and must not be touched here,
        # or this loop would fetch their (nonexistent) Lichess stream, fail, and
        # mark them UNKNOWN_FINISH ("Finalização desconhecida").
        db_games = (
            self.db.query(Game)
            .filter(Game.account_id == account.id)
            .filter(Game.status == GameStatus.STARTED)
            .filter(Game.backend == BACKEND_LICHESS)
            .all()
        )
        for db_game in db_games:
            if db_game.lichess_game_id not in ongoing_ids:
                # This game is no longer ongoing, so fetch its final state from Lichess
                try:
                    stream = lichess.get_game_stream(db_game.lichess_game_id)
                    try:
                        state = next(stream)
                    except StopIteration:
                        state = None
                    if isinstance(state, dict):
                        gamestate = state.get("state") or state
                        db_game.status = self._map_game_status(gamestate.get("status"))
                        self._apply_streamed_moves(
                            db_game, state.get("initialFen"), gamestate.get("moves") or ""
                        )
                        db_game.raw_json = json.dumps(
                            state,
                            default=lambda obj: (
                                obj.isoformat() if hasattr(obj, "isoformat") else str(obj)
                            ),
                        )
                except Exception:
                    # If stream fails, just mark as finished with unknown status
                    db_game.status = GameStatus.UNKNOWN_FINISH
            sync_count += 1

        if ongoing or db_games:
            self.db.commit()

        # Sync incoming challenges
        try:
            challenges_payload = lichess.get_challenges()
        except Exception:
            challenges_payload = {}

        incoming = challenges_payload.get("in") or challenges_payload.get("incoming") or []
        incoming_ids: set[str] = set()

        for challenge in incoming:
            if not isinstance(challenge, dict):
                continue
            challenge_id = challenge.get("id")
            if not challenge_id:
                continue

            incoming_ids.add(challenge_id)

            challenger = challenge.get("challenger") or {}
            variant = challenge.get("variant") or {}
            time_control = challenge.get("timeControl") or {}

            existing = (
                self.db.query(LichessChallenge)
                .filter(LichessChallenge.account_id == account_id)
                .filter(LichessChallenge.lichess_challenge_id == challenge_id)
                .first()
            )

            if not existing:
                existing = LichessChallenge(
                    account_id=account_id,
                    lichess_challenge_id=challenge_id,
                )
                self.db.add(existing)

            existing.challenger_username = challenger.get("name")
            existing.challenger_title = challenger.get("title")
            existing.rated = bool(challenge.get("rated", False))
            existing.color = challenge.get("color")
            existing.variant = variant.get("key") or variant.get("name")
            existing.speed = challenge.get("speed")
            existing.status = challenge.get("status")
            existing.time_control_type = time_control.get("type")
            existing.time_control_limit = time_control.get("limit")
            existing.time_control_increment = time_control.get("increment")
            existing.time_control_days = time_control.get("days")
            existing.raw_json = json.dumps(challenge)
            existing.updated_at = datetime.utcnow()

        # Remove challenges no longer present
        if incoming_ids:
            (
                self.db.query(LichessChallenge)
                .filter(LichessChallenge.account_id == account_id)
                .filter(~LichessChallenge.lichess_challenge_id.in_(incoming_ids))
                .delete(synchronize_session=False)
            )
        else:
            (
                self.db.query(LichessChallenge)
                .filter(LichessChallenge.account_id == account_id)
                .delete(synchronize_session=False)
            )

        self.db.commit()

        return sync_count

    # def sync_single_game(self, account: LichessAccount, lichess_id: str) -> None:
    #     """Sync a single game by lichess_id for the given account."""
    #     if not account or not account.api_token:
    #         return
    #     lichess = LichessService(account.api_token)
    #     stmt = select(Game).where(Game.lichess_game_id == lichess_id)
    #     existing_game = self.db.scalar(stmt)
    #     try:
    #         stream = lichess.get_game_stream(lichess_id)
    #         # The stream yields the current game state as the first item
    #         try:
    #             stream_event = next(stream)
    #         except StopIteration:
    #             stream_event = None
    #         if isinstance(stream_event, dict):
    #             player_color = self._determine_player_color(account.username, stream_event)
    #             opponent_username = self._determine_opponent_username(
    #                 account.username, stream_event
    #             )
    #             gamestate = stream_event.get("state")
    #             status = self._map_game_status(gamestate)
    #             moves = gamestate["moves"]
    #             initial_fen = stream_event["initialFen"] or ""

    #             # now mount the fen using the moves an the initial fen
    #             board = chess.Board(initial_fen) if initial_fen else chess.Board()
    #             for m in moves.split():
    #                 try:
    #                     board.push_uci(m)
    #                 except Exception:
    #                     raise
    #             fen = board.fen()
    #             is_my_turn = player_color == (GameColor.WHITE if board.turn else GameColor.BLACK)
    #             if moves:
    #                 parts = moves.split()
    #                 last_move = parts[-1] if parts else ""
    #             else:
    #                 last_move = ""

    #             if existing_game:
    #                 existing_game.account_id = account.id
    #                 existing_game.player_color = player_color
    #                 existing_game.opponent_username = opponent_username
    #                 existing_game.status = status
    #                 existing_game.is_my_turn = is_my_turn
    #                 existing_game.last_move = last_move

    #                 if existing_game.initial_fen and existing_game.moves:
    #                     new_initial, new_moves = self._merge_moves_and_initial_fen(
    #                         existing_game.initial_fen,
    #                         existing_game.moves or "",
    #                         initial_fen,
    #                         moves or "",
    #                     )
    #                     existing_game.initial_fen = new_initial
    #                     existing_game.moves = new_moves
    #                 else:
    #                     existing_game.fen = fen
    #                     existing_game.initial_fen = (
    #                         initial_fen if initial_fen != "startpos" else chess.STARTING_FEN
    #                     )
    #                     existing_game.moves = moves
    #             else:
    #                 new_game = Game(
    #                     lichess_game_id=lichess_id,
    #                     account_id=account.id,
    #                     player_color=player_color,
    #                     opponent_username=opponent_username,
    #                     status=status,
    #                     is_my_turn=is_my_turn,
    #                     fen=fen,
    #                     initial_fen=(
    #                         incoming_initial_fen
    #                         if incoming_initial_fen != "startpos"
    #                         else chess.STARTING_FEN
    #                     ),
    #                     last_move=last_move,
    #                     moves=moves,
    #                     raw_json=(
    #                         json.dumps(stream_event) if isinstance(stream_event, dict) else None
    #                     ),
    #                 )
    #                 self.db.add(new_game)

    #     except Exception:
    #         # If stream fails, fall back to provided game_data
    #         pass

    def _determine_player_color(self, username: str, game_data: dict[str, Any]) -> GameColor:
        if game_data["color"].lower() == "white":
            return GameColor.WHITE
        elif game_data["color"].lower() == "black":
            return GameColor.BLACK
        return GameColor.WHITE

    def _determine_opponent_username(self, username: str, game_data: dict[str, Any]) -> str | None:
        return game_data["opponent"]["id"] or game_data["opponent"]["username"]

    @staticmethod
    def _apply_streamed_moves(game: Game, initial_fen: Optional[str], moves: str) -> None:
        """Set the position from a Board stream's move list. The stream carries
        only the moves: no FEN, last move or side to move, so they are rebuilt
        here. Set `game.status` first; the turn depends on it."""
        start = initial_fen or game.initial_fen or chess.STARTING_FEN
        if start == "startpos":
            start = chess.STARTING_FEN
        game.moves = moves
        game.is_my_turn = False
        if moves:
            game.last_move = moves.split()[-1]
        try:
            board = chess.Board(start)
            for uci in moves.split():
                board.push(chess.Move.from_uci(uci))
        except Exception:
            return  # keep the final status even if the position can't be rebuilt
        game.initial_fen = start
        game.fen = board.fen()
        mine = chess.WHITE if game.player_color == GameColor.WHITE else chess.BLACK
        game.is_my_turn = board.turn == mine and game.status == GameStatus.STARTED

    def _map_game_status(self, status_value: Optional[str]) -> GameStatus:
        mapping = {
            "created": GameStatus.CREATED,
            "started": GameStatus.STARTED,
            "aborted": GameStatus.ABORTED,
            "mate": GameStatus.MATE,
            "resign": GameStatus.RESIGN,
            "stalemate": GameStatus.STALEMATE,
            "timeout": GameStatus.TIMEOUT,
            "draw": GameStatus.DRAW,
            "outoftime": GameStatus.OUT_OF_TIME,
            "cheat": GameStatus.CHEAT,
            "noStart": GameStatus.NO_START,
            "variantEnd": GameStatus.VARIANT_END,
            "unknownFinish": GameStatus.UNKNOWN_FINISH,
        }
        if not status_value:
            return GameStatus.UNKNOWN_FINISH
        return mapping.get(status_value.lower(), GameStatus.UNKNOWN_FINISH)

    def _merge_moves_and_initial_fen(
        self,
        existing_initial_fen: Optional[str],
        existing_moves: str,
        incoming_initial_fen: Optional[str],
        incoming_moves: str,
    ) -> tuple[Optional[str], Optional[str]]:
        """Merge existing and incoming moves, deciding whether to keep initial_fen.

        If incoming moves overlap with the tail of existing moves we keep the
        existing_initial_fen and merge the sequences. Otherwise we adopt the
        incoming initial fen and move list.
        """
        # Normalize to lists
        existing_list = (existing_moves or "").split()
        incoming_list = (incoming_moves or "").split()

        if not incoming_list:
            return existing_initial_fen, existing_moves

        if not existing_list:
            return incoming_initial_fen, incoming_moves

        # Fast overlap check using list equality on suffix/prefix
        max_overlap = min(len(existing_list), len(incoming_list))
        for overlap in range(max_overlap, 0, -1):
            if existing_list[-overlap:] == incoming_list[:overlap]:
                merged = existing_list + incoming_list[overlap:]
                return existing_initial_fen, " ".join(merged)

        # No simple overlap found. As a secondary check, try to use chess to
        # verify whether applying incoming moves from its initial_fen leads to
        # a position that appears inside the existing move sequence. This is
        # more expensive and may fail for malformed data; if it fails, fall
        # back to replacing with incoming values.
        try:
            # Build board for incoming moves
            b_in = chess.Board(incoming_initial_fen) if incoming_initial_fen else chess.Board()
            for m in incoming_list:
                try:
                    b_in.push_uci(m)
                except Exception:
                    # If a move cannot be applied as UCI, abort this strategy
                    raise

            # Build board for existing moves
            b_ex = chess.Board(existing_initial_fen) if existing_initial_fen else chess.Board()
            for m in existing_list:
                try:
                    b_ex.push_uci(m)
                except Exception:
                    raise

            # If the final FENs match, we can merge by picking the longer sequence
            if b_in.fen() == b_ex.fen():
                # Pick the longer move list
                if len(existing_list) >= len(incoming_list):
                    return existing_initial_fen, existing_moves
                else:
                    return incoming_initial_fen, incoming_moves
        except Exception:
            # Fall back: replace with incoming if no overlap detected
            pass

        return incoming_initial_fen, incoming_moves

    def _cycle_color(
        self,
        instance: Instance,
        state: dict[str, Optional[str]],
        direction: int,
    ) -> tuple[bool, Optional[str]]:
        """Cycle the selected color."""
        try:
            idx = NEW_MATCH_COLORS.index(state.get("color", NEW_MATCH_COLORS[0]))
        except ValueError:
            idx = 0
        state["color"] = NEW_MATCH_COLORS[(idx + direction) % len(NEW_MATCH_COLORS)]
        self._save_new_match_state(instance, state)
        return True, None

    def _cycle_adversary(
        self,
        instance: Instance,
        state: dict[str, Optional[str]],
        direction: int,
    ) -> tuple[bool, Optional[str]]:
        """Cycle through the selectable opponents (Stockfish AI + humans)."""
        if not instance.linked_account_id:
            return False, "No account linked"

        options = self._adversary_options(instance.linked_account_id)
        if not options:
            return False, "No adversaries configured"

        ids = [o.id for o in options]
        try:
            idx = ids.index(state.get("adversary_id"))
        except ValueError:
            idx = 0
        state["adversary_id"] = ids[(idx + direction) % len(ids)]
        self._save_new_match_state(instance, state)
        return True, None

    def _select_adversary(
        self,
        adversaries: list[Adversary],
        selected_id: Optional[str],
    ) -> Adversary:
        """Return the matching adversary or fallback to the first in the list."""
        if not adversaries:
            raise ValueError("adversary list is empty")
        selected = next((adv for adv in adversaries if adv.id == selected_id), None)
        return selected or adversaries[0]

    def _get_adversaries_for_account(self, account_id: str) -> list[Adversary]:
        """Fetch the friends/adversaries for the given account."""
        # If adversary list hasn't been synced in the last minute, refresh it.
        latest_ts = self.db.scalar(
            select(func.max(Adversary.updated_at)).where(Adversary.account_id == account_id)
        )

        # If there is no timestamp (no adversaries) or it's older than 60s, sync.
        if not latest_ts or (datetime.utcnow() - latest_ts).total_seconds() > 60:
            account = self.db.get(LichessAccount, account_id)
            if account:
                try:
                    # Local import to avoid circular imports at module import time
                    from hlss.routers.configure import _sync_account_adversaries

                    _sync_account_adversaries(self.db, account)
                except Exception:
                    # Swallow sync errors and continue with whatever data we have
                    pass

        stmt = (
            select(Adversary)
            .where(Adversary.account_id == account_id)
            .order_by(Adversary.friendly_name)
        )
        return list(self.db.scalars(stmt).all())

    def _load_new_match_state(self, instance: Instance) -> dict[str, Optional[str]]:
        """Load new match selection state from the instance."""
        return load_new_match_state(instance)

    def _save_new_match_state(self, instance: Instance, state: dict[str, Optional[str]]) -> None:
        """Persist new match selection state."""
        instance.new_match_state = serialize_new_match_state(state)
        self.db.commit()

    @staticmethod
    def _outcome_to_status(outcome) -> GameStatus:
        """Map a python-chess Outcome to our GameStatus. With claim_draw=False
        only forced terminations occur: checkmate, stalemate, insufficient
        material, fivefold repetition, seventyfive-move rule."""
        if outcome.termination == chess.Termination.CHECKMATE:
            return GameStatus.MATE
        if outcome.termination == chess.Termination.STALEMATE:
            return GameStatus.STALEMATE
        # insufficient material / 5-fold repetition / 75-move -> draw
        return GameStatus.DRAW

    def apply_local_move(self, game: Game, move_uci: str) -> None:
        """Apply our own just-sent move to the game state locally so the board
        renders instantly without a Lichess round-trip (the /playing poll is
        anti-cheat-delayed anyway). Rebuilds the board from the move history so
        python-chess can judge legality and EVERY forced end condition —
        checkmate, stalemate, insufficient material, 5-fold repetition, 75-move.
        Authoritative state still arrives via the realtime game stream; on any
        inconsistency we fall back to a full sync."""
        try:
            start = (
                game.initial_fen
                if (game.initial_fen and game.initial_fen != "startpos")
                else chess.STARTING_FEN
            )
            board = chess.Board(start)
            for u in (game.moves or "").split():
                board.push(chess.Move.from_uci(u))

            mv = chess.Move.from_uci(move_uci)
            if mv not in board.legal_moves:
                # Local history disagrees with the move we just sent — reconcile.
                self.sync_active_games_for_account(game.account_id)
                return

            board.push(mv)
            game.fen = board.fen()
            game.moves = ((game.moves or "") + " " + move_uci).strip()
            game.last_move = move_uci
            game.is_my_turn = False
            game.move_state = None

            outcome = board.outcome(claim_draw=False)
            if outcome is not None:
                game.status = self._outcome_to_status(outcome)

            self.db.commit()
        except Exception:
            # Never let an optimistic-update glitch break the move; reconcile.
            try:
                self.sync_active_games_for_account(game.account_id)
            except Exception:
                pass

    def _handle_play_input(
        self,
        instance: Instance,
        button: ButtonType,
        long_press: bool = False,
    ) -> tuple[bool, Optional[str]]:
        """Handle input on the play screen."""
        if not instance.current_game_id:
            return False, "No active game"

        game = self.db.get(Game, instance.current_game_id)
        if not game:
            return False, "Game not found"

        # When we believe it's the opponent's turn, pull the latest state before
        # deciding: the opponent's reply — or a game-ending move such as
        # checkmate — arrives asynchronously after our move, and nothing else
        # re-syncs it. Without this, being mated by Stockfish froze the board and
        # every button press bounced off "Not your turn" forever.
        if (
            game.backend != BACKEND_LOCAL
            and game.status == GameStatus.STARTED
            and not game.is_my_turn
        ):
            try:
                self.sync_active_games_for_account(game.account_id)
                self.db.refresh(game)
            except Exception:
                pass

        if game.status != GameStatus.STARTED:
            if is_puzzle(game):
                if button != ButtonType.BTN_8:  # BTN_8 = "Próximo"
                    return False, None
                from hlss.services import puzzles

                return puzzles.open_puzzle(self.db, instance)
            # BTN_8 = "Repetir Jogo" on the game-over screen -> rematch the same
            # opponent. Any other button just re-shows the game-over board.
            if button == ButtonType.BTN_8:
                return self._repeat_game(instance, game)
            return True, "Game finished"

        if not game.is_my_turn:
            return False, "Not your turn"

        # Load or create move state
        move_state = self._load_move_state(game)
        board = chess.Board(game.fen)

        # Process based on current step. The step handlers mutate `move_state`
        # in place (and persist it), so after the call we can inspect it to see
        # whether the selection resolved the move.
        if move_state.step == MoveStateStep.SELECT_PIECE:
            result = self._handle_piece_selection(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.SELECT_FILE:
            result = self._handle_file_selection(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.SELECT_RANK:
            result = self._handle_rank_selection(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.DISAMBIGUATION:
            result = self._handle_disambiguation(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.CONFIRM:
            # Already at CONFIRM: BTN_1/BTN_8 confirm/cancel as usual. A long
            # press adds nothing here, so just run the normal handler.
            return self._handle_confirmation(instance, button, move_state, game)
        else:
            return False, None

        # Long-press auto-confirm: when a coordinate/disambiguation selection
        # just resolved the move to a single pending UCI (advanced to CONFIRM),
        # a LONG_PRESS commits it immediately — skipping the explicit CONFIRM
        # step and saving one slow e-ink round-trip. A short PRESS keeps the
        # confirm-for-safety step so an accidental tap can't fire a move.
        if (
            long_press
            and result
            and result[0]
            and move_state.step == MoveStateStep.CONFIRM
            and move_state.pending_move
        ):
            pending_move = move_state.pending_move
            self._clear_move_state(game)
            return True, pending_move

        return result

    def play_short_press_hint(
        self,
        instance: Instance,
        button: ButtonType,
    ) -> Optional[str]:
        """Decide whether a PLAY-screen short press of BTN_15/BTN_16 should be
        swallowed and echoed back as an on-device "hold the button" hint.

        Draw (BTN_15) and resign (BTN_16) are deliberate, game-altering actions, so
        they are LONG_PRESS-only. A short press that would otherwise do nothing
        useful becomes a hint instead of a silent no-op.

        Returns the hint text to show (caller returns NO_CHANGE + notice), or
        None to let the press fall through to normal processing. Text is kept
        ASCII-only (no accents) to match the device fonts, which is why the
        codebase writes "botao"/"conteudo" rather than "botão"/"conteúdo".
        """
        if not instance.current_game_id:
            return None
        game = self.db.get(Game, instance.current_game_id)
        if not game or game.status != GameStatus.STARTED:
            return None

        if is_puzzle(game):
            # BTN_16 is only "Voltar" here; pressed idle it does nothing.
            return "Segure para ver a solucao" if button == buttons.DRAW else None

        if button == buttons.DRAW:
            # BTN_15 has no move-composition role, so a short press is always a
            # no-op today -> always the offer-draw hint. (Valid on either
            # player's turn, same as the long-press draw action.)
            return "Segure o botao para oferecer empate"

        if button == buttons.RESIGN:
            # BTN_16 short-press is the move-composition back/cancel. Only when
            # there is nothing in progress to cancel does it become the resign
            # hint; mid-composition it must keep its back-step behaviour, so
            # return None there and let normal processing run.
            move_state = self._load_move_state(game)
            idle = (
                move_state.step == MoveStateStep.SELECT_PIECE
                and not move_state.selected_piece
                and not move_state.pending_move
            )
            return "Segure o botao para desistir" if idle else None

        return None

    def _load_move_state(self, game: Game) -> MoveState:
        """Load move state from the game or create a new one."""
        if game.move_state:
            try:
                data = json.loads(game.move_state)
                if isinstance(data, dict):
                    return MoveState(**data)
            except (json.JSONDecodeError, ValueError):
                pass
        return MoveState()

    def _save_move_state(self, game: Game, move_state: MoveState) -> None:
        """Save move state to the game."""
        game.move_state = json.dumps(move_state.model_dump())
        self.db.commit()

    def _clear_move_state(self, game: Game) -> None:
        """Clear move state from the game."""
        game.move_state = None
        self.db.commit()

    def _return_legal_moves(self, board: chess.Board, move_state: MoveState) -> int:
        """Check if there is a single legal move matching the current selection."""
        if move_state.step == MoveStateStep.SELECT_PIECE:
            return len(board.legal_moves)
        elif move_state.step == MoveStateStep.SELECT_FILE:
            return self._handle_file_selection(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.SELECT_RANK:
            return self._handle_rank_selection(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.DISAMBIGUATION:
            return self._handle_disambiguation(instance, game, button, move_state, board)
        elif move_state.step == MoveStateStep.CONFIRM:
            return self._handle_confirmation(instance, button, move_state, game)

    def _handle_piece_selection(
        self,
        instance: Instance,
        game: Game,
        button: ButtonType,
        move_state: MoveState,
        board: chess.Board,
    ) -> tuple[bool, Optional[str]]:
        """Handle piece type selection."""
        if button == buttons.BACK:
            self._clear_move_state(game)
            return True, None

        piece = self.PIECE_BUTTONS.get(button)
        if not piece:
            return False, None

        # Handle castling
        if piece in ["O-O", "O-O-O"]:
            # Check if castling is legal
            castle_move = None
            for move in board.legal_moves:
                if board.is_castling(move):
                    san = board.san(move)
                    if (piece == "O-O" and san in ["O-O", "0-0"]) or (
                        piece == "O-O-O" and san in ["O-O-O", "0-0-0"]
                    ):
                        castle_move = move
                        break

            if castle_move:
                move_state.pending_move = castle_move.uci()
                move_state.step = MoveStateStep.CONFIRM
                self._save_move_state(game, move_state)
                return True, None
            else:
                return False, "Castling not legal"

        # Check if any legal move exists for this piece type
        piece_moves = MoveSelectionHelper.get_piece_moves(board, piece)
        has_moves = bool(piece_moves)

        if not has_moves:
            return False, f"No legal moves for {piece}"

        move_state.selected_piece = piece
        move_state.selected_file = None
        move_state.selected_rank = None
        move_state.disambiguation_options = []
        move_state.pending_move = None

        file_options = MoveSelectionHelper.get_file_options_for_piece(board, piece)
        if len(file_options) == 1:
            move_state.selected_file = file_options[0]
            rank_options = MoveSelectionHelper.get_rank_options_for_piece_and_file(
                board, piece, file_options[0]
            )
            if len(rank_options) == 1:
                move_state.selected_rank = rank_options[0]
                matching_moves = MoveSelectionHelper.get_matching_moves_for_selection(
                    board, piece, file_options[0], rank_options[0]
                )
                if not matching_moves:
                    return False, "Invalid move"
                if len(matching_moves) == 1:
                    move_state.pending_move = matching_moves[0].uci()
                    move_state.step = MoveStateStep.CONFIRM
                else:
                    move_state.disambiguation_options = [m.uci() for m in matching_moves]
                    move_state.step = MoveStateStep.DISAMBIGUATION
            else:
                move_state.step = MoveStateStep.SELECT_RANK
        else:
            move_state.step = MoveStateStep.SELECT_FILE
        self._save_move_state(game, move_state)
        return True, None

    def _handle_file_selection(
        self,
        instance: Instance,
        game: Game,
        button: ButtonType,
        move_state: MoveState,
        board: chess.Board,
    ) -> tuple[bool, Optional[str]]:
        """Handle destination file selection."""
        if button == buttons.BACK:
            move_state.step = MoveStateStep.SELECT_PIECE
            move_state.selected_piece = None
            self._save_move_state(game, move_state)
            return True, None

        file = self.FILE_BUTTONS.get(button)
        if not file:
            return False, None

        selected_piece = move_state.selected_piece
        if not selected_piece:
            return False, None

        file_options = MoveSelectionHelper.get_file_options_for_piece(board, selected_piece)
        if file not in file_options:
            return False, "Invalid file"

        move_state.selected_file = file
        move_state.selected_rank = None
        move_state.disambiguation_options = []
        move_state.pending_move = None

        rank_options = MoveSelectionHelper.get_rank_options_for_piece_and_file(
            board, selected_piece, file
        )
        if len(rank_options) == 1:
            move_state.selected_rank = rank_options[0]
            matching_moves = MoveSelectionHelper.get_matching_moves_for_selection(
                board, selected_piece, file, rank_options[0]
            )
            if not matching_moves:
                return False, "Invalid move"
            if len(matching_moves) == 1:
                move_state.pending_move = matching_moves[0].uci()
                move_state.step = MoveStateStep.CONFIRM
            else:
                move_state.disambiguation_options = [m.uci() for m in matching_moves]
                move_state.step = MoveStateStep.DISAMBIGUATION
        else:
            move_state.step = MoveStateStep.SELECT_RANK
        self._save_move_state(game, move_state)
        return True, None

    def _handle_rank_selection(
        self,
        instance: Instance,
        game: Game,
        button: ButtonType,
        move_state: MoveState,
        board: chess.Board,
    ) -> tuple[bool, Optional[str]]:
        """Handle destination rank selection."""
        if button == buttons.BACK:
            move_state.step = MoveStateStep.SELECT_FILE
            move_state.selected_file = None
            self._save_move_state(game, move_state)
            return True, None

        rank = self.RANK_BUTTONS.get(button)
        if not rank:
            return False, None

        selected_piece = move_state.selected_piece
        selected_file = move_state.selected_file
        if not selected_piece or not selected_file:
            return False, None

        rank_options = MoveSelectionHelper.get_rank_options_for_piece_and_file(
            board, selected_piece, selected_file
        )
        if rank not in rank_options:
            return False, "Invalid rank"

        move_state.selected_rank = rank
        matching_moves = MoveSelectionHelper.get_matching_moves_for_selection(
            board, selected_piece, selected_file, rank
        )

        if not matching_moves:
            return False, "Invalid move"

        if len(matching_moves) == 1:
            # Unambiguous move
            move_state.pending_move = matching_moves[0].uci()
            move_state.step = MoveStateStep.CONFIRM
        else:
            # Need disambiguation
            move_state.disambiguation_options = [m.uci() for m in matching_moves]
            move_state.step = MoveStateStep.DISAMBIGUATION

        self._save_move_state(game, move_state)
        return True, None

    def _handle_disambiguation(
        self,
        instance: Instance,
        game: Game,
        button: ButtonType,
        move_state: MoveState,
        board: chess.Board,
    ) -> tuple[bool, Optional[str]]:
        """Handle move disambiguation."""
        if button == buttons.BACK:
            move_state.step = MoveStateStep.SELECT_RANK
            move_state.selected_rank = None
            move_state.disambiguation_options = []
            self._save_move_state(game, move_state)
            return True, None

        # Map buttons to disambiguation options
        btn_num = int(button.value[-1]) if button.value.startswith("BTN_") else None
        if btn_num and btn_num <= len(move_state.disambiguation_options):
            move_state.pending_move = move_state.disambiguation_options[btn_num - 1]
            move_state.step = MoveStateStep.CONFIRM
            self._save_move_state(game, move_state)
            return True, None

        return False, None

    def _handle_confirmation(
        self,
        instance: Instance,
        button: ButtonType,
        move_state: MoveState,
        game: Game,
    ) -> tuple[bool, Optional[str]]:
        """Handle move confirmation."""
        if button == ButtonType.BTN_8:
            # Cancel the move
            self._clear_move_state(game)
            return True, None

        if button == ButtonType.BTN_1:
            # Confirm the move - will be sent to Lichess
            # The actual move submission is handled by a separate service
            # For now, just clear the move state
            self._clear_move_state(game)
            return True, move_state.pending_move  # Return the move to be executed

        return False, None
