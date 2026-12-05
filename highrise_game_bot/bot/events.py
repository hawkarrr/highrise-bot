"""Main Highrise BaseBot event handler class."""

from __future__ import annotations

from typing import Any, Literal

from highrise import BaseBot
from highrise.models import AnchorPosition, Position, SessionMetadata, User
from quattro import TaskGroup

from bot.movement import MovementController
from utils.logger import get_logger
from utils.messages import send_room_chat, send_user_reply

logger = get_logger(__name__)


class HighriseGameBot(BaseBot):
    """
    Event-driven Highrise bot implementing verified `highrise.BaseBot` callbacks.

    Delegates chat/whisper messages to the no-prefix command router,
    movement events to MovementController (Superman mode), and moderation
    events to ModerationSystem.
    """

    def __init__(self, context: Any) -> None:
        super().__init__()
        self.ctx = context
        self.movement = MovementController(context.superman)
        self.room_users_cache: dict[str, User] = {}
        self.room_name: str = ""
        self.room_owner_id: str = ""

    async def before_start(self, tg: TaskGroup) -> None:
        """Store task group reference before websocket connection starts."""
        self.ctx.task_group = tg
        logger.debug("before_start initialized.")

    async def on_start(self, session_metadata: SessionMetadata) -> None:
        """Called whenever a connection/reconnection to the Highrise room succeeds."""
        self.ctx.bind_runtime(
            highrise_client=self.highrise,
            webapi_client=self.webapi,
            bot_id=str(session_metadata.user_id),
        )
        self.room_name = session_metadata.room_info.room_name
        self.room_owner_id = session_metadata.room_info.owner_id

        await self.ctx.superman.load_persisted_state()
        logger.info(
            "Connected to room '%s' (room_owner=%s, bot_id=%s, connection_id=%s).",
            self.room_name,
            self.room_owner_id,
            session_metadata.user_id,
            session_metadata.connection_id,
        )

        # Warm player profiles for users already in the room.
        try:
            resp = await self.highrise.get_room_users()
            content = getattr(resp, "content", None)
            if content:
                self.room_users_cache.clear()
                for room_user, pos in content:
                    self.room_users_cache[room_user.id] = room_user
                    self.movement.record_position(room_user.id, pos)
                    if room_user.id != str(session_metadata.user_id):
                        await self.ctx.profiles.register_or_refresh(
                            room_user.id, room_user.username
                        )
        except Exception as exc:
            logger.warning("Failed to sync initial room users on_start: %s", exc)

    async def on_user_join(
        self, user: User, position: Position | AnchorPosition
    ) -> None:
        """Register joining players and track their position."""
        try:
            self.room_users_cache[user.id] = user
            self.movement.record_position(user.id, position)
            if self.ctx.bot_id and user.id == self.ctx.bot_id:
                return
            await self.ctx.profiles.register_or_refresh(user.id, user.username)
            logger.info("User joined: %s (%s).", user.username, user.id)
        except Exception as exc:
            logger.exception("Error in on_user_join for %s: %s", user.username, exc)

    async def on_user_leave(self, user: User) -> None:
        """Clean up room caches and active game membership on leave."""
        try:
            self.room_users_cache.pop(user.id, None)
            self.movement.clear_user(user.id)
            await self.ctx.game_manager.handle_user_leave(user.id, user.username)
            logger.info("User left: %s (%s).", user.username, user.id)
        except Exception as exc:
            logger.exception("Error in on_user_leave for %s: %s", user.username, exc)

    async def on_user_move(
        self, user: User, destination: Position | AnchorPosition
    ) -> None:
        """Track movement and run Superman mode when enabled for the owner."""
        try:
            self.room_users_cache[user.id] = user
            await self.movement.on_user_move(
                user=user,
                destination=destination,
                highrise_client=self.highrise,
                bot_id=self.ctx.bot_id,
            )
        except Exception as exc:
            logger.exception("Error in on_user_move for %s: %s", user.username, exc)

    async def on_moderate(
        self,
        moderator_id: str,
        target_user_id: str,
        moderation_type: Literal["kick", "mute", "unmute", "ban", "unban"],
        duration: int | None,
    ) -> None:
        """Synchronize internal moderation state when room moderation events fire."""
        try:
            self.ctx.moderation.sync_room_mute_event(
                target_user_id, moderation_type, duration
            )
            logger.info(
                "RoomModeratedEvent: mod=%s target=%s action=%s duration=%s",
                moderator_id,
                target_user_id,
                moderation_type,
                duration,
            )
        except Exception as exc:
            logger.exception("Error in on_moderate: %s", exc)

    async def on_chat(self, user: User, message: str) -> None:
        """Process room chat messages through the no-prefix command router."""
        await self._handle_incoming_message(user=user, message=message, is_whisper=False)

    async def on_whisper(self, user: User, message: str) -> None:
        """Process whispers through the same no-prefix command router."""
        await self._handle_incoming_message(user=user, message=message, is_whisper=True)

    async def _handle_incoming_message(
        self,
        *,
        user: User,
        message: str,
        is_whisper: bool,
    ) -> None:
        try:
            if self.ctx.bot_id and user.id == self.ctx.bot_id:
                return
            self.room_users_cache[user.id] = user
            await self.ctx.profiles.register_or_refresh(user.id, user.username)

            if self.ctx.moderation.is_muted(user.id):
                logger.debug("Ignored message from muted user %s (%s).", user.username, user.id)
                return

            response = await self.ctx.router.dispatch(
                user=user,
                raw_message=message,
                is_whisper=is_whisper,
            )
            if response:
                if is_whisper:
                    await send_user_reply(
                        self.highrise, user.id, response, prefer_whisper=True
                    )
                else:
                    await send_room_chat(self.highrise, response)
        except Exception as exc:
            logger.exception(
                "Unhandled exception processing message from %s (%s): %s",
                user.username,
                user.id,
                exc,
            )
            try:
                await send_user_reply(
                    self.highrise,
                    user.id,
                    "An unexpected error occurred while processing that command.",
                    prefer_whisper=is_whisper,
                )
            except Exception:
                pass
