"""Versioned PostgreSQL schema migrations for all bot tables."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_schema",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS players (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                coins INTEGER NOT NULL DEFAULT 100 CHECK (coins >= 0),
                games_played INTEGER NOT NULL DEFAULT 0 CHECK (games_played >= 0),
                wins INTEGER NOT NULL DEFAULT 0 CHECK (wins >= 0),
                losses INTEGER NOT NULL DEFAULT 0 CHECK (losses >= 0),
                challenges_completed INTEGER NOT NULL DEFAULT 0 CHECK (challenges_completed >= 0),
                rank TEXT NOT NULL DEFAULT 'Novice',
                registered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_activity TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_players_username_lower ON players (LOWER(username));",
            "CREATE INDEX IF NOT EXISTS idx_players_coins_desc ON players (coins DESC, wins DESC);",
            """
            CREATE TABLE IF NOT EXISTS moderators (
                id SERIAL PRIMARY KEY,
                user_id TEXT NOT NULL UNIQUE REFERENCES players(user_id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                appointed_by TEXT NOT NULL,
                appointed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_moderators_username_lower ON moderators (LOWER(username));",
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES players(user_id) ON DELETE CASCADE,
                amount INTEGER NOT NULL,
                balance_after INTEGER NOT NULL CHECK (balance_after >= 0),
                tx_type TEXT NOT NULL,
                reason TEXT NOT NULL,
                reference_id TEXT,
                actor_id TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_transactions_user_created ON transactions (user_id, created_at DESC);",
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_transactions_reward_ref
            ON transactions (user_id, tx_type, reference_id)
            WHERE reference_id IS NOT NULL;
            """,
            """
            CREATE TABLE IF NOT EXISTS game_history (
                id BIGSERIAL PRIMARY KEY,
                game_id TEXT NOT NULL UNIQUE,
                game_type TEXT NOT NULL,
                status TEXT NOT NULL,
                started_by TEXT NOT NULL,
                winner_id TEXT REFERENCES players(user_id) ON DELETE SET NULL,
                winner_username TEXT,
                reward_amount INTEGER NOT NULL DEFAULT 0 CHECK (reward_amount >= 0),
                player_count INTEGER NOT NULL DEFAULT 0 CHECK (player_count >= 0),
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                ended_at TIMESTAMPTZ
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_game_history_type_started ON game_history (game_type, started_at DESC);",
            """
            CREATE TABLE IF NOT EXISTS game_players (
                id BIGSERIAL PRIMARY KEY,
                game_id TEXT NOT NULL REFERENCES game_history(game_id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES players(user_id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                score INTEGER NOT NULL DEFAULT 0,
                eliminated BOOLEAN NOT NULL DEFAULT FALSE,
                outcome TEXT,
                rewarded BOOLEAN NOT NULL DEFAULT FALSE,
                joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_game_players_game_user UNIQUE (game_id, user_id)
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_game_players_user ON game_players (user_id);",
            """
            CREATE TABLE IF NOT EXISTS moderation_logs (
                id BIGSERIAL PRIMARY KEY,
                target_user_id TEXT NOT NULL,
                target_username TEXT NOT NULL,
                moderator_id TEXT NOT NULL,
                action TEXT NOT NULL,
                duration_seconds INTEGER,
                reason TEXT,
                success BOOLEAN NOT NULL DEFAULT TRUE,
                error_message TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_moderation_logs_target ON moderation_logs (target_user_id, created_at DESC);",
            "CREATE INDEX IF NOT EXISTS idx_moderation_logs_created ON moderation_logs (created_at DESC);",
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_by TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS daily_rewards (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES players(user_id) ON DELETE CASCADE,
                claim_date DATE NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_daily_rewards_user_date UNIQUE (user_id, claim_date)
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_daily_rewards_user_date ON daily_rewards (user_id, claim_date DESC);",
        ),
    ),
)


async def run_migrations(db: Any) -> None:
    """Apply pending database migrations atomically."""
    async with db.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        applied_rows = await conn.fetch("SELECT version FROM schema_migrations;")
        applied_versions = {int(row["version"]) for row in applied_rows}

        for migration in MIGRATIONS:
            if migration.version in applied_versions:
                continue
            logger.info("Applying migration v%s (%s)...", migration.version, migration.name)
            async with conn.transaction():
                for stmt in migration.statements:
                    await conn.execute(stmt)
                await conn.execute(
                    """
                    INSERT INTO schema_migrations (version, name)
                    VALUES ($1, $2)
                    ON CONFLICT (version) DO NOTHING;
                    """,
                    migration.version,
                    migration.name,
                )
            logger.info("Applied migration v%s (%s).", migration.version, migration.name)
