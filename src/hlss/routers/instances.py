"""
API routes for HLSS instance management.

Implements the HLSS OpenAPI specification for instance lifecycle,
input handling, and frame rendering.
"""

import logging
import hashlib
import json
import re
from datetime import datetime
from typing import Annotated, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from hlss import buttons
from hlss.config import get_settings
from hlss.database import get_db
from hlss.models import (
    ButtonType,
    Frame,
    Game,
    GameStatus,
    InputEventType,
    Instance,
    LichessAccount,
    LichessChallenge,
    ScreenType,
)
from hlss.models import InputEvent as InputEventModel
from hlss.schemas import (
    FrameMetadataResponse,
    FrameSendResponse,
    InputEventCreate,
    InputProcessResponse,
    InputProcessStatus,
    InstanceCreate,
    InstanceInitRequest,
    InstanceInitResponse,
    InstanceResponse,
    InstanceStatusResponse,
    MoveState,
    RenderResponse,
)
from hlss.security import require_llss_auth
from hlss.services import games_menu
from hlss.services.backends import is_local, is_puzzle, local_backend
from hlss.services.input_processor import InputProcessorService
from hlss.services.lichess import LichessService
from hlss.services.renderer import RendererService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/instances", tags=["instances"])

DbSession = Annotated[Session, Depends(get_db)]
settings = get_settings()

_UCI_MOVE_PATTERN = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$", re.IGNORECASE)


def _is_uci_move(value: str) -> bool:
    return bool(_UCI_MOVE_PATTERN.match(value))


# ============================================================================
# HLSS OpenAPI Endpoints (called by LLSS)
# ============================================================================


