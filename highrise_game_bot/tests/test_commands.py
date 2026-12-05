"""Tests for prefix-free command parsing, Superman mode, and Highrise event hooks."""

from __future__ import annotations

import math

import pytest
from highrise.models import AnchorPosition, Position

from bot.events import HighriseGameBot
from main import AppContext
from tests.conftest import (
    BOT_USER,
    OWNER_USER,
    PLAYER_ONE,
    FakeHighriseClient,
    FakeWebAPIClient,
    InMemoryStore,
)


def test_no_prefix_command_parser_accepts_plain_commands_only(ctx: AppContext) -> None:
    router = ctx.router

    # Valid prefix-free commands (with varied spacing & case)
    assert router.parse("help").name == "help"  # type: ignore[union-attr]
    assert router.parse("  HeLp  ").name == "help"  # type: ignore[union-attr]
    assert router.parse("kickall").name == "kickall"  # type: ignore[union-attr]
    assert router.parse("KICKALL   CONFIRM").name == "kickall_confirm"  # type: ignore[union-attr]
    assert router.parse("kick Hawkar").args == ("Hawkar",)  # type: ignore[union-attr]
    assert router.parse("mod add Hawkar").args == ("Hawkar",)  # type: ignore[union-attr]
    assert router.parse("superman on").name == "superman_on"  # type: ignore[union-attr]
    assert router.parse("give Hawkar 500").args == ("Hawkar", "500")  # type: ignore[union-attr]
    assert router.parse("start quiz").name == "start_quiz"  # type: ignore[union-attr]

    # Announcements preserve exact user capitalization & inner text
    ann = router.parse("announce Room Event   Starting NOW!")
    assert ann is not None
    assert ann.name == "announce"
    assert ann.args == ("Room Event   Starting NOW!",)

    # Prefixes must NOT be required or accepted
    for prefixed in ("!help", "/help", ".help", "!kickall", "/give Hawkar 50", ".superman on"):
        assert router.parse(prefixed) is None

    # Casual chat must be ignored cleanly without false command triggers
    casual_messages = [
        "hello everyone!",
        "can someone help me with my outfit?",
        "give me a break lol",
        "please kick the ball over here",
        "guess what happened today",
        "I have the answer to that riddle",
        "top of the leaderboard looks close",
        "truth be told I love this game",
        "start the party whenever you want",
    ]
    for msg in casual_messages:
        assert router.parse(msg) is None, f"False positive command parse for: {msg!r}"

    # Malformed command attempts return explicit usage guidance
    malformed = [
        "mod add",
        "superman fly",
        "start checkers",
        "announce",
        "mute Hawkar abc",
        "setcoins Hawkar lots",
    ]
    for bad in malformed:
        parsed = router.parse(bad)
        assert parsed is not None and parsed.malformed_error, f"Expected error for {bad!r}"


@pytest.mark.asyncio
async def test_superman_follows_owner_only_with_cooldown_and_validation(
    ctx: AppContext,
    highrise_client: FakeHighriseClient,
    webapi_client: FakeWebAPIClient,
    store: InMemoryStore,
) -> None:
    bot = HighriseGameBot(ctx)
    bot.highrise = highrise_client  # type: ignore[assignment]
    bot.webapi = webapi_client  # type: ignore[assignment]

    status_before = await ctx.router.dispatch(user=OWNER_USER, raw_message="superman status")
    assert status_before is not None and "OFF" in status_before

    on_msg = await ctx.router.dispatch(user=OWNER_USER, raw_message="superman on")
    assert on_msg is not None and "ON" in on_msg
    assert store.settings["superman_enabled"].value == "true"

    # Non-owner movement must NEVER be followed
    await bot.on_user_move(PLAYER_ONE, Position(1.0, 0.0, 1.0))
    assert len(highrise_client.teleports) == 0

    # Invalid owner position (NaN) must be ignored
    await bot.on_user_move(OWNER_USER, Position(math.nan, 0.0, 1.0))
    assert len(highrise_client.teleports) == 0

    # Valid owner movement triggers teleport
    dest1 = Position(4.0, 0.0, 6.0, facing="FrontLeft")
    await bot.on_user_move(OWNER_USER, dest1)
    assert highrise_client.teleports == [(BOT_USER.id, dest1)]

    # Immediate second move within cooldown is rate-limited
    dest2 = Position(8.0, 0.0, 9.0)
    await bot.on_user_move(OWNER_USER, dest2)
    assert len(highrise_client.teleports) == 1

    # Bypass cooldown to test teleport fallback to walk_to and anchor movement
    ctx.superman._last_move_at = 0.0
    highrise_client.fail_teleport = True
    await bot.on_user_move(OWNER_USER, dest2)
    assert highrise_client.walks == [dest2]

    ctx.superman._last_move_at = 0.0
    anchor = AnchorPosition(entity_id="chair_1", anchor_ix=0)
    await bot.on_user_move(OWNER_USER, anchor)
    assert highrise_client.walks[-1] == anchor

    # Disable immediately stops following
    off_msg = await ctx.router.dispatch(user=OWNER_USER, raw_message="superman off")
    assert off_msg is not None and "OFF" in off_msg
    highrise_client.fail_teleport = False
    await bot.on_user_move(OWNER_USER, Position(12.0, 0.0, 12.0))
    assert len(highrise_client.teleports) == 1


@pytest.mark.asyncio
async def test_muted_user_chat_ignored_and_shutdown_invokes_callback(
    ctx: AppContext,
    highrise_client: FakeHighriseClient,
    webapi_client: FakeWebAPIClient,
) -> None:
    bot = HighriseGameBot(ctx)
    bot.highrise = highrise_client  # type: ignore[assignment]
    bot.webapi = webapi_client  # type: ignore[assignment]

    # Mute PLAYER_ONE, then verify their chat commands produce no response
    await ctx.router.dispatch(user=OWNER_USER, raw_message=f"mute {PLAYER_ONE.username} 60")
    before_count = len(highrise_client.chat_messages)
    await bot.on_chat(PLAYER_ONE, "help")
    assert len(highrise_client.chat_messages) == before_count

    # Unmute restores command handling via room chat
    await ctx.router.dispatch(user=OWNER_USER, raw_message=f"unmute {PLAYER_ONE.username}")
    await bot.on_chat(PLAYER_ONE, "rules")
    assert len(highrise_client.chat_messages) > before_count

    # Start a game, then verify shutdown stops the game and triggers callback
    reasons: list[str] = []
    ctx.shutdown_callback = reasons.append
    await ctx.router.dispatch(user=OWNER_USER, raw_message="start quiz")
    await ctx.router.dispatch(user=OWNER_USER, raw_message="shutdown")
    assert ctx.game_manager.active_game is None
    assert len(reasons) == 1
    assert any("shutting down gracefully" in msg.lower() for msg in highrise_client.chat_messages)
