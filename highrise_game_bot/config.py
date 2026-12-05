"""Central configuration loaded strictly from environment variables."""

from __future__ import annotations

import base64
import binascii
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# Load .env when running locally (Render injects env vars directly).
load_dotenv(Path(__file__).resolve().parent / ".env")


_REQUIRED_SERVICE_ACCOUNT_FIELDS = ("type", "project_id", "private_key", "client_email")


def parse_service_account_json(raw_value: str) -> dict[str, Any]:
    """
    Parse and validate Firebase service account credentials from an environment value.

    Accepts either a raw JSON string or a base64-encoded JSON string.
    Never treats filesystem paths as inline credentials and never includes private key
    material in validation error messages.
    """
    cleaned = raw_value.strip()
    if not cleaned:
        raise ValueError("FIREBASE_SERVICE_ACCOUNT_JSON is empty.")

    json_text = cleaned
    if not cleaned.startswith("{"):
        try:
            decoded_bytes = base64.b64decode(cleaned, validate=True)
            json_text = decoded_bytes.decode("utf-8").strip()
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ValueError(
                "FIREBASE_SERVICE_ACCOUNT_JSON must be a valid JSON object (or base64-encoded JSON) "
                "supplied via environment variable."
            ) from exc

    try:
        parsed = json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            "FIREBASE_SERVICE_ACCOUNT_JSON contains malformed JSON."
        ) from exc

    if not isinstance(parsed, dict):
        raise ValueError("FIREBASE_SERVICE_ACCOUNT_JSON must decode to a JSON object.")

    missing = [field for field in _REQUIRED_SERVICE_ACCOUNT_FIELDS if not str(parsed.get(field, "")).strip()]
    if missing:
        raise ValueError(
            "FIREBASE_SERVICE_ACCOUNT_JSON is missing required field(s): " + ", ".join(missing)
        )

    if parsed.get("type") != "service_account":
        raise ValueError(
            "FIREBASE_SERVICE_ACCOUNT_JSON must have \"type\": \"service_account\"."
        )

    # Normalize escaped newlines commonly preserved when pasting single-line JSON into env vars.
    normalized = dict(parsed)
    private_key = str(normalized["private_key"])
    if "\\n" in private_key and "\n" not in private_key:
        normalized["private_key"] = private_key.replace("\\n", "\n")

    if "BEGIN" not in str(normalized["private_key"]):
        raise ValueError("FIREBASE_SERVICE_ACCOUNT_JSON contains an invalid private_key format.")

    return normalized


def _parse_int_env(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer.") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}.")
    return value


