"""Async PostgreSQL connection pool, transactions, and singleton advisory lock."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from typing import AsyncIterator

import asyncpg

from config import BotConfig
from utils.logger import get_logger

logger = get_logger(__name__)


class DatabaseError(RuntimeError):
    """Raised when a PostgreSQL operation fails."""


def _advisory_lock_key(room_id: str) -> int:
    """Derive a deterministic signed 64-bit advisory lock ID per room."""
    digest = hashlib.sha256(f"highrise_game_bot:{room_id}".encode("utf-8")).digest()
    raw = int.from_bytes(digest[:8], "big", signed=False)
    # PostgreSQL bigint is signed 64-bit.
    return raw & ((1 << 63) - 1)


class DatabaseManager:
    """Manages asyncpg connection pooling and transactional lifetimes."""

    def __init__(self, config: BotConfig) -> None:
        self._config = config
        self._pool: asyncpg.Pool | None = None
        self._lock_conn: asyncpg.Connection | None = None
        self._lock_key: int = _advisory_lock_key(config.room_id or "default")

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise DatabaseError("Database pool has not been initialized.")
        return self._pool

    async def connect(self) -> None:
        """Create the PostgreSQL connection pool."""
        if self._pool is not None:
            return
        try:
            ssl_arg = "require" if self._config.db_ssl else None
            self._pool = await asyncpg.create_pool(
                dsn=self._config.database_url,
                min_size=self._config.db_pool_min_size,
                max_size=self._config.db_pool_max_size,
                command_timeout=30,
                ssl=ssl_arg,
            )
            logger.info(
                "Connected to PostgreSQL pool (min=%s, max=%s, target=%s).",
                self._config.db_pool_min_size,
                self._config.db_pool_max_size,
                self._config.redacted_database_url,
            )
        except Exception as exc:
            logger.exception("Failed to connect to PostgreSQL: %s", exc)
            raise DatabaseError(f"Failed to connect to PostgreSQL: {exc}") from exc

    async def acquire_instance_lock(self) -> bool:
        """
        Acquire a session-level PostgreSQL advisory lock so duplicate bot instances
        cannot simultaneously operate on the same room.
        """
        if not self._config.instance_lock_enabled:
            return True
        if self._lock_conn is not None:
            return True
        try:
            conn = await self.pool.acquire()
            acquired = await conn.fetchval("SELECT pg_try_advisory_lock($1);", self._lock_key)
            if not acquired:
                await self.pool.release(conn)
                return False
            self._lock_conn = conn
            logger.info("Acquired PostgreSQL singleton instance lock (key=%s).", self._lock_key)
            return True
        except Exception as exc:
            logger.exception("Error acquiring PostgreSQL advisory lock: %s", exc)
            raise DatabaseError(f"Failed to acquire instance lock: {exc}") from exc

    async def release_instance_lock(self) -> None:
        """Release the PostgreSQL advisory lock if held."""
        if self._lock_conn is None or self._pool is None:
            return
        try:
            await self._lock_conn.execute("SELECT pg_advisory_unlock($1);", self._lock_key)
        except Exception as exc:
            logger.warning("Failed to release PostgreSQL advisory lock cleanly: %s", exc)
        finally:
            try:
                await self._pool.release(self._lock_conn)
            except Exception:
                pass
            self._lock_conn = None

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Borrow a connection from the pool."""
        async with self.pool.acquire() as conn:
            yield conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        """Borrow a connection wrapped in an explicit PostgreSQL transaction."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                yield conn

    async def close(self) -> None:
        """Release advisory locks and close the connection pool cleanly."""
        await self.release_instance_lock()
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            logger.info("Closed PostgreSQL connection pool.")
