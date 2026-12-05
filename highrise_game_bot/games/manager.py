"""Reusable multiplayer game engine managing lifecycles, lobbies, rewards, and cleanup."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any, Awaitable, Callable

from config import BotConfig
from database.repositories import GameRepository, PlayerRepository
from systems.economy import EconomySystem
from utils.logger import get_logger

logger = get_logger(__name__)


class GameState(str, Enum):
    IDLE = "idle"
    LOBBY = "lobby"
    ACTIVE = "active"
    ENDED = "ended"


class BaseGame(ABC):
    """Abstract base class implemented by independent game modules."""

    game_type: str = "base"
    display_name: str = "Game"
    min_players: int = 1
    max_players: int = 30

    def __init__(self, manager: "GameManager") -> None:
        self.manager = manager
        self.game_id: str = uuid.uuid4().hex[:12]
        self.state: GameState = GameState.LOBBY
        self.players: dict[str, str] = {}
        self.scores: dict[str, int] = {}

    @abstractmethod
    async def on_lobby_open(self) -> str:
        """Return announcement shown when lobby opens."""

    @abstractmethod
    async def start_active_phase(self) -> None:
        """Transition from lobby into active gameplay."""

    @abstractmethod
    async def cleanup(self) -> None:
        """Cancel internal timers and release state cleanly."""

    async def on_player_left_active(self, user_id: str, username: str) -> None:
        """Optional hook for games that react when an active player leaves."""
        _ = (user_id, username)


class GameManager:
    """
    Coordinates active game instances, lobby timers, persistence, and Coin rewards.

    Prevents conflicting games from running simultaneously.
    """

    def __init__(
        self,
        *,
        config: BotConfig,
        player_repo: PlayerRepository,
        game_repo: GameRepository,
        economy: EconomySystem,
    ) -> None:
        self.config = config
        self.player_repo = player_repo
        self.game_repo = game_repo
        self.economy = economy
        self._active_game: BaseGame | None = None
        self._lobby_task: asyncio.Task[Any] | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._broadcaster: Callable[[str], Awaitable[Any]] | None = None
        self._lock = asyncio.Lock()

        # Standalone Truth/Dare anti-repeat deck & per-user direct challenges
        self._standalone_truth_bag: list[str] = []
        self._standalone_dare_bag: list[str] = []
        self._personal_challenges: dict[str, str] = {}

    @property
    def active_game(self) -> BaseGame | None:
        return self._active_game

    def set_broadcaster(self, broadcaster: Callable[[str], Awaitable[Any]]) -> None:
        self._broadcaster = broadcaster

    async def broadcast(self, message: str) -> None:
        if not message or self._broadcaster is None:
            return
        try:
            await self._broadcaster(message)
        except Exception as exc:
            logger.warning("Game broadcast failed: %s", exc)

    def schedule_task(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        """Track scheduled game tasks so stop/shutdown cleanly cancels them."""
        task = asyncio.create_task(self._run_guarded(coro))
        self._background_tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(done_task)
            if inspect.iscoroutine(coro) and inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                coro.close()

        task.add_done_callback(_on_done)
        return task

    async def _run_guarded(self, coro: Awaitable[Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Game background task error: %s", exc)
            await self.force_stop("Game ended unexpectedly due to an internal error.")

    def _build_game(self, game_name: str) -> BaseGame | None:
        from games.challenges import ChallengeGame
        from games.elimination import EliminationGame
        from games.guessing import NumberGuessingGame
        from games.quiz import QuizGame
        from games.truth_dare import TruthOrDareGame

        normalized = game_name.strip().lower()
        if normalized == "quiz":
            return QuizGame(self)
        if normalized == "truth":
            return TruthOrDareGame(self, mode="truth")
        if normalized == "dare":
            return TruthOrDareGame(self, mode="dare")
        if normalized == "elimination":
            return EliminationGame(self)
        if normalized in {"guess", "guessing"}:
            return NumberGuessingGame(self)
        if normalized in {"challenge", "challenges"}:
            return ChallengeGame(self)
        return None

    async def start_game(
        self,
        *,
        game_name: str,
        started_by_id: str,
        started_by_username: str,
    ) -> tuple[bool, str]:
        """Start a new game lobby if no other game is currently active."""
        async with self._lock:
            if self._active_game is not None and self._active_game.state != GameState.ENDED:
                return False, (
                    f"{self._active_game.display_name} is already running ({self._active_game.state.value}). "
                    "Use 'stop' before starting another game."
                )

            game = self._build_game(game_name)
            if game is None:
                return False, (
                    f"Unknown game '{game_name}'. Available: quiz, truth, dare, elimination, guessing, challenge."
                )

            self._active_game = game
            await self.game_repo.create_game(
                game_id=game.game_id,
                game_type=game.game_type,
                started_by=started_by_id,
                status=GameState.LOBBY.value,
                metadata={"started_by_username": started_by_username},
            )
            lobby_msg = await game.on_lobby_open()
            self._lobby_task = self.schedule_task(self._lobby_countdown(game.game_id))
            logger.info(
                "Game %s (%s) opened by %s (%s).",
                game.game_type,
                game.game_id,
                started_by_username,
                started_by_id,
            )
            return True, lobby_msg

    async def _lobby_countdown(self, game_id: str) -> None:
        await asyncio.sleep(self.config.lobby_join_seconds)
        game = self._active_game
        if game is None or game.game_id != game_id or game.state != GameState.LOBBY:
            return
        await game.start_active_phase()

    async def start_now(self) -> tuple[bool, str]:
        """Skip lobby countdown and start the pending game immediately."""
        game = self._active_game
        if game is None or game.state == GameState.ENDED:
            return False, "No game is currently open to start."
        if game.state == GameState.ACTIVE:
            return False, f"{game.display_name} is already in progress."
        if len(game.players) < game.min_players:
            return False, (
                f"Cannot start {game.display_name} yet: need at least {game.min_players} "
                f"player(s) (currently {len(game.players)})."
            )

        if self._lobby_task and not self._lobby_task.done():
            self._lobby_task.cancel()
        self._lobby_task = None
        await game.start_active_phase()
        return True, f"Started {game.display_name} immediately!"

    async def stop_game(self) -> tuple[bool, str]:
        """Stop the current active or lobby game cleanly."""
        if self._active_game is None or self._active_game.state == GameState.ENDED:
            return False, "No game is currently running."
        name = self._active_game.display_name
        await self.force_stop(f"{name} was stopped by the owner.")
        return True, f"Stopped {name}."

    async def force_stop(self, reason: str = "") -> None:
        """Terminate active game, cancel timers, and update game_history."""
        game = self._active_game
        if game is None:
            return
        self._active_game = None
        if self._lobby_task and not self._lobby_task.done():
            self._lobby_task.cancel()
        self._lobby_task = None

        prev_state = game.state
        game.state = GameState.ENDED
        await game.cleanup()
        if prev_state != GameState.ENDED:
            await self.game_repo.finish_game(
                game.game_id,
                status="cancelled",
                player_count=len(game.players),
            )
            if reason:
                await self.broadcast(reason)

    async def join_player(self, user_id: str, username: str) -> str:
        game = self._active_game
        if game is None or game.state == GameState.ENDED:
            return "No game is currently open. Wait for the owner to start one!"
        if game.state != GameState.LOBBY:
            return f"{game.display_name} has already started. Wait for the next round!"
        if user_id in game.players:
            return f"{username}, you are already in {game.display_name}!"
        if len(game.players) >= game.max_players:
            return f"{game.display_name} is full (max {game.max_players} players)."

        await self.player_repo.ensure_player(user_id, username)
        game.players[user_id] = username
        game.scores.setdefault(user_id, 0)
        await self.game_repo.add_player(game.game_id, user_id, username)
        return f"{username} joined {game.display_name}! ({len(game.players)}/{game.max_players} players)"

    async def leave_player(self, user_id: str, username: str) -> str:
        game = self._active_game
        if game is None or game.state == GameState.ENDED or user_id not in game.players:
            return f"{username}, you are not currently in a game."

        game.players.pop(user_id, None)
        game.scores.pop(user_id, None)
        if game.state == GameState.LOBBY:
            await self.game_repo.remove_player(game.game_id, user_id)
            return f"{username} left the {game.display_name} lobby."

        await game.on_player_left_active(user_id, username)
        return f"{username} left {game.display_name}."

    async def handle_user_leave(self, user_id: str, username: str) -> None:
        game = self._active_game
        if game is None or user_id not in game.players:
            return
        await self.leave_player(user_id, username)

    async def cancel_due_to_low_players(self, game_id: str, message: str) -> None:
        if self._active_game is None or self._active_game.game_id != game_id:
            return
        await self.force_stop(message)

    async def finish_with_winner(
        self,
        *,
        game_id: str,
        winner_id: str,
        winner_username: str,
        reward_amount: int,
        announcement: str,
    ) -> None:
        game = self._active_game
        if game is None or game.game_id != game_id or game.state == GameState.ENDED:
            return

        self._active_game = None
        if self._lobby_task and not self._lobby_task.done():
            self._lobby_task.cancel()
        self._lobby_task = None

        game.state = GameState.ENDED
        await game.cleanup()

        for uid in list(game.players.keys()):
            if uid == winner_id:
                await self.player_repo.record_game_outcome(uid, won=True)
                await self.game_repo.update_player_result(
                    game_id, uid, outcome="win", rewarded=(reward_amount > 0)
                )
            else:
                await self.player_repo.record_game_outcome(uid, lost=True)
                await self.game_repo.update_player_result(
                    game_id, uid, outcome="loss", rewarded=False
                )

        if reward_amount > 0:
            await self.economy.award_game_reward(
                user_id=winner_id,
                username=winner_username,
                amount=reward_amount,
                game_type=game.game_type,
                reference_id=f"game:{game_id}:{winner_id}",
            )

        await self.game_repo.finish_game(
            game_id,
            status="completed",
            winner_id=winner_id,
            winner_username=winner_username,
            reward_amount=reward_amount,
            player_count=len(game.players),
        )
        await self.broadcast(announcement)

    async def finish_without_winner(
        self,
        game_id: str,
        announcement: str,
        *,
        mark_completed: bool = False,
    ) -> None:
        game = self._active_game
        if game is None or game.game_id != game_id or game.state == GameState.ENDED:
            return

        self._active_game = None
        if self._lobby_task and not self._lobby_task.done():
            self._lobby_task.cancel()
        self._lobby_task = None

        game.state = GameState.ENDED
        await game.cleanup()

        if mark_completed:
            for uid in list(game.players.keys()):
                await self.player_repo.record_game_outcome(uid, lost=True)
                await self.game_repo.update_player_result(game_id, uid, outcome="draw")

        await self.game_repo.finish_game(
            game_id,
            status="completed" if mark_completed else "cancelled",
            player_count=len(game.players),
        )
        await self.broadcast(announcement)

    def draw_truth(self) -> str:
        from games.truth_dare import TRUTH_QUESTIONS
        import random

        if not self._standalone_truth_bag:
            self._standalone_truth_bag = list(TRUTH_QUESTIONS)
            random.shuffle(self._standalone_truth_bag)
        return self._standalone_truth_bag.pop()

    def draw_dare(self) -> str:
        from games.truth_dare import DARE_CHALLENGES
        import random

        if not self._standalone_dare_bag:
            self._standalone_dare_bag = list(DARE_CHALLENGES)
            random.shuffle(self._standalone_dare_bag)
        return self._standalone_dare_bag.pop()

    def assign_personal_challenge(self, user_id: str) -> str:
        from games.challenges import CHALLENGES_BANK
        import random

        task = random.choice(CHALLENGES_BANK)
        self._personal_challenges[user_id] = task
        return task

    async def complete_challenge(self, target_user_id: str, target_username: str) -> tuple[bool, str]:
        """Complete either the hosted ChallengeGame or a player's assigned personal challenge."""
        from games.challenges import ChallengeGame

        if isinstance(self._active_game, ChallengeGame) and self._active_game.state == GameState.ACTIVE:
            ok, msg = await self._active_game.complete_for_player(target_user_id)
            if ok:
                return True, msg or f"Challenge verified for {target_username}."
            # Fall through if target had a personal challenge instead.
            if target_user_id not in self._personal_challenges:
                return False, msg

        personal = self._personal_challenges.pop(target_user_id, None)
        if personal is None:
            return False, f"{target_username} does not have an active challenge."

        reward = self.config.challenge_reward_coins
        await self.player_repo.record_game_outcome(target_user_id, challenge_completed=True)
        if reward > 0:
            await self.economy.award_game_reward(
                user_id=target_user_id,
                username=target_username,
                amount=reward,
                game_type="challenge",
                reference_id=f"challenge:{target_user_id}:{uuid.uuid4().hex[:8]}",
            )
        return True, f"Challenge completed by {target_username}! Awarded {reward} Coins."
