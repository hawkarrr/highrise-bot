"""Database domain models and rank progression helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

RecordId = str | int


def compute_rank(*, wins: int, games_played: int, coins: int) -> str:
    """Compute a deterministic player rank from verified stats."""
    score = wins * 25 + games_played * 5 + (coins // 50)
    if wins >= 50 or score >= 2000:
        return "Legend"
    if wins >= 25 or score >= 1000:
        return "Elite"
    if wins >= 10 or score >= 450:
        return "VIP"
    if wins >= 5 or score >= 200:
        return "Champion"
    if games_played >= 3 or score >= 75:
        return "Challenger"
    return "Novice"


@dataclass(frozen=True)
class PlayerRecord:
    user_id: str
    username: str
    coins: int
    games_played: int
    wins: int
    losses: int
    challenges_completed: int
    rank: str
    registered_at: datetime
    last_activity: datetime


@dataclass(frozen=True)
class ModeratorRecord:
    id: RecordId
    user_id: str
    username: str
    appointed_by: str
    appointed_at: datetime


@dataclass(frozen=True)
class TransactionRecord:
    id: RecordId
    user_id: str
    amount: int
    balance_after: int
    tx_type: str
    reason: str
    reference_id: str | None
    actor_id: str | None
    created_at: datetime


@dataclass(frozen=True)
class GameHistoryRecord:
    id: RecordId
    game_id: str
    game_type: str
    status: str
    started_by: str
    winner_id: str | None
    winner_username: str | None
    reward_amount: int
    player_count: int
    metadata: dict[str, Any] = field(default_factory=dict)
    started_at: datetime | None = None
    ended_at: datetime | None = None


@dataclass(frozen=True)
class GamePlayerRecord:
    id: RecordId
    game_id: str
    user_id: str
    username: str
    score: int
    eliminated: bool
    outcome: str | None
    rewarded: bool
    joined_at: datetime


@dataclass(frozen=True)
class ModerationLogRecord:
    id: RecordId
    target_user_id: str
    target_username: str
    moderator_id: str
    action: str
    duration_seconds: int | None
    reason: str | None
    success: bool
    error_message: str | None
    created_at: datetime


@dataclass(frozen=True)
class BotSettingRecord:
    key: str
    value: str
    updated_by: str | None
    updated_at: datetime


@dataclass(frozen=True)
class DailyRewardRecord:
    id: RecordId
    user_id: str
    claim_date: date
    amount: int
    claimed_at: datetime
