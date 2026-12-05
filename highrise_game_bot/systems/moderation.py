"""Moderation system: kick, mute, unmute, and owner-only kickall with confirmation."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from database.repositories import ModerationLogRepository
from systems.permissions import PermissionSystem, Role
from utils.helpers import fetch_room_users_safe
from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class KickAllPending:
    owner_id: str
    expires_at: float
    eligible_count: int


@dataclass(frozen=True)
class KickAllOutcome:
    success: bool
    message: str
    kicked_count: int = 0
    failed_count: int = 0
    protected_count: int = 0


class ModerationSystem:
    """
    Handles room moderation actions with strict permission & target protection.

    SDK limitation note (verified in highrise-bot-sdk 25.1.0):
    `ModerateRoomRequest` only accepts actions: "kick", "ban", "unban", "mute".
    There is no "unmute" action in `ModerateRoomRequest`. To unmute via SDK as
    closely as possible, the bot clears its internal mute state immediately and
    sends `moderate_room(user_id, "mute", action_length=1)` to expire the room mute
    after 1 second (handling API errors safely if unsupported by the room).
    """

    def __init__(
        self,
        *,
        permissions: PermissionSystem,
        mod_log_repo: ModerationLogRepository,
        default_mute_seconds: int = 600,
        kickall_confirm_window_seconds: int = 20,
    ) -> None:
        self._permissions = permissions
        self._mod_log_repo = mod_log_repo
        self._default_mute_seconds = default_mute_seconds
        self._confirm_window = kickall_confirm_window_seconds
        self._muted_until: dict[str, float] = {}
        self._pending_kickall: KickAllPending | None = None

    def is_muted(self, user_id: str) -> bool:
        """Check whether a player is currently muted in bot records."""
        if self._permissions.is_owner(user_id):
            return False
        expiry = self._muted_until.get(user_id)
        if expiry is None:
            return False
        if time.monotonic() >= expiry:
            self._muted_until.pop(user_id, None)
            return False
        return True

    def sync_room_mute_event(
        self,
        target_user_id: str,
        moderation_type: str,
        duration: int | None,
    ) -> None:
        """Keep internal mute cache aligned with RoomModeratedEvent notifications."""
        if moderation_type == "mute":
            secs = duration if duration and duration > 0 else self._default_mute_seconds
            self._muted_until[target_user_id] = time.monotonic() + secs
        elif moderation_type in {"unmute", "kick", "ban"}:
            self._muted_until.pop(target_user_id, None)

    async def kick_player(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        highrise_client: Any,
        bot_id: str | None,
    ) -> tuple[bool, str]:
        """Kick a single player from the room (Moderator or Owner)."""
        auth = await self._permissions.authorize(actor_id, Role.MODERATOR)
        if not auth.allowed:
            return False, auth.reason or "Permission denied."

        if bot_id and target_user_id == bot_id:
            return False, "Cannot kick the bot itself."
        if self._permissions.is_owner(target_user_id):
            return False, "Cannot kick the room/bot owner."

        target_role = await self._permissions.get_role(target_user_id)
        if auth.role == Role.MODERATOR and target_role >= Role.MODERATOR:
            return False, "Moderators cannot kick other moderators or the owner."

        try:
            await highrise_client.moderate_room(target_user_id, "kick")
            await self._mod_log_repo.log_action(
                target_user_id=target_user_id,
                target_username=target_username,
                moderator_id=actor_id,
                action="kick",
                success=True,
            )
            logger.info("Actor %s kicked %s (%s).", actor_id, target_username, target_user_id)
            return True, f"Kicked {target_username} from the room."
        except Exception as exc:
            await self._mod_log_repo.log_action(
                target_user_id=target_user_id,
                target_username=target_username,
                moderator_id=actor_id,
                action="kick",
                success=False,
                error_message=str(exc),
            )
            logger.warning("Kick failed for %s (%s): %s", target_username, target_user_id, exc)
            return False, f"Failed to kick {target_username}: {exc}"

    async def mute_player(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        highrise_client: Any,
        bot_id: str | None,
        duration_seconds: int | None = None,
    ) -> tuple[bool, str]:
        """Mute a player in the room and in the bot's command handler."""
        auth = await self._permissions.authorize(actor_id, Role.MODERATOR)
        if not auth.allowed:
            return False, auth.reason or "Permission denied."

        if bot_id and target_user_id == bot_id:
            return False, "Cannot mute the bot itself."
        if self._permissions.is_owner(target_user_id):
            return False, "Cannot mute the bot owner."

        target_role = await self._permissions.get_role(target_user_id)
        if auth.role == Role.MODERATOR and target_role >= Role.MODERATOR:
            return False, "Moderators cannot mute other moderators or the owner."

        seconds = duration_seconds if duration_seconds and duration_seconds > 0 else self._default_mute_seconds

        try:
            await highrise_client.moderate_room(target_user_id, "mute", action_length=seconds)
            self._muted_until[target_user_id] = time.monotonic() + seconds
            await self._mod_log_repo.log_action(
                target_user_id=target_user_id,
                target_username=target_username,
                moderator_id=actor_id,
                action="mute",
                duration_seconds=seconds,
                success=True,
            )
            logger.info("Actor %s muted %s (%s) for %ss.", actor_id, target_username, target_user_id, seconds)
            return True, f"Muted {target_username} for {seconds} seconds."
        except Exception as exc:
            await self._mod_log_repo.log_action(
                target_user_id=target_user_id,
                target_username=target_username,
                moderator_id=actor_id,
                action="mute",
                duration_seconds=seconds,
                success=False,
                error_message=str(exc),
            )
            logger.warning("Mute failed for %s (%s): %s", target_username, target_user_id, exc)
            return False, f"Failed to mute {target_username}: {exc}"

    async def unmute_player(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        highrise_client: Any,
    ) -> tuple[bool, str]:
        """
        Unmute a player.

        Uses internal unmute + shortest SDK mute duration (1s) because Highrise's
        ModerateRoomRequest does not provide an 'unmute' action literal.
        """
        auth = await self._permissions.authorize(actor_id, Role.MODERATOR)
        if not auth.allowed:
            return False, auth.reason or "Permission denied."

        self._muted_until.pop(target_user_id, None)

        try:
            await highrise_client.moderate_room(target_user_id, "mute", action_length=1)
            await self._mod_log_repo.log_action(
                target_user_id=target_user_id,
                target_username=target_username,
                moderator_id=actor_id,
                action="unmute",
                duration_seconds=1,
                reason="SDK override via 1s mute expiration (no native unmute request in SDK)",
                success=True,
            )
            logger.info("Actor %s unmuted %s (%s) via 1s mute override.", actor_id, target_username, target_user_id)
            return True, (
                f"Unmuted {target_username} in bot commands and set room mute to 1s expiration "
                "(Highrise Bot SDK has no direct unmute request)."
            )
        except Exception as exc:
            await self._mod_log_repo.log_action(
                target_user_id=target_user_id,
                target_username=target_username,
                moderator_id=actor_id,
                action="unmute",
                success=False,
                error_message=str(exc),
            )
            logger.warning("Room unmute override failed for %s: %s", target_username, exc)
            return False, (
                f"Cleared bot-side mute for {target_username}, but Highrise room mute update failed: {exc}"
            )

    async def request_kickall(
        self,
        *,
        actor_id: str,
        highrise_client: Any,
        bot_id: str | None,
    ) -> tuple[bool, str]:
        """Step 1 of owner-only kickall: inspect eligible users and open confirmation window."""
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied: kickall is owner-only."

        users_with_pos, fetch_err = await fetch_room_users_safe(highrise_client)
        if fetch_err:
            return False, f"Cannot prepare kickall: {fetch_err}"

        eligible = [
            u
            for u, _pos in users_with_pos
            if u.id != self._permissions.owner_id and (not bot_id or u.id != bot_id)
        ]

        if not eligible:
            self._pending_kickall = None
            return False, "No eligible players in the room to kick (owner and bot are protected)."

        self._pending_kickall = KickAllPending(
            owner_id=actor_id,
            expires_at=time.monotonic() + self._confirm_window,
            eligible_count=len(eligible),
        )
        return True, (
            f"Confirmation required: {len(eligible)} eligible player(s) will be kicked "
            f"(owner and bot protected). Type 'kickall confirm' within {self._confirm_window}s to proceed."
        )

    async def execute_kickall_confirm(
        self,
        *,
        actor_id: str,
        highrise_client: Any,
        bot_id: str | None,
    ) -> KickAllOutcome:
        """Step 2 of owner-only kickall: validate confirmation window and kick eligible users."""
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return KickAllOutcome(
                success=False,
                message=auth.reason or "Permission denied: kickall confirm is owner-only.",
            )

        pending = self._pending_kickall
        now = time.monotonic()
        if pending is None or pending.owner_id != actor_id:
            return KickAllOutcome(
                success=False,
                message="No pending kickall request. Send 'kickall' first to request confirmation.",
            )
        if now > pending.expires_at:
            self._pending_kickall = None
            return KickAllOutcome(
                success=False,
                message="Kickall confirmation expired. Send 'kickall' again to start a new window.",
            )

        # Consume token immediately so it cannot be replayed.
        self._pending_kickall = None

        users_with_pos, fetch_err = await fetch_room_users_safe(highrise_client)
        if fetch_err:
            return KickAllOutcome(
                success=False,
                message=f"Kickall aborted: {fetch_err}",
            )

        kicked = 0
        failed = 0
        protected = 0

        for target_user, _pos in users_with_pos:
            if target_user.id == self._permissions.owner_id or (bot_id and target_user.id == bot_id):
                protected += 1
                continue

            try:
                await highrise_client.moderate_room(target_user.id, "kick")
                kicked += 1
                await self._mod_log_repo.log_action(
                    target_user_id=target_user.id,
                    target_username=target_user.username,
                    moderator_id=actor_id,
                    action="kickall",
                    success=True,
                )
            except Exception as exc:
                failed += 1
                await self._mod_log_repo.log_action(
                    target_user_id=target_user.id,
                    target_username=target_user.username,
                    moderator_id=actor_id,
                    action="kickall",
                    success=False,
                    error_message=str(exc),
                )
                logger.warning(
                    "kickall failed on %s (%s): %s",
                    target_user.username,
                    target_user.id,
                    exc,
                )

        summary = (
            f"Kickall finished: {kicked} kicked, {failed} failed, "
            f"{protected} protected (owner/bot)."
        )
        logger.info("Owner %s executed kickall confirm: %s", actor_id, summary)
        return KickAllOutcome(
            success=(kicked > 0 or failed == 0),
            message=summary,
            kicked_count=kicked,
            failed_count=failed,
            protected_count=protected,
        )