@router.post("/init", response_model=InstanceInitResponse, tags=["hlss-api"])
def initialize_instance(
    data: InstanceInitRequest,
    background_tasks: BackgroundTasks,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> InstanceInitResponse:
    """
    Initialize a new HLSS instance.

    Called by LLSS when a new instance is created.
    Establishes trust, stores callbacks, and initializes state.

    This is the main entry point for LLSS to set up communication with HLSS.
    """
    # Check if instance already exists with this LLSS ID
    stmt = select(Instance).where(Instance.llss_instance_id == data.instance_id)
    existing = db.scalars(stmt).first()

    if existing:
        # Update existing instance with new callbacks
        existing.callback_frames = data.callbacks.frames
        existing.callback_inputs = data.callbacks.inputs
        existing.callback_notify = data.callbacks.notify
        existing.display_width = data.display.width
        existing.display_height = data.display.height
        existing.display_bit_depth = data.display.bit_depth
        existing.is_initialized = True
        existing.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(existing)
        instance = existing
    else:
        # Create new instance
        instance = Instance(
            llss_instance_id=data.instance_id,
            name=f"Lichess Instance {data.instance_id[:8]}",
            instance_type="chess",
            callback_frames=data.callbacks.frames,
            callback_inputs=data.callbacks.inputs,
            callback_notify=data.callbacks.notify,
            display_width=data.display.width,
            display_height=data.display.height,
            display_bit_depth=data.display.bit_depth,
            is_initialized=True,
            is_ready=False,
            needs_configuration=True,
            current_screen=ScreenType.SETUP,
        )
        db.add(instance)
        db.commit()
        db.refresh(instance)

    # An instance plays as the one Lichess account it was configured with: a new one
    # starts on SETUP (its QR code opens /configure), and a re-init keeps the link and
    # the screen it has. Never link to "the default account" here: with several
    # players on one server that would quietly turn someone's instance into another
    # person's (a re-init used to do exactly that).

    # Generate configuration URL
    config_url = f"{settings.public_url}/configure/{instance.id}"
    instance.configuration_url = config_url
    db.commit()

    # Queue initial frame render
    background_tasks.add_task(
        _render_and_submit_frame,
        instance_id=instance.id,
    )

    return InstanceInitResponse(
        status="initialized",
        needs_configuration=instance.needs_configuration,
        configuration_url=config_url if instance.needs_configuration else None,
    )


@router.post(
    "/{instance_id}/inputs",
    status_code=status.HTTP_200_OK,
    response_model=InputProcessResponse,
    tags=["hlss-api", "inputs"],
)
def receive_instance_input(
    instance_id: str,
    data: InputEventCreate,
    background_tasks: BackgroundTasks,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> InputProcessResponse:
    """
    Receive input event from LLSS.

    Receives abstract button events forwarded by LLSS.
    HLSS updates internal state and may render a new frame.

    The instance_id is the LLSS-assigned instance ID.
    """
    # Find instance by LLSS instance ID
    stmt = select(Instance).where(Instance.llss_instance_id == instance_id)
    instance = db.scalars(stmt).first()

    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Instance not found: {instance_id}",
        )

    button = ButtonType(data.button.value)

    # Store the input event
    event = InputEventModel(
        button=button,
        event_type=InputEventType(data.event_type.value),
        event_timestamp=data.timestamp,
        processed=False,
    )
    db.add(event)
    db.commit()
    db.refresh(event)

    # Process the input event synchronously.
    # In PLAY, LONG_PRESS on the draw/resign keys (BTN_15/BTN_16) is
    # reserved for those game actions — labels on the strip match. Short
    # presses keep the move-composition flow so an accidental tap mid-move
    # can't end the game. While the games menu is open it owns every key.
    processor = InputProcessorService(db)
    in_play = (
        instance.current_screen == ScreenType.PLAY
        and instance.current_game_id
        and not games_menu.is_open(instance.id)
    )

    # PLAY-screen short-press hint: draw/resign are LONG_PRESS-only, so a short
    # press that would otherwise do nothing useful is swallowed and echoed
    # back as an on-device "hold the button" notice — no state change.
    # (play_short_press_hint returns None for BTN_16 mid-move-composition, so
    # the normal back/cancel behaviour still runs there.)
    if (
        in_play
        and data.event_type.value == "PRESS"
        and button in (buttons.DRAW, buttons.RESIGN)
    ):
        hint = processor.play_short_press_hint(instance, button)
        if hint is not None:
            event.processed = True
            event.processed_at = datetime.utcnow()
            db.commit()
            return InputProcessResponse(
                status=InputProcessStatus.NO_CHANGE, notice=hint
            )

    state_changed: bool
    move_or_error: Optional[str]
    if (
        in_play
        and data.event_type.value == "LONG_PRESS"
        and button in (buttons.DRAW, buttons.RESIGN)
    ):
        state_changed, move_or_error = _handle_play_long_press(
            db, instance, button
        )
    else:
        state_changed, move_or_error = processor.process_button(
            instance=instance,
            button=button,
            long_press=(data.event_type.value == "LONG_PRESS"),
        )

    move_uci: Optional[str] = None
    info_message: Optional[str] = None
    error_message: Optional[str] = None
    if move_or_error:
        if _is_uci_move(move_or_error):
            move_uci = move_or_error
        elif state_changed:
            info_message = move_or_error
        else:
            error_message = move_or_error

    # If a move was confirmed, apply it (local engine) or send it to Lichess.
    if move_uci and not error_message:
        if not instance.current_game_id:
            error_message = "No active game to send move"
        else:
            game = db.get(Game, instance.current_game_id)
            if not game:
                error_message = "Game not found"
            elif not game.account:
                error_message = "No linked account"
            elif is_puzzle(game):
                from hlss.services import puzzles, refresh_state

                puzzles.submit_move(db, game, move_uci)
                refresh_state.mark(instance.id)
            elif is_local(game):
                # Local backend: apply our move + (for an AI game) Stockfish's
                # reply, synchronously. No network.
                local_backend.submit_move(db, game, move_uci)
                from hlss.services import refresh_state
                refresh_state.mark(instance.id)
            else:
                lichess_service = LichessService(game.account.api_token)
                success = lichess_service.make_move(game.lichess_game_id, move_uci)
                if not success:
                    error_message = "Failed to send move to Lichess"
                else:
                    # Optimistic local update: we know our own move, so apply it
                    # locally and render instantly — no Lichess round-trip, and no
                    # anti-cheat-delayed /playing poll. python-chess validates
                    # legality + every end condition (mate, stalemate, insufficient
                    # material, 5-fold repetition, 75-move). The opponent's reply
                    # arrives via the realtime game stream.
                    processor.apply_local_move(game, move_uci)
                    db.commit()
                    from hlss.services import refresh_state
                    refresh_state.mark(instance.id)

    # Keep a realtime Board stream open for the active game so the opponent's
    # moves and game-end arrive and render automatically — no per-press stream
    # opens. No-ops if already streaming.
    try:
        if instance.current_screen == ScreenType.PLAY and instance.current_game_id:
            _game = db.get(Game, instance.current_game_id)
            if (
                _game
                and not is_local(_game)
                and not is_puzzle(_game)
                and _game.status == GameStatus.STARTED
                and _game.account
                and _game.account.api_token
            ):
                from hlss.services.game_stream import game_stream_manager

                game_stream_manager.ensure_stream(
                    instance.id, _game.lichess_game_id, _game.account.api_token
                )
    except Exception:
        pass

    # Mark event as processed
    event.processed = True
    event.processed_at = datetime.utcnow()
    db.commit()

    if error_message:
        return InputProcessResponse(status=InputProcessStatus.ERROR, message=error_message)

    if state_changed:
        # Render and submit immediately so LLSS can respond with a frame ID.
        try:
            import asyncio

            frame_id = asyncio.run(_render_and_submit_frame(instance_id=instance.id))
        except Exception:
            frame_id = None

        if frame_id:
            return InputProcessResponse(
                status=InputProcessStatus.NEW_FRAME,
                frame_id=frame_id,
                message=info_message,
            )

        return InputProcessResponse(
            status=InputProcessStatus.ERROR,
            message="Failed to render or submit frame",
        )

    return InputProcessResponse(status=InputProcessStatus.NO_CHANGE)


@router.get(
    "/{instance_id}/status",
    response_model=InstanceStatusResponse,
    tags=["hlss-api"],
)
def get_instance_status(
    instance_id: str,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> InstanceStatusResponse:
    """
    Get instance status.

    Returns the current status of the instance, including whether
    user configuration is required.

    The instance_id is the LLSS-assigned instance ID.
    """
    # Find instance by LLSS instance ID
    stmt = select(Instance).where(Instance.llss_instance_id == instance_id)
    instance = db.scalars(stmt).first()

    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Instance not found: {instance_id}",
        )

    # Determine active screen name
    active_screen = instance.current_screen.value
    if instance.current_game_id:
        active_screen = f"game_{instance.current_game_id}"

    return InstanceStatusResponse(
        instance_id=instance_id,
        ready=instance.is_ready,
        needs_configuration=instance.needs_configuration,
        configuration_url=instance.configuration_url if instance.needs_configuration else None,
        active_screen=active_screen,
    )


@router.post(
    "/{instance_id}/render",
    response_model=RenderResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["hlss-api", "rendering"],
)
def force_render(
    instance_id: str,
    background_tasks: BackgroundTasks,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> RenderResponse:
    """
    Force frame rendering.

    Optional endpoint allowing LLSS to request a fresh render
    (e.g. after reconnect or cache loss).

    The instance_id is the LLSS-assigned instance ID.
    """
    # Find instance by LLSS instance ID
    stmt = select(Instance).where(Instance.llss_instance_id == instance_id)
    instance = db.scalars(stmt).first()

    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Instance not found: {instance_id}",
        )

    # Queue a render task
    background_tasks.add_task(
        _render_and_submit_frame,
        instance_id=instance.id,
    )

    return RenderResponse(
        status="scheduled",
        frame_id=None,  # Will be available after background task completes
    )


@router.get(
    "/{instance_id}/frame",
    response_model=FrameMetadataResponse,
    tags=["hlss-api", "frames"],
)
def get_frame_metadata(
    instance_id: str,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> FrameMetadataResponse:
    """
    Get current frame metadata.

    Returns metadata about the current frame for this instance,
    including frame ID, hash, dimensions, and screen type.
    LLSS can use this to check if it has the latest frame.

    The instance_id is the LLSS-assigned instance ID.
    """
    # Find instance by LLSS instance ID
    stmt = select(Instance).where(Instance.llss_instance_id == instance_id)
    instance = db.scalars(stmt).first()

    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Instance not found: {instance_id}",
        )

    # Waiting on a challenge this device sent: when the opponent answers,
    # open the game (or show who declined) without a key press.
    if instance.current_screen == ScreenType.NEW_MATCH:
        try:
            from hlss.services import outgoing_challenge

            if outgoing_challenge.poll(db, instance):
                return _fresh_frame_metadata(instance, db)
        except Exception:
            logger.exception("outgoing challenge poll failed")

    # Sync the account's games, then open one with news or redraw the current one.
    from hlss.services import focus

    if instance.linked_account_id and (
        instance.current_game_id
        or (instance.current_screen == ScreenType.NEW_MATCH and focus.sync_due(instance.id))
    ):
        try:
            # What the last frame showed: position and status. A game can end
            # without a move (resignation, timeout), so the FEN is not enough.
            game_id = instance.current_game_id
            game_before = db.get(Game, game_id) if game_id else None
            before = (game_before.fen, game_before.status) if game_before else None

            # Sync games for the linked account (may update this game's status)
            processor = InputProcessorService(db)
            processor.sync_active_games_for_account(instance.linked_account_id)

            if focus.jump(db, instance):
                return _fresh_frame_metadata(instance, db)

            game_after = db.get(Game, game_id) if game_id else None
            after = (game_after.fen, game_after.status) if game_after else None

            # Re-render immediately to reflect the new game state
            if before is not None and after is not None and before != after:
                return _fresh_frame_metadata(instance, db)
        except Exception:
            # Don't fail the endpoint on sync/render errors; fall back to existing frame
            logger.exception("game sync during a frame poll failed")

    if not instance.last_frame_id:
        frame = _render_frame(instance, db)
    else:
        frame = db.get(Frame, instance.last_frame_id)
    if not frame:
        return FrameMetadataResponse(
            instance_id=instance_id,
            has_frame=False,
        )

    return FrameMetadataResponse(
        instance_id=instance_id,
        has_frame=True,
        # Report the LLSS-namespace id so LLSS recognizes its cached frame and
        # returns NOOP instead of re-pulling every poll (see _check_hlss_for_new_frame).
        frame_id=frame.llss_frame_id or frame.id,
        frame_hash=frame.image_hash,
        screen_type=frame.screen_type.value if frame.screen_type else None,
        width=frame.width,
        height=frame.height,
        created_at=frame.created_at,
    )


def _fresh_frame_metadata(instance: Instance, db: Session) -> FrameMetadataResponse:
    """Render the screen after a change found while LLSS polls (the opponent
    moved, a challenge was answered) and submit it to LLSS before answering.

    LLSS asks for this metadata while a device checks in. If the answer named
    a frame LLSS did not have yet, LLSS would ask for it in the background and
    tell the device "nothing new"; a device on battery then sleeps a whole
    cycle (5 min) before it hears of the frame. Submitting first means the
    answer carries LLSS's own frame id, which LLSS hands to the device at once.
    """
    frame = _render_frame(instance, db)
    if not frame.llss_frame_id:
        try:
            import asyncio

            asyncio.run(_submit_frame(instance, frame, db))
        except Exception:
            logger.exception("submitting the fresh frame to LLSS failed")
    return FrameMetadataResponse(
        instance_id=instance.llss_instance_id,
        has_frame=True,
        # LLSS's id once submitted, so LLSS recognizes the frame it now holds;
        # the HLSS id otherwise, which makes LLSS pull it.
        frame_id=frame.llss_frame_id or frame.id,
        frame_hash=frame.image_hash,
        screen_type=frame.screen_type.value if frame.screen_type else None,
        width=frame.width,
        height=frame.height,
        created_at=frame.created_at,
    )


@router.post(
    "/{instance_id}/frame/send",
    response_model=FrameSendResponse,
    tags=["hlss-api", "frames"],
)
def send_frame(
    instance_id: str,
    background_tasks: BackgroundTasks,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> FrameSendResponse:
    """
    Request HLSS to send (or re-send) the current frame to LLSS.

    If a frame exists, it will be submitted to LLSS via the callback URL.
    If no frame exists, a new one will be rendered and sent.

    The instance_id is the LLSS-assigned instance ID.
    """
    # Find instance by LLSS instance ID
    stmt = select(Instance).where(Instance.llss_instance_id == instance_id)
    instance = db.scalars(stmt).first()

    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Instance not found: {instance_id}",
        )

    # Check if we have a frame to send
    if instance.last_frame_id:
        frame = db.get(Frame, instance.last_frame_id)
        if frame:
            # Re-submit existing frame
            background_tasks.add_task(
                _submit_existing_frame,
                instance_id=instance.id,
                frame_id=frame.id,
            )
            return FrameSendResponse(
                status="sent",
                frame_id=frame.id,
            )

    # No frame exists, render a new one
    background_tasks.add_task(
        _render_and_submit_frame,
        instance_id=instance.id,
    )
    return FrameSendResponse(
        status="scheduled",
        frame_id=None,
    )


@router.delete(
    "/{instance_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["hlss-api"],
)
def delete_instance_by_llss_id(
    instance_id: str,
    db: DbSession,
    _: dict = Depends(require_llss_auth),
) -> None:
    """
    Delete an instance.

    Called by LLSS when an instance is deleted. HLSS cleans up
    all resources associated with this instance (state, cached frames, etc.).

    The instance_id is the LLSS-assigned instance ID.
    """
    # Find instance by LLSS instance ID
    stmt = select(Instance).where(Instance.llss_instance_id == instance_id)
    instance = db.scalars(stmt).first()

    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Instance not found: {instance_id}",
        )

    # Delete associated frames
    frames_stmt = select(Frame).where(Frame.id == instance.last_frame_id)
    frames = db.scalars(frames_stmt).all()
    for frame in frames:
        db.delete(frame)

    # Delete the instance
    db.delete(instance)
    db.commit()


