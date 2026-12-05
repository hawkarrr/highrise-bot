"""Owner-only administration, game control, economy, Superman, and shutdown handlers."""

from __future__ import annotations

from typing import Any

from highrise.models import User

from utils.helpers import resolve_target_user
from utils.messages import send_room_chat


async def handle_start_game(ctx: Any, actor: User, game_name: str) -> str:
    _ok, msg = await ctx.game_manager.start_game(
        game_name=game_name,
        started_by_id=actor.id,
        started_by_username=actor.username,
    )
    return msg


async def handle_startnow(ctx: Any, _actor: User) -> str:
    _ok, msg = await ctx.game_manager.start_now()
    return msg


async def handle_stop_game(ctx: Any, _actor: User) -> str:
    _ok, msg = await ctx.game_manager.stop_game()
    return msg


async def handle_complete_challenge(ctx: Any, _actor: User, target_username: str) -> str:
    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Player '{target_username}' not found."
    _ok, msg = await ctx.game_manager.complete_challenge(res.user_id, res.username)
    return msg


async def handle_kickall(ctx: Any, actor: User) -> str:
    if ctx.highrise_client is None:
        return "Bot is not connected to a room."
    _ok, msg = await ctx.moderation.request_kickall(
        actor_id=actor.id,
        highrise_client=ctx.highrise_client,
        bot_id=ctx.bot_id,
    )
    return msg


async def handle_kickall_confirm(ctx: Any, actor: User) -> str:
    if ctx.highrise_client is None:
        return "Bot is not connected to a room."
    outcome = await ctx.moderation.execute_kickall_confirm(
        actor_id=actor.id,
        highrise_client=ctx.highrise_client,
        bot_id=ctx.bot_id,
    )
    return outcome.message


async def handle_mod_add(ctx: Any, actor: User, target_username: str) -> str:
    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not resolve user '{target_username}'."

    _ok, msg = await ctx.permissions.add_moderator(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        bot_id=ctx.bot_id,
    )
    return msg


async def handle_mod_remove(ctx: Any, actor: User, target_username: str) -> str:
    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        # Also allow removing by stored moderator username if not in players cache
        mods = await ctx.permissions.list_moderators()
        matches = [m for m in mods if m.username.lower() == target_username.lstrip("@").lower()]
        if len(matches) == 1:
            _ok, msg = await ctx.permissions.remove_moderator(
                actor_id=actor.id,
                target_user_id=matches[0].user_id,
                target_username=matches[0].username,
            )
            return msg
        return res.error or f"Could not resolve moderator '{target_username}'."

    _ok, msg = await ctx.permissions.remove_moderator(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
    )
    return msg


async def handle_mods_list(ctx: Any, _actor: User) -> str:
    mods = await ctx.permissions.list_moderators()
    if not mods:
        return "No moderators appointed yet."
    lines = ["MODERATORS"]
    for idx, mod in enumerate(mods, start=1):
        lines.append(f"{idx}. {mod.username} (ID: {mod.user_id})")
    return "\n".join(lines)


async def handle_give(ctx: Any, actor: User, target_username: str, amount_raw: str) -> str:
    try:
        amount = int(amount_raw.strip())
    except ValueError:
        return "Invalid amount. Usage: give <username> <amount>"

    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not find player '{target_username}'."

    _ok, msg = await ctx.economy.give_coins(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        amount=amount,
    )
    return msg


async def handle_remove_coins(
    ctx: Any, actor: User, target_username: str, amount_raw: str
) -> str:
    try:
        amount = int(amount_raw.strip())
    except ValueError:
        return "Invalid amount. Usage: remove <username> <amount>"

    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not find player '{target_username}'."

    _ok, msg = await ctx.economy.remove_coins(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        amount=amount,
    )
    return msg


async def handle_setcoins(
    ctx: Any, actor: User, target_username: str, amount_raw: str
) -> str:
    try:
        amount = int(amount_raw.strip())
    except ValueError:
        return "Invalid amount. Usage: setcoins <username> <amount>"

    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not find player '{target_username}'."

    _ok, msg = await ctx.economy.set_coins(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        amount=amount,
    )
    return msg


async def handle_announce(ctx: Any, _actor: User, message: str) -> str:
    cleaned = message.strip()
    if not cleaned:
        return "Usage: announce <message>"
    if ctx.highrise_client is not None:
        await send_room_chat(ctx.highrise_client, f"[ANNOUNCEMENT] {cleaned}")
        return ""
    return f"[ANNOUNCEMENT] {cleaned}"


async def handle_superman(ctx: Any, actor: User, subcommand: str) -> str:
    sub = subcommand.strip().lower()
    if sub == "on":
        _ok, msg = await ctx.superman.set_enabled(actor_id=actor.id, enabled=True)
        return msg
    if sub == "off":
        _ok, msg = await ctx.superman.set_enabled(actor_id=actor.id, enabled=False)
        return msg
    if sub == "status":
        _ok, msg = await ctx.superman.get_status(actor_id=actor.id)
        return msg
    return "Usage: superman on | superman off | superman status"


async def handle_shutdown(ctx: Any, actor: User) -> str:
    await ctx.game_manager.force_stop("Bot is shutting down by owner command.")
    if ctx.highrise_client is not None:
        await send_room_chat(ctx.highrise_client, "Bot shutting down gracefully. Goodbye!")
    if ctx.shutdown_callback is not None:
        ctx.shutdown_callback(f"Owner shutdown command by {actor.username} ({actor.id})")
    return ""
