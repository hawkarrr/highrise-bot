"""Central configuration loaded strictly from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from dotenv import load_dotenv

# Load .env when running locally (Render injects env vars directly).
load_dotenv(Path(__file__).resolve().parent / ".env")


def _normalize_database_url(raw_url: str) -> str:
    """Normalize PostgreSQL URLs (e.g. Render's postgres://) for asyncpg."""
    cleaned = raw_url.strip()
    if cleaned.startswith("postgres://"):
        cleaned = "postgresql://" + cleaned[len("postgres://") :]
    return cleaned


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
    database_url: str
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
    db_pool_min_size: int = 2
    db_pool_max_size: int = 10
    db_ssl: bool = False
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

    @property
    def redacted_database_url(self) -> str:
        """Return DATABASE_URL with password masked for safe diagnostics."""
        if not self.database_url:
            return "<unset>"
        try:
            parsed = urlparse(self.database_url)
            if parsed.password:
                netloc = f"{parsed.username or ''}:****@{parsed.hostname or ''}"
                if parsed.port:
                    netloc = f"{netloc}:{parsed.port}"
                return urlunparse(parsed._replace(netloc=netloc))
            return self.database_url
        except Exception:
            return "<redacted>"

    @classmethod
    def from_env(cls, *, require_runtime_secrets: bool = True) -> "BotConfig":
        """Build and validate BotConfig from environment variables."""
        bot_token = os.getenv("HIGHRISE_BOT_TOKEN", "").strip()
        room_id = os.getenv("HIGHRISE_ROOM_ID", "").strip()
        owner_id = os.getenv("OWNER_ID", "").strip()
        database_url = _normalize_database_url(os.getenv("DATABASE_URL", ""))
        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

        if require_runtime_secrets:
            missing = [
                name
                for name, val in (
                    ("HIGHRISE_BOT_TOKEN", bot_token),
                    ("HIGHRISE_ROOM_ID", room_id),
                    ("OWNER_ID", owner_id),
                    ("DATABASE_URL", database_url),
                )
                if not val
            ]
            if missing:
                raise RuntimeError(
                    "Missing required environment variable(s): " + ", ".join(missing)
                )

        # Auto-enable SSL when connecting to Render managed PostgreSQL hostnames unless overridden.
        inferred_ssl = (
            "render.com" in database_url
            or "sslmode=require" in database_url.lower()
        )
        db_ssl = _parse_bool_env("DB_SSL", inferred_ssl)

        return cls(
            bot_token=bot_token,
            room_id=room_id,
            owner_id=owner_id,
            database_url=database_url,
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
            db_pool_min_size=_parse_int_env("DB_POOL_MIN_SIZE", 2, minimum=1),
            db_pool_max_size=_parse_int_env("DB_POOL_MAX_SIZE", 10, minimum=1),
            db_ssl=db_ssl,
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
