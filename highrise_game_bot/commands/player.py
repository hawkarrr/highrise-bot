"""Player-accessible command handlers (no prefix)."""

from __future__ import annotations

from typing import Any

from highrise.models import User

from utils.helpers import fetch_room_users_safe
from utils.messages import ROOM_RULES, format_help_text


async def handle_help(ctx: Any, user: User) -> str:
    role = await ctx.permissions.get_role(user.id)
    return format_help_text(role.name)


async def handle_games(_ctx: Any, _user: User) -> str:
    return (
        "AVAILABLE GAMES\n"
        "- Quiz (start quiz | answer <A/B/C/D>) — 50 Coins\n"
        "- Truth or Dare (truth / dare / start truth / start dare)\n"
        "- Number Guessing (start guessing | guess <number>) — 50 Coins\n"
        "- Elimination (start elimination | join) — 100 Coins\n"
        "- Player Challenges (challenge / start challenge) — 40 Coins"
    )


async def handle_rules(_ctx: Any, _user: User) -> str:
    return ROOM_RULES


async def handle_profile(ctx: Any, user: User) -> str:
    return await ctx.profiles.format_profile_message(user.id, user.username)


async def handle_balance(ctx: Any, user: User) -> str:
    coins = await ctx.economy.get_balance(user.id, user.username)
    return f"{user.username}, your balance is {coins} Coins."


async def handle_daily(ctx: Any, user: User) -> str:
    _ok, msg, _player = await ctx.economy.claim_daily(user.id, user.username)
    return msg


async def handle_top(ctx: Any, _user: User) -> str:
    return await ctx.leaderboard.format_top_richest(limit=5)


async def handle_stats(ctx: Any, _user: User) -> str:
    return await ctx.leaderboard.format_stats()


async def handle_rank(ctx: Any, user: User) -> str:
    return await ctx.profiles.format_rank_message(user.id, user.username)


async def handle_online(ctx: Any, _user: User) -> str:
    if ctx.highrise_client is None:
        return "Room status is unavailable while disconnected."
    users_with_pos, err = await fetch_room_users_safe(ctx.highrise_client)
    if err:
        return f"Could not retrieve online room info: {err}"

    count = len(users_with_pos)
    names = [u.username for u, _pos in users_with_pos[:8]]
    preview = ", ".join(names) + ("..." if count > 8 else "")
    active = ctx.game_manager.active_game
    game_str = f"{active.display_name} ({active.state.value})" if active else "None"
    return f"Room Users ({count}): {preview or 'None'} | Active Game: {game_str}"
