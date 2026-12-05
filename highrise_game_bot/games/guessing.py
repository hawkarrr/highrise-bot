"""Number Guessing game with higher/lower hints, max attempts, and Coin rewards."""

from __future__ import annotations

import asyncio
import random
from typing import Any

from games.manager import BaseGame, GameState


class NumberGuessingGame(BaseGame):
    """Multiplayer (or solo) Number Guessing game."""

    game_type = "guessing"
    display_name = "Number Guessing"
    min_players = 1
    max_players = 30

    def __init__(self, manager: Any, low: int = 1, high: int = 100) -> None:
        super().__init__(manager)
        self._low = low
        self._high = high
        self._secret = random.randint(low, high)
        self._attempts: dict[str, int] = {}
        self._max_attempts = manager.config.guessing_max_attempts
        self._timeout_task: asyncio.Task[Any] | None = None

    @property
    def secret_number(self) -> int:
        return self._secret

    async def on_lobby_open(self) -> str:
        return (
            f"Number Guessing lobby opened! Type 'join' to enter "
            f"(starts in {self.manager.config.lobby_join_seconds}s or 'startnow'). "
            f"Reward: {self.manager.config.guessing_reward_coins} Coins!"
        )

    async def start_active_phase(self) -> None:
        if len(self.players) < self.min_players:
            await self.manager.cancel_due_to_low_players(
                self.game_id,
                "Number Guessing cancelled: no players joined.",
            )
            return
        self.state = GameState.ACTIVE
        await self.manager.broadcast(
            f"Number Guessing started! Guess a number between {self._low} and {self._high} "
            f"using 'guess <number>'. Each player has {self._max_attempts} attempts "
            f"({self.manager.config.guessing_timeout_seconds}s limit)!"
        )
        self._timeout_task = self.manager.schedule_task(self._run_timeout())

    async def _run_timeout(self) -> None:
        await asyncio.sleep(self.manager.config.guessing_timeout_seconds)
        if self.state != GameState.ACTIVE:
            return
        await self.manager.finish_without_winner(
            self.game_id,
            f"Time's up! Nobody guessed the number ({self._secret}).",
            mark_completed=True,
        )

    async def handle_guess(self, user_id: str, username: str, number: int) -> str:
        if self.state != GameState.ACTIVE:
            return "No active Number Guessing round right now."
        if user_id not in self.players:
            return f"{username}, type 'join' before guessing in the next round."
        if number < self._low or number > self._high:
            return f"{username}, please guess a number between {self._low} and {self._high}."

        used = self._attempts.get(user_id, 0)
        if used >= self._max_attempts:
            return f"{username}, you have used all {self._max_attempts} of your attempts!"

        used += 1
        self._attempts[user_id] = used
        remaining = self._max_attempts - used

        if number == self._secret:
            self.scores[user_id] = max(1, (self._max_attempts - used + 1) * 10)
            await self.manager.game_repo.update_player_result(
                self.game_id, user_id, score=self.scores[user_id]
            )
            await self.manager.finish_with_winner(
                game_id=self.game_id,
                winner_id=user_id,
                winner_username=username,
                reward_amount=self.manager.config.guessing_reward_coins,
                announcement=(
                    f"BINGO! {username} guessed {self._secret} in {used} attempt(s) "
                    f"and won {self.manager.config.guessing_reward_coins} Coins!"
                ),
            )
            return ""

        hint = "HIGHER" if number < self._secret else "LOWER"
        if remaining == 0:
            # Check if every participant exhausted attempts
            all_exhausted = all(
                self._attempts.get(uid, 0) >= self._max_attempts for uid in self.players
            )
            if all_exhausted:
                await self.manager.finish_without_winner(
                    self.game_id,
                    f"All players are out of attempts! The secret number was {self._secret}.",
                    mark_completed=True,
                )
                return ""
            return f"{username}: {number} is too {'low' if hint == 'HIGHER' else 'high'}. 0 attempts left!"

        return f"{username}: Go {hint}! ({remaining} attempt(s) left)"

    async def cleanup(self) -> None:
        if self._timeout_task and not self._timeout_task.done():
            self._timeout_task.cancel()
        self._timeout_task = None
