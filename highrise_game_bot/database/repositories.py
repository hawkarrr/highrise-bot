"""PostgreSQL repositories using parameterized queries and atomic transactions."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import asyncpg

from database.db import DatabaseManager
from database.models import (
    BotSettingRecord,
    DailyRewardRecord,
    GameHistoryRecord,
    ModeratorRecord,
    ModerationLogRecord,
    PlayerRecord,
    TransactionRecord,
    compute_rank,
)


class InsufficientBalanceError(Exception):
    """Raised when an economy deduction would make a balance negative."""


class DuplicateDailyClaimError(Exception):
    """Raised when a player has already claimed today's daily reward."""


class DuplicateRewardError(Exception):
    """Raised when a reward transaction with the same reference_id already exists."""


def _row_to_player(row: asyncpg.Record) -> PlayerRecord:
    return PlayerRecord(
        user_id=row["user_id"],
        username=row["username"],
        coins=int(row["coins"]),
        games_played=int(row["games_played"]),
        wins=int(row["wins"]),
        losses=int(row["losses"]),
        challenges_completed=int(row["challenges_completed"]),
        rank=row["rank"],
        registered_at=row["registered_at"],
        last_activity=row["last_activity"],
    )


class PlayerRepository:
    """CRUD and stat updates for the `players` table."""

    def __init__(self, db: DatabaseManager, starting_coins: int = 100) -> None:
        self._db = db
        self._starting_coins = starting_coins

    async def ensure_player(self, user_id: str, username: str) -> PlayerRecord:
        """Create a new player with starting coins or refresh username & activity."""
        async with self._db.transaction() as conn:
            existing = await conn.fetchrow(
                "SELECT * FROM players WHERE user_id = $1 FOR UPDATE;",
                user_id,
            )
            if existing is None:
                rank = compute_rank(wins=0, games_played=0, coins=self._starting_coins)
                row = await conn.fetchrow(
                    """
                    INSERT INTO players (user_id, username, coins, rank)
                    VALUES ($1, $2, $3, $4)
                    RETURNING *;
                    """,
                    user_id,
                    username,
                    self._starting_coins,
                    rank,
                )
                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, amount, balance_after, tx_type, reason, reference_id, actor_id)
                    VALUES ($1, $2, $3, 'starting_balance', 'Initial player registration', $4, $1)
                    ON CONFLICT DO NOTHING;
                    """,
                    user_id,
                    self._starting_coins,
                    self._starting_coins,
                    f"init:{user_id}",
                )
                return _row_to_player(row)

            rank = compute_rank(
                wins=int(existing["wins"]),
                games_played=int(existing["games_played"]),
                coins=int(existing["coins"]),
            )
            row = await conn.fetchrow(
                """
                UPDATE players
                SET username = $2,
                    rank = $3,
                    last_activity = NOW()
                WHERE user_id = $1
                RETURNING *;
                """,
                user_id,
                username,
                rank,
            )
            return _row_to_player(row)

    async def get_by_id(self, user_id: str) -> PlayerRecord | None:
        async with self._db.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM players WHERE user_id = $1;", user_id)
            return _row_to_player(row) if row else None

    async def find_by_username(self, username: str) -> list[PlayerRecord]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM players WHERE LOWER(username) = LOWER($1) ORDER BY last_activity DESC;",
                username.strip(),
            )
            return [_row_to_player(r) for r in rows]

    async def get_top_richest(self, limit: int = 10) -> list[PlayerRecord]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM players ORDER BY coins DESC, wins DESC, registered_at ASC LIMIT $1;",
                limit,
            )
            return [_row_to_player(r) for r in rows]

    async def get_top_winners(self, limit: int = 10) -> list[PlayerRecord]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM players ORDER BY wins DESC, coins DESC, registered_at ASC LIMIT $1;",
                limit,
            )
            return [_row_to_player(r) for r in rows]

    async def record_game_outcome(
        self,
        user_id: str,
        *,
        won: bool = False,
        lost: bool = False,
        challenge_completed: bool = False,
    ) -> PlayerRecord | None:
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM players WHERE user_id = $1 FOR UPDATE;",
                user_id,
            )
            if row is None:
                return None
            new_games = int(row["games_played"]) + (1 if (won or lost) else 0)
            new_wins = int(row["wins"]) + (1 if won else 0)
            new_losses = int(row["losses"]) + (1 if lost else 0)
            new_challenges = int(row["challenges_completed"]) + (1 if challenge_completed else 0)
            new_rank = compute_rank(
                wins=new_wins,
                games_played=new_games,
                coins=int(row["coins"]),
            )
            updated = await conn.fetchrow(
                """
                UPDATE players
                SET games_played = $2,
                    wins = $3,
                    losses = $4,
                    challenges_completed = $5,
                    rank = $6,
                    last_activity = NOW()
                WHERE user_id = $1
                RETURNING *;
                """,
                user_id,
                new_games,
                new_wins,
                new_losses,
                new_challenges,
                new_rank,
            )
            return _row_to_player(updated)


class ModeratorRepository:
    """Persistent storage for bot moderators keyed by permanent user_id."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def is_moderator(self, user_id: str) -> bool:
        async with self._db.acquire() as conn:
            val = await conn.fetchval(
                "SELECT 1 FROM moderators WHERE user_id = $1;",
                user_id,
            )
            return val is not None

    async def add_moderator(
        self,
        user_id: str,
        username: str,
        appointed_by: str,
    ) -> tuple[ModeratorRecord, bool]:
        """Insert a moderator; returns (record, created_bool)."""
        async with self._db.transaction() as conn:
            existing = await conn.fetchrow(
                "SELECT * FROM moderators WHERE user_id = $1;",
                user_id,
            )
            if existing is not None:
                if existing["username"] != username:
                    existing = await conn.fetchrow(
                        "UPDATE moderators SET username = $2 WHERE user_id = $1 RETURNING *;",
                        user_id,
                        username,
                    )
                return self._to_record(existing), False

            row = await conn.fetchrow(
                """
                INSERT INTO moderators (user_id, username, appointed_by)
                VALUES ($1, $2, $3)
                RETURNING *;
                """,
                user_id,
                username,
                appointed_by,
            )
            return self._to_record(row), True

    async def remove_moderator(self, user_id: str) -> bool:
        async with self._db.transaction() as conn:
            res = await conn.execute("DELETE FROM moderators WHERE user_id = $1;", user_id)
            return res.endswith("1")

    async def list_moderators(self) -> list[ModeratorRecord]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM moderators ORDER BY appointed_at ASC;")
            return [self._to_record(r) for r in rows]

    @staticmethod
    def _to_record(row: asyncpg.Record) -> ModeratorRecord:
        return ModeratorRecord(
            id=int(row["id"]),
            user_id=row["user_id"],
            username=row["username"],
            appointed_by=row["appointed_by"],
            appointed_at=row["appointed_at"],
        )


