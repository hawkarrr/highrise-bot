"""Superman mode: owner-only movement following via Highrise movement events."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from highrise.models import AnchorPosition, Position

from database.repositories import SettingsRepository
from systems.permissions import PermissionSystem, Role
from utils.helpers import is_valid_position
from utils.logger import get_logger

logger = get_logger(__name__)

SUPERMAN_SETTING_KEY = "superman_enabled"


class SupermanSystem:
    """
    Follows ONLY the bot owner's reported Highrise `on_user_move` positions.

    - Strictly owner-controlled (`superman on`, `superman off`, `superman status`).
    - Ignores all non-owner movements and invalid positions.
    - Enforces a cooldown to protect rate limits.
    - Uses verified `teleport` (for `Position`) or `walk_to` (for `AnchorPosition` / fallback).
    """

    def __init__(
        self,
        *,
        permissions: PermissionSystem,
        settings_repo: SettingsRepository,
        cooldown_seconds: float = 0.45,
    ) -> None:
        self._permissions = permissions
        self._settings_repo = settings_repo
        self._cooldown_seconds = cooldown_seconds
        self._enabled: bool = False
        self._last_move_at: float = 0.0
        self._move_lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def load_persisted_state(self) -> bool:
        raw = await self._settings_repo.get_setting(SUPERMAN_SETTING_KEY, "false")
        self._enabled = str(raw).lower() in {"1", "true", "on", "yes"}
        return self._enabled

    async def set_enabled(self, *, actor_id: str, enabled: bool) -> tuple[bool, str]:
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied: Superman mode is owner-only."

        self._enabled = enabled
        if not enabled:
            self._last_move_at = 0.0
        await self._settings_repo.set_setting(
            SUPERMAN_SETTING_KEY,
            "true" if enabled else "false",
            updated_by=actor_id,
        )
        state_word = "ON" if enabled else "OFF"
        logger.info("Owner %s turned Superman mode %s.", actor_id, state_word)
        return True, f"Superman mode is now {state_word}."

    async def get_status(self, *, actor_id: str) -> tuple[bool, str]:
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied: Superman mode is owner-only."

        status = "ON" if self._enabled else "OFF"
        return True, (
            f"Superman mode: {status} (cooldown: {self._cooldown_seconds:.2f}s, tracking owner only)."
        )

    async def handle_user_move(
        self,
        *,
        user_id: str,
        destination: Position | AnchorPosition,
        highrise_client: Any,
        bot_id: str | None,
    ) -> bool:
        """React to `on_user_move` events; returns True if the bot moved."""
        if not self._enabled:
            return False
        if not self._permissions.is_owner(user_id):
            return False
        if not is_valid_position(destination):
            logger.debug("Ignored invalid owner move destination: %r", destination)
            return False

        async with self._move_lock:
            if not self._enabled:
                return False
            now = time.monotonic()
            if (now - self._last_move_at) < self._cooldown_seconds:
                return False
            self._last_move_at = now

            try:
                if isinstance(destination, Position) and bot_id:
                    try:
                        await highrise_client.teleport(bot_id, destination)
                        return True
                    except Exception as teleport_exc:
                        logger.debug(
                            "Teleport failed (%s); falling back to walk_to.",
                            teleport_exc,
                        )
                await highrise_client.walk_to(destination)
                return True
            except Exception as exc:
                logger.warning("Superman movement failed: %s", exc)
                return False
