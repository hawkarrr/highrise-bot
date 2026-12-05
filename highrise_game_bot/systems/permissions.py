"""Centralized three-tier permission system keyed by permanent Highrise user IDs."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from database.models import ModeratorRecord
from database.repositories import ModeratorRepository, PlayerRepository
from utils.logger import get_logger

logger = get_logger(__name__)


class Role(IntEnum):
    """Hierarchical role levels."""

    PLAYER = 1
    MODERATOR = 2
    OWNER = 3


@dataclass(frozen=True)
class PermissionResult:
    """Result of a centralized permission check."""

    allowed: bool
    role: Role
    reason: str | None = None


class PermissionSystem:
    """
    Central authority for OWNER, MODERATOR, and PLAYER role verification.

    - Owner is identified strictly via permanent `OWNER_ID` from configuration.
    - Moderators are stored in Cloud Firestore by permanent `user_id` (never username alone).
    """

    def __init__(
        self,
        *,
        owner_id: str,
        moderator_repo: ModeratorRepository,
        player_repo: PlayerRepository,
    ) -> None:
        self._owner_id = owner_id.strip()
        self._moderator_repo = moderator_repo
        self._player_repo = player_repo

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def is_owner(self, user_id: str) -> bool:
        return bool(self._owner_id) and user_id == self._owner_id

    async def get_role(self, user_id: str) -> Role:
        if self.is_owner(user_id):
            return Role.OWNER
        if await self._moderator_repo.is_moderator(user_id):
            return Role.MODERATOR
        return Role.PLAYER

    async def authorize(self, user_id: str, required_role: Role) -> PermissionResult:
        """Central permission check evaluated before executing any command."""
        role = await self.get_role(user_id)
        if role >= required_role:
            return PermissionResult(allowed=True, role=role)

        if required_role == Role.OWNER:
            reason = "Permission denied: this command is restricted to the bot owner."
        elif required_role == Role.MODERATOR:
            reason = "Permission denied: this command requires moderator or owner privileges."
        else:
            reason = "Permission denied."
        return PermissionResult(allowed=False, role=role, reason=reason)

    async def add_moderator(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        bot_id: str | None = None,
    ) -> tuple[bool, str]:
        """Appoint a moderator by permanent user ID (owner-only)."""
        auth = await self.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied."

        if target_user_id == self._owner_id:
            return False, f"{target_username} is already the bot owner and holds all privileges."
        if bot_id and target_user_id == bot_id:
            return False, "The bot itself cannot be appointed as a moderator."

        await self._player_repo.ensure_player(target_user_id, target_username)
        record, created = await self._moderator_repo.add_moderator(
            target_user_id, target_username, actor_id
        )
        if not created:
            return False, f"{record.username} is already a moderator."
        logger.info("Owner %s appointed moderator %s (%s).", actor_id, record.username, record.user_id)
        return True, f"{record.username} has been appointed as a moderator."

    async def remove_moderator(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
    ) -> tuple[bool, str]:
        """Remove a moderator by permanent user ID (owner-only)."""
        auth = await self.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied."

        if target_user_id == self._owner_id:
            return False, "The owner cannot be removed."

        removed = await self._moderator_repo.remove_moderator(target_user_id)
        if not removed:
            return False, f"{target_username} is not currently a moderator."
        logger.info("Owner %s removed moderator %s (%s).", actor_id, target_username, target_user_id)
        return True, f"{target_username} has been removed from moderators."

    async def list_moderators(self) -> list[ModeratorRecord]:
        return await self._moderator_repo.list_moderators()
