"""Idempotent migration tool to transfer SQLite or legacy PostgreSQL data to Cloud Firestore."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

# Allow invoking as `python database/migrate_to_firestore.py` or `python -m database.migrate_to_firestore`.
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from config import BotConfig
from database.db import DatabaseManager
from database.migrations import ensure_firestore_initialized
from database.models import compute_rank
from database.repositories import (
    _daily_doc_id,
    _game_player_doc_id,
    _ref_tx_doc_id,
    _safe_doc_id,
)
from utils.logger import get_logger, setup_logging

logger = get_logger(__name__)

_BATCH_CHUNK_LIMIT = 400


@dataclass
class MigrationReport:
    """Summary counts per Firestore collection written during migration."""

    counts: dict[str, int] = field(default_factory=dict)
    dry_run: bool = False

    def total(self) -> int:
        return sum(self.counts.values())


def _parse_dt(value: Any, *, allow_none: bool = False) -> datetime | None:
    if value is None:
        return None if allow_none else datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None if allow_none else datetime.now(timezone.utc)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _parse_date_str(value: Any) -> str:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date().isoformat()
    return date.fromisoformat(str(value).strip()[:10]).isoformat()


def _parse_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
            return loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def load_sqlite_dataset(sqlite_path: Path) -> dict[str, list[dict[str, Any]]]:
    """Read bot tables from an existing SQLite database file into portable dicts."""
    if not sqlite_path.exists():
        raise FileNotFoundError(f"SQLite database not found: {sqlite_path}")

    dataset: dict[str, list[dict[str, Any]]] = {
        "players": [],
        "moderators": [],
        "transactions": [],
        "daily_rewards": [],
        "game_history": [],
        "game_players": [],
        "moderation_logs": [],
        "bot_settings": [],
    }
    conn = sqlite3.connect(str(sqlite_path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        for table in dataset:
            if table in tables:
                rows = conn.execute(f'SELECT * FROM "{table}";').fetchall()
                dataset[table] = [dict(r) for r in rows]
    finally:
        conn.close()
    return dataset


async def load_postgres_dataset(database_url: str) -> dict[str, list[dict[str, Any]]]:
    """
    Read existing tables from a legacy PostgreSQL database.

    Imports `asyncpg` lazily so the main Firestore bot runtime needs no Postgres driver.
    """
    try:
        import asyncpg  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Migrating directly from PostgreSQL requires `asyncpg` in your migration environment "
            "(pip install asyncpg) or exporting tables to JSON/SQLite first."
        ) from exc

    normalized = database_url.strip()
    if normalized.startswith("postgres://"):
        normalized = "postgresql://" + normalized[len("postgres://") :]

    dataset: dict[str, list[dict[str, Any]]] = {
        "players": [],
        "moderators": [],
        "transactions": [],
        "daily_rewards": [],
        "game_history": [],
        "game_players": [],
        "moderation_logs": [],
        "bot_settings": [],
    }

    conn = await asyncpg.connect(dsn=normalized)
    try:
        existing_rows = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public';"
        )
        tables = {r["tablename"] for r in existing_rows}
        for table in dataset:
            if table in tables:
                rows = await conn.fetch(f'SELECT * FROM "{table}";')
                dataset[table] = [dict(r) for r in rows]
    finally:
        await conn.close()
    return dataset


def build_firestore_documents(
    dataset: dict[str, list[dict[str, Any]]],
) -> list[tuple[str, str, dict[str, Any]]]:
    """Transform relational rows into (collection_name, doc_id, document_payload) tuples."""
    writes: list[tuple[str, str, dict[str, Any]]] = []

    for row in dataset.get("players", []):
        user_id = str(row["user_id"])
        username = str(row.get("username") or user_id)
        coins = max(0, int(row.get("coins", 100)))
        games_played = max(0, int(row.get("games_played", 0)))
        wins = max(0, int(row.get("wins", 0)))
        losses = max(0, int(row.get("losses", 0)))
        challenges = max(0, int(row.get("challenges_completed", 0)))
        rank = str(
            row.get("rank")
            or compute_rank(wins=wins, games_played=games_played, coins=coins)
        )
        writes.append(
            (
                "players",
                _safe_doc_id(user_id),
                {
                    "user_id": user_id,
                    "username": username,
                    "username_lower": username.strip().lower(),
                    "coins": coins,
                    "games_played": games_played,
                    "wins": wins,
                    "losses": losses,
                    "challenges_completed": challenges,
                    "rank": rank,
                    "registered_at": _parse_dt(row.get("registered_at")),
                    "last_activity": _parse_dt(row.get("last_activity")),
                },
            )
        )

    for row in dataset.get("moderators", []):
        user_id = str(row["user_id"])
        username = str(row.get("username") or user_id)
        doc_id = _safe_doc_id(user_id)
        writes.append(
            (
                "moderators",
                doc_id,
                {
                    "id": doc_id,
                    "user_id": user_id,
                    "username": username,
                    "username_lower": username.strip().lower(),
                    "appointed_by": str(row.get("appointed_by") or "migrated"),
                    "appointed_at": _parse_dt(row.get("appointed_at")),
                },
            )
        )

    for idx, row in enumerate(dataset.get("transactions", []), start=1):
        user_id = str(row["user_id"])
        tx_type = str(row.get("tx_type") or "migrated")
        reference_id = row.get("reference_id")
        if reference_id:
            doc_id = _ref_tx_doc_id(user_id, tx_type, str(reference_id))
        else:
            legacy_id = row.get("id", idx)
            doc_id = _safe_doc_id(f"migrated_tx_{legacy_id}")
        writes.append(
            (
                "transactions",
                doc_id,
                {
                    "id": doc_id,
                    "user_id": user_id,
                    "amount": int(row.get("amount", 0)),
                    "balance_after": max(0, int(row.get("balance_after", 0))),
                    "tx_type": tx_type,
                    "reason": str(row.get("reason") or ""),
                    "reference_id": str(reference_id) if reference_id is not None else None,
                    "actor_id": str(row["actor_id"]) if row.get("actor_id") is not None else None,
                    "created_at": _parse_dt(row.get("created_at")),
                },
            )
        )

    for row in dataset.get("daily_rewards", []):
        user_id = str(row["user_id"])
        claim_date_iso = _parse_date_str(row["claim_date"])
        doc_id = _daily_doc_id(user_id, date.fromisoformat(claim_date_iso))
        writes.append(
            (
                "daily_rewards",
                doc_id,
                {
                    "id": doc_id,
                    "user_id": user_id,
                    "claim_date": claim_date_iso,
                    "amount": int(row.get("amount", 100)),
                    "claimed_at": _parse_dt(row.get("claimed_at")),
                },
            )
        )

    for row in dataset.get("game_history", []):
        game_id = str(row["game_id"])
        doc_id = _safe_doc_id(game_id)
        writes.append(
            (
                "game_history",
                doc_id,
                {
                    "id": game_id,
                    "game_id": game_id,
                    "game_type": str(row.get("game_type") or "unknown"),
                    "status": str(row.get("status") or "completed"),
                    "started_by": str(row.get("started_by") or "system"),
                    "winner_id": (
                        str(row["winner_id"]) if row.get("winner_id") is not None else None
                    ),
                    "winner_username": (
                        str(row["winner_username"])
                        if row.get("winner_username") is not None
                        else None
                    ),
                    "reward_amount": max(0, int(row.get("reward_amount", 0))),
                    "player_count": max(0, int(row.get("player_count", 0))),
                    "metadata": _parse_metadata(row.get("metadata")),
                    "started_at": _parse_dt(row.get("started_at")),
                    "ended_at": _parse_dt(row.get("ended_at"), allow_none=True),
                },
            )
        )

    for row in dataset.get("game_players", []):
        game_id = str(row["game_id"])
        user_id = str(row["user_id"])
        doc_id = _game_player_doc_id(game_id, user_id)
        writes.append(
            (
                "game_players",
                doc_id,
                {
                    "id": doc_id,
                    "game_id": game_id,
                    "user_id": user_id,
                    "username": str(row.get("username") or user_id),
                    "score": int(row.get("score", 0)),
                    "eliminated": bool(row.get("eliminated", False)),
                    "outcome": (
                        str(row["outcome"]) if row.get("outcome") is not None else None
                    ),
                    "rewarded": bool(row.get("rewarded", False)),
                    "joined_at": _parse_dt(row.get("joined_at")),
                },
            )
        )

    for idx, row in enumerate(dataset.get("moderation_logs", []), start=1):
        legacy_id = row.get("id", idx)
        doc_id = _safe_doc_id(f"migrated_modlog_{legacy_id}")
        duration_val = row.get("duration_seconds")
        writes.append(
            (
                "moderation_logs",
                doc_id,
                {
                    "id": doc_id,
                    "target_user_id": str(row.get("target_user_id") or ""),
                    "target_username": str(row.get("target_username") or ""),
                    "moderator_id": str(row.get("moderator_id") or ""),
                    "action": str(row.get("action") or ""),
                    "duration_seconds": int(duration_val) if duration_val is not None else None,
                    "reason": str(row["reason"]) if row.get("reason") is not None else None,
                    "success": bool(row.get("success", True)),
                    "error_message": (
                        str(row["error_message"])
                        if row.get("error_message") is not None
                        else None
                    ),
                    "created_at": _parse_dt(row.get("created_at")),
                },
            )
        )

    for row in dataset.get("bot_settings", []):
        key = str(row["key"])
        doc_id = _safe_doc_id(key)
        writes.append(
            (
                "bot_settings",
                doc_id,
                {
                    "key": key,
                    "value": str(row.get("value", "")),
                    "updated_by": (
                        str(row["updated_by"]) if row.get("updated_by") is not None else None
                    ),
                    "updated_at": _parse_dt(row.get("updated_at")),
                },
            )
        )

    return writes


async def migrate_dataset_to_firestore(
    db: DatabaseManager,
    dataset: dict[str, list[dict[str, Any]]],
    *,
    merge: bool = True,
    dry_run: bool = False,
) -> MigrationReport:
    """Write normalized records into Firestore in bounded WriteBatch chunks."""
    writes = build_firestore_documents(dataset)
    report = MigrationReport(dry_run=dry_run)

    for collection_name, _doc_id, _payload in writes:
        report.counts[collection_name] = report.counts.get(collection_name, 0) + 1

    if dry_run or not writes:
        return report

    def _commit_batches() -> None:
        batch = db.client.batch()
        pending = 0
        for collection_name, doc_id, payload in writes:
            ref = db.collection(collection_name).document(doc_id)
            batch.set(ref, payload, merge=merge)
            pending += 1
            if pending >= _BATCH_CHUNK_LIMIT:
                batch.commit()
                batch = db.client.batch()
                pending = 0
        if pending > 0:
            batch.commit()

    await db.run_sync(_commit_batches)
    await ensure_firestore_initialized(db)
    logger.info("Migrated %s record(s) to Cloud Firestore: %s", report.total(), report.counts)
    return report


async def migrate_sqlite_to_firestore(
    db: DatabaseManager,
    sqlite_path: Path,
    *,
    merge: bool = True,
    dry_run: bool = False,
) -> MigrationReport:
    """Convenience entrypoint migrating all tables from a SQLite file to Cloud Firestore."""
    dataset = load_sqlite_dataset(sqlite_path)
    return await migrate_dataset_to_firestore(db, dataset, merge=merge, dry_run=dry_run)


async def _run_cli(args: argparse.Namespace) -> int:
    config = BotConfig.from_env(require_runtime_secrets=False)
    if not config.firebase_service_account_json and not args.dry_run:
        raise RuntimeError(
            "FIREBASE_SERVICE_ACCOUNT_JSON environment variable is required to write to Firestore."
        )

    setup_logging(
        level=config.log_level,
        secrets=config.extract_secret_values(),
    )

    if args.sqlite:
        dataset = load_sqlite_dataset(Path(args.sqlite))
    elif args.postgres_url:
        dataset = await load_postgres_dataset(args.postgres_url)
    elif args.json_file:
        with Path(args.json_file).open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError("JSON export file must be a top-level object keyed by table name.")
        dataset = raw
    else:
        raise ValueError("Specify one source: --sqlite, --postgres-url, or --json-file.")

    if args.dry_run:
        report = await migrate_dataset_to_firestore(None, dataset, dry_run=True)  # type: ignore[arg-type]
        print(f"[DRY RUN] Would migrate {report.total()} records: {report.counts}")
        return 0

    db = DatabaseManager(config)
    await db.connect()
    try:
        report = await migrate_dataset_to_firestore(
            db,
            dataset,
            merge=not args.overwrite,
            dry_run=False,
        )
        print(f"Successfully migrated {report.total()} records to Firestore: {report.counts}")
        return 0
    finally:
        await db.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate existing SQLite, PostgreSQL, or JSON bot records to Cloud Firestore."
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--sqlite", help="Path to an existing SQLite .db file")
    source_group.add_argument("--postgres-url", help="Legacy PostgreSQL connection URL")
    source_group.add_argument("--json-file", help="Path to a JSON dump keyed by table name")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace matching Firestore documents instead of merging fields",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect source data and report counts without writing to Firestore",
    )
    args = parser.parse_args()
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
