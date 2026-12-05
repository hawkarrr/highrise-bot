"""Managed connection supervisor with backoff, signal handling, and graceful shutdown."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from pathlib import Path
from typing import Any

from highrise.__main__ import bot_runner

from bot.events import HighriseGameBot
from config import BotConfig
from utils.logger import get_logger

logger = get_logger(__name__)


class SingleInstanceFileLock:
    """Best-effort local process lock file complementing PostgreSQL advisory locking."""

    def __init__(self, lock_path: Path) -> None:
        self._path = lock_path
        self._fd: int | None = None

    def acquire(self) -> bool:
        try:
            self._fd = os.open(str(self._path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self._fd, str(os.getpid()).encode("ascii"))
            return True
        except FileExistsError:
            # Check if stale PID
            try:
                raw_pid = self._path.read_text(encoding="utf-8").strip()
                if raw_pid.isdigit() and not _pid_is_running(int(raw_pid)):
                    self._path.unlink(missing_ok=True)
                    self._fd = os.open(str(self._path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(self._fd, str(os.getpid()).encode("ascii"))
                    return True
            except Exception:
                pass
            return False
        except OSError:
            # Never block startup if filesystem does not allow lock creation.
            return True

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            pass


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class BotConnectionManager:
    """Supervises the Highrise SDK connection loop with backoff and graceful shutdown."""

    def __init__(self, config: BotConfig, context: Any) -> None:
        self._config = config
        self._context = context
        self._shutdown_event = asyncio.Event()
        self._runner_task: asyncio.Task[Any] | None = None
        self._file_lock = SingleInstanceFileLock(
            Path(__file__).resolve().parent.parent / f".bot_{config.room_id or 'default'}.lock"
        )

    @property
    def shutdown_event(self) -> asyncio.Event:
        return self._shutdown_event

    def request_shutdown(self, reason: str = "Shutdown requested") -> None:
        """Signal the supervisor to cleanly stop active games and disconnect."""
        if not self._shutdown_event.is_set():
            logger.info("Initiating graceful shutdown: %s", reason)
            self._shutdown_event.set()
            if self._runner_task and not self._runner_task.done():
                self._runner_task.cancel()

    def install_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Register cross-platform SIGINT and SIGTERM handlers."""
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(
                    sig, lambda s=sig_name: self.request_shutdown(f"Signal {s}")
                )
            except NotImplementedError:
                # Windows ProactorEventLoop does not support add_signal_handler.
                signal.signal(
                    sig,
                    lambda _signum, _frame, s=sig_name: loop.call_soon_threadsafe(
                        self.request_shutdown, f"Signal {s}"
                    ),
                )

    async def run_forever(self) -> None:
        """Maintain connection to Highrise with exponential backoff until shutdown."""
        if self._config.instance_lock_enabled and not self._file_lock.acquire():
            raise RuntimeError(
                "Another local bot instance lock is already active for this room."
            )

        delay = self._config.reconnect_initial_delay
        try:
            while not self._shutdown_event.is_set():
                bot = HighriseGameBot(self._context)
                started_at = time.monotonic()
                logger.info(
                    "Connecting to Highrise room_id=%s...",
                    self._config.room_id,
                )
                self._runner_task = asyncio.create_task(
                    bot_runner(bot, self._config.room_id, self._config.bot_token)
                )
                shutdown_wait = asyncio.create_task(self._shutdown_event.wait())

                try:
                    done, pending = await asyncio.wait(
                        {self._runner_task, shutdown_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass

                    if self._shutdown_event.is_set():
                        break

                    if self._runner_task in done:
                        exc = self._runner_task.exception()
                        if exc is not None:
                            logger.error(
                                "Highrise connection terminated with error: %s",
                                exc,
                                exc_info=exc,
                            )
                        else:
                            logger.warning(
                                "Highrise bot_runner exited unexpectedly; scheduling reconnect."
                            )
                except asyncio.CancelledError:
                    if self._shutdown_event.is_set():
                        break
                    raise

                uptime = time.monotonic() - started_at
                if uptime >= 30.0:
                    delay = self._config.reconnect_initial_delay

                logger.info("Reconnecting in %.1f seconds...", delay)
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    delay = min(delay * 2.0, self._config.reconnect_max_delay)
        finally:
            await self._cleanup_on_exit()

    async def _cleanup_on_exit(self) -> None:
        try:
            await self._context.game_manager.force_stop("Bot shutting down.")
        except Exception as exc:
            logger.warning("Error stopping active game during shutdown: %s", exc)
        self._file_lock.release()
        logger.info("Bot connection supervisor stopped cleanly.")
