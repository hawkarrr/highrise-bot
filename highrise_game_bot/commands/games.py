"""Game participation command handlers (join, leave, truth, dare, guess, answer, challenge)."""

from __future__ import annotations

from typing import Any

from highrise.models import User

from games.guessing import NumberGuessingGame
from games.quiz import QuizGame


async def handle_join(ctx: Any, user: User) -> str:
    return await ctx.game_manager.join_player(user.id, user.username)


async def handle_leave(ctx: Any, user: User) -> str:
    return await ctx.game_manager.leave_player(user.id, user.username)


async def handle_truth(ctx: Any, user: User) -> str:
    prompt = ctx.game_manager.draw_truth()
    return f"[TRUTH for {user.username}] {prompt}"


async def handle_dare(ctx: Any, user: User) -> str:
    prompt = ctx.game_manager.draw_dare()
    return f"[DARE for {user.username}] {prompt}"


async def handle_challenge(ctx: Any, user: User) -> str:
    await ctx.profiles.register_or_refresh(user.id, user.username)
    task = ctx.game_manager.assign_personal_challenge(user.id)
    return (
        f"[CHALLENGE for {user.username}] {task}\n"
        f"Reward: {ctx.config.challenge_reward_coins} Coins (verified with 'complete {user.username}')."
    )


async def handle_guess(ctx: Any, user: User, raw_number: str) -> str:
    game = ctx.game_manager.active_game
    if not isinstance(game, NumberGuessingGame):
        return "No Number Guessing game is currently active. Wait for the owner to run 'start guessing'."
    try:
        number = int(raw_number.strip())
    except ValueError:
        return "Invalid number. Usage: guess <whole number>"
    return await game.handle_guess(user.id, user.username, number)


async def handle_answer(ctx: Any, user: User, raw_answer: str) -> str:
    game = ctx.game_manager.active_game
    if not isinstance(game, QuizGame):
        return "No Quiz game is currently active."
    return await game.handle_answer(user.id, user.username, raw_answer)
