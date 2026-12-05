"""Virtual coin economy with strict validation, daily claims, and reward deduplication."""

from __future__ import annotations

from datetime import date, datetime, timezone

from config import BotConfig
from database.models import PlayerRecord, TransactionRecord
from database.repositories import (
    DuplicateDailyClaimError,
    DuplicateRewardError,
    EconomyRepository,
    InsufficientBalanceError,
    PlayerRepository,
)
from systems.permissions import PermissionSystem, Role
from utils.logger import get_logger

logger = get_logger(__name__)


class EconomySystem:
    """Manages virtual Coins balances, daily rewards, game payouts, and owner adjustments."""

    def __init__(
        self,
        *,
        config: BotConfig,
        permissions: PermissionSystem,
        player_repo: PlayerRepository,
        economy_repo: EconomyRepository,
    ) -> None:
        self._config = config
        self._permissions = permissions
        self._player_repo = player_repo
        self._economy_repo = economy_repo

    @staticmethod
    def _validate_positive_amount(amount: int) -> str | None:
        if not isinstance(amount, int) or isinstance(amount, bool):
            return "Amount must be a whole number."
        if amount <= 0:
            return "Amount must be greater than zero."
        if amount > 1_000_000_000:
            return "Amount exceeds maximum allowed transaction limit."
        return None

    async def get_balance(self, user_id: str, username: str) -> int:
        player = await self._player_repo.ensure_player(user_id, username)
        return player.coins

    async def claim_daily(
        self,
        user_id: str,
        username: str,
        *,
        claim_date: date | None = None,
    ) -> tuple[bool, str, PlayerRecord | None]:
        await self._player_repo.ensure_player(user_id, username)
        today = claim_date or datetime.now(timezone.utc).date()
        try:
            player, reward = await self._economy_repo.claim_daily_reward(
                user_id,
                self._config.daily_reward_coins,
                today,
            )
            logger.info("Player %s (%s) claimed daily +%s coins.", username, user_id, reward.amount)
            return (
                True,
                f"{username} claimed {reward.amount} daily Coins! New balance: {player.coins} Coins.",
                player,
            )
        except DuplicateDailyClaimError:
            return (
                False,
                f"{username}, you have already claimed your daily Coins today. Come back tomorrow (UTC)!",
                None,
            )

    async def give_coins(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        amount: int,
    ) -> tuple[bool, str]:
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied: give is owner-only."

        err = self._validate_positive_amount(amount)
        if err:
            return False, err

        await self._player_repo.ensure_player(target_user_id, target_username)
        player, _tx = await self._economy_repo.apply_delta(
            target_user_id,
            amount,
            tx_type="admin_give",
            reason=f"Owner granted {amount} Coins",
            actor_id=actor_id,
        )
        logger.info("Owner %s gave %s Coins to %s (%s).", actor_id, amount, target_username, target_user_id)
        return True, f"Gave {amount} Coins to {player.username}. New balance: {player.coins} Coins."

    async def remove_coins(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        amount: int,
    ) -> tuple[bool, str]:
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied: remove is owner-only."

        err = self._validate_positive_amount(amount)
        if err:
            return False, err

        await self._player_repo.ensure_player(target_user_id, target_username)
        try:
            player, _tx = await self._economy_repo.apply_delta(
                target_user_id,
                -amount,
                tx_type="admin_remove",
                reason=f"Owner removed {amount} Coins",
                actor_id=actor_id,
            )
            logger.info("Owner %s removed %s Coins from %s (%s).", actor_id, amount, target_username, target_user_id)
            return True, f"Removed {amount} Coins from {player.username}. New balance: {player.coins} Coins."
        except InsufficientBalanceError as exc:
            return False, f"Cannot remove {amount} Coins from {target_username}: {exc}"

    async def set_coins(
        self,
        *,
        actor_id: str,
        target_user_id: str,
        target_username: str,
        amount: int,
    ) -> tuple[bool, str]:
        auth = await self._permissions.authorize(actor_id, Role.OWNER)
        if not auth.allowed:
            return False, auth.reason or "Permission denied: setcoins is owner-only."

        if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
            return False, "Balance amount must be a non-negative whole number."
        if amount > 1_000_000_000:
            return False, "Balance exceeds maximum allowed limit."

        await self._player_repo.ensure_player(target_user_id, target_username)
        player, _tx = await self._economy_repo.set_balance(
            target_user_id,
            amount,
            actor_id=actor_id,
        )
        logger.info("Owner %s set %s (%s) balance to %s Coins.", actor_id, target_username, target_user_id, amount)
        return True, f"Set {player.username}'s balance to {player.coins} Coins."

    async def award_game_reward(
        self,
        *,
        user_id: str,
        username: str,
        amount: int,
        game_type: str,
        reference_id: str,
    ) -> tuple[bool, PlayerRecord | None, TransactionRecord | None]:
        """Award coins for winning a game or completing a challenge, deduplicated by reference_id."""
        if amount <= 0:
            return False, None, None
        await self._player_repo.ensure_player(user_id, username)
        try:
            player, tx = await self._economy_repo.apply_delta(
                user_id,
                amount,
                tx_type=f"reward_{game_type}",
                reason=f"{game_type} reward",
                reference_id=reference_id,
                actor_id="system",
            )
            return True, player, tx
        except DuplicateRewardError:
            logger.warning("Duplicate reward blocked: user=%s ref=%s", user_id, reference_id)
            return False, None, None
