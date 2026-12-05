"""Tests for multiplayer GameManager, individual games, player selection, and rewards."""

from __future__ import annotations

import pytest

from games.challenges import ChallengeGame, RandomPlayerSelector
from games.guessing import NumberGuessingGame
from games.manager import GameState
from games.quiz import QuizGame
from main import AppContext
from tests.conftest import (
    OWNER_USER,
    PLAYER_ONE,
    PLAYER_TWO,
    FakeHighriseClient,
    InMemoryStore,
)


@pytest.mark.asyncio
async def test_game_manager_prevents_concurrent_games_and_cleans_up(
    ctx: AppContext,
) -> None:
    start1 = await ctx.router.dispatch(user=OWNER_USER, raw_message="start quiz")
    assert start1 is not None
    assert ctx.game_manager.active_game is not None
    assert ctx.game_manager.active_game.state == GameState.LOBBY

    # Conflicting game start must be blocked while quiz lobby/game is open
    conflict = await ctx.router.dispatch(user=OWNER_USER, raw_message="start elimination")
    assert conflict is not None
    assert "already running" in conflict.lower()

    stop_msg = await ctx.router.dispatch(user=OWNER_USER, raw_message="stop")
    assert stop_msg is not None
    assert "stopped" in stop_msg.lower()
    assert ctx.game_manager.active_game is None

    # Starting another game works once stopped
    start2 = await ctx.router.dispatch(user=OWNER_USER, raw_message="start guessing")
    assert start2 is not None
    assert isinstance(ctx.game_manager.active_game, NumberGuessingGame)
    await ctx.game_manager.force_stop()


@pytest.mark.asyncio
async def test_quiz_gameplay_scoring_and_winner_reward(
    ctx: AppContext,
    highrise_client: FakeHighriseClient,
    store: InMemoryStore,
) -> None:
    await ctx.router.dispatch(user=OWNER_USER, raw_message="start quiz")
    join1 = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="join")
    join2 = await ctx.router.dispatch(user=PLAYER_TWO, raw_message="join")
    assert join1 is not None and "joined" in join1.lower()
    assert join2 is not None and "joined" in join2.lower()

    await ctx.router.dispatch(user=OWNER_USER, raw_message="startnow")
    game = ctx.game_manager.active_game
    assert isinstance(game, QuizGame)
    assert game.state == GameState.ACTIVE
    assert any("[Quiz Q1/" in msg for msg in highrise_client.chat_messages)

    # First question: PLAYER_ONE answers correctly, PLAYER_TWO answers wrong
    q1 = game._questions[game._current_index]
    wrong_letter = next(ch for ch in "ABCD" if ch != q1.correct_letter)

    r_ok = await ctx.router.dispatch(user=PLAYER_ONE, raw_message=f"answer {q1.correct_letter}")
    r_bad = await ctx.router.dispatch(user=PLAYER_TWO, raw_message=f"answer {wrong_letter}")
    assert r_ok is not None and "correct" in r_ok.lower()
    assert r_bad is not None and "wrong" in r_bad.lower()
    assert game.scores[PLAYER_ONE.id] == 15

    # Finish quiz explicitly and verify reward + stats + cleanup
    await game._finish_quiz()
    assert ctx.game_manager.active_game is None
    assert store.players[PLAYER_ONE.id].coins == 100 + ctx.config.quiz_reward_coins
    assert store.players[PLAYER_ONE.id].wins == 1
    assert store.players[PLAYER_TWO.id].losses == 1
    assert store.games[game.game_id].status == "completed"


@pytest.mark.asyncio
async def test_number_guessing_hints_attempt_limit_and_win(
    ctx: AppContext,
    highrise_client: FakeHighriseClient,
    store: InMemoryStore,
) -> None:
    await ctx.router.dispatch(user=OWNER_USER, raw_message="start guessing")
    await ctx.router.dispatch(user=PLAYER_ONE, raw_message="join")
    await ctx.router.dispatch(user=OWNER_USER, raw_message="startnow")

    game = ctx.game_manager.active_game
    assert isinstance(game, NumberGuessingGame)
    game._secret = 42  # Deterministic target for testing hints & win

    low_reply = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="guess 10")
    assert low_reply is not None and "higher" in low_reply.lower()

    high_reply = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="guess 80")
    assert high_reply is not None and "lower" in high_reply.lower()

    win_reply = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="guess 42")
    assert win_reply == ""  # Broadcasts win announcement to room
    assert ctx.game_manager.active_game is None
    assert store.players[PLAYER_ONE.id].coins == 100 + ctx.config.guessing_reward_coins
    assert any("bingo!" in msg.lower() for msg in highrise_client.chat_messages)


@pytest.mark.asyncio
async def test_elimination_minimum_players_and_survivor_win(
    ctx: AppContext,
    store: InMemoryStore,
) -> None:
    await ctx.router.dispatch(user=OWNER_USER, raw_message="start elimination")
    await ctx.router.dispatch(user=PLAYER_ONE, raw_message="join")

    # Need at least 2 players for elimination
    blocked = await ctx.router.dispatch(user=OWNER_USER, raw_message="startnow")
    assert blocked is not None and "at least 2" in blocked.lower()

    await ctx.router.dispatch(user=PLAYER_TWO, raw_message="join")
    started = await ctx.router.dispatch(user=OWNER_USER, raw_message="startnow")
    assert started is not None and "started" in started.lower()

    # When PLAYER_TWO leaves active game, PLAYER_ONE becomes final survivor
    await ctx.router.dispatch(user=PLAYER_TWO, raw_message="leave")
    assert ctx.game_manager.active_game is None
    assert store.players[PLAYER_ONE.id].coins == 100 + ctx.config.elimination_reward_coins
    assert store.players[PLAYER_ONE.id].wins == 1


@pytest.mark.asyncio
async def test_truth_dare_non_repeating_and_player_challenges(
    ctx: AppContext,
    highrise_client: FakeHighriseClient,
    store: InMemoryStore,
) -> None:
    # Standalone truth/dare draws do not repeat on consecutive draws
    drawn_truths = {ctx.game_manager.draw_truth() for _ in range(10)}
    assert len(drawn_truths) == 10
    drawn_dares = {ctx.game_manager.draw_dare() for _ in range(10)}
    assert len(drawn_dares) == 10

    # RandomPlayerSelector avoids repeats across a full cycle
    selector = RandomPlayerSelector()
    pool = [("u1", "A"), ("u2", "B"), ("u3", "C")]
    picked = [selector.select(pool)[0] for _ in range(3)]  # type: ignore[index]
    assert set(picked) == {"u1", "u2", "u3"}

    # Challenge game + owner completion reward
    await ctx.router.dispatch(user=OWNER_USER, raw_message="start challenge")
    await ctx.router.dispatch(user=PLAYER_ONE, raw_message="join")
    await ctx.router.dispatch(user=OWNER_USER, raw_message="startnow")
    game = ctx.game_manager.active_game
    assert isinstance(game, ChallengeGame)

    comp = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"complete {PLAYER_ONE.username}"
    )
    assert comp is not None
    assert "verified" in comp.lower() or "completed" in comp.lower()
    assert any("challenge completed by" in msg.lower() for msg in highrise_client.chat_messages)
    assert store.players[PLAYER_ONE.id].challenges_completed == 1
    assert store.players[PLAYER_ONE.id].coins == 100 + ctx.config.challenge_reward_coins
