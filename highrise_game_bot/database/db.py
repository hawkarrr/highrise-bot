"""Firebase Admin / Cloud Firestore client lifecycle, transactions, and singleton lock."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, TypeVar

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1 import Client, CollectionReference, Transaction

from config import BotConfig
from utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")


class DatabaseError(RuntimeError):
    """Raised when a Firebase / Cloud Firestore operation fails."""


def _lock_doc_id(room_id: str) -> str:
    """Derive a deterministic Firestore document ID for a room's singleton lock."""
    digest = hashlib.sha256(f"highrise_game_bot:{room_id}".encode("utf-8")).hexdigest()[:32]
    return f"room_{digest}"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Any) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    if isinstance(dt, str):
        parsed = datetime.fromisoformat(dt)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


class DatabaseManager:
    """Manages the official `firebase-admin` app, Cloud Firestore client, transactions, and room locks."""

    def __init__(self, config: BotConfig, *, client: Client | None = None) -> None:
        self._config = config
        self._app: firebase_admin.App | None = None
        self._client: Client | None = client
        self._holder_id: str = uuid.uuid4().hex
        self._lock_doc_name: str = _lock_doc_id(config.room_id or "default")
        self._lock_acquired: bool = False
        self._heartbeat_task: asyncio.Task[Any] | None = None

    @property
    def client(self) -> Client:
        if self._client is None:
            raise DatabaseError("Firestore client has not been initialized.")
        return self._client

    def collection_name(self, base_name: str) -> str:
        """Apply optional FIRESTORE_COLLECTION_PREFIX cleanly."""
        prefix = self._config.firestore_collection_prefix.strip()
        return f"{prefix}{base_name}" if prefix else base_name

    def collection(self, base_name: str) -> CollectionReference:
        """Return a top-level Firestore CollectionReference."""
        return self.client.collection(self.collection_name(base_name))

    async def run_sync(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run synchronous Firestore client I/O in a worker thread without blocking asyncio."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def run_transaction(self, fn: Callable[[Transaction], T]) -> T:
        """Execute a callback inside an atomic Cloud Firestore transaction with retry support."""

        def _execute() -> T:
            tx = self.client.transaction(max_attempts=5)
            wrapped = firestore.transactional(fn)
            return wrapped(tx)

        return await asyncio.to_thread(_execute)

    async def connect(self) -> None:
        """Initialize the Firebase Admin SDK app and verify Cloud Firestore connectivity."""
        if self._client is not None:
            return

        app_name = f"highrise_game_bot_{self._holder_id}"
        initialized_app: firebase_admin.App | None = None

        try:
            sa_info = self._config.parse_firebase_service_account()
            project_id = str(sa_info["project_id"])
            cred = credentials.Certificate(sa_info)
            initialized_app = firebase_admin.initialize_app(
                cred,
                options={"projectId": project_id},
                name=app_name,
            )
            fs_client = firestore.client(app=initialized_app)

            # Verify credentials and Firestore reachability without reading sensitive documents.
            health_ref = fs_client.collection(self.collection_name("bot_settings")).document(
                "__connection_check__"
            )
            await asyncio.to_thread(health_ref.get)

            self._app = initialized_app
            self._client = fs_client
            logger.info(
                "Connected to Firebase Cloud Firestore (target=%s).",
                self._config.redacted_firebase_target,
            )
        except Exception as exc:
            if initialized_app is not None:
                with contextlib.suppress(Exception):
                    firebase_admin.delete_app(initialized_app)
            self._app = None
            self._client = None
            logger.exception("Failed to connect to Firebase Cloud Firestore: %s", exc)
            raise DatabaseError(
                f"Failed to initialize Firebase Cloud Firestore: {exc}"
            ) from exc

    async def acquire_instance_lock(self) -> bool:
        """
        Acquire a TTL-leased singleton lock document in Firestore (`bot_locks`)
        so duplicate workers cannot simultaneously operate on the same room.
        """
        if not self._config.instance_lock_enabled:
            return True
        if self._lock_acquired:
            return True

        ttl_seconds = max(15, int(self._config.instance_lock_ttl_seconds))
        lock_ref = self.collection("bot_locks").document(self._lock_doc_name)

        def _try_acquire(tx: Transaction) -> bool:
            now = _utc_now()
            snap = lock_ref.get(transaction=tx)
            if snap.exists:
                data = snap.to_dict() or {}
                holder = data.get("holder_id")
                expires_at = _ensure_utc(data.get("expires_at"))
                if holder != self._holder_id and expires_at is not None and expires_at > now:
                    return False

            payload = {
                "room_id": self._config.room_id or "default",
                "holder_id": self._holder_id,
                "pid": os.getpid(),
                "acquired_at": now,
                "expires_at": now + timedelta(seconds=ttl_seconds),
            }
            tx.set(lock_ref, payload)
            return True

        try:
            acquired = await self.run_transaction(_try_acquire)
            if acquired:
                self._lock_acquired = True
                if self._heartbeat_task is None or self._heartbeat_task.done():
                    self._heartbeat_task = asyncio.create_task(
                        self._lock_heartbeat(ttl_seconds)
                    )
                logger.info(
                    "Acquired Firestore singleton instance lock (doc=%s, ttl=%ss).",
                    self._lock_doc_name,
                    ttl_seconds,
                )
            return acquired
        except Exception as exc:
            logger.exception("Error acquiring Firestore instance lock: %s", exc)
            raise DatabaseError(f"Failed to acquire Firestore instance lock: {exc}") from exc

    async def _lock_heartbeat(self, ttl_seconds: int) -> None:
        interval = max(5.0, ttl_seconds / 3.0)
        lock_ref = self.collection("bot_locks").document(self._lock_doc_name)

        while self._lock_acquired:
            await asyncio.sleep(interval)
            if not self._lock_acquired:
                break

            def _renew(tx: Transaction) -> None:
                snap = lock_ref.get(transaction=tx)
                if not snap.exists:
                    return
                data = snap.to_dict() or {}
                if data.get("holder_id") != self._holder_id:
                    return
                tx.update(
                    lock_ref,
                    {"expires_at": _utc_now() + timedelta(seconds=ttl_seconds)},
                )

            try:
                await self.run_transaction(_renew)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Failed to renew Firestore instance lock: %s", exc)

    async def release_instance_lock(self) -> None:
        """Release the Firestore singleton instance lock if held by this process."""
        was_acquired = self._lock_acquired
        self._lock_acquired = False

        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
        self._heartbeat_task = None

        if not was_acquired or self._client is None:
            return

        lock_ref = self.collection("bot_locks").document(self._lock_doc_name)

        def _release(tx: Transaction) -> None:
            snap = lock_ref.get(transaction=tx)
            if not snap.exists:
                return
            data = snap.to_dict() or {}
            if data.get("holder_id") == self._holder_id:
                tx.delete(lock_ref)

        try:
            await self.run_transaction(_release)
        except Exception as exc:
            logger.warning("Failed to release Firestore instance lock cleanly: %s", exc)

    async def close(self) -> None:
        """Release locks, close the Firestore client, and clean up the Firebase app."""
        await self.release_instance_lock()

        if self._client is not None:
            client = self._client
            self._client = None
            with contextlib.suppress(Exception):
                await asyncio.to_thread(client.close)

        if self._app is not None:
            app = self._app
            self._app = None
            with contextlib.suppress(Exception):
                firebase_admin.delete_app(app)

        logger.info("Closed Firebase Cloud Firestore client cleanly.")


FirestoreDatabaseManager = DatabaseManager
