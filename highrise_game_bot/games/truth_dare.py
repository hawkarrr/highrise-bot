"""Truth or Dare question bank and hosted round game implementation."""

from __future__ import annotations

import asyncio
import random
from typing import Any

from games.manager import BaseGame, GameState

TRUTH_QUESTIONS: tuple[str, ...] = (
    "What is the funniest thing that ever happened to you in Highrise?",
    "If you could teleport anywhere in the world right now, where would you go?",
    "What is a hidden talent most people in this room do not know about?",
    "What is the last song you listened to on repeat?",
    "Have you ever laughed at the worst possible moment? What happened?",
    "Which emoji do you overuse the most in chat?",
    "What is one goal you want to achieve before the year ends?",
    "Who in this room has the best outfit style right now?",
    "What is a movie or show you can rewatch forever?",
    "What was your very first impression of this room?",
    "What is your most embarrassing typo in a chat message?",
    "If you had to eat only one meal for a week, what would it be?",
    "What is the bravest thing you have ever done?",
    "Have you ever stayed up way too late playing games online?",
    "What is one skill you wish you could learn overnight?",
)

DARE_CHALLENGES: tuple[str, ...] = (
    "Do three different emotes in a row right now!",
    "Compliment the player standing closest to you in room chat.",
    "Talk using only questions for the next 30 seconds!",
    "Send a wave or heart reaction to two people in the room.",
    "Describe your current avatar outfit in exactly 4 words.",
    "Type a mini 5-word poem about coins in the chat.",
    "Spin around or move to the opposite corner of the room!",
    "Share your favorite snack using only 3 emojis.",
    "Say something super positive to hype up the whole room!",
    "Use 'clap' reaction on the last person who spoke before you.",
    "Make up a funny bot slogan right now in chat.",
    "Challenge someone else in the room to guess a number 1-10!",
)


class PromptDeck:
    """Draws non-repeating random prompts until exhausted, then reshuffles."""

    def __init__(self, items: tuple[str, ...]) -> None:
        self._items = list(items)
        self._bag: list[str] = []

    def draw(self) -> str:
        if not self._bag:
            self._bag = list(self._items)
            random.shuffle(self._bag)
        return self._bag.pop()


class TruthOrDareGame(BaseGame):
    """Hosted Truth or Dare multiplayer round game with anti-repeat selection."""

    game_type = "truth_dare"
    display_name = "Truth or Dare"
    min_players = 2
    max_players = 20

    def __init__(self, manager: Any, mode: str = "truth") -> None:
        super().__init__(manager)
        self._default_mode = mode if mode in {"truth", "dare"} else "truth"
        self._truth_deck = PromptDeck(TRUTH_QUESTIONS)
        self._dare_deck = PromptDeck(DARE_CHALLENGES)
        self._recent_picked: list[str] = []
        self._selected_user_id: str | None = None
        self._selected_username: str | None = None
        self._round_number = 0
        self._round_task: asyncio.Task[Any] | None = None

    def get_standalone_truth(self) -> str:
        return self._truth_deck.draw()

    def get_standalone_dare(self) -> str:
        return self._dare_deck.draw()

    async def on_lobby_open(self) -> str:
        label = "Truth" if self._default_mode == "truth" else "Dare"
        return (
            f"{label} Game lobby opened! Type 'join' to enter "
            f"(starts in {self.manager.config.lobby_join_seconds}s or when owner types 'startnow')."
        )

    async def start_active_phase(self) -> None:
        if len(self.players) < self.min_players:
            await self.manager.cancel_due_to_low_players(
                self.game_id,
                f"{self.display_name} cancelled: at least {self.min_players} players are required.",
            )
            return

        self.state = GameState.ACTIVE
        await self._advance_round()

    async def _advance_round(self) -> None:
        if self.state != GameState.ACTIVE:
            return
        if len(self.players) < self.min_players:
            await self.manager.finish_without_winner(
                self.game_id,
                f"{self.display_name} ended because fewer than {self.min_players} players remain.",
            )
            return

        self._round_number += 1
        candidates = [uid for uid in self.players if uid not in self._recent_picked]
        if not candidates:
            self._recent_picked.clear()
            candidates = list(self.players.keys())

        picked_id = random.choice(candidates)
        self._recent_picked.append(picked_id)
        if len(self._recent_picked) >= len(self.players):
            self._recent_picked = [picked_id]

        self._selected_user_id = picked_id
        self._selected_username = self.players[picked_id]
        prompt_text = (
            self._truth_deck.draw() if self._default_mode == "truth" else self._dare_deck.draw()
        )
        tag = "TRUTH" if self._default_mode == "truth" else "DARE"

        await self.manager.broadcast(
            f"[{tag} Round {self._round_number}] Selected: {self._selected_username}\n"
            f"{prompt_text}\n"
            f"Type 'truth' or 'dare' to draw a bonus prompt, or complete within {self.manager.config.truth_dare_round_seconds}s!"
        )
        self._round_task = self.manager.schedule_task(self._round_timer(self._round_number))

    async def _round_timer(self, round_num: int) -> None:
        await asyncio.sleep(self.manager.config.truth_dare_round_seconds)
        if self.state != GameState.ACTIVE or self._round_number != round_num:
            return
        reward = self.manager.config.truth_dare_reward_coins
        if self._selected_user_id and self._selected_username and reward > 0:
            awarded, _p, _tx = await self.manager.economy.award_game_reward(
                user_id=self._selected_user_id,
                username=self._selected_username,
                amount=reward,
                game_type=f"{self._default_mode}_round",
                reference_id=f"td:{self.game_id}:{round_num}:{self._selected_user_id}",
            )
            if awarded:
                await self.manager.broadcast(
                    f"Round {round_num} complete! {self._selected_username} earned {reward} Coins."
                )
        if self._round_number >= 3:
            await self.manager.finish_without_winner(
                self.game_id,
                f"{self.display_name} session complete! Thanks for playing.",
                mark_completed=True,
            )
            return
        await self._advance_round()

    async def cleanup(self) -> None:
        if self._round_task and not self._round_task.done():
            self._round_task.cancel()
        self._round_task = None
