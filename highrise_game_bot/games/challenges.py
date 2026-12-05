"""Random player selector and player challenge tracking with completion rewards."""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from typing import Any

from games.manager import BaseGame, GameState

CHALLENGES_BANK: tuple[str, ...] = (
    "Greet 3 players in the room by username.",
    "Stand near the center of the room and perform a dance emote.",
    "Say a fun trivia fact in chat within 30 seconds.",
    "Give someone a compliment and react with heart.",
    "Rhyme two sentences about Highrise in room chat.",
    "Tell a clean one-line joke that makes the room smile.",
    "Share your favorite game mode in this room!",
    "Pick another player and wish them good luck in the next game.",
)


class RandomPlayerSelector:
    """Selects random eligible players while avoiding repeated picks when possible."""

    def __init__(self) -> None:
        self._recent_ids: list[str] = []

    def select(self, candidates: list[tuple[str, str]]) -> tuple[str, str] | None:
        """Choose (user_id, username) avoiding recent selections until exhausted."""
        if not candidates:
            return None
        fresh = [pair for pair in candidates if pair[0] not in self._recent_ids]
        if not fresh:
            # Keep only the very last picked ID excluded if pool has >= 2 players.
            last_id = self._recent_ids[-1] if self._recent_ids else None
            self._recent_ids.clear()
            fresh = [pair for pair in candidates if pair[0] != last_id] or list(candidates)

        chosen = random.choice(fresh)
        self._recent_ids.append(chosen[0])
        return chosen


@dataclass
class ActiveChallengeAssignment:
    user_id: str
    username: str
    challenge_text: str
    reward_coins: int
    completed: bool = False


class ChallengeGame(BaseGame):
    """Hosted Challenge game selecting players, assigning challenges, and tracking completion."""

    game_type = "challenge"
    display_name = "Player Challenges"
    min_players = 1
    max_players = 30

    def __init__(self, manager: Any) -> None:
        super().__init__(manager)
        self._selector = RandomPlayerSelector()
        self._active_assignment: ActiveChallengeAssignment | None = None
        self._timeout_task: asyncio.Task[Any] | None = None

    @property
    def active_assignment(self) -> ActiveChallengeAssignment | None:
        return self._active_assignment

    async def on_lobby_open(self) -> str:
        return (
            f"Challenge lobby opened! Type 'join' to enter "
            f"(starts in {self.manager.config.lobby_join_seconds}s or 'startnow'). "
            f"Completion reward: {self.manager.config.challenge_reward_coins} Coins!"
        )

    async def start_active_phase(self) -> None:
        if len(self.players) < self.min_players:
            await self.manager.cancel_due_to_low_players(
                self.game_id,
                "Challenge game cancelled: no players joined.",
            )
            return

        self.state = GameState.ACTIVE
        chosen = self._selector.select(list(self.players.items()))
        if chosen is None:
            await self.manager.cancel_due_to_low_players(self.game_id, "No eligible players.")
            return

        uid, uname = chosen
        challenge_text = random.choice(CHALLENGES_BANK)
        reward = self.manager.config.challenge_reward_coins
        self._active_assignment = ActiveChallengeAssignment(
            user_id=uid,
            username=uname,
            challenge_text=challenge_text,
            reward_coins=reward,
        )
        await self.manager.broadcast(
            f"[CHALLENGE] Selected Player: {uname}\n"
            f"Task: {challenge_text}\n"
            f"Owner can verify completion with 'complete {uname}' for {reward} Coins!"
        )
        self._timeout_task = self.manager.schedule_task(self._challenge_timeout())

    async def _challenge_timeout(self) -> None:
        await asyncio.sleep(self.manager.config.challenge_timeout_seconds)
        if self.state != GameState.ACTIVE:
            return
        if self._active_assignment and not self._active_assignment.completed:
            await self.manager.finish_without_winner(
                self.game_id,
                f"Challenge expired for {self._active_assignment.username}.",
                mark_completed=True,
            )

    async def complete_for_player(self, target_user_id: str) -> tuple[bool, str]:
        if self.state != GameState.ACTIVE or self._active_assignment is None:
            return False, "No active challenge is currently running."
        if self._active_assignment.user_id != target_user_id:
            return False, (
                f"The active challenge is assigned to {self._active_assignment.username}."
            )
        if self._active_assignment.completed:
            return False, "This challenge has already been completed."

        self._active_assignment.completed = True
        uname = self._active_assignment.username
        reward = self._active_assignment.reward_coins
        await self.manager.player_repo.record_game_outcome(
            target_user_id, challenge_completed=True
        )
        await self.manager.finish_with_winner(
            game_id=self.game_id,
            winner_id=target_user_id,
            winner_username=uname,
            reward_amount=reward,
            announcement=(
                f"Challenge completed by {uname}! Awarded {reward} Coins."
            ),
        )
        return True, ""

    async def cleanup(self) -> None:
        if self._timeout_task and not self._timeout_task.done():
            self._timeout_task.cancel()
        self._timeout_task = None