class EconomyRepository:
    """Atomic coin mutations, daily reward locking, and transaction ledger."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def apply_delta(
        self,
        user_id: str,
        delta: int,
        *,
        tx_type: str,
        reason: str,
        reference_id: str | None = None,
        actor_id: str | None = None,
    ) -> tuple[PlayerRecord, TransactionRecord]:
        """Atomically add or subtract coins with negative-balance & duplicate-reward guards."""
        async with self._db.transaction() as conn:
            player_row = await conn.fetchrow(
                "SELECT * FROM players WHERE user_id = $1 FOR UPDATE;",
                user_id,
            )
            if player_row is None:
                raise LookupError(f"Player '{user_id}' not found.")

            current_coins = int(player_row["coins"])
            new_balance = current_coins + delta
            if new_balance < 0:
                raise InsufficientBalanceError(
                    f"Insufficient balance: has {current_coins}, tried to deduct {abs(delta)}."
                )

            try:
                tx_row = await conn.fetchrow(
                    """
                    INSERT INTO transactions (user_id, amount, balance_after, tx_type, reason, reference_id, actor_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    RETURNING *;
                    """,
                    user_id,
                    delta,
                    new_balance,
                    tx_type,
                    reason,
                    reference_id,
                    actor_id,
                )
            except asyncpg.UniqueViolationError as exc:
                raise DuplicateRewardError(
                    f"Duplicate reward rejected for reference_id={reference_id}"
                ) from exc

            new_rank = compute_rank(
                wins=int(player_row["wins"]),
                games_played=int(player_row["games_played"]),
                coins=new_balance,
            )
            updated_player = await conn.fetchrow(
                """
                UPDATE players
                SET coins = $2,
                    rank = $3,
                    last_activity = NOW()
                WHERE user_id = $1
                RETURNING *;
                """,
                user_id,
                new_balance,
                new_rank,
            )
            return _row_to_player(updated_player), self._to_tx(tx_row)

    async def set_balance(
        self,
        user_id: str,
        new_balance: int,
        *,
        actor_id: str,
        reason: str = "Owner setcoins",
    ) -> tuple[PlayerRecord, TransactionRecord]:
        if new_balance < 0:
            raise ValueError("Balance cannot be negative.")

        async with self._db.transaction() as conn:
            player_row = await conn.fetchrow(
                "SELECT * FROM players WHERE user_id = $1 FOR UPDATE;",
                user_id,
            )
            if player_row is None:
                raise LookupError(f"Player '{user_id}' not found.")

            delta = new_balance - int(player_row["coins"])
            tx_row = await conn.fetchrow(
                """
                INSERT INTO transactions (user_id, amount, balance_after, tx_type, reason, reference_id, actor_id)
                VALUES ($1, $2, $3, 'admin_set', $4, NULL, $5)
                RETURNING *;
                """,
                user_id,
                delta,
                new_balance,
                reason,
                actor_id,
            )
            new_rank = compute_rank(
                wins=int(player_row["wins"]),
                games_played=int(player_row["games_played"]),
                coins=new_balance,
            )
            updated = await conn.fetchrow(
                """
                UPDATE players
                SET coins = $2,
                    rank = $3,
                    last_activity = NOW()
                WHERE user_id = $1
                RETURNING *;
                """,
                user_id,
                new_balance,
                new_rank,
            )
            return _row_to_player(updated), self._to_tx(tx_row)

    async def claim_daily_reward(
        self,
        user_id: str,
        amount: int,
        claim_date: date,
    ) -> tuple[PlayerRecord, DailyRewardRecord]:
        """Claim daily coins once per UTC date inside a single atomic transaction."""
        if amount <= 0:
            raise ValueError("Daily reward amount must be positive.")

        async with self._db.transaction() as conn:
            player_row = await conn.fetchrow(
                "SELECT * FROM players WHERE user_id = $1 FOR UPDATE;",
                user_id,
            )
            if player_row is None:
                raise LookupError(f"Player '{user_id}' not found.")

            try:
                daily_row = await conn.fetchrow(
                    """
                    INSERT INTO daily_rewards (user_id, claim_date, amount)
                    VALUES ($1, $2, $3)
                    RETURNING *;
                    """,
                    user_id,
                    claim_date,
                    amount,
                )
            except asyncpg.UniqueViolationError as exc:
                raise DuplicateDailyClaimError(
                    f"Daily reward already claimed for {claim_date.isoformat()}."
                ) from exc

            new_balance = int(player_row["coins"]) + amount
            await conn.execute(
                """
                INSERT INTO transactions (user_id, amount, balance_after, tx_type, reason, reference_id, actor_id)
                VALUES ($1, $2, $3, 'daily_reward', 'Daily reward claim', $4, $1);
                """,
                user_id,
                amount,
                new_balance,
                f"daily:{user_id}:{claim_date.isoformat()}",
            )
            new_rank = compute_rank(
                wins=int(player_row["wins"]),
                games_played=int(player_row["games_played"]),
                coins=new_balance,
            )
            updated = await conn.fetchrow(
                """
                UPDATE players
                SET coins = $2,
                    rank = $3,
                    last_activity = NOW()
                WHERE user_id = $1
                RETURNING *;
                """,
                user_id,
                new_balance,
                new_rank,
            )
            return _row_to_player(updated), DailyRewardRecord(
                id=int(daily_row["id"]),
                user_id=daily_row["user_id"],
                claim_date=daily_row["claim_date"],
                amount=int(daily_row["amount"]),
                claimed_at=daily_row["claimed_at"],
            )

    @staticmethod
    def _to_tx(row: asyncpg.Record) -> TransactionRecord:
        return TransactionRecord(
            id=int(row["id"]),
            user_id=row["user_id"],
            amount=int(row["amount"]),
            balance_after=int(row["balance_after"]),
            tx_type=row["tx_type"],
            reason=row["reason"],
            reference_id=row["reference_id"],
            actor_id=row["actor_id"],
            created_at=row["created_at"],
        )


class GameRepository:
    """Persistence for `game_history` and `game_players`."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def create_game(
        self,
        *,
        game_id: str,
        game_type: str,
        started_by: str,
        status: str = "lobby",
        metadata: dict[str, Any] | None = None,
    ) -> GameHistoryRecord:
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO game_history (game_id, game_type, status, started_by, metadata)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                RETURNING *;
                """,
                game_id,
                game_type,
                status,
                started_by,
                json.dumps(metadata or {}),
            )
            return self._to_history(row)

    async def add_player(self, game_id: str, user_id: str, username: str) -> None:
        async with self._db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO game_players (game_id, user_id, username)
                VALUES ($1, $2, $3)
                ON CONFLICT (game_id, user_id) DO UPDATE SET username = EXCLUDED.username;
                """,
                game_id,
                user_id,
                username,
            )
            await conn.execute(
                """
                UPDATE game_history
                SET player_count = (SELECT COUNT(*) FROM game_players WHERE game_id = $1)
                WHERE game_id = $1;
                """,
                game_id,
            )

    async def remove_player(self, game_id: str, user_id: str) -> None:
        async with self._db.acquire() as conn:
            await conn.execute(
                "DELETE FROM game_players WHERE game_id = $1 AND user_id = $2;",
                game_id,
                user_id,
            )
            await conn.execute(
                """
                UPDATE game_history
                SET player_count = (SELECT COUNT(*) FROM game_players WHERE game_id = $1)
                WHERE game_id = $1;
                """,
                game_id,
            )

    async def update_player_result(
        self,
        game_id: str,
        user_id: str,
        *,
        score: int | None = None,
        eliminated: bool | None = None,
        outcome: str | None = None,
        rewarded: bool | None = None,
    ) -> None:
        async with self._db.acquire() as conn:
            await conn.execute(
                """
                UPDATE game_players
                SET score = COALESCE($3, score),
                    eliminated = COALESCE($4, eliminated),
                    outcome = COALESCE($5, outcome),
                    rewarded = COALESCE($6, rewarded)
                WHERE game_id = $1 AND user_id = $2;
                """,
                game_id,
                user_id,
                score,
                eliminated,
                outcome,
                rewarded,
            )

    async def finish_game(
        self,
        game_id: str,
        *,
        status: str,
        winner_id: str | None = None,
        winner_username: str | None = None,
        reward_amount: int = 0,
        player_count: int | None = None,
    ) -> None:
        async with self._db.acquire() as conn:
            await conn.execute(
                """
                UPDATE game_history
                SET status = $2,
                    winner_id = $3,
                    winner_username = $4,
                    reward_amount = $5,
                    player_count = COALESCE($6, player_count),
                    ended_at = NOW()
                WHERE game_id = $1;
                """,
                game_id,
                status,
                winner_id,
                winner_username,
                reward_amount,
                player_count,
            )

    async def get_global_stats(self) -> dict[str, int]:
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    (SELECT COUNT(*) FROM players) AS total_players,
                    (SELECT COUNT(*) FROM game_history WHERE status = 'completed') AS completed_games,
                    (SELECT COALESCE(SUM(coins), 0) FROM players) AS total_coins;
                """
            )
            return {
                "total_players": int(row["total_players"]),
                "completed_games": int(row["completed_games"]),
                "total_coins": int(row["total_coins"]),
            }

    @staticmethod
    def _to_history(row: asyncpg.Record) -> GameHistoryRecord:
        meta = row["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        return GameHistoryRecord(
            id=int(row["id"]),
            game_id=row["game_id"],
            game_type=row["game_type"],
            status=row["status"],
            started_by=row["started_by"],
            winner_id=row["winner_id"],
            winner_username=row["winner_username"],
            reward_amount=int(row["reward_amount"]),
            player_count=int(row["player_count"]),
            metadata=dict(meta or {}),
            started_at=row["started_at"],
            ended_at=row["ended_at"],
        )


class ModerationLogRepository:
    """Audit trail for kicks, mutes, unmutes, and kickall actions."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def log_action(
        self,
        *,
        target_user_id: str,
        target_username: str,
        moderator_id: str,
        action: str,
        duration_seconds: int | None = None,
        reason: str | None = None,
        success: bool = True,
        error_message: str | None = None,
    ) -> ModerationLogRecord:
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO moderation_logs (
                    target_user_id, target_username, moderator_id,
                    action, duration_seconds, reason, success, error_message
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                RETURNING *;
                """,
                target_user_id,
                target_username,
                moderator_id,
                action,
                duration_seconds,
                reason,
                success,
                error_message,
            )
            return ModerationLogRecord(
                id=int(row["id"]),
                target_user_id=row["target_user_id"],
                target_username=row["target_username"],
                moderator_id=row["moderator_id"],
                action=row["action"],
                duration_seconds=row["duration_seconds"],
                reason=row["reason"],
                success=bool(row["success"]),
                error_message=row["error_message"],
                created_at=row["created_at"],
            )


class SettingsRepository:
    """Key-value persistent settings for Superman mode and runtime flags."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with self._db.acquire() as conn:
            val = await conn.fetchval("SELECT value FROM bot_settings WHERE key = $1;", key)
            return val if val is not None else default

    async def set_setting(
        self,
        key: str,
        value: str,
        *,
        updated_by: str | None = None,
    ) -> BotSettingRecord:
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO bot_settings (key, value, updated_by, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (key) DO UPDATE
                SET value = EXCLUDED.value,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
                RETURNING *;
                """,
                key,
                value,
                updated_by,
            )
            return BotSettingRecord(
                key=row["key"],
                value=row["value"],
                updated_by=row["updated_by"],
                updated_at=row["updated_at"],
            )
