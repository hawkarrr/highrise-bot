"""Shared pytest fixtures with stateful Firestore client mock and mocked Highrise SDK clients."""

from __future__ import annotations

import copy
import json
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.api_core.exceptions import Aborted, AlreadyExists, NotFound
from google.cloud.firestore_v1 import FieldFilter, Query
from google.cloud.firestore_v1.base_aggregation import AggregationResult
from highrise.models import AnchorPosition, GetRoomUsersRequest, Position, User

_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from config import BotConfig
from database.db import DatabaseManager
from database.models import (
    BotSettingRecord,
    GameHistoryRecord,
    ModerationLogRecord,
    ModeratorRecord,
    PlayerRecord,
    TransactionRecord,
    compute_rank,
)
from main import AppContext, build_app_context


def generate_test_service_account_dict(project_id: str = "highrise-bot-test") -> dict[str, Any]:
    """Generate an ephemeral valid service-account JSON dict at test runtime (never hardcoded)."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return {
        "type": "service_account",
        "project_id": project_id,
        "private_key_id": f"test-key-{uuid.uuid4().hex[:12]}",
        "private_key": pem,
        "client_email": f"bot-test@{project_id}.iam.gserviceaccount.com",
        "client_id": "100000000000000000001",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_x509_cert_url": f"https://www.googleapis.com/robot/v1/metadata/x509/bot-test%40{project_id}.iam.gserviceaccount.com",
    }


class FakeDocumentSnapshot:
    """In-memory snapshot matching `google.cloud.firestore_v1.base_document.DocumentSnapshot`."""

    def __init__(
        self,
        doc_id: str,
        data: dict[str, Any] | None,
        reference: "FakeDocumentReference",
    ) -> None:
        self.id = doc_id
        self.reference = reference
        self._data = copy.deepcopy(data) if data is not None else None

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._data) if self._data is not None else None

    def get(self, field_path: str) -> Any:
        if self._data is None:
            raise KeyError(field_path)
        return copy.deepcopy(self._data.get(field_path))


class FakeDocumentReference:
    """In-memory document reference matching Cloud Firestore DocumentReference semantics."""

    def __init__(self, client: "FakeFirestoreClient", collection_name: str, doc_id: str) -> None:
        self._client = client
        self._collection_name = collection_name
        self.id = doc_id
        self.path = f"{collection_name}/{doc_id}"

    def get(
        self,
        field_paths: Any = None,
        transaction: "FakeTransaction | None" = None,
        **_: Any,
    ) -> FakeDocumentSnapshot:
        _ = field_paths
        if transaction is not None:
            return transaction._read(self)
        with self._client._lock:
            coll = self._client._collections.get(self._collection_name, {})
            return FakeDocumentSnapshot(self.id, coll.get(self.id), self)

    def set(self, document_data: dict[str, Any], merge: bool = False, **_: Any) -> None:
        with self._client._lock:
            coll = self._client._collections.setdefault(self._collection_name, {})
            if merge and self.id in coll:
                merged = copy.deepcopy(coll[self.id])
                merged.update(copy.deepcopy(document_data))
                coll[self.id] = merged
            else:
                coll[self.id] = copy.deepcopy(document_data)

    def update(self, field_updates: dict[str, Any], **_: Any) -> None:
        with self._client._lock:
            coll = self._client._collections.get(self._collection_name, {})
            if self.id not in coll:
                raise NotFound(f"Document {self.path} does not exist.")
            updated = copy.deepcopy(coll[self.id])
            updated.update(copy.deepcopy(field_updates))
            coll[self.id] = updated

    def delete(self, **_: Any) -> None:
        with self._client._lock:
            coll = self._client._collections.get(self._collection_name, {})
            coll.pop(self.id, None)


class FakeAggregationQuery:
    """Mimics `AggregationQuery.get()` returning `[[AggregationResult]]`."""

    def __init__(self, value: int | float, alias: str = "field_0") -> None:
        self._value = value
        self._alias = alias

    def get(self, **_: Any) -> list[list[AggregationResult]]:
        return [[AggregationResult(self._alias, self._value)]]


def _matches_filter(doc: dict[str, Any], field_path: str, op: str, value: Any) -> bool:
    actual = doc.get(field_path)
    if op == "==":
        return actual == value
    if op == "!=":
        return actual != value
    if op == "<":
        return actual is not None and actual < value
    if op == "<=":
        return actual is not None and actual <= value
    if op == ">":
        return actual is not None and actual > value
    if op == ">=":
        return actual is not None and actual >= value
    if op == "in":
        return actual in value
    raise ValueError(f"Unsupported FakeQuery operator: {op}")


class FakeQuery:
    """In-memory query supporting `FieldFilter`, `order_by`, `limit`, `count`, and `sum`."""

    def __init__(
        self,
        client: "FakeFirestoreClient",
        collection_name: str,
        *,
        filters: list[tuple[str, str, Any]] | None = None,
        order_bys: list[tuple[str, str]] | None = None,
        limit_val: int | None = None,
    ) -> None:
        self._client = client
        self._collection_name = collection_name
        self._filters = list(filters or [])
        self._order_bys = list(order_bys or [])
        self._limit_val = limit_val

    def where(
        self,
        field_path: str | None = None,
        op_string: str | None = None,
        value: Any = None,
        *,
        filter: FieldFilter | None = None,
    ) -> "FakeQuery":
        new_filters = list(self._filters)
        if filter is not None:
            new_filters.append((filter.field_path, filter.op_string, filter.value))
        elif field_path is not None and op_string is not None:
            new_filters.append((field_path, op_string, value))
        else:
            raise ValueError("Specify filter=FieldFilter(...) or positional filter arguments.")
        return FakeQuery(
            self._client,
            self._collection_name,
            filters=new_filters,
            order_bys=self._order_bys,
            limit_val=self._limit_val,
        )

    def order_by(self, field_path: str, direction: str = Query.ASCENDING) -> "FakeQuery":
        return FakeQuery(
            self._client,
            self._collection_name,
            filters=self._filters,
            order_bys=[*self._order_bys, (field_path, direction)],
            limit_val=self._limit_val,
        )

    def limit(self, count: int) -> "FakeQuery":
        return FakeQuery(
            self._client,
            self._collection_name,
            filters=self._filters,
            order_bys=self._order_bys,
            limit_val=count,
        )

    def _matched_items(self) -> list[tuple[str, dict[str, Any]]]:
        with self._client._lock:
            coll = self._client._collections.get(self._collection_name, {})
            items: list[tuple[str, dict[str, Any]]] = []
            for doc_id, data in coll.items():
                if all(_matches_filter(data, fp, op, val) for fp, op, val in self._filters):
                    items.append((doc_id, copy.deepcopy(data)))

        for field_path, direction in reversed(self._order_bys):
            reverse = direction == Query.DESCENDING
            items.sort(key=lambda pair: pair[1].get(field_path), reverse=reverse)

        if self._limit_val is not None:
            items = items[: self._limit_val]
        return items

    def stream(self, transaction: Any = None, **_: Any) -> list[FakeDocumentSnapshot]:
        _ = transaction
        return [
            FakeDocumentSnapshot(
                doc_id,
                data,
                FakeDocumentReference(self._client, self._collection_name, doc_id),
            )
            for doc_id, data in self._matched_items()
        ]

    def count(self, alias: str | None = None) -> FakeAggregationQuery:
        return FakeAggregationQuery(len(self._matched_items()), alias=alias or "field_0")

    def sum(self, field_ref: str, alias: str | None = None) -> FakeAggregationQuery:
        total = sum(int(data.get(field_ref, 0) or 0) for _id, data in self._matched_items())
        return FakeAggregationQuery(total, alias=alias or "field_0")


class FakeCollectionReference(FakeQuery):
    """In-memory collection supporting `.document(id)` and query chaining."""

    def document(self, document_id: str | None = None) -> FakeDocumentReference:
        doc_id = document_id or uuid.uuid4().hex[:20]
        return FakeDocumentReference(self._client, self._collection_name, doc_id)


class FakeWriteBatch:
    """In-memory batched write supporting `.set(..., merge=...)` and `.commit()`."""

    def __init__(self, client: "FakeFirestoreClient") -> None:
        self._client = client
        self._ops: list[tuple[FakeDocumentReference, dict[str, Any], bool]] = []

    def set(
        self, reference: FakeDocumentReference, document_data: dict[str, Any], merge: bool = False
    ) -> None:
        self._ops.append((reference, copy.deepcopy(document_data), merge))

    def commit(self) -> list[Any]:
        with self._client._lock:
            for ref, data, merge in self._ops:
                ref.set(data, merge=merge)
            self._ops.clear()
        return []


class FakeTransaction:
    """
    Compatible with `@firebase_admin.firestore.transactional` retry/commit protocol.

    Enforces Firestore read-before-write rules, atomic commits, `AlreadyExists`
    on `create()`, and configurable `Aborted` retries for contention testing.
    """

    def __init__(self, client: "FakeFirestoreClient", max_attempts: int = 5) -> None:
        self._client = client
        self._max_attempts = max_attempts
        self._read_only = False
        self._id: bytes | None = None
        self._in_progress = False
        self._read_versions: dict[tuple[str, str], Any] = {}
        self._staged_ops: list[tuple[str, FakeDocumentReference, Any]] = []
        self._wrote_in_attempt = False

    def _clean_up(self) -> None:
        self._in_progress = False
        self._id = None
        self._read_versions.clear()
        self._staged_ops.clear()
        self._wrote_in_attempt = False

    def _begin(self, retry_id: bytes | None = None) -> None:
        _ = retry_id
        self._id = uuid.uuid4().bytes
        self._in_progress = True

    def _read(self, ref: FakeDocumentReference) -> FakeDocumentSnapshot:
        if self._wrote_in_attempt:
            raise ValueError("Firestore transactions require all reads to execute before writes.")
        key = (ref._collection_name, ref.id)
        with self._client._lock:
            coll = self._client._collections.get(ref._collection_name, {})
            data = coll.get(ref.id)
            snap = FakeDocumentSnapshot(ref.id, data, ref)
            self._read_versions[key] = copy.deepcopy(data)
            return snap

    def create(self, reference: FakeDocumentReference, document_data: dict[str, Any]) -> None:
        self._wrote_in_attempt = True
        self._staged_ops.append(("create", reference, copy.deepcopy(document_data)))

    def set(
        self, reference: FakeDocumentReference, document_data: dict[str, Any], merge: bool = False
    ) -> None:
        self._wrote_in_attempt = True
        self._staged_ops.append(("set", reference, (copy.deepcopy(document_data), merge)))

    def update(self, reference: FakeDocumentReference, field_updates: dict[str, Any], **_: Any) -> None:
        self._wrote_in_attempt = True
        self._staged_ops.append(("update", reference, copy.deepcopy(field_updates)))

    def delete(self, reference: FakeDocumentReference, **_: Any) -> None:
        self._wrote_in_attempt = True
        self._staged_ops.append(("delete", reference, None))

    def _commit(self) -> list[Any]:
        if self._client.aborts_remaining > 0:
            self._client.aborts_remaining -= 1
            raise Aborted("Simulated Firestore optimistic concurrency contention")

        with self._client._lock:
            # Verify optimistic concurrency: read documents must not have changed externally.
            for (coll_name, doc_id), expected_data in self._read_versions.items():
                current_data = self._client._collections.get(coll_name, {}).get(doc_id)
                if current_data != expected_data:
                    raise Aborted(f"Concurrent modification detected on {coll_name}/{doc_id}")

            # Stage onto snapshot copy first so failures remain atomic.
            for op, ref, payload in self._staged_ops:
                coll = self._client._collections.setdefault(ref._collection_name, {})
                if op == "create":
                    if ref.id in coll:
                        raise AlreadyExists(f"Document already exists: {ref.path}")
                    coll[ref.id] = payload
                elif op == "set":
                    data, merge = payload
                    if merge and ref.id in coll:
                        merged = copy.deepcopy(coll[ref.id])
                        merged.update(data)
                        coll[ref.id] = merged
                    else:
                        coll[ref.id] = data
                elif op == "update":
                    if ref.id not in coll:
                        raise NotFound(f"Document not found for update: {ref.path}")
                    coll[ref.id].update(payload)
                elif op == "delete":
                    coll.pop(ref.id, None)

        self._clean_up()
        return []

    def _rollback(self) -> None:
        self._clean_up()


class FakeFirestoreClient:
    """Thread-safe stateful in-memory Cloud Firestore client for unit & concurrency testing."""

    def __init__(self) -> None:
        self._collections: dict[str, dict[str, dict[str, Any]]] = {}
        self._lock = threading.RLock()
        self.closed = False
        self.aborts_remaining = 0

    def collection(self, *collection_path: str) -> FakeCollectionReference:
        path = "/".join(collection_path)
        return FakeCollectionReference(self, path)

    def document(self, *document_path: str) -> FakeDocumentReference:
        joined = "/".join(document_path)
        parts = joined.split("/")
        return FakeDocumentReference(self, "/".join(parts[:-1]), parts[-1])

    def transaction(self, max_attempts: int = 5, read_only: bool = False) -> FakeTransaction:
        tx = FakeTransaction(self, max_attempts=max_attempts)
        tx._read_only = read_only
        return tx

    def batch(self) -> FakeWriteBatch:
        return FakeWriteBatch(self)

    def close(self) -> None:
        self.closed = True


class FirestoreStoreView:
    """
    Read-only inspection helper reading live records straight out of FakeFirestoreClient.

    Allows existing domain test suites (`store.players`, `store.transactions`, etc.) to
    assert directly against real Firestore document storage.
    """

    def __init__(self, client: FakeFirestoreClient, prefix: str = "") -> None:
        self._client = client
        self._prefix = prefix

    def _coll(self, name: str) -> dict[str, dict[str, Any]]:
        return self._client._collections.get(f"{self._prefix}{name}", {})

    @property
    def players(self) -> dict[str, PlayerRecord]:
        res: dict[str, PlayerRecord] = {}
        for doc_id, data in self._coll("players").items():
            uid = str(data.get("user_id") or doc_id)
            coins = int(data.get("coins", 0))
            gp = int(data.get("games_played", 0))
            wins = int(data.get("wins", 0))
            res[uid] = PlayerRecord(
                user_id=uid,
                username=str(data.get("username", uid)),
                coins=coins,
                games_played=gp,
                wins=wins,
                losses=int(data.get("losses", 0)),
                challenges_completed=int(data.get("challenges_completed", 0)),
                rank=str(data.get("rank") or compute_rank(wins=wins, games_played=gp, coins=coins)),
                registered_at=data["registered_at"],
                last_activity=data["last_activity"],
            )
        return res

    @property
    def moderators(self) -> dict[str, ModeratorRecord]:
        res: dict[str, ModeratorRecord] = {}
        for doc_id, data in self._coll("moderators").items():
            uid = str(data.get("user_id") or doc_id)
            res[uid] = ModeratorRecord(
                id=data.get("id") or doc_id,
                user_id=uid,
                username=str(data.get("username", "")),
                appointed_by=str(data.get("appointed_by", "")),
                appointed_at=data["appointed_at"],
            )
        return res

    @property
    def transactions(self) -> list[TransactionRecord]:
        items: list[TransactionRecord] = []
        for doc_id, data in self._coll("transactions").items():
            items.append(
                TransactionRecord(
                    id=data.get("id") or doc_id,
                    user_id=str(data["user_id"]),
                    amount=int(data["amount"]),
                    balance_after=int(data["balance_after"]),
                    tx_type=str(data["tx_type"]),
                    reason=str(data.get("reason", "")),
                    reference_id=data.get("reference_id"),
                    actor_id=data.get("actor_id"),
                    created_at=data["created_at"],
                )
            )
        items.sort(key=lambda t: t.created_at)
        return items

    @property
    def games(self) -> dict[str, GameHistoryRecord]:
        res: dict[str, GameHistoryRecord] = {}
        for doc_id, data in self._coll("game_history").items():
            gid = str(data.get("game_id") or doc_id)
            res[gid] = GameHistoryRecord(
                id=data.get("id") or doc_id,
                game_id=gid,
                game_type=str(data["game_type"]),
                status=str(data["status"]),
                started_by=str(data["started_by"]),
                winner_id=data.get("winner_id"),
                winner_username=data.get("winner_username"),
                reward_amount=int(data.get("reward_amount", 0)),
                player_count=int(data.get("player_count", 0)),
                metadata=dict(data.get("metadata") or {}),
                started_at=data.get("started_at"),
                ended_at=data.get("ended_at"),
            )
        return res

    @property
    def mod_logs(self) -> list[ModerationLogRecord]:
        items: list[ModerationLogRecord] = []
        for doc_id, data in self._coll("moderation_logs").items():
            items.append(
                ModerationLogRecord(
                    id=data.get("id") or doc_id,
                    target_user_id=str(data["target_user_id"]),
                    target_username=str(data["target_username"]),
                    moderator_id=str(data["moderator_id"]),
                    action=str(data["action"]),
                    duration_seconds=data.get("duration_seconds"),
                    reason=data.get("reason"),
                    success=bool(data.get("success", True)),
                    error_message=data.get("error_message"),
                    created_at=data["created_at"],
                )
            )
        return items

    @property
    def settings(self) -> dict[str, BotSettingRecord]:
        res: dict[str, BotSettingRecord] = {}
        for doc_id, data in self._coll("bot_settings").items():
            key = str(data.get("key") or doc_id)
            res[key] = BotSettingRecord(
                key=key,
                value=str(data.get("value", "")),
                updated_by=data.get("updated_by"),
                updated_at=data["updated_at"],
            )
        return res

    @property
    def daily_rewards(self) -> dict[str, dict[str, Any]]:
        return copy.deepcopy(self._coll("daily_rewards"))


InMemoryStore = FirestoreStoreView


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
        return GetRoomUsersRequest.GetRoomUsersResponse(
            content=list(self.room_users),
            rid="mock_rid",
        )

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

    async def get_users(self, *, username: str | None = None, **_: Any) -> _WebUsersResp:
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


@pytest.fixture(scope="session")
def test_service_account_dict() -> dict[str, Any]:
    return generate_test_service_account_dict()


@pytest.fixture
def test_config(test_service_account_dict: dict[str, Any]) -> BotConfig:
    return BotConfig(
        bot_token="secret_test_token",
        room_id="room_test_001",
        owner_id=OWNER_USER.id,
        firebase_service_account_json=json.dumps(test_service_account_dict),
        firebase_project_id=str(test_service_account_dict["project_id"]),
        firestore_collection_prefix="",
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
def firestore_client() -> FakeFirestoreClient:
    return FakeFirestoreClient()


@pytest.fixture
def db_manager(test_config: BotConfig, firestore_client: FakeFirestoreClient) -> DatabaseManager:
    return DatabaseManager(test_config, client=firestore_client)  # type: ignore[arg-type]


@pytest.fixture
def store(firestore_client: FakeFirestoreClient, test_config: BotConfig) -> FirestoreStoreView:
    return FirestoreStoreView(
        firestore_client, prefix=test_config.firestore_collection_prefix
    )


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
    db_manager: DatabaseManager,
    highrise_client: FakeHighriseClient,
    webapi_client: FakeWebAPIClient,
) -> AppContext:
    app = build_app_context(test_config, db_manager)
    app.bind_runtime(
        highrise_client=highrise_client,
        webapi_client=webapi_client,
        bot_id=BOT_USER.id,
    )
    return app
