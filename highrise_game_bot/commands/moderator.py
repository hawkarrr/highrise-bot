"""Moderator command handlers (kick, mute, unmute, modhelp)."""

from __future__ import annotations

from typing import Any

from highrise.models import User

from utils.helpers import resolve_target_user


async def handle_modhelp(_ctx: Any, _user: User) -> str:
    return (
        "MODERATOR COMMANDS (no prefix)\n"
        "kick <username> — Kick a player from the room\n"
        "mute <username> [seconds] — Mute a player (default 600s)\n"
        "unmute <username> — Unmute a player\n"
        "Note: Moderators cannot kickall, manage mods, edit coins, control Superman, or shutdown."
    )


async def handle_kick(ctx: Any, actor: User, target_username: str) -> str:
    if ctx.highrise_client is None:
        return "Bot is not connected to a room."
    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=True,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not find player '{target_username}'."

    _ok, msg = await ctx.moderation.kick_player(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        highrise_client=ctx.highrise_client,
        bot_id=ctx.bot_id,
    )
    return msg


async def handle_mute(
    ctx: Any,
    actor: User,
    target_username: str,
    duration_raw: str | None = None,
) -> str:
    if ctx.highrise_client is None:
        return "Bot is not connected to a room."

    duration: int | None = None
    if duration_raw is not None:
        try:
            duration = int(duration_raw.strip())
            if duration <= 0:
                return "Mute duration must be a positive number of seconds."
        except ValueError:
            return "Invalid mute duration. Usage: mute <username> [seconds]"

    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=True,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not find player '{target_username}'."

    _ok, msg = await ctx.moderation.mute_player(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        highrise_client=ctx.highrise_client,
        bot_id=ctx.bot_id,
        duration_seconds=duration,
    )
    return msg


async def handle_unmute(ctx: Any, actor: User, target_username: str) -> str:
    if ctx.highrise_client is None:
        return "Bot is not connected to a room."
    res = await resolve_target_user(
        target_username,
        highrise_client=ctx.highrise_client,
        player_repo=ctx.player_repo,
        webapi_client=ctx.webapi_client,
        require_in_room=False,
    )
    if not res.found or not res.user_id or not res.username:
        return res.error or f"Could not find player '{target_username}'."

    _ok, msg = await ctx.moderation.unmute_player(
        actor_id=actor.id,
        target_user_id=res.user_id,
        target_username=res.username,
        highrise_client=ctx.highrise_client,
    )
    return msg
