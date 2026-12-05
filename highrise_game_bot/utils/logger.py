"""Structured logging with automatic secret/credential redaction."""

from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


class SecretRedactingFilter(logging.Filter):
    """Mask tokens, passwords, and connection strings before emitting log records."""

    _URL_PW_RE = re.compile(r"(postgres(?:ql)?://[^:\s/]+:)([^@\s]+)(@)", re.IGNORECASE)
    _TOKEN_KV_RE = re.compile(
        r"((?:token|api[_-]?token|password|secret|database_url)\s*[=:]\s*)([^\s,;]+)",
        re.IGNORECASE,
    )

    def __init__(self, extra_secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in extra_secrets if s and len(s) >= 6)

    def _redact(self, text: str) -> str:
        masked = self._URL_PW_RE.sub(r"\1****\3", text)
        masked = self._TOKEN_KV_RE.sub(r"\1****", masked)
        for secret in self._secrets:
            if secret in masked:
                masked = masked.replace(secret, "****")
        return masked

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: self._redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def setup_logging(
    level: str = "INFO",
    secrets: tuple[str, ...] = (),
    log_dir: Path | None = None,
) -> logging.Logger:
    """Configure root logger for stdout (Render) and optional rotating file logging."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    # Reset existing handlers cleanly when reconfigured.
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    env_secrets = (
        os.getenv("HIGHRISE_BOT_TOKEN", ""),
        os.getenv("DATABASE_URL", ""),
    )
    redactor = SecretRedactingFilter(extra_secrets=(*secrets, *env_secrets))

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)
    root_logger.addHandler(stream_handler)

    if log_dir is not None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_dir / "bot.log",
                maxBytes=2 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            file_handler.setLevel(numeric_level)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            root_logger.addHandler(file_handler)
        except OSError:
            # Read-only or ephemeral filesystems must never crash startup.
            pass

    # Silence verbose third-party loggers slightly unless DEBUG is requested.
    if numeric_level > logging.DEBUG:
        logging.getLogger("aiohttp").setLevel(logging.WARNING)
        logging.getLogger("asyncpg").setLevel(logging.WARNING)

    return logging.getLogger("highrise_game_bot")


def get_logger(name: str) -> logging.Logger:
    """Return a module-scoped logger."""
    return logging.getLogger(name)
