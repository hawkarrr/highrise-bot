"""Shared utility helpers for input sanitization, text chunking, and user lookup."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from highrise.models import AnchorPosition, Error, Position, User

MAX_CHAT_CHARS = 240
VALID_FACINGS = frozenset({"FrontRight", "FrontLeft", "BackRight", "BackLeft"})


def normalize_username(raw: str) -> str:
    """Normalize a Highrise username input by trimming whitespace and leading '@'."""
    return raw.strip().lstrip("@").strip()


def collapse_whitespace(text: str) -> str:
    """Trim outer whitespace and collapse internal runs of whitespace to single spaces."""
    return " ".join(text.strip().split())


def chunk_message(text: str, max_length: int = MAX_CHAT_CHARS) -> list[str]:
    """Split long room announcements or help replies safely within Highrise chat bounds."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_length:
        return [cleaned]

    chunks: list[str] = []
    for paragraph in cleaned.splitlines():
        line = paragraph.strip()
        if not line:
            continue
        while len(line) > max_length:
            split_at = line.rfind(" ", 0, max_length)
            if split_at <= 0:
                split_at = max_length
            chunks.append(line[:split_at].rstrip())
            line = line[split_at:].lstrip()
        if line:
            chunks.append(line)
    return chunks


def is_valid_position(destination: Position | AnchorPosition | Any) -> bool:
    """Validate Position or AnchorPosition values before calling movement/teleport APIs."""
    if isinstance(destination, AnchorPosition):
        return bool(destination.entity_id) and isinstance(destination.anchor_ix, int) and destination.anchor_ix >= 0
    if isinstance(destination, Position):
        coords = (destination.x, destination.y, destination.z)
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in coords):
            return False
        if not (-200.0 <= destination.x <= 200.0 and -100.0 <= destination.y <= 200.0 and -200.0 <= destination.z <= 200.0):
            return False
        return destination.facing in VALID_FACINGS
    return False


@dataclass(frozen=True)
class UserResolutionResult:
    """Outcome of resolving a username to a permanent Highrise user_id."""

    found: bool
    user_id: str | None = None
    username: str | None = None
    ambiguous: bool = False
    in_room: bool = False
    error: str | None = None


async def fetch_room_users_safe(
    highrise_client: Any,
) -> tuple[list[tuple[User, Position | AnchorPosition]], str | None]:
    """Retrieve room users from the verified Highrise SDK method without raising on Error."""
    try:
        resp = await highrise_client.get_room_users()
    except Exception as exc:
        return [], f"Failed to fetch room users: {exc}"

    if isinstance(resp, Error):
        return [], f"Highrise API error: {resp.message}"

    content = getattr(resp, "content", None)
    if content is None:
        return [], "Unexpected empty room users response."
    return list(content), None


async def resolve_target_user(
    raw_username: str,
    *,
    highrise_client: Any | None = None,
    player_repo: Any | None = None,
    webapi_client: Any | None = None,
    require_in_room: bool = False,
) -> UserResolutionResult:
    """
    Reliably resolve a username to a permanent Highrise user_id.

    Resolution order:
    1. Live room users (`get_room_users`) — exact case-insensitive match; rejects ambiguity.
    2. Persistent database `players` records (if `require_in_room` is False) — rejects ambiguity.
    3. Highrise WebAPI `get_users(username=...)` fallback (if `require_in_room` is False).
    """
    target = normalize_username(raw_username)
    if not target:
        return UserResolutionResult(found=False, error="Username cannot be empty.")

    target_lower = target.lower()

    if highrise_client is not None:
        room_users, fetch_err = await fetch_room_users_safe(highrise_client)
        if fetch_err and require_in_room:
            return UserResolutionResult(found=False, error=fetch_err)

        exact_room = [u for u, _pos in room_users if u.username.lower() == target_lower]
        if len(exact_room) == 1:
            u = exact_room[0]
            return UserResolutionResult(found=True, user_id=u.id, username=u.username, in_room=True)
        if len(exact_room) > 1:
            return UserResolutionResult(
                found=False,
                ambiguous=True,
                error=f"Multiple users matched '{target}' in room.",
            )

        if require_in_room:
            return UserResolutionResult(
                found=False,
                error=f"Player '{target}' is not currently in the room.",
            )

    if player_repo is not None:
        matches = await player_repo.find_by_username(target)
        exact_db = [m for m in matches if m.username.lower() == target_lower]
        if len(exact_db) == 1:
            m = exact_db[0]
            return UserResolutionResult(found=True, user_id=m.user_id, username=m.username, in_room=False)
        if len(exact_db) > 1:
            return UserResolutionResult(
                found=False,
                ambiguous=True,
                error=f"Ambiguous username '{target}' matches multiple stored player IDs.",
            )

    if webapi_client is not None:
        try:
            res = await webapi_client.get_users(username=target, limit=10)
            exact_api = [
                u for u in getattr(res, "users", []) if (u.username or "").lower() == target_lower
            ]
            if len(exact_api) == 1:
                u = exact_api[0]
                return UserResolutionResult(
                    found=True,
                    user_id=u.user_id,
                    username=u.username or target,
                    in_room=False,
                )
            if len(exact_api) > 1:
                return UserResolutionResult(
                    found=False,
                    ambiguous=True,
                    error=f"Ambiguous username '{target}' on Highrise.",
                )
        except Exception:
            pass

    return UserResolutionResult(found=False, error=f"Player '{target}' could not be found.")
