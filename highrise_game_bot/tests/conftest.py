"""Shared pytest fixtures with in-memory repositories and mocked Highrise SDK clients."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from highrise.models import AnchorPosition, GetRoomUsersRequest, Position, User

_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from config import BotConfig
from database.models import (
    BotSettingRecord,
    DailyRewardRecord,
    GameHistoryRecord,
    GamePlayerRecord,
    ModerationLogRecord,
    ModeratorRecord,
    PlayerRecord,
    TransactionRecord,
    compute_rank,
)
from database.repositories import (
    DuplicateDailyClaimError,
    DuplicateRewardError,
    InsufficientBalanceError,
)
from main import AppContext, build_app_context


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class InMemoryStore:
    """In-memory relational tables mirroring PostgreSQL schema constraints."""

    players: dict[str, PlayerRecord] = field(default_factory=dict)
    moderators: dict[str, ModeratorRecord] = field(default_factory=dict)
    transactions: list[TransactionRecord] = field(default_factory=list)
    tx_refs: set[str] = field(default_factory=set)
    daily_claims: dict[tuple[str, date], DailyRewardRecord] = field(default_factory=dict)
    games: dict[str, GameHistoryRecord] = field(default_factory=dict)
    game_players: dict[tuple[str, str], GamePlayerRecord] = field(default_factory=dict)
    mod_logs: list[ModerationLogRecord] = field(default_factory=list)
    settings: dict[str, BotSettingRecord] = field(default_factory=dict)
    _seq: int = 0

    def next_id(self) -> int:
        self._seq += 1
        return self._seq


class FakePlayerRepository:
    def __init__(self, store: InMemoryStore, starting_coins: int = 100) -> None:
        self._store = store
        self._starting_coins = starting_coins

    async def ensure_player(self, user_id: str, username: str) -> PlayerRecord:
        now = _utcnow()
        existing = self._store.players.get(user_id)
        if existing is None:
            rank = compute_rank(wins=0, games_played=0, coins=self._starting_coins)
            rec = PlayerRecord(
                user_id=user_id,
                username=username,
                coins=self._starting_coins,
                games_played=0,
                wins=0,
                losses=0,
                challenges_completed=0,
                rank=rank,
                registered_at=now,
                last_activity=now,
            )
            self._store.players[user_id] = rec
            ref = f"init:{user_id}"
            if ref not in self._store.tx_refs:
                self._store.tx_refs.add(ref)
                self._store.transactions.append(
                    TransactionRecord(
                        id=self._store.next_id(),
                        user_id=user_id,
                        amount=self._starting_coins,
                        balance_after=self._starting_coins,
                        tx_type="starting_balance",
                        reason="Initial player registration",
                        reference_id=ref,
                        actor_id=user_id,
                        created_at=now,
                    )
                )
            return rec

        rank = compute_rank(
            wins=existing.wins,
            games_played=existing.games_played,
            coins=existing.coins,
        )
        updated = replace(existing, username=username, rank=rank, last_activity=now)
        self._store.players[user_id] = updated
        return updated

    async def get_by_id(self, user_id: str) -> PlayerRecord | None:
        return self._store.players.get(user_id)

    async def find_by_username(self, username: str) -> list[PlayerRecord]:
        target = username.strip().lower()
        matches = [p for p in self._store.players.values() if p.username.lower() == target]
        matches.sort(key=lambda p: p.last_activity, reverse=True)
        return matches

    async def get_top_richest(self, limit: int = 10) -> list[PlayerRecord]:
        items = list(self._store.players.values())
        items.sort(key=lambda p: (-p.coins, -p.wins, p.registered_at))
        return items[:limit]

    async def get_top_winners(self, limit: int = 10) -> list[PlayerRecord]:
        items = list(self._store.players.values())
        items.sort(key=lambda p: (-p.wins, -p.coins, p.registered_at))
        return items[:limit]

    async def record_game_outcome(
        self,
        user_id: str,
        *,
        won: bool = False,
        lost: bool = False,
        challenge_completed: bool = False,
    ) -> PlayerRecord | None:
        existing = self._store.players.get(user_id)
        if existing is None:
            return None
        new_games = existing.games_played + (1 if (won or lost) else 0)
        new_wins = existing.wins + (1 if won else 0)
        new_losses = existing.losses + (1 if lost else 0)
        new_challenges = existing.challenges_completed + (1 if challenge_completed else 0)
        new_rank = compute_rank(wins=new_wins, games_played=new_games, coins=existing.coins)
        updated = replace(
            existing,
            games_played=new_games,
            wins=new_wins,
            losses=new_losses,
            challenges_completed=new_challenges,
            rank=new_rank,
            last_activity=_utcnow(),
        )
        self._store.players[user_id] = updated
        return updated


class FakeModeratorRepository:
    def __init__(self, store: InMemoryStore) -> None:
        self._store = store

    async def is_moderator(self, user_id: str) -> bool:
        return user_id in self._store.moderators

    async def add_moderator(
        self, user_id: str, username: str, appointed_by: str
    ) -> tuple[ModeratorRecord, bool]:
        existing = self._store.moderators.get(user_id)
        if existing is not None:
            if existing.username != username:
                existing = replace(existing, username=username)
                self._store.moderators[user_id] = existing
            return existing, False

        rec = ModeratorRecord(
            id=self._store.next_id(),
            user_id=user_id,
            username=username,
            appointed_by=appointed_by,
            appointed_at=_utcnow(),
        )
        self._store.moderators[user_id] = rec
        return rec, True

    async def remove_moderator(self, user_id: str) -> bool:
        return self._store.moderators.pop(user_id, None) is not None

    async def list_moderators(self) -> list[ModeratorRecord]:
        mods = list(self._store.moderators.values())
        mods.sort(key=lambda m: m.appointed_at)
        return mods


class FakeEconomyRepository:
    def __init__(self, store: InMemoryStore) -> None:
        self._store = store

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
        player = self._store.players.get(user_id)
        if player is None:
            raise LookupError(f"Player '{user_id}' not found.")

        new_balance = player.coins + delta
        if new_balance < 0:
            raise InsufficientBalanceError(
                f"Insufficient balance: has {player.coins}, tried to deduct {abs(delta)}."
            )

        if reference_id is not None:
            if reference_id in self._store.tx_refs:
                raise DuplicateRewardError(
                    f"Duplicate reward rejected for reference_id={reference_id}"
                )
            self._store.tx_refs.add(reference_id)

        now = _utcnow()
        tx = TransactionRecord(
            id=self._store.next_id(),
            user_id=user_id,
            amount=delta,
            balance_after=new_balance,
            tx_type=tx_type,
            reason=reason,
            reference_id=reference_id,
            actor_id=actor_id,
            created_at=now,
        )
        self._store.transactions.append(tx)

        new_rank = compute_rank(
            wins=player.wins, games_played=player.games_played, coins=new_balance
        )
        updated = replace(player, coins=new_balance, rank=new_rank, last_activity=now)
        self._store.players[user_id] = updated
        return updated, tx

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
        player = self._store.players.get(user_id)
        if player is None:
            raise LookupError(f"Player '{user_id}' not found.")

        delta = new_balance - player.coins
        now = _utcnow()
        tx = TransactionRecord(
            id=self._store.next_id(),
            user_id=user_id,
            amount=delta,
            balance_after=new_balance,
            tx_type="admin_set",
            reason=reason,
            reference_id=None,
            actor_id=actor_id,
            created_at=now,
        )
        self._store.transactions.append(tx)
        new_rank = compute_rank(
            wins=player.wins, games_played=player.games_played, coins=new_balance
        )
        updated = replace(player, coins=new_balance, rank=new_rank, last_activity=now)
        self._store.players[user_id] = updated
        return updated, tx

    async def claim_daily_reward(
        self, user_id: str, amount: int, claim_date: date
    ) -> tuple[PlayerRecord, DailyRewardRecord]:
        if amount <= 0:
            raise ValueError("Daily reward amount must be positive.")
        player = self._store.players.get(user_id)
        if player is None:
            raise LookupError(f"Player '{user_id}' not found.")

        key = (user_id, claim_date)
        if key in self._store.daily_claims:
            raise DuplicateDailyClaimError(
                f"Daily reward already claimed for {claim_date.isoformat()}."
            )

        now = _utcnow()
        daily = DailyRewardRecord(
            id=self._store.next_id(),
            user_id=user_id,
            claim_date=claim_date,
            amount=amount,
            claimed_at=now,
        )
        self._store.daily_claims[key] = daily

        new_balance = player.coins + amount
        ref = f"daily:{user_id}:{claim_date.isoformat()}"
        self._store.tx_refs.add(ref)
        self._store.transactions.append(
            TransactionRecord(
                id=self._store.next_id(),
                user_id=user_id,
                amount=amount,
                balance_after=new_balance,
                tx_type="daily_reward",
                reason="Daily reward claim",
                reference_id=ref,
                actor_id=user_id,
                created_at=now,
            )
        )
        new_rank = compute_rank(
            wins=player.wins, games_played=player.games_played, coins=new_balance
        )
        updated = replace(player, coins=new_balance, rank=new_rank, last_activity=now)
        self._store.players[user_id] = updated
        return updated, daily


class FakeGameRepository:
    def __init__(self, store: InMemoryStore) -> None:
        self._store = store

    async def create_game(
        self,
        *,
        game_id: str,
        game_type: str,
        started_by: str,
        status: str = "lobby",
        metadata: dict[str, Any] | None = None,
    ) -> GameHistoryRecord:
        rec = GameHistoryRecord(
            id=self._store.next_id(),
            game_id=game_id,
            game_type=game_type,
            status=status,
            started_by=started_by,
            winner_id=None,
            winner_username=None,
            reward_amount=0,
            player_count=0,
            metadata=dict(metadata or {}),
            started_at=_utcnow(),
            ended_at=None,
        )
        self._store.games[game_id] = rec
        return rec

    async def add_player(self, game_id: str, user_id: str, username: str) -> None:
        key = (game_id, user_id)
        existing = self._store.game_players.get(key)
        if existing is None:
            self._store.game_players[key] = GamePlayerRecord(
                id=self._store.next_id(),
                game_id=game_id,
                user_id=user_id,
                username=username,
                score=0,
                eliminated=False,
                outcome=None,
                rewarded=False,
                joined_at=_utcnow(),
            )
        else:
            self._store.game_players[key] = replace(existing, username=username)

        game = self._store.games.get(game_id)
        if game is not None:
            count = sum(1 for (gid, _) in self._store.game_players if gid == game_id)
            self._store.games[game_id] = replace(game, player_count=count)

    async def remove_player(self, game_id: str, user_id: str) -> None:
        self._store.game_players.pop((game_id, user_id), None)
        game = self._store.games.get(game_id)
        if game is not None:
            count = sum(1 for (gid, _) in self._store.game_players if gid == game_id)
            self._store.games[game_id] = replace(game, player_count=count)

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
        key = (game_id, user_id)
        existing = self._store.game_players.get(key)
        if existing is None:
            return
        self._store.game_players[key] = replace(
            existing,
            score=score if score is not None else existing.score,
            eliminated=eliminated if eliminated is not None else existing.eliminated,
            outcome=outcome if outcome is not None else existing.outcome,
            rewarded=rewarded if rewarded is not None else existing.rewarded,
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
        game = self._store.games.get(game_id)
        if game is None:
            return
        self._store.games[game_id] = replace(
            game,
            status=status,
            winner_id=winner_id,
            winner_username=winner_username,
            reward_amount=reward_amount,
            player_count=player_count if player_count is not None else game.player_count,
            ended_at=_utcnow(),
        )

    async def get_global_stats(self) -> dict[str, int]:
        return {
            "total_players": len(self._store.players),
            "completed_games": sum(
                1 for g in self._store.games.values() if g.status == "completed"
            ),
            "total_coins": sum(p.coins for p in self._store.players.values()),
        }


class FakeModerationLogRepository:
    def __init__(self, store: InMemoryStore) -> None:
        self._store = store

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
        rec = ModerationLogRecord(
            id=self._store.next_id(),
            target_user_id=target_user_id,
            target_username=target_username,
            moderator_id=moderator_id,
            action=action,
            duration_seconds=duration_seconds,
            reason=reason,
            success=success,
            error_message=error_message,
            created_at=_utcnow(),
        )
        self._store.mod_logs.append(rec)
        return rec


class FakeSettingsRepository:
    def __init__(self, store: InMemoryStore) -> None:
        self._store = store

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        rec = self._store.settings.get(key)
        return rec.value if rec is not None else default

    async def set_setting(
        self, key: str, value: str, *, updated_by: str | None = None
    ) -> BotSettingRecord:
        rec = BotSettingRecord(
            key=key,
            value=value,
            updated_by=updated_by,
            updated_at=_utcnow(),
        )
        self._store.settings[key] = rec
        return rec


class FakeHighriseClient:
    """Mock of `highrise.Highrise` implementing verified SDK methods."""

    def __init__(self, bot_id: str = "bot_001") -> None:
        self.my_id = bot_id
        self.room_users: list[tuple[User, Position | AnchorPosition]] = []
        self.chat_messages: list[str] = []
        self.whispers: list[tuple[str, str]] = []
        self.moderations: list[tuple[str, str, int | None]] = []
        self.teleports: list[tuple[str, Position]] = []
        self.walks: list[Position | AnchorPosition] = []
        self.fail_kick_ids: set[str] = set()
        self.fail_teleport: bool = False

    async def chat(self, message: str) -> None:
        self.chat_messages.append(message)

    async def send_whisper(self, user_id: str, message: str) -> None:
        self.whispers.append((user_id, message))

    async def get_room_users(self) -> GetRoomUsersRequest.GetRoomUsersResponse:
        return GetRoomUsersRequest.GetRoomUsersResponse(content=list(self.room_users))

    async def moderate_room(
        self, user_id: str, action: str, action_length: int | None = None
    ) -> None:
        if action == "kick" and user_id in self.fail_kick_ids:
            raise RuntimeError(f"Room rejected kick for {user_id}")
        self.moderations.append((user_id, action, action_length))

    async def teleport(self, user_id: str, dest: Position) -> None:
        if self.fail_teleport:
            raise RuntimeError("Teleport failed")
        self.teleports.append((user_id, dest))

    async def walk_to(self, dest: Position | AnchorPosition) -> None:
        self.walks.append(dest)


@dataclass
class _WebUserBasic:
    user_id: str
    username: str


@dataclass
class _WebUsersResp:
    users: list[_WebUserBasic]


class FakeWebAPIClient:
    """Mock of `highrise.webapi.WebAPI.get_users`."""

    def __init__(self, users: list[tuple[str, str]] | None = None) -> None:
        self._users = [_WebUserBasic(user_id=uid, username=uname) for uid, uname in (users or [])]

    async def get_users(self, *, username: str | None = None) -> _WebUsersResp:
        if username is None:
            return _WebUsersResp(users=list(self._users))
        target = username.lower()
        return _WebUsersResp(
            users=[u for u in self._users if u.username.lower() == target]
        )


OWNER_USER = User(id="owner_001", username="BossOwner")
MOD_USER = User(id="mod_001", username="ModAlice")
PLAYER_ONE = User(id="player_001", username="Hawkar")
PLAYER_TWO = User(id="player_002", username="Zana")
BOT_USER = User(id="bot_001", username="GameBot")


@pytest.fixture
def test_config() -> BotConfig:
    return BotConfig(
        bot_token="secret_test_token",
        room_id="room_test_001",
        owner_id=OWNER_USER.id,
        database_url="postgresql://user:secret@localhost:5432/testdb",
        log_level="DEBUG",
        starting_coins=100,
        daily_reward_coins=100,
        quiz_reward_coins=50,
        guessing_reward_coins=50,
        elimination_reward_coins=100,
        challenge_reward_coins=40,
        truth_dare_reward_coins=15,
        superman_cooldown_seconds=0.45,
        kickall_confirm_window_seconds=20,
        default_mute_seconds=600,
        lobby_join_seconds=30,
        quiz_question_seconds=20,
        quiz_questions_per_game=2,
        guessing_timeout_seconds=60,
        guessing_max_attempts=5,
        elimination_round_seconds=10,
        truth_dare_round_seconds=30,
        challenge_timeout_seconds=60,
    )


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


@pytest.fixture
def highrise_client() -> FakeHighriseClient:
    client = FakeHighriseClient(bot_id=BOT_USER.id)
    default_pos = Position(x=5.0, y=0.0, z=5.0, facing="FrontRight")
    client.room_users = [
        (BOT_USER, default_pos),
        (OWNER_USER, default_pos),
        (MOD_USER, default_pos),
        (PLAYER_ONE, default_pos),
        (PLAYER_TWO, default_pos),
    ]
    return client


@pytest.fixture
def webapi_client() -> FakeWebAPIClient:
    return FakeWebAPIClient(
        [
            (OWNER_USER.id, OWNER_USER.username),
            (MOD_USER.id, MOD_USER.username),
            (PLAYER_ONE.id, PLAYER_ONE.username),
            (PLAYER_TWO.id, PLAYER_TWO.username),
        ]
    )


@pytest.fixture
def ctx(
    test_config: BotConfig,
    store: InMemoryStore,
    highrise_client: FakeHighriseClient,
    webapi_client: FakeWebAPIClient,
) -> AppContext:
    app = build_app_context(
        test_config,
        db=None,
        player_repo=FakePlayerRepository(store, starting_coins=test_config.starting_coins),
        moderator_repo=FakeModeratorRepository(store),
        economy_repo=FakeEconomyRepository(store),
        game_repo=FakeGameRepository(store),
        mod_log_repo=FakeModerationLogRepository(store),
        settings_repo=FakeSettingsRepository(store),
    )
    app.bind_runtime(
        highrise_client=highrise_client,
        webapi_client=webapi_client,
        bot_id=BOT_USER.id,
    )
    return app