def _parse_float_env(name: str, default: float, minimum: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a float.") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}.")
    return value


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BotConfig:
    """Validated runtime configuration for the Highrise Ultimate Game Bot."""

    bot_token: str
    room_id: str
    owner_id: str
    firebase_service_account_json: str
    firebase_project_id: str = ""
    firestore_collection_prefix: str = ""
    log_level: str = "INFO"

    # Economy rewards
    starting_coins: int = 100
    daily_reward_coins: int = 100
    quiz_reward_coins: int = 50
    guessing_reward_coins: int = 50
    elimination_reward_coins: int = 100
    challenge_reward_coins: int = 40
    truth_dare_reward_coins: int = 15

    # Operational parameters
    superman_cooldown_seconds: float = 0.45
    kickall_confirm_window_seconds: int = 20
    default_mute_seconds: int = 600
    instance_lock_ttl_seconds: int = 90
    reconnect_initial_delay: float = 2.0
    reconnect_max_delay: float = 60.0
    instance_lock_enabled: bool = True

    # Game defaults
    lobby_join_seconds: int = 25
    quiz_question_seconds: int = 20
    quiz_questions_per_game: int = 5
    guessing_timeout_seconds: int = 90
    guessing_max_attempts: int = 7
    elimination_round_seconds: int = 8
    truth_dare_round_seconds: int = 45
    challenge_timeout_seconds: int = 120

    def parse_firebase_service_account(self) -> dict[str, Any]:
        """Parse and validate FIREBASE_SERVICE_ACCOUNT_JSON into a credential dict."""
        info = parse_service_account_json(self.firebase_service_account_json)
        if self.firebase_project_id.strip():
            info["project_id"] = self.firebase_project_id.strip()
        return info

    @property
    def redacted_firebase_target(self) -> str:
        """Return safe Firestore diagnostic target without exposing private key data."""
        if not self.firebase_service_account_json.strip():
            return "<unset>"
        try:
            info = self.parse_firebase_service_account()
            project_id = info.get("project_id", "<unknown>")
            prefix = self.firestore_collection_prefix.strip()
            suffix = f", prefix={prefix}" if prefix else ""
            return f"firestore://project/{project_id}{suffix}"
        except Exception:
            return "<invalid-service-account>"

    def extract_secret_values(self) -> tuple[str, ...]:
        """Collect sensitive runtime secret substrings for log redaction."""
        secrets: list[str] = [self.bot_token, self.firebase_service_account_json]
        try:
            parsed = self.parse_firebase_service_account()
            for key in ("private_key", "private_key_id"):
                val = parsed.get(key)
                if isinstance(val, str) and val:
                    secrets.append(val)
                    secrets.append(val.replace("\n", "\\n"))
        except Exception:
            pass
        return tuple(s for s in secrets if s)

    @classmethod
    def from_env(cls, *, require_runtime_secrets: bool = True) -> "BotConfig":
        """Build and validate BotConfig from environment variables."""
        bot_token = os.getenv("HIGHRISE_BOT_TOKEN", "").strip()
        room_id = os.getenv("HIGHRISE_ROOM_ID", "").strip()
        owner_id = os.getenv("OWNER_ID", "").strip()
        firebase_sa_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
        firebase_project_id = os.getenv("FIREBASE_PROJECT_ID", "").strip()
        collection_prefix = os.getenv("FIRESTORE_COLLECTION_PREFIX", "").strip()
        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

        if require_runtime_secrets:
            missing = [
                name
                for name, val in (
                    ("HIGHRISE_BOT_TOKEN", bot_token),
                    ("HIGHRISE_ROOM_ID", room_id),
                    ("OWNER_ID", owner_id),
                    ("FIREBASE_SERVICE_ACCOUNT_JSON", firebase_sa_json),
                )
                if not val
            ]
            if missing:
                raise RuntimeError(
                    "Missing required environment variable(s): " + ", ".join(missing)
                )
            # Validate JSON structure up front without printing secret payload.
            parsed_sa = parse_service_account_json(firebase_sa_json)
            if not firebase_project_id:
                firebase_project_id = str(parsed_sa["project_id"]).strip()

        return cls(
            bot_token=bot_token,
            room_id=room_id,
            owner_id=owner_id,
            firebase_service_account_json=firebase_sa_json,
            firebase_project_id=firebase_project_id,
            firestore_collection_prefix=collection_prefix,
            log_level=log_level,
            starting_coins=_parse_int_env("STARTING_COINS", 100, minimum=0),
            daily_reward_coins=_parse_int_env("DAILY_REWARD_COINS", 100, minimum=1),
            quiz_reward_coins=_parse_int_env("QUIZ_REWARD_COINS", 50, minimum=0),
            guessing_reward_coins=_parse_int_env("GUESSING_REWARD_COINS", 50, minimum=0),
            elimination_reward_coins=_parse_int_env("ELIMINATION_REWARD_COINS", 100, minimum=0),
            challenge_reward_coins=_parse_int_env("CHALLENGE_REWARD_COINS", 40, minimum=0),
            truth_dare_reward_coins=_parse_int_env("TRUTH_DARE_REWARD_COINS", 15, minimum=0),
            superman_cooldown_seconds=_parse_float_env("SUPERMAN_COOLDOWN", 0.45, minimum=0.1),
            kickall_confirm_window_seconds=_parse_int_env("KICKALL_CONFIRM_SECONDS", 20, minimum=5),
            default_mute_seconds=_parse_int_env("DEFAULT_MUTE_SECONDS", 600, minimum=1),
            instance_lock_ttl_seconds=_parse_int_env("INSTANCE_LOCK_TTL_SECONDS", 90, minimum=15),
            reconnect_initial_delay=_parse_float_env("RECONNECT_INITIAL_DELAY", 2.0, minimum=0.5),
            reconnect_max_delay=_parse_float_env("RECONNECT_MAX_DELAY", 60.0, minimum=2.0),
            instance_lock_enabled=_parse_bool_env("INSTANCE_LOCK_ENABLED", True),
            lobby_join_seconds=_parse_int_env("LOBBY_JOIN_SECONDS", 25, minimum=5),
            quiz_question_seconds=_parse_int_env("QUIZ_QUESTION_SECONDS", 20, minimum=5),
            quiz_questions_per_game=_parse_int_env("QUIZ_QUESTIONS_PER_GAME", 5, minimum=1),
            guessing_timeout_seconds=_parse_int_env("GUESSING_TIMEOUT_SECONDS", 90, minimum=15),
            guessing_max_attempts=_parse_int_env("GUESSING_MAX_ATTEMPTS", 7, minimum=1),
            elimination_round_seconds=_parse_int_env("ELIMINATION_ROUND_SECONDS", 8, minimum=2),
            truth_dare_round_seconds=_parse_int_env("TRUTH_DARE_ROUND_SECONDS", 45, minimum=10),
            challenge_timeout_seconds=_parse_int_env("CHALLENGE_TIMEOUT_SECONDS", 120, minimum=15),
        )