# ============================================================================
# Helper Functions
# ============================================================================


def _handle_play_long_press(
    db: Session, instance: Instance, button: ButtonType
) -> tuple[bool, Optional[str]]:
    """Top-strip long-press actions in PLAY:
       BTN_15 (½) LONG_PRESS = offer/accept a draw
       BTN_16 (⚑) LONG_PRESS = resign
    Dispatched to the appropriate backend. Returns (state_changed, msg)
    so the surrounding handler can render + submit a frame on success."""
    game = db.get(Game, instance.current_game_id)
    if not game:
        return False, "No active game"
    if game.status != GameStatus.STARTED:
        # Already over — nothing to do.
        return False, None

    if is_puzzle(game):
        if button != buttons.DRAW:
            return False, None
        from hlss.services import puzzles, refresh_state

        refresh_state.mark(instance.id)
        return puzzles.show_solution(db, game), None

    if is_local(game):
        if button == buttons.DRAW:
            ok = local_backend.offer_draw(db, game)
            return ok, None if ok else "Could not offer draw"
        # RESIGN
        ok = local_backend.resign(db, game)
        return ok, None if ok else "Could not resign"

    # Lichess path — uses the existing berserk wrappers.
    if not game.account or not game.account.api_token:
        return False, "No linked account"
    svc = LichessService(game.account.api_token)
    if button == buttons.DRAW:
        ok = svc.offer_draw(game.lichess_game_id)
        return ok, None if ok else "Lichess refused the draw offer"
    ok = svc.resign_game(game.lichess_game_id)
    return ok, None if ok else "Lichess refused the resign"


