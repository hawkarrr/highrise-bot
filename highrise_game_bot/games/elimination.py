"""Multiplayer Elimination game with timed rounds and final survivor payout."""

from __future__ import annotations

import asyncio
import random
from typing import Any

from games.manager import BaseGame, GameState


class EliminationGame(BaseGame):
    """Eliminates one random survivor each round until one winner remains."""

    game_type = "elimination"
    display_name = "Elimination"
    min_players = 2
    max_players = 40

    def __init__(self, manager: Any) -> None:
        super().__init__(manager)
        self._alive: list[str] = []
        self._round = 0
        self._loop_task: asyncio.Task[Any] | None = None

    async def on_lobby_open(self) -> str:
        return (
            f"Elimination lobby opened! Type 'join' to enter "
            f"(min {self.min_players} players, starts in {self.manager.config.lobby_join_seconds}s or 'startnow'). "
            f"Last survivor wins {self.manager.config.elimination_reward_coins} Coins!"
        )

    async def start_active_phase(self) -> None:
        if len(self.players) < self.min_players:
            await self.manager.cancel_due_to_low_players(
                self.game_id,
                f"Elimination cancelled: need at least {self.min_players} players.",
            )
            return

        self.state = GameState.ACTIVE
        self._alive = list(self.players.keys())
        await self.manager.broadcast(
            f"Elimination started with {len(self._alive)} players! "
            f"One player is eliminated every {self.manager.config.elimination_round_seconds}s..."
        )
        self._loop_task = self.manager.schedule_task(self._run_rounds())

    async def on_player_left_active(self, user_id: str, username: str) -> None:
        if user_id in self._alive:
            self._alive.remove(user_id)
            await self.manager.game_repo.update_player_result(
                self.game_id, user_id, eliminated=True, outcome="left"
            )
            if len(self._alive) == 1 and self.state == GameState.ACTIVE:
                winner_id = self._alive[0]
                winner_name = self.players.get(winner_id, "Unknown")
                await self.manager.finish_with_winner(
                    game_id=self.game_id,
                    winner_id=winner_id,
                    winner_username=winner_name,
                    reward_amount=self.manager.config.elimination_reward_coins,
                    announcement=(
                        f"{username} left! {winner_name} is the final survivor and wins "
                        f"{self.manager.config.elimination_reward_coins} Coins!"
                    ),
                )

    async def _run_rounds(self) -> None:
        while self.state == GameState.ACTIVE and len(self._alive) > 1:
            await asyncio.sleep(self.manager.config.elimination_round_seconds)
            if self.state != GameState.ACTIVE or len(self._alive) <= 1:
                return

            self._round += 1
            victim_id = random.choice(self._alive)
            self._alive.remove(victim_id)
            victim_name = self.players.get(victim_id, victim_id)
            await self.manager.game_repo.update_player_result(
                self.game_id, victim_id, eliminated=True, outcome="eliminated"
            )

            if len(self._alive) == 1:
                winner_id = self._alive[0]
                winner_name = self.players.get(winner_id, winner_id)
                await self.manager.finish_with_winner(
                    game_id=self.game_id,
                    winner_id=winner_id,
                    winner_username=winner_name,
                    reward_amount=self.manager.config.elimination_reward_coins,
                    announcement=(
                        f"Round {self._round}: {victim_name} was eliminated!\n"
                        f"WINNER: {winner_name} is the last survivor and wins "
                        f"{self.manager.config.elimination_reward_coins} Coins!"
                    ),
                )
                return

            await self.manager.broadcast(
                f"Round {self._round}: {victim_name} has been eliminated! "
                f"({len(self._alive)} survivor(s) remaining)"
            )

    async def cleanup(self) -> None:
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
        self._loop_task = None
