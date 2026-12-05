"""Tests for virtual Coins economy, daily rewards, negative balance guard, and ranks."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from database.models import compute_rank
from main import AppContext
from tests.conftest import OWNER_USER, PLAYER_ONE, PLAYER_TWO, InMemoryStore


@pytest.mark.asyncio
async def test_starting_balance_and_profile(ctx: AppContext, store: InMemoryStore) -> None:
    bal_msg = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="balance")
    assert bal_msg is not None
    assert "100 coins" in bal_msg.lower()

    player = store.players[PLAYER_ONE.id]
    assert player.coins == 100
    assert any(tx.tx_type == "starting_balance" and tx.amount == 100 for tx in store.transactions)

    profile_msg = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="profile")
    assert profile_msg is not None
    assert "PLAYER PROFILE" in profile_msg
    assert f"Username: {PLAYER_ONE.username}" in profile_msg
    assert "Coins: 100" in profile_msg


@pytest.mark.asyncio
async def test_daily_reward_and_duplicate_claim_prevention(ctx: AppContext) -> None:
    first_msg = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="daily")
    assert first_msg is not None
    assert "claimed 100 daily coins" in first_msg.lower()
    assert await ctx.economy.get_balance(PLAYER_ONE.id, PLAYER_ONE.username) == 200

    # Second claim on same UTC date must be denied
    dup_msg = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="daily")
    assert dup_msg is not None
    assert "already claimed" in dup_msg.lower()
    assert await ctx.economy.get_balance(PLAYER_ONE.id, PLAYER_ONE.username) == 200

    # Claim on a subsequent UTC date succeeds
    tomorrow = date.today() + timedelta(days=2)
    ok, next_msg, updated = await ctx.economy.claim_daily(
        PLAYER_ONE.id, PLAYER_ONE.username, claim_date=tomorrow
    )
    assert ok is True
    assert updated is not None and updated.coins == 300
    assert "300 coins" in next_msg.lower()


@pytest.mark.asyncio
async def test_owner_coin_adjustments_and_negative_balance_guard(
    ctx: AppContext, store: InMemoryStore
) -> None:
    give_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"give {PLAYER_ONE.username} 500"
    )
    assert give_msg is not None
    assert "new balance: 600 coins" in give_msg.lower()

    # Deduct valid amount
    rem_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"remove {PLAYER_ONE.username} 250"
    )
    assert rem_msg is not None
    assert "new balance: 350 coins" in rem_msg.lower()

    # Over-deduction is rejected and never creates negative balance
    over_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"remove {PLAYER_ONE.username} 9999"
    )
    assert over_msg is not None
    assert "cannot remove" in over_msg.lower() or "insufficient" in over_msg.lower()
    assert store.players[PLAYER_ONE.id].coins == 350

    # Zero or negative give amount is rejected
    zero_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"give {PLAYER_ONE.username} 0"
    )
    assert zero_msg is not None
    assert "greater than zero" in zero_msg.lower()

    # setcoins exact balance + negative setcoins rejection
    set_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"setcoins {PLAYER_ONE.username} 450"
    )
    assert set_msg is not None
    assert "450 coins" in set_msg.lower()
    assert store.players[PLAYER_ONE.id].coins == 450

    neg_set = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"setcoins {PLAYER_ONE.username} -10"
    )
    assert neg_set is not None
    assert "non-negative" in neg_set.lower()
    assert store.players[PLAYER_ONE.id].coins == 450


@pytest.mark.asyncio
async def test_duplicate_game_reward_prevented_by_reference_id(ctx: AppContext) -> None:
    ok1, player1, tx1 = await ctx.economy.award_game_reward(
        user_id=PLAYER_ONE.id,
        username=PLAYER_ONE.username,
        amount=50,
        game_type="quiz",
        reference_id="game:quiz_1:player_001",
    )
    assert ok1 is True
    assert player1 is not None and player1.coins == 150
    assert tx1 is not None

    # Exact same reference_id cannot grant duplicate payout
    ok2, player2, tx2 = await ctx.economy.award_game_reward(
        user_id=PLAYER_ONE.id,
        username=PLAYER_ONE.username,
        amount=50,
        game_type="quiz",
        reference_id="game:quiz_1:player_001",
    )
    assert ok2 is False
    assert player2 is None
    assert tx2 is None
    assert await ctx.economy.get_balance(PLAYER_ONE.id, PLAYER_ONE.username) == 150


@pytest.mark.asyncio
async def test_leaderboard_and_rank_progression(ctx: AppContext) -> None:
    assert compute_rank(wins=0, games_played=0, coins=100) == "Novice"
    assert compute_rank(wins=12, games_played=25, coins=450) == "VIP"
    assert compute_rank(wins=50, games_played=60, coins=2000) == "Legend"

    await ctx.router.dispatch(user=OWNER_USER, raw_message=f"setcoins {PLAYER_ONE.username} 750")
    await ctx.router.dispatch(user=OWNER_USER, raw_message=f"setcoins {PLAYER_TWO.username} 300")

    top_msg = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="top")
    assert top_msg is not None
    assert "TOP RICHEST PLAYERS" in top_msg
    assert top_msg.index(PLAYER_ONE.username) < top_msg.index(PLAYER_TWO.username)

    stats_msg = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="stats")
    assert stats_msg is not None
    assert "GAME STATISTICS" in stats_msg