def _footer_enabled_mask(button_labels: list[str]) -> int:
    """Compute the 8-bit bottom-strip enabled-slot mask from a footer
    button list (slot S enabled iff buttons[S] has a non-empty label).
    Only the first 8 entries are inspected — the top keys have their own mask.
    """
    mask = 0
    for i, lab in enumerate((button_labels or [])[:8]):
        if lab and lab.strip():
            mask |= (1 << i)
    return mask


def _render_frame(instance: Instance, db: Session) -> Frame:
    """
    Render a frame for the given instance based on its current screen state.

    Creates and stores the frame in the database, updating the instance's
    last_frame_id reference.

    Args:
        instance: The instance to render a frame for.
        db: Database session.

    Returns:
        The rendered Frame object.
    """
    renderer = RendererService()

    # Optional bottom pressed strip — populated only for screens that have
    # usable buttons (PIL path only). Top pressed strip stays None: the
    # device's invert fallback handles top presses.
    bottom_pressed_data: Optional[bytes] = None
    bottom_enabled_mask: Optional[int] = None  # 0-255, bit S = slot S pressable
    top_enabled_mask: Optional[int] = None     # bit S = top slot S (2..7 = BTN_11..16)

    if instance.current_screen == ScreenType.SETUP:
        games_menu.close(instance.id)  # nothing to switch to before setup

    # Render based on current screen
    if games_menu.is_open(instance.id):
        (image_data, bottom_pressed_data, bottom_enabled_mask,
         top_enabled_mask) = renderer.render_games_menu(instance, db)
    elif instance.current_screen == ScreenType.SETUP:
        image_data = renderer.render_setup_screen(config_url=instance.configuration_url or "")
    elif instance.current_screen == ScreenType.NEW_MATCH:
        # Get linked account for new match screen
        username = "Not configured"
        if instance.linked_account_id:
            account = db.get(LichessAccount, instance.linked_account_id)
            if account:
                username = account.username

        challenge = None
        if instance.linked_account_id:
            challenge = (
                db.query(LichessChallenge)
                .filter(LichessChallenge.account_id == instance.linked_account_id)
                .order_by(LichessChallenge.created_at)
                .first()
            )

        from hlss.services.new_match_state import (
            ai_adversary_label,
            ai_level_from_id,
            load_new_match_state,
        )

        nm_state = load_new_match_state(instance)
        waiting = nm_state.get("pending")

        selected_color = "random"
        # Default selection is the first option (Stockfish nível 1) until cycled.
        selected_adversary = ai_adversary_label(1)
        if instance.new_match_state:
            try:
                data = json.loads(instance.new_match_state)
                if isinstance(data, dict):
                    new_match = data.get("new_match")
                    if isinstance(new_match, dict):
                        color = new_match.get("color")
                        if color in ["random", "white", "black"]:
                            selected_color = color
                        if adversary_id := new_match.get("adversary_id"):
                            ai_level = ai_level_from_id(adversary_id)
                            if ai_level is not None:
                                selected_adversary = ai_adversary_label(ai_level)
                            elif adversary_id.startswith("local-"):
                                acc = db.get(
                                    LichessAccount, adversary_id[len("local-"):]
                                )
                                if acc:
                                    selected_adversary = acc.username
                            else:
                                from hlss.models import Adversary

                                adversary = db.get(Adversary, adversary_id)
                                if adversary:
                                    selected_adversary = (
                                        adversary.friendly_name
                                        or adversary.lichess_username
                                    )
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

        color_labels = {"white": "Brancas", "black": "Pretas", "random": "Sorteio"}
        selected_color_label = color_labels.get(selected_color, selected_color)

        if challenge:
            challenger_name = challenge.challenger_username or "Desconhecido"
            if challenge.challenger_title:
                challenger_name = f"{challenge.challenger_title} {challenger_name}"

            tc_label = ""
            if challenge.time_control_type == "clock":
                if challenge.time_control_limit is not None:
                    minutes = max(1, challenge.time_control_limit // 60)
                    inc = challenge.time_control_increment or 0
                    tc_label = f"{minutes}+{inc}"
            elif challenge.time_control_type == "correspondence":
                if challenge.time_control_days:
                    tc_label = f"{challenge.time_control_days}d"

            details = []
            if challenge.variant:
                details.append(challenge.variant)
            if challenge.speed:
                details.append(challenge.speed)
            if tc_label:
                details.append(tc_label)
            details.append("Ranqueado" if challenge.rated else "Amistoso")

            card_sub = " • ".join(details)

            challenge_buttons = [" "] * 8
            bottom_enabled_mask = _footer_enabled_mask(challenge_buttons)
            top_enabled_mask = renderer.top_enabled_mask(
                renderer.engine.new_match_top_keys("Aceitar", "Recusar"))
            image_data = renderer.render_new_match_screen(
                mode="incoming",
                card_title="Desafio recebido",
                card_main=challenger_name,
                card_sub=card_sub,
                primary_action="Aceitar",
                secondary_action="Recusar",
                helper_text="",
                button_labels=challenge_buttons,
            )
            bottom_pressed_data = renderer.render_new_match_pressed_strip(challenge_buttons)
        elif waiting:
            # A challenge this device sent, waiting on the opponent
            # (services/outgoing_challenge.py polls it and opens the game).
            waiting_buttons = [" "] * 8
            bottom_enabled_mask = _footer_enabled_mask(waiting_buttons)
            top_enabled_mask = renderer.top_enabled_mask(
                renderer.engine.new_match_top_keys("", "Cancelar"))
            w_color = {"white": "Você joga de brancas", "black": "Você joga de pretas"}.get(
                waiting.get("color") or "random", "Cor sorteada")
            image_data = renderer.render_new_match_screen(
                mode="waiting",
                card_title="Desafio enviado",
                card_main=waiting.get("name") or waiting.get("username") or "—",
                card_sub="Esperando aceitar o desafio",
                primary_action="",
                secondary_action="Cancelar",
                helper_text=f"{w_color}  •  3 dias por lance  •  "
                            "o jogo abre sozinho quando for aceito",
                button_labels=waiting_buttons,
            )
            bottom_pressed_data = renderer.render_new_match_pressed_strip(waiting_buttons)
        else:
            new_match_buttons = [
                "< Adv",
                " ",
                "< Cor",
                " ",
                "Criar",
                "Cor >",
                " ",
                "Adv >",
            ]
            bottom_enabled_mask = _footer_enabled_mask(new_match_buttons)
            top_enabled_mask = renderer.top_enabled_mask(
                renderer.engine.new_match_top_keys())
            image_data = renderer.render_new_match_screen(
                mode="empty",
                # A notice ("Tio Gui recusou o desafio") takes the title bar
                # until the next key press.
                card_title=nm_state.get("notice") or "Novo jogo",
                card_main=selected_adversary,
                card_sub=f"Cor: {selected_color_label}  •  {username}",
                primary_action="",
                secondary_action="",
                helper_text="< > escolhem adversário e cor",
                button_labels=new_match_buttons,
            )
            bottom_pressed_data = renderer.render_new_match_pressed_strip(new_match_buttons)
    elif instance.current_screen == ScreenType.PLAY:
        # Render play screen - requires game state
        if instance.current_game_id:
            play_player_name = (
                instance.linked_account.username if instance.linked_account else "Player"
            )
            from hlss.services import view_state
            view_mode = view_state.get(instance.id)
            image_data = renderer.render_play_screen(
                game_id=instance.current_game_id,
                player_name=play_player_name,
                db=db,
                view_mode=view_mode,
            )
            bottom_pressed_data = renderer.render_play_screen_pressed_strip_pil(
                game_id=instance.current_game_id,
                player_name=play_player_name,
                db=db,
            )
            bottom_enabled_mask = renderer.render_play_screen_enabled_mask_pil(
                game_id=instance.current_game_id,
                player_name=play_player_name,
                db=db,
            )
            top_enabled_mask = renderer.render_play_screen_top_mask_pil(
                game_id=instance.current_game_id,
                player_name=play_player_name,
                db=db,
            )
        else:
            image_data = renderer.render_setup_screen(config_url=instance.configuration_url or "")
    else:
        # Default to setup screen
        image_data = renderer.render_setup_screen(config_url=instance.configuration_url or "")

    # Compute hash
    image_hash = hashlib.sha256(image_data).hexdigest()

    # Consume any pending "needs full refresh" hint set by the input
    # processor (view toggle, move applied) or the game-stream worker
    # (opponent move arrived). The flag rides on the Frame so a
    # downstream re-submit can forward it to LLSS in the same multipart.
    from hlss.services import refresh_state
    full_refresh = refresh_state.consume(instance.id)

    # Store frame locally
    frame = Frame(
        screen_type=instance.current_screen,
        image_data=image_data,
        image_hash=image_hash,
        width=instance.display_width,
        height=instance.display_height,
        bottom_pressed_data=bottom_pressed_data,
        bottom_enabled_mask=bottom_enabled_mask,
        top_enabled_mask=top_enabled_mask,
        full_refresh=full_refresh,
    )
    if instance.current_screen == ScreenType.PLAY and not games_menu.is_open(instance.id):
        shown = db.get(Game, instance.current_game_id) if instance.current_game_id else None
        if shown is not None:
            from hlss.services import focus

            focus.mark_seen(shown)
    db.add(frame)
    db.flush()  # Flush to get the frame ID
    instance.last_frame_id = frame.id
    db.commit()
    db.refresh(frame)

    return frame


def _deserialize_move_state(serialized: Optional[str]) -> MoveState:
    """Restore a MoveState from the stored JSON blob."""

    if not serialized:
        return MoveState()

    try:
        data = json.loads(serialized)
        if isinstance(data, dict):
            return MoveState(**data)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass

    return MoveState()


async def _submit_frame(instance: Instance, frame: Frame, db: Session) -> Optional[str]:
    """
    Submit a frame to LLSS.

    Args:
        instance: The instance the frame belongs to.
        frame: The frame to submit.
        db: Database session.

    Returns:
        The frame ID if successful, None otherwise.
    """
    from hlss.services.llss import LLSSService

    if not instance.llss_instance_id:
        return None

    llss = LLSSService()
    try:
        result = await llss.submit_frame(
            instance_id=instance.llss_instance_id,
            image_data=frame.image_data,
            top_pressed=frame.top_pressed_data,
            bottom_pressed=frame.bottom_pressed_data,
            top_enabled_mask=frame.top_enabled_mask,
            bottom_enabled_mask=frame.bottom_enabled_mask,
            full_refresh=bool(frame.full_refresh),
        )

        # Update frame with LLSS response
        frame.llss_frame_id = result.get("frame_id")
        frame.submitted_at = datetime.utcnow()
        db.commit()

        return frame.llss_frame_id
    except Exception as e:
        # Log error but don't fail
        print(f"Failed to submit frame to LLSS: {e}")
        return None


async def _render_and_submit_frame(instance_id: str) -> Optional[str]:
    """
    Render current screen and submit to LLSS.

    This is called as a background task after input processing or render request.

    Returns the frame ID if successful, None otherwise.
    """
    from hlss.database import SessionLocal

    db = SessionLocal()
    try:
        instance = db.get(Instance, instance_id)
        if not instance or not instance.llss_instance_id:
            return None

        frame = _render_frame(instance, db)
        return await _submit_frame(instance, frame, db)

    finally:
        db.close()


async def _submit_existing_frame(instance_id: str, frame_id: str) -> Optional[str]:
    """
    Submit an existing frame to LLSS.

    This is called as a background task when LLSS requests a frame re-send.

    Returns the frame ID if successful, None otherwise.
    """
    from hlss.database import SessionLocal

    db = SessionLocal()
    try:
        instance = db.get(Instance, instance_id)
        if not instance or not instance.llss_instance_id:
            return None

        frame = db.get(Frame, frame_id)
        if not frame:
            return None

        return await _submit_frame(instance, frame, db)

    finally:
        db.close()


# ============================================================================
# Internal Instance Management Endpoints
# ============================================================================


@router.get("", response_model=list[InstanceResponse])
def list_instances(db: DbSession) -> list[Instance]:
    """List all HLSS instances."""
    stmt = select(Instance).order_by(Instance.created_at.desc())
    return list(db.scalars(stmt).all())


@router.get("/by-id/{instance_id}", response_model=InstanceResponse)
def get_instance(instance_id: str, db: DbSession) -> Instance:
    """Get a specific instance by internal ID."""
    instance = db.get(Instance, instance_id)
    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Instance not found",
        )
    return instance


