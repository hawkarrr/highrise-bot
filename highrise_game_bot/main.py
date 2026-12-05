"""Application entrypoint for the Highrise Ultimate Game Bot."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# Allow launching cleanly as `python main.py` or `python highrise_game_bot/main.py`.
_ROOT_DIR = Path(__file__).resolve().parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from bot.connection import BotConnectionManager
from commands.router import CommandRouter
from config import BotConfig
from database.db import DatabaseManager
from database.migrations import ensure_firestore_initialized
from database.repositories import (
    EconomyRepository,
    GameRepository,
    ModerationLogRepository,
    ModeratorRepository,
    PlayerRepository,
    SettingsRepository,
)
from games.manager import GameManager
from systems.economy import EconomySystem
from systems.leaderboard import LeaderboardSystem
from systems.moderation import ModerationSystem
from systems.permissions import PermissionSystem
from systems.profiles import ProfileSystem
from systems.superman import SupermanSystem
from utils.logger import get_logger, setup_logging
from utils.messages import send_room_chat


@dataclass
class AppContext:
    """Shared dependency container accessed by event handlers, commands, and games."""

    config: BotConfig
    db: Any
    player_repo: PlayerRepository
    moderator_repo: ModeratorRepository
    economy_repo: EconomyRepository
    game_repo: GameRepository
    mod_log_repo: ModerationLogRepository
    settings_repo: SettingsRepository
    permissions: PermissionSystem
    moderation: ModerationSystem
    superman: SupermanSystem
    economy: EconomySystem
    profiles: ProfileSystem
    leaderboard: LeaderboardSystem
    game_manager: GameManager
    router: CommandRouter
    highrise_client: Any | None = None
    webapi_client: Any | None = None
    bot_id: str | None = None
    task_group: Any | None = None
    shutdown_callback: Callable[[str], None] | None = None

    def bind_runtime(
        self,
        *,
        highrise_client: Any,
        webapi_client: Any,
        bot_id: str,
    ) -> None:
        """Bind active Highrise SDK clients for the current websocket session."""
        self.highrise_client = highrise_client
        self.webapi_client = webapi_client
        self.bot_id = bot_id

        async def _broadcast_room_chat(message: str) -> None:
            if self.highrise_client is not None:
                await send_room_chat(self.highrise_client, message)

        self.game_manager.set_broadcaster(_broadcast_room_chat)


def build_app_context(
    config: BotConfig,
    db: Any,
    *,
    player_repo: Any | None = None,
    moderator_repo: Any | None = None,
    economy_repo: Any | None = None,
    game_repo: Any | None = None,
    mod_log_repo: Any | None = None,
    settings_repo: Any | None = None,
) -> AppContext:
    """Wire Firestore repositories, domain systems, game engine, and command router."""
    p_repo = player_repo or PlayerRepository(db, starting_coins=config.starting_coins)
    m_repo = moderator_repo or ModeratorRepository(db)
    e_repo = economy_repo or EconomyRepository(db)
    g_repo = game_repo or GameRepository(db)
    ml_repo = mod_log_repo or ModerationLogRepository(db)
    s_repo = settings_repo or SettingsRepository(db)

    permissions = PermissionSystem(
        owner_id=config.owner_id,
        moderator_repo=m_repo,
        player_repo=p_repo,
    )
    moderation = ModerationSystem(
        permissions=permissions,
        mod_log_repo=ml_repo,
        default_mute_seconds=config.default_mute_seconds,
        kickall_confirm_window_seconds=config.kickall_confirm_window_seconds,
    )
    superman = SupermanSystem(
        permissions=permissions,
        settings_repo=s_repo,
        cooldown_seconds=config.superman_cooldown_seconds,
    )
    economy = EconomySystem(
        config=config,
        permissions=permissions,
        player_repo=p_repo,
        economy_repo=e_repo,
    )
    profiles = ProfileSystem(p_repo)
    leaderboard = LeaderboardSystem(player_repo=p_repo, game_repo=g_repo)
    game_manager = GameManager(
        config=config,
        player_repo=p_repo,
        game_repo=g_repo,
        economy=economy,
    )

    ctx = AppContext(
        config=config,
        db=db,
        player_repo=p_repo,
        moderator_repo=m_repo,
        economy_repo=e_repo,
        game_repo=g_repo,
        mod_log_repo=ml_repo,
        settings_repo=s_repo,
        permissions=permissions,
        moderation=moderation,
        superman=superman,
        economy=economy,
        profiles=profiles,
        leaderboard=leaderboard,
        game_manager=game_manager,
        router=None,  # type: ignore[arg-type]
    )
    ctx.router = CommandRouter(ctx)
    return ctx


async def run_bot() -> None:
    """Load config, initialize Firebase Cloud Firestore, acquire lock, and supervise bot loop."""
    config = BotConfig.from_env(require_runtime_secrets=True)
    setup_logging(
        level=config.log_level,
        secrets=config.extract_secret_values(),
    )
    logger = get_logger("main")
    logger.info(
        "Starting Highrise Ultimate Game Bot (room_id=%s, owner_id=%s, db=%s).",
        config.room_id,
        config.owner_id,
        config.redacted_firebase_target,
    )

    db = DatabaseManager(config)
    await db.connect()

    try:
        if config.instance_lock_enabled:
            acquired = await db.acquire_instance_lock()
            if not acquired:
                raise RuntimeError(
                    "Another bot instance already holds the Firestore singleton lock "
                    f"for room_id={config.room_id}. Aborting duplicate startup."
                )

        await ensure_firestore_initialized(db)
        ctx = build_app_context(config, db)
        connection_manager = BotConnectionManager(config, ctx)
        ctx.shutdown_callback = connection_manager.request_shutdown

        loop = asyncio.get_running_loop()
        connection_manager.install_signal_handlers(loop)

        await connection_manager.run_forever()
    finally:
        await db.release_instance_lock()
        await db.close()
        logger.info("Shutdown complete.")


def main() -> int:
    """Synchronous process entrypoint."""
    try:
        asyncio.run(run_bot())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger = get_logger("main")
        logger.critical("Fatal startup/runtime error: %s", exc, exc_info=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
