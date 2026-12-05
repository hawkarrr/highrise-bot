"""Cloud Firestore repositories using atomic Firestore transactions."""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, timezone
from typing import Any

from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore_v1 import DocumentSnapshot, FieldFilter, Query, Transaction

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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_datetime(value: Any, *, fallback: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.strip())
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    if fallback is not None:
        return fallback
    return _utc_now()


def _to_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date()
    return date.fromisoformat(str(value).strip()[:10])


def _safe_doc_id(raw: str) -> str:
    cleaned = raw.strip().replace("/", "_")
    if not cleaned or cleaned in {".", ".."} or cleaned.startswith("__"):
        return f"id_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"
    if len(cleaned.encode("utf-8")) > 400:
        return f"id_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"
    return cleaned


def _ref_tx_doc_id(user_id: str, tx_type: str, reference_id: str) -> str:
    digest = hashlib.sha256(f"{user_id}|{tx_type}|{reference_id}".encode("utf-8")).hexdigest()[:40]
    return f"ref_{digest}"


def _daily_doc_id(user_id: str, claim_date: date) -> str:
    digest = hashlib.sha256(f"{user_id}|{claim_date.isoformat()}".encode("utf-8")).hexdigest()[:32]
    return f"daily_{digest}"


def _game_player_doc_id(game_id: str, user_id: str) -> str:
    digest = hashlib.sha256(f"{game_id}|{user_id}".encode("utf-8")).hexdigest()[:32]
    return f"gp_{digest}"


def _extract_agg_int(results: Any, default: int = 0) -> int:
    if not results:
        return default
    first = results[0]
    if isinstance(first, (list, tuple)):
        if not first:
            return default
        first = first[0]
    val = getattr(first, "value", None)
    return int(val) if val is not None else default


def _snap_to_player(snap: DocumentSnapshot) -> PlayerRecord:
    data = snap.to_dict() or {}
    now = _utc_now()
    user_id = str(data.get("user_id") or snap.id)
    coins = int(data.get("coins", 0))
    games_played = int(data.get("games_played", 0))
    wins = int(data.get("wins", 0))
    return PlayerRecord(
        user_id=user_id,
        username=str(data.get("username", user_id)),
        coins=coins,
        games_played=games_played,
        wins=wins,
        losses=int(data.get("losses", 0)),
        challenges_completed=int(data.get("challenges_completed", 0)),
        rank=str(
            data.get("rank")
            or compute_rank(wins=wins, games_played=games_played, coins=coins)
        ),
        registered_at=_to_datetime(data.get("registered_at"), fallback=now),
        last_activity=_to_datetime(data.get("last_activity"), fallback=now),
    )