@router.post("", response_model=InstanceResponse, status_code=status.HTTP_201_CREATED)
def create_instance(data: InstanceCreate, db: DbSession) -> Instance:
    """
    Create a new HLSS instance.

    This creates a local instance record. Registration with LLSS
    is handled separately by the LLSS integration service.
    """
    instance = Instance(
        name=data.name,
        instance_type=data.type,
        current_screen=ScreenType.SETUP,
    )
    db.add(instance)
    db.commit()
    db.refresh(instance)

    return instance


@router.patch("/by-id/{instance_id}/screen", response_model=InstanceResponse)
def update_instance_screen(
    instance_id: str,
    screen_type: str,
    db: DbSession,
    game_id: str | None = None,
) -> Instance:
    """Update the current screen for an instance."""
    instance = db.get(Instance, instance_id)
    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Instance not found",
        )

    try:
        instance.current_screen = ScreenType(screen_type)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid screen type: {screen_type}",
        )

    instance.current_game_id = game_id
    db.commit()
    db.refresh(instance)

    return instance


@router.patch("/by-id/{instance_id}/link-account", response_model=InstanceResponse)
def link_account_to_instance(
    instance_id: str,
    account_id: str,
    db: DbSession,
) -> Instance:
    """Link a Lichess account to an instance."""
    instance = db.get(Instance, instance_id)
    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Instance not found",
        )

    account = db.get(LichessAccount, account_id)
    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )

    instance.linked_account_id = account_id
    instance.is_ready = True
    instance.needs_configuration = False
    instance.current_screen = ScreenType.NEW_MATCH
    db.commit()
    db.refresh(instance)

    return instance


@router.delete("/by-id/{instance_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_instance(instance_id: str, db: DbSession) -> None:
    """Delete an HLSS instance."""
    instance = db.get(Instance, instance_id)
    if not instance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Instance not found",
        )

    db.delete(instance)
    db.commit()
