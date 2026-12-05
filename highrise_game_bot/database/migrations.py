"""Firestore schema initialization helper."""

from __future__ import annotations

from datetime import datetime, timezone

from database.db import DatabaseManager
from utils.logger import get_logger

logger = get_logger(__name__)

FIRESTORE_SCHEMA_VERSION = 1


async def ensure_firestore_initialized(db: DatabaseManager) -> None:
    """
    Record schema initialization metadata idempotently in Firestore (`schema_migrations`).

    Firestore creates collections lazily on first write and does not require SQL DDL,
    so this records the active data model version safely on startup.
    """
    meta_ref = db.collection("schema_migrations").document("firestore_v1")
    snap = await db.run_sync(meta_ref.get)
    if snap.exists:
        return

    payload = {
        "version": FIRESTORE_SCHEMA_VERSION,
        "backend": "cloud_firestore",
        "collections": [
            "players",
            "moderators",
            "transactions",
            "daily_rewards",
            "game_history",
            "game_players",
            "moderation_logs",
            "bot_settings",
            "bot_locks",
        ],
        "applied_at": datetime.now(timezone.utc),
    }
    await db.run_sync(meta_ref.set, payload, merge=True)
    logger.info("Initialized Firestore metadata marker (version=%s).", FIRESTORE_SCHEMA_VERSION)


async def run_migrations(db: DatabaseManager) -> None:
    """Backward-compatible alias invoked at startup to initialize Firestore metadata."""
    await ensure_firestore_initialized(db)