class PlayerRepository:
    """CRUD and stat updates for the Firestore `players` collection."""

    def __init__(self, db: DatabaseManager, starting_coins: int = 100) -> None:
        self._db = db
        self._starting_coins = starting_coins

    async def ensure_player(self, user_id: str, username: str) -> PlayerRecord:
        """Create a new player with starting coins or refresh username & activity atomically."""
        players_coll = self._db.collection("players")
        tx_coll = self._db.collection("transactions")
        player_ref = players_coll.document(_safe_doc_id(user_id))
        init_ref_id = f"init:{user_id}"
        init_tx_ref = tx_coll.document(_ref_tx_doc_id(user_id, "starting_balance", init_ref_id))

        def _tx_ensure(tx: Transaction) -> PlayerRecord:
            now = _utc_now()
            player_snap = player_ref.get(transaction=tx)
            if not player_snap.exists:
                init_tx_snap = init_tx_ref.get(transaction=tx)
                rank = compute_rank(wins=0, games_played=0, coins=self._starting_coins)
                player_payload = {
                    "user_id": user_id,
                    "username": username,
                    "username_lower": username.strip().lower(),
                    "coins": self._starting_coins,
                    "games_played": 0,
                    "wins": 0,
                    "losses": 0,
                    "challenges_completed": 0,
                    "rank": rank,
                    "registered_at": now,
                    "last_activity": now,
                }
                tx.create(player_ref, player_payload)
                if not init_tx_snap.exists:
                    tx.create(
                        init_tx_ref,
                        {
                            "id": init_tx_ref.id,
                            "user_id": user_id,
                            "amount": self._starting_coins,
                            "balance_after": self._starting_coins,
                            "tx_type": "starting_balance",
                            "reason": "Initial player registration",
                            "reference_id": init_ref_id,
                            "actor_id": user_id,
                            "created_at": now,
                        },
                    )
                return PlayerRecord(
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

            existing = _snap_to_player(player_snap)
            rank = compute_rank(
                wins=existing.wins,
                games_played=existing.games_played,
                coins=existing.coins,
            )
            tx.update(
                player_ref,
                {
                    "username": username,
                    "username_lower": username.strip().lower(),
                    "rank": rank,
                    "last_activity": now,
                },
            )
            return PlayerRecord(
                user_id=existing.user_id,
                username=username,
                coins=existing.coins,
                games_played=existing.games_played,
                wins=existing.wins,
                losses=existing.losses,
                challenges_completed=existing.challenges_completed,
                rank=rank,
                registered_at=existing.registered_at,
                last_activity=now,
            )

        return await self._db.run_transaction(_tx_ensure)

    async def get_by_id(self, user_id: str) -> PlayerRecord | None:
        player_ref = self._db.collection("players").document(_safe_doc_id(user_id))
        snap = await self._db.run_sync(player_ref.get)
        return _snap_to_player(snap) if snap.exists else None

    async def find_by_username(self, username: str) -> list[PlayerRecord]:
        target_lower = username.strip().lower()
        if not target_lower:
            return []
        query = self._db.collection("players").where(
            filter=FieldFilter("username_lower", "==", target_lower)
        )
        snaps = await self._db.run_sync(lambda: list(query.stream()))
        records = [_snap_to_player(s) for s in snaps if s.exists]
        records.sort(key=lambda p: p.last_activity, reverse=True)
        return records

    async def get_top_richest(self, limit: int = 10) -> list[PlayerRecord]:
        fetch_limit = max(limit, 50)
        query = (
            self._db.collection("players")
            .order_by("coins", direction=Query.DESCENDING)
            .limit(fetch_limit)
        )
        snaps = await self._db.run_sync(lambda: list(query.stream()))
        records = [_snap_to_player(s) for s in snaps if s.exists]
        records.sort(key=lambda p: (-p.coins, -p.wins, p.registered_at))
        return records[:limit]

    async def get_top_winners(self, limit: int = 10) -> list[PlayerRecord]:
        fetch_limit = max(limit, 50)
        query = (
            self._db.collection("players")
            .order_by("wins", direction=Query.DESCENDING)
            .limit(fetch_limit)
        )
        snaps = await self._db.run_sync(lambda: list(query.stream()))
        records = [_snap_to_player(s) for s in snaps if s.exists]
        records.sort(key=lambda p: (-p.wins, -p.coins, p.registered_at))
        return records[:limit]

    async def record_game_outcome(
        self,
        user_id: str,
        *,
        won: bool = False,
        lost: bool = False,
        challenge_completed: bool = False,
    ) -> PlayerRecord | None:
        player_ref = self._db.collection("players").document(_safe_doc_id(user_id))

        def _tx_record(tx: Transaction) -> PlayerRecord | None:
            snap = player_ref.get(transaction=tx)
            if not snap.exists:
                return None
            existing = _snap_to_player(snap)
            now = _utc_now()
            new_games = existing.games_played + (1 if (won or lost) else 0)
            new_wins = existing.wins + (1 if won else 0)
            new_losses = existing.losses + (1 if lost else 0)
            new_challenges = existing.challenges_completed + (1 if challenge_completed else 0)
            new_rank = compute_rank(
                wins=new_wins,
                games_played=new_games,
                coins=existing.coins,
            )
            tx.update(
                player_ref,
                {
                    "games_played": new_games,
                    "wins": new_wins,
                    "losses": new_losses,
                    "challenges_completed": new_challenges,
                    "rank": new_rank,
                    "last_activity": now,
                },
            )
            return PlayerRecord(
                user_id=existing.user_id,
                username=existing.username,
                coins=existing.coins,
                games_played=new_games,
                wins=new_wins,
                losses=new_losses,
                challenges_completed=new_challenges,
                rank=new_rank,
                registered_at=existing.registered_at,
                last_activity=now,
            )

        return await self._db.run_transaction(_tx_record)


class ModeratorRepository:
    """Persistent Firestore storage for bot moderators keyed by permanent user_id."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def is_moderator(self, user_id: str) -> bool:
        mod_ref = self._db.collection("moderators").document(_safe_doc_id(user_id))
        snap = await self._db.run_sync(mod_ref.get)
        return snap.exists

    async def add_moderator(
        self,
        user_id: str,
        username: str,
        appointed_by: str,
    ) -> tuple[ModeratorRecord, bool]:
        """Insert a moderator atomically; returns (record, created_bool)."""
        mod_ref = self._db.collection("moderators").document(_safe_doc_id(user_id))

        def _tx_add(tx: Transaction) -> tuple[ModeratorRecord, bool]:
            snap = mod_ref.get(transaction=tx)
            if snap.exists:
                existing = self._snap_to_record(snap)
                if existing.username != username:
                    tx.update(
                        mod_ref,
                        {
                            "username": username,
                            "username_lower": username.strip().lower(),
                        },
                    )
                    existing = ModeratorRecord(
                        id=existing.id,
                        user_id=existing.user_id,
                        username=username,
                        appointed_by=existing.appointed_by,
                        appointed_at=existing.appointed_at,
                    )
                return existing, False

            now = _utc_now()
            payload = {
                "id": mod_ref.id,
                "user_id": user_id,
                "username": username,
                "username_lower": username.strip().lower(),
                "appointed_by": appointed_by,
                "appointed_at": now,
            }
            tx.create(mod_ref, payload)
            return ModeratorRecord(
                id=mod_ref.id,
                user_id=user_id,
                username=username,
                appointed_by=appointed_by,
                appointed_at=now,
            ), True

        return await self._db.run_transaction(_tx_add)

    async def remove_moderator(self, user_id: str) -> bool:
        mod_ref = self._db.collection("moderators").document(_safe_doc_id(user_id))

        def _tx_remove(tx: Transaction) -> bool:
            snap = mod_ref.get(transaction=tx)
            if not snap.exists:
                return False
            tx.delete(mod_ref)
            return True

        return await self._db.run_transaction(_tx_remove)

    async def list_moderators(self) -> list[ModeratorRecord]:
        query = self._db.collection("moderators").order_by(
            "appointed_at", direction=Query.ASCENDING
        )
        snaps = await self._db.run_sync(lambda: list(query.stream()))
        return [self._snap_to_record(s) for s in snaps if s.exists]

    @staticmethod
    def _snap_to_record(snap: DocumentSnapshot) -> ModeratorRecord:
        data = snap.to_dict() or {}
        return ModeratorRecord(
            id=data.get("id") or snap.id,
            user_id=str(data.get("user_id") or snap.id),
            username=str(data.get("username", "")),
            appointed_by=str(data.get("appointed_by", "")),
            appointed_at=_to_datetime(data.get("appointed_at")),
        )


class EconomyRepository:
    """Atomic Firestore coin transactions, daily reward deduplication, and ledger."""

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
        """Atomically add or subtract coins using a Cloud Firestore transaction."""
        player_ref = self._db.collection("players").document(_safe_doc_id(user_id))
        tx_coll = self._db.collection("transactions")
        if reference_id is not None:
            tx_doc_id = _ref_tx_doc_id(user_id, tx_type, reference_id)
        else:
            tx_doc_id = f"tx_{uuid.uuid4().hex}"
        tx_ref = tx_coll.document(tx_doc_id)

        def _tx_apply(tx: Transaction) -> tuple[PlayerRecord, TransactionRecord]:
            # Firestore requires all reads before any write in the transaction.
            player_snap = player_ref.get(transaction=tx)
            ref_snap = tx_ref.get(transaction=tx) if reference_id is not None else None

            if not player_snap.exists:
                raise LookupError(f"Player '{user_id}' not found.")

            if ref_snap is not None and ref_snap.exists:
                raise DuplicateRewardError(
                    f"Duplicate reward rejected for reference_id={reference_id}"
                )

            existing = _snap_to_player(player_snap)
            new_balance = existing.coins + delta
            if new_balance < 0:
                raise InsufficientBalanceError(
                    f"Insufficient balance: has {existing.coins}, tried to deduct {abs(delta)}."
                )

            now = _utc_now()
            new_rank = compute_rank(
                wins=existing.wins,
                games_played=existing.games_played,
                coins=new_balance,
            )
            tx_payload = {
                "id": tx_doc_id,
                "user_id": user_id,
                "amount": delta,
                "balance_after": new_balance,
                "tx_type": tx_type,
                "reason": reason,
                "reference_id": reference_id,
                "actor_id": actor_id,
                "created_at": now,
            }
            tx.create(tx_ref, tx_payload)
            tx.update(
                player_ref,
                {
                    "coins": new_balance,
                    "rank": new_rank,
                    "last_activity": now,
                },
            )
            updated_player = PlayerRecord(
                user_id=existing.user_id,
                username=existing.username,
                coins=new_balance,
                games_played=existing.games_played,
                wins=existing.wins,
                losses=existing.losses,
                challenges_completed=existing.challenges_completed,
                rank=new_rank,
                registered_at=existing.registered_at,
                last_activity=now,
            )
            tx_record = TransactionRecord(
                id=tx_doc_id,
                user_id=user_id,
                amount=delta,
                balance_after=new_balance,
                tx_type=tx_type,
                reason=reason,
                reference_id=reference_id,
                actor_id=actor_id,
                created_at=now,
            )
            return updated_player, tx_record

        try:
            return await self._db.run_transaction(_tx_apply)
        except AlreadyExists as exc:
            raise DuplicateRewardError(
                f"Duplicate reward rejected for reference_id={reference_id}"
            ) from exc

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

        player_ref = self._db.collection("players").document(_safe_doc_id(user_id))
        tx_doc_id = f"tx_{uuid.uuid4().hex}"
        tx_ref = self._db.collection("transactions").document(tx_doc_id)

        def _tx_set(tx: Transaction) -> tuple[PlayerRecord, TransactionRecord]:
            player_snap = player_ref.get(transaction=tx)
            if not player_snap.exists:
                raise LookupError(f"Player '{user_id}' not found.")

            existing = _snap_to_player(player_snap)
            delta = new_balance - existing.coins
            now = _utc_now()
            new_rank = compute_rank(
                wins=existing.wins,
                games_played=existing.games_played,
                coins=new_balance,
            )
            tx_payload = {
                "id": tx_doc_id,
                "user_id": user_id,
                "amount": delta,
                "balance_after": new_balance,
                "tx_type": "admin_set",
                "reason": reason,
                "reference_id": None,
                "actor_id": actor_id,
                "created_at": now,
            }
            tx.create(tx_ref, tx_payload)
            tx.update(
                player_ref,
                {
                    "coins": new_balance,
                    "rank": new_rank,
                    "last_activity": now,
                },
            )
            return (
                PlayerRecord(
                    user_id=existing.user_id,
                    username=existing.username,
                    coins=new_balance,
                    games_played=existing.games_played,
                    wins=existing.wins,
                    losses=existing.losses,
                    challenges_completed=existing.challenges_completed,
                    rank=new_rank,
                    registered_at=existing.registered_at,
                    last_activity=now,
                ),
                TransactionRecord(
                    id=tx_doc_id,
                    user_id=user_id,
                    amount=delta,
                    balance_after=new_balance,
                    tx_type="admin_set",
                    reason=reason,
                    reference_id=None,
                    actor_id=actor_id,
                    created_at=now,
                ),
            )

        return await self._db.run_transaction(_tx_set)

    async def claim_daily_reward(
        self,
        user_id: str,
        amount: int,
        claim_date: date,
    ) -> tuple[PlayerRecord, DailyRewardRecord]:
        """Claim daily coins once per UTC date inside a single Firestore transaction."""
        if amount <= 0:
            raise ValueError("Daily reward amount must be positive.")

        player_ref = self._db.collection("players").document(_safe_doc_id(user_id))
        daily_id = _daily_doc_id(user_id, claim_date)
        daily_ref = self._db.collection("daily_rewards").document(daily_id)
        ref_id = f"daily:{user_id}:{claim_date.isoformat()}"
        tx_doc_id = _ref_tx_doc_id(user_id, "daily_reward", ref_id)
        tx_ref = self._db.collection("transactions").document(tx_doc_id)

        def _tx_daily(tx: Transaction) -> tuple[PlayerRecord, DailyRewardRecord]:
            # All reads before any writes.
            player_snap = player_ref.get(transaction=tx)
            daily_snap = daily_ref.get(transaction=tx)
            tx_snap = tx_ref.get(transaction=tx)

            if not player_snap.exists:
                raise LookupError(f"Player '{user_id}' not found.")
            if daily_snap.exists or tx_snap.exists:
                raise DuplicateDailyClaimError(
                    f"Daily reward already claimed for {claim_date.isoformat()}."
                )

            existing = _snap_to_player(player_snap)
            now = _utc_now()
            new_balance = existing.coins + amount
            new_rank = compute_rank(
                wins=existing.wins,
                games_played=existing.games_played,
                coins=new_balance,
            )

            tx.create(
                daily_ref,
                {
                    "id": daily_id,
                    "user_id": user_id,
                    "claim_date": claim_date.isoformat(),
                    "amount": amount,
                    "claimed_at": now,
                },
            )
            tx.create(
                tx_ref,
                {
                    "id": tx_doc_id,
                    "user_id": user_id,
                    "amount": amount,
                    "balance_after": new_balance,
                    "tx_type": "daily_reward",
                    "reason": "Daily reward claim",
                    "reference_id": ref_id,
                    "actor_id": user_id,
                    "created_at": now,
                },
            )
            tx.update(
                player_ref,
                {
                    "coins": new_balance,
                    "rank": new_rank,
                    "last_activity": now,
                },
            )
            return (
                PlayerRecord(
                    user_id=existing.user_id,
                    username=existing.username,
                    coins=new_balance,
                    games_played=existing.games_played,
                    wins=existing.wins,
                    losses=existing.losses,
                    challenges_completed=existing.challenges_completed,
                    rank=new_rank,
                    registered_at=existing.registered_at,
                    last_activity=now,
                ),
                DailyRewardRecord(
                    id=daily_id,
                    user_id=user_id,
                    claim_date=claim_date,
                    amount=amount,
                    claimed_at=now,
                ),
            )

        try:
            return await self._db.run_transaction(_tx_daily)
        except AlreadyExists as exc:
            raise DuplicateDailyClaimError(
                f"Daily reward already claimed for {claim_date.isoformat()}."
            ) from exc


class GameRepository:
    """Persistence for Firestore `game_history` and `game_players` collections."""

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
        now = _utc_now()
        doc_ref = self._db.collection("game_history").document(_safe_doc_id(game_id))
        payload = {
            "id": game_id,
            "game_id": game_id,
            "game_type": game_type,
            "status": status,
            "started_by": started_by,
            "winner_id": None,
            "winner_username": None,
            "reward_amount": 0,
            "player_count": 0,
            "metadata": dict(metadata or {}),
            "started_at": now,
            "ended_at": None,
        }
        await self._db.run_sync(doc_ref.set, payload)
        return GameHistoryRecord(
            id=game_id,
            game_id=game_id,
            game_type=game_type,
            status=status,
            started_by=started_by,
            winner_id=None,
            winner_username=None,
            reward_amount=0,
            player_count=0,
            metadata=dict(metadata or {}),
            started_at=now,
            ended_at=None,
        )

    async def add_player(self, game_id: str, user_id: str, username: str) -> None:
        gp_ref = self._db.collection("game_players").document(_game_player_doc_id(game_id, user_id))
        game_ref = self._db.collection("game_history").document(_safe_doc_id(game_id))

        def _tx_add_player(tx: Transaction) -> None:
            gp_snap = gp_ref.get(transaction=tx)
            game_snap = game_ref.get(transaction=tx)
            now = _utc_now()
            if gp_snap.exists:
                tx.update(gp_ref, {"username": username})
                return

            tx.create(
                gp_ref,
                {
                    "id": gp_ref.id,
                    "game_id": game_id,
                    "user_id": user_id,
                    "username": username,
                    "score": 0,
                    "eliminated": False,
                    "outcome": None,
                    "rewarded": False,
                    "joined_at": now,
                },
            )
            if game_snap.exists:
                data = game_snap.to_dict() or {}
                curr_count = int(data.get("player_count", 0))
                tx.update(game_ref, {"player_count": curr_count + 1})

        await self._db.run_transaction(_tx_add_player)

    async def remove_player(self, game_id: str, user_id: str) -> None:
        gp_ref = self._db.collection("game_players").document(_game_player_doc_id(game_id, user_id))
        game_ref = self._db.collection("game_history").document(_safe_doc_id(game_id))

        def _tx_remove_player(tx: Transaction) -> None:
            gp_snap = gp_ref.get(transaction=tx)
            game_snap = game_ref.get(transaction=tx)
            if not gp_snap.exists:
                return
            tx.delete(gp_ref)
            if game_snap.exists:
                data = game_snap.to_dict() or {}
                curr_count = int(data.get("player_count", 0))
                tx.update(game_ref, {"player_count": max(0, curr_count - 1)})

        await self._db.run_transaction(_tx_remove_player)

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
        gp_ref = self._db.collection("game_players").document(_game_player_doc_id(game_id, user_id))
        updates: dict[str, Any] = {}
        if score is not None:
            updates["score"] = score
        if eliminated is not None:
            updates["eliminated"] = eliminated
        if outcome is not None:
            updates["outcome"] = outcome
        if rewarded is not None:
            updates["rewarded"] = rewarded
        if not updates:
            return

        def _tx_update(tx: Transaction) -> None:
            if gp_ref.get(transaction=tx).exists:
                tx.update(gp_ref, updates)

        await self._db.run_transaction(_tx_update)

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
        game_ref = self._db.collection("game_history").document(_safe_doc_id(game_id))
        updates: dict[str, Any] = {
            "status": status,
            "winner_id": winner_id,
            "winner_username": winner_username,
            "reward_amount": reward_amount,
            "ended_at": _utc_now(),
        }
        if player_count is not None:
            updates["player_count"] = player_count

        def _tx_finish(tx: Transaction) -> None:
            if game_ref.get(transaction=tx).exists:
                tx.update(game_ref, updates)

        await self._db.run_transaction(_tx_finish)

    async def get_global_stats(self) -> dict[str, int]:
        players_coll = self._db.collection("players")
        games_coll = self._db.collection("game_history")

        def _fetch_stats() -> dict[str, int]:
            total_players = _extract_agg_int(players_coll.count().get())
            completed_games = _extract_agg_int(
                games_coll.where(filter=FieldFilter("status", "==", "completed")).count().get()
            )
            total_coins = _extract_agg_int(players_coll.sum("coins").get())
            return {
                "total_players": total_players,
                "completed_games": completed_games,
                "total_coins": total_coins,
            }

        return await self._db.run_sync(_fetch_stats)


class ModerationLogRepository:
    """Audit trail for kicks, mutes, unmutes, and kickall actions in Firestore."""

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
        now = _utc_now()
        doc_id = f"modlog_{uuid.uuid4().hex}"
        doc_ref = self._db.collection("moderation_logs").document(doc_id)
        payload = {
            "id": doc_id,
            "target_user_id": target_user_id,
            "target_username": target_username,
            "moderator_id": moderator_id,
            "action": action,
            "duration_seconds": duration_seconds,
            "reason": reason,
            "success": bool(success),
            "error_message": error_message,
            "created_at": now,
        }
        await self._db.run_sync(doc_ref.set, payload)
        return ModerationLogRecord(
            id=doc_id,
            target_user_id=target_user_id,
            target_username=target_username,
            moderator_id=moderator_id,
            action=action,
            duration_seconds=duration_seconds,
            reason=reason,
            success=bool(success),
            error_message=error_message,
            created_at=now,
        )


class SettingsRepository:
    """Key-value persistent Firestore settings for Superman mode and runtime flags."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        doc_ref = self._db.collection("bot_settings").document(_safe_doc_id(key))
        snap = await self._db.run_sync(doc_ref.get)
        if not snap.exists:
            return default
        data = snap.to_dict() or {}
        val = data.get("value")
        return str(val) if val is not None else default

    async def set_setting(
        self,
        key: str,
        value: str,
        *,
        updated_by: str | None = None,
    ) -> BotSettingRecord:
        now = _utc_now()
        doc_ref = self._db.collection("bot_settings").document(_safe_doc_id(key))
        payload = {
            "key": key,
            "value": value,
            "updated_by": updated_by,
            "updated_at": now,
        }
        await self._db.run_sync(doc_ref.set, payload, merge=True)
        return BotSettingRecord(
            key=key,
            value=value,
            updated_by=updated_by,
            updated_at=now,
        )


__all__ = [
    "DuplicateDailyClaimError",
    "DuplicateRewardError",
    "EconomyRepository",
    "GameRepository",
    "InsufficientBalanceError",
    "ModerationLogRepository",
    "ModeratorRepository",
    "PlayerRepository",
    "SettingsRepository",
    "_daily_doc_id",
    "_game_player_doc_id",
    "_ref_tx_doc_id",
    "_safe_doc_id",
]
