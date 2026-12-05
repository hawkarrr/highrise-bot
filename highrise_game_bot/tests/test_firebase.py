"""Tests dedicated to Firebase connection lifecycle, Firestore transactions, security, and SQLite migration."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import firebase_admin
import pytest

from config import BotConfig, parse_service_account_json
from database.db import DatabaseError, DatabaseManager
from database.migrate_to_firestore import migrate_sqlite_to_firestore
from database.migrations import ensure_firestore_initialized
from database.repositories import (
    DuplicateDailyClaimError,
    DuplicateRewardError,
    EconomyRepository,
    GameRepository,
    InsufficientBalanceError,
    ModeratorRepository,
    PlayerRepository,
)
from tests.conftest import (
    MOD_USER,
    OWNER_USER,
    PLAYER_ONE,
    PLAYER_TWO,
    FakeFirestoreClient,
)
from utils.logger import SecretRedactingFilter


def test_service_account_parsing_supports_raw_and_base64_and_hides_secrets(
    test_service_account_dict: dict[str, Any],
) -> None:
    raw_json = json.dumps(test_service_account_dict)
    parsed = parse_service_account_json(raw_json)
    assert parsed["project_id"] == test_service_account_dict["project_id"]
    assert "BEGIN PRIVATE KEY" in parsed["private_key"]

    # Escaped newlines in env var strings are normalized safely
    escaped_dict = dict(test_service_account_dict)
    escaped_dict["private_key"] = escaped_dict["private_key"].replace("\n", "\\n")
    parsed_escaped = parse_service_account_json(json.dumps(escaped_dict))
    assert "\n" in parsed_escaped["private_key"]

    # Base64-encoded service account JSON is also supported
    b64_payload = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")
    parsed_b64 = parse_service_account_json(b64_payload)
    assert parsed_b64["client_email"] == test_service_account_dict["client_email"]

    # Invalid JSON / wrong type must fail without exposing key material
    with pytest.raises(ValueError, match="malformed JSON"):
        parse_service_account_json("{invalid_json")

    bad_type = dict(test_service_account_dict, type="authorized_user")
    with pytest.raises(ValueError, match="service_account"):
        parse_service_account_json(json.dumps(bad_type))

    # SecretRedactingFilter must scrub full JSON and private key strings from logs
    cfg = BotConfig(
        bot_token="highrise_secret_token_999",
        room_id="room_1",
        owner_id=OWNER_USER.id,
        firebase_service_account_json=raw_json,
    )
    redactor = SecretRedactingFilter(extra_secrets=cfg.extract_secret_values())
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Failed using FIREBASE_SERVICE_ACCOUNT_JSON=%s and key %s",
        args=(raw_json, test_service_account_dict["private_key"]),
        exc_info=None,
    )
    redactor.filter(rec)
    rendered = rec.getMessage()
    assert test_service_account_dict["private_key_id"] not in rendered
    assert "BEGIN PRIVATE KEY-----\n****" in rendered or "****" in rendered


@pytest.mark.asyncio
async def test_firebase_connect_sdk_wiring_lock_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    test_config: BotConfig,
) -> None:
    fake_client = FakeFirestoreClient()
    captured: dict[str, Any] = {}

    def _fake_firestore_client(app: Any = None, database_id: Any = None) -> FakeFirestoreClient:
        _ = database_id
        captured["app_name"] = app.name
        captured["project_id"] = app.project_id
        return fake_client

    monkeypatch.setattr("database.db.firestore.client", _fake_firestore_client)

    manager1 = DatabaseManager(test_config)
    await manager1.connect()
    assert captured["project_id"] == test_config.firebase_project_id
    assert captured["app_name"] in firebase_admin._apps

    # Schema marker initialization works cleanly
    await ensure_firestore_initialized(manager1)
    assert "firestore_v1" in fake_client._collections["schema_migrations"]

    # Singleton lock prevents duplicate second worker on the same room
    assert await manager1.acquire_instance_lock() is True
    manager2 = DatabaseManager(test_config, client=fake_client)  # type: ignore[arg-type]
    assert await manager2.acquire_instance_lock() is False

    # Closing releases the lock, closes client, and deletes Firebase App cleanly
    await manager1.close()
    assert fake_client.closed is True
    assert captured["app_name"] not in firebase_admin._apps
    assert await manager2.acquire_instance_lock() is True
    await manager2.release_instance_lock()


@pytest.mark.asyncio
async def test_firebase_connect_rejects_invalid_credentials(
    test_service_account_dict: dict[str, Any],
) -> None:
    bad_sa = dict(test_service_account_dict, private_key="-----BEGIN PRIVATE KEY-----\ninvalid\n-----END PRIVATE KEY-----\n")
    bad_cfg = BotConfig(
        bot_token="tok_123456",
        room_id="room_bad",
        owner_id=OWNER_USER.id,
        firebase_service_account_json=json.dumps(bad_sa),
    )
    manager = DatabaseManager(bad_cfg)
    with pytest.raises(DatabaseError):
        await manager.connect()


@pytest.mark.asyncio
async def test_firestore_transactions_prevent_race_conditions_and_duplicate_rewards(
    db_manager: DatabaseManager,
    firestore_client: FakeFirestoreClient,
) -> None:
    player_repo = PlayerRepository(db_manager, starting_coins=100)
    economy_repo = EconomyRepository(db_manager)

    await player_repo.ensure_player(PLAYER_ONE.id, PLAYER_ONE.username)

    # Simulate Firestore Aborted contention retry during transaction
    firestore_client.aborts_remaining = 1
    p_updated, tx = await economy_repo.apply_delta(
        PLAYER_ONE.id,
        50,
        tx_type="reward_quiz",
        reason="Quiz winner",
        reference_id="game:q_retry:player_001",
        actor_id="system",
    )
    assert p_updated.coins == 150
    assert tx.balance_after == 150
    assert firestore_client.aborts_remaining == 0

    # Concurrent duplicate reward submissions with identical reference_id:
    # only 1 succeeds, the rest raise DuplicateRewardError.
    results = await asyncio.gather(
        *(
            economy_repo.apply_delta(
                PLAYER_ONE.id,
                50,
                tx_type="reward_quiz",
                reason="Duplicate race test",
                reference_id="game:q_race:player_001",
                actor_id="system",
            )
            for _ in range(5)
        ),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    duplicates = [r for r in results if isinstance(r, DuplicateRewardError)]
    assert len(successes) == 1
    assert len(duplicates) == 4
    final_player = await player_repo.get_by_id(PLAYER_ONE.id)
    assert final_player is not None and final_player.coins == 200

    # Concurrent daily claims on same UTC date: only 1 succeeds
    today = date(2026, 12, 5)
    daily_results = await asyncio.gather(
        *(
            economy_repo.claim_daily_reward(PLAYER_ONE.id, 100, today)
            for _ in range(4)
        ),
        return_exceptions=True,
    )
    daily_ok = [r for r in daily_results if not isinstance(r, BaseException)]
    daily_dups = [r for r in daily_results if isinstance(r, DuplicateDailyClaimError)]
    assert len(daily_ok) == 1
    assert len(daily_dups) == 3
    final_player = await player_repo.get_by_id(PLAYER_ONE.id)
    assert final_player is not None and final_player.coins == 300

    # Negative balance protection inside Firestore transaction
    with pytest.raises(InsufficientBalanceError):
        await economy_repo.apply_delta(
            PLAYER_ONE.id,
            -9999,
            tx_type="admin_remove",
            reason="Too much",
            actor_id=OWNER_USER.id,
        )
    unchanged = await player_repo.get_by_id(PLAYER_ONE.id)
    assert unchanged is not None and unchanged.coins == 300


@pytest.mark.asyncio
async def test_firestore_player_moderator_and_game_stats_queries(
    db_manager: DatabaseManager,
) -> None:
    player_repo = PlayerRepository(db_manager, starting_coins=100)
    mod_repo = ModeratorRepository(db_manager)
    game_repo = GameRepository(db_manager)

    await player_repo.ensure_player(PLAYER_ONE.id, PLAYER_ONE.username)
    await player_repo.ensure_player(PLAYER_TWO.id, PLAYER_TWO.username)
    await player_repo.record_game_outcome(PLAYER_ONE.id, won=True)

    # Case-insensitive username lookup backed by username_lower
    found = await player_repo.find_by_username("hAwKaR")
    assert len(found) == 1
    assert found[0].user_id == PLAYER_ONE.id

    # Moderator persistence keyed by permanent user_id
    mod_rec, created = await mod_repo.add_moderator(MOD_USER.id, MOD_USER.username, OWNER_USER.id)
    assert created is True
    assert mod_rec.user_id == MOD_USER.id
    assert await mod_repo.is_moderator(MOD_USER.id) is True

    # Game history + player count + global aggregation stats
    await game_repo.create_game(game_id="g_stat_1", game_type="quiz", started_by=OWNER_USER.id)
    await game_repo.add_player("g_stat_1", PLAYER_ONE.id, PLAYER_ONE.username)
    await game_repo.add_player("g_stat_1", PLAYER_TWO.id, PLAYER_TWO.username)
    await game_repo.remove_player("g_stat_1", PLAYER_TWO.id)
    await game_repo.finish_game(
        "g_stat_1",
        status="completed",
        winner_id=PLAYER_ONE.id,
        winner_username=PLAYER_ONE.username,
        reward_amount=50,
    )

    stats = await game_repo.get_global_stats()
    assert stats == {
        "total_players": 2,
        "completed_games": 1,
        "total_coins": 200,
    }


@pytest.mark.asyncio
async def test_sqlite_to_firestore_migration_transfers_all_records_idempotently(
    tmp_path: Path,
    db_manager: DatabaseManager,
    firestore_client: FakeFirestoreClient,
) -> None:
    sqlite_file = tmp_path / "legacy_highrise.db"
    conn = sqlite3.connect(str(sqlite_file))
    try:
        conn.executescript(
            """
            CREATE TABLE players (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                coins INTEGER NOT NULL,
                games_played INTEGER NOT NULL,
                wins INTEGER NOT NULL,
                losses INTEGER NOT NULL,
                challenges_completed INTEGER NOT NULL,
                rank TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                last_activity TEXT NOT NULL
            );
            CREATE TABLE moderators (
                id INTEGER PRIMARY KEY,
                user_id TEXT UNIQUE NOT NULL,
                username TEXT NOT NULL,
                appointed_by TEXT NOT NULL,
                appointed_at TEXT NOT NULL
            );
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY,
                user_id TEXT NOT NULL,
                amount INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                tx_type TEXT NOT NULL,
                reason TEXT NOT NULL,
                reference_id TEXT,
                actor_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE daily_rewards (
                id INTEGER PRIMARY KEY,
                user_id TEXT NOT NULL,
                claim_date TEXT NOT NULL,
                amount INTEGER NOT NULL,
                claimed_at TEXT NOT NULL
            );
            CREATE TABLE game_history (
                id INTEGER PRIMARY KEY,
                game_id TEXT UNIQUE NOT NULL,
                game_type TEXT NOT NULL,
                status TEXT NOT NULL,
                started_by TEXT NOT NULL,
                winner_id TEXT,
                winner_username TEXT,
                reward_amount INTEGER NOT NULL,
                player_count INTEGER NOT NULL,
                metadata TEXT NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT
            );
            CREATE TABLE game_players (
                id INTEGER PRIMARY KEY,
                game_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                username TEXT NOT NULL,
                score INTEGER NOT NULL,
                eliminated INTEGER NOT NULL,
                outcome TEXT,
                rewarded INTEGER NOT NULL,
                joined_at TEXT NOT NULL
            );
            CREATE TABLE moderation_logs (
                id INTEGER PRIMARY KEY,
                target_user_id TEXT NOT NULL,
                target_username TEXT NOT NULL,
                moderator_id TEXT NOT NULL,
                action TEXT NOT NULL,
                duration_seconds INTEGER,
                reason TEXT,
                success INTEGER NOT NULL,
                error_message TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_by TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        now_iso = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO players VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
            ("u_legacy_1", "LegacyHero", 450, 12, 7, 5, 3, "VIP", now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO moderators VALUES (?, ?, ?, ?, ?);",
            (1, "u_legacy_1", "LegacyHero", OWNER_USER.id, now_iso),
        )
        conn.execute(
            "INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (10, "u_legacy_1", 100, 450, "reward_quiz", "Legacy quiz win", "game:old1:u_legacy_1", "system", now_iso),
        )
        conn.execute(
            "INSERT INTO daily_rewards VALUES (?, ?, ?, ?, ?);",
            (5, "u_legacy_1", "2026-12-01", 100, now_iso),
        )
        conn.execute(
            "INSERT INTO game_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (1, "old1", "quiz", "completed", OWNER_USER.id, "u_legacy_1", "LegacyHero", 50, 2, '{"round":5}', now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO game_players VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (1, "old1", "u_legacy_1", "LegacyHero", 45, 0, "win", 1, now_iso),
        )
        conn.execute(
            "INSERT INTO moderation_logs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (9, "u_bad", "Troublemaker", OWNER_USER.id, "mute", 300, "spam", 1, None, now_iso),
        )
        conn.execute(
            "INSERT INTO bot_settings VALUES (?, ?, ?, ?);",
            ("superman_enabled", "true", OWNER_USER.id, now_iso),
        )
        conn.commit()
    finally:
        conn.close()

    report = await migrate_sqlite_to_firestore(db_manager, sqlite_file)
    assert report.counts == {
        "players": 1,
        "moderators": 1,
        "transactions": 1,
        "daily_rewards": 1,
        "game_history": 1,
        "game_players": 1,
        "moderation_logs": 1,
        "bot_settings": 1,
    }

    # Re-running migration is idempotent (same document counts, zero duplicates)
    await migrate_sqlite_to_firestore(db_manager, sqlite_file)
    for coll_name, expected_count in report.counts.items():
        assert len(firestore_client._collections[coll_name]) == expected_count

    # Repositories immediately read the migrated data
    player_repo = PlayerRepository(db_manager)
    migrated_player = await player_repo.get_by_id("u_legacy_1")
    assert migrated_player is not None
    assert migrated_player.username == "LegacyHero"
    assert migrated_player.coins == 450
    assert migrated_player.challenges_completed == 3

    # Duplicate daily claim on migrated date is blocked; subsequent date succeeds
    economy_repo = EconomyRepository(db_manager)
    with pytest.raises(DuplicateDailyClaimError):
        await economy_repo.claim_daily_reward("u_legacy_1", 100, date(2026, 12, 1))

    updated_p, _ = await economy_repo.claim_daily_reward(
        "u_legacy_1", 100, date(2026, 12, 1) + timedelta(days=1)
    )
    assert updated_p.coins == 550
