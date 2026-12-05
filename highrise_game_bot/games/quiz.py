"""Multiple-choice Quiz game with timers, scoring, winner selection, and Coin rewards."""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from typing import Any

from games.manager import BaseGame, GameState


@dataclass(frozen=True)
class QuizQuestion:
    prompt: str
    options: tuple[str, str, str, str]
    correct_letter: str  # "A" | "B" | "C" | "D"


QUIZ_QUESTIONS: tuple[QuizQuestion, ...] = (
    QuizQuestion(
        prompt="Which planet is known as the Red Planet?",
        options=("Venus", "Mars", "Jupiter", "Mercury"),
        correct_letter="B",
    ),
    QuizQuestion(
        prompt="What is the largest planet in our Solar System?",
        options=("Saturn", "Neptune", "Jupiter", "Uranus"),
        correct_letter="C",
    ),
    QuizQuestion(
        prompt="How many minutes does sunlight roughly take to reach Earth?",
        options=("2 minutes", "8 minutes", "24 minutes", "60 minutes"),
        correct_letter="B",
    ),
    QuizQuestion(
        prompt="Which gas makes up about 78% of Earth's atmosphere?",
        options=("Oxygen", "Carbon Dioxide", "Nitrogen", "Argon"),
        correct_letter="C",
    ),
    QuizQuestion(
        prompt="Which ocean is the largest on Earth?",
        options=("Atlantic Ocean", "Indian Ocean", "Arctic Ocean", "Pacific Ocean"),
        correct_letter="D",
    ),
    QuizQuestion(
        prompt="What is the chemical symbol for Gold?",
        options=("Gd", "Ag", "Au", "Go"),
        correct_letter="C",
    ),
    QuizQuestion(
        prompt="Which moon of Saturn has lakes of liquid methane?",
        options=("Europa", "Titan", "Io", "Phobos"),
        correct_letter="B",
    ),
    QuizQuestion(
        prompt="How many continents are there on Earth?",
        options=("5", "6", "7", "8"),
        correct_letter="C",
    ),
    QuizQuestion(
        prompt="What is the fastest land animal?",
        options=("Lion", "Cheetah", "Gazelle", "Greyhound"),
        correct_letter="B",
    ),
    QuizQuestion(
        prompt="Which planet has the most prominent icy ring system?",
        options=("Saturn", "Mercury", "Mars", "Venus"),
        correct_letter="A",
    ),
    QuizQuestion(
        prompt="What instrument is used to measure atmospheric pressure?",
        options=("Thermometer", "Barometer", "Anemometer", "Hygrometer"),
        correct_letter="B",
    ),
    QuizQuestion(
        prompt="Which programming language powers this Highrise bot?",
        options=("Ruby", "Go", "Python", "Rust"),
        correct_letter="C",
    ),
)


class QuizGame(BaseGame):
    """Timed multiple-choice Quiz game."""

    game_type = "quiz"
    display_name = "Quiz"
    min_players = 1
    max_players = 30

    def __init__(self, manager: Any) -> None:
        super().__init__(manager)
        total = min(manager.config.quiz_questions_per_game, len(QUIZ_QUESTIONS))
        self._questions = random.sample(QUIZ_QUESTIONS, total)
        self._current_index = -1
        self._answered_current: set[str] = set()
        self._first_correct_claimed = False
        self._round_task: asyncio.Task[Any] | None = None

    async def on_lobby_open(self) -> str:
        return (
            f"Quiz lobby opened! Type 'join' to participate "
            f"(starts in {self.manager.config.lobby_join_seconds}s or 'startnow'). "
            f"Winner earns {self.manager.config.quiz_reward_coins} Coins!"
        )

    async def start_active_phase(self) -> None:
        if len(self.players) < self.min_players:
            await self.manager.cancel_due_to_low_players(
                self.game_id,
                "Quiz cancelled: no players joined.",
            )
            return
        self.state = GameState.ACTIVE
        await self._ask_next_question()

    async def _ask_next_question(self) -> None:
        if self.state != GameState.ACTIVE:
            return
        self._current_index += 1
        if self._current_index >= len(self._questions):
            await self._finish_quiz()
            return

        self._answered_current.clear()
        self._first_correct_claimed = False
        q = self._questions[self._current_index]
        msg = (
            f"[Quiz Q{self._current_index + 1}/{len(self._questions)}] {q.prompt}\n"
            f"A) {q.options[0]} | B) {q.options[1]}\n"
            f"C) {q.options[2]} | D) {q.options[3]}\n"
            f"Type: answer <A/B/C/D or word> ({self.manager.config.quiz_question_seconds}s)"
        )
        await self.manager.broadcast(msg)
        self._round_task = self.manager.schedule_task(
            self._question_timeout(self._current_index)
        )

    async def _question_timeout(self, q_idx: int) -> None:
        await asyncio.sleep(self.manager.config.quiz_question_seconds)
        if self.state != GameState.ACTIVE or self._current_index != q_idx:
            return
        q = self._questions[q_idx]
        correct_text = q.options["ABCD".index(q.correct_letter)]
        await self.manager.broadcast(
            f"Time's up! Correct answer: {q.correct_letter}) {correct_text}."
        )
        await self._ask_next_question()

    async def handle_answer(
        self, user_id: str, username: str, raw_answer: str
    ) -> str:
        if self.state != GameState.ACTIVE:
            return "The quiz is not accepting answers right now."
        if user_id not in self.players:
            return f"{username}, type 'join' first or join the next round."
        if self._current_index < 0 or self._current_index >= len(self._questions):
            return "No active question right now."
        if user_id in self._answered_current:
            return f"{username}, you already submitted an answer for this question."

        self._answered_current.add(user_id)
        q = self._questions[self._current_index]
        cleaned = raw_answer.strip()
        if not cleaned:
            return "Please provide an answer (example: answer B)."

        correct_idx = "ABCD".index(q.correct_letter)
        correct_text = q.options[correct_idx]
        norm = cleaned.lower()

        is_correct = (
            norm == q.correct_letter.lower()
            or norm == correct_text.lower()
            or norm == f"{q.correct_letter.lower()})"
        )

        if is_correct:
            points = 15 if not self._first_correct_claimed else 10
            self._first_correct_claimed = True
            self.scores[user_id] = self.scores.get(user_id, 0) + points
            await self.manager.game_repo.update_player_result(
                self.game_id, user_id, score=self.scores[user_id]
            )
            return f"Correct, {username}! +{points} pts (Total: {self.scores[user_id]})."

        return f"Wrong answer, {username}!"

    async def _finish_quiz(self) -> None:
        if self.state != GameState.ACTIVE:
            return
        if not self.scores or max(self.scores.values()) <= 0:
            await self.manager.finish_without_winner(
                self.game_id,
                "Quiz ended! Nobody scored any points this time.",
                mark_completed=True,
            )
            return

        ranked = sorted(self.scores.items(), key=lambda item: item[1], reverse=True)
        winner_id, top_score = ranked[0]
        winner_name = self.players.get(winner_id, "Unknown")
        board = " | ".join(
            f"{self.players.get(uid, uid)}: {pts}" for uid, pts in ranked[:5]
        )
        await self.manager.finish_with_winner(
            game_id=self.game_id,
            winner_id=winner_id,
            winner_username=winner_name,
            reward_amount=self.manager.config.quiz_reward_coins,
            announcement=(
                f"Quiz Complete! Winner: {winner_name} with {top_score} pts "
                f"(+{self.manager.config.quiz_reward_coins} Coins)!\nScores: {board}"
            ),
        )

    async def cleanup(self) -> None:
        if self._round_task and not self._round_task.done():
            self._round_task.cancel()
        self._round_task = None
