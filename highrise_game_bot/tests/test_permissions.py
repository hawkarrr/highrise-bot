"""Tests for centralized three-tier permissions, moderation rules, and two-step kickall."""

from __future__ import annotations

import pytest
from highrise.models import User

from main import AppContext
from systems.permissions import Role
from tests.conftest import (
    BOT_USER,
    MOD_USER,
    OWNER_USER,
    PLAYER_ONE,
    PLAYER_TWO,
    FakeHighriseClient,
    InMemoryStore,
)


@pytest.mark.asyncio
async def test_owner_verified_strictly_by_id_not_username(ctx: AppContext) -> None:
    owner_auth = await ctx.permissions.authorize(OWNER_USER.id, Role.OWNER)
    assert owner_auth.allowed is True
    assert owner_auth.role == Role.OWNER

    # Username spoofing must never grant owner or moderator access.
    impersonator = User(id="impersonator_999", username=OWNER_USER.username)
    spoof_auth = await ctx.permissions.authorize(impersonator.id, Role.OWNER)
    assert spoof_auth.allowed is False
    assert spoof_auth.role == Role.PLAYER

    spoof_reply = await ctx.router.dispatch(user=impersonator, raw_message="kickall")
    assert spoof_reply is not None
    assert "denied" in spoof_reply.lower()


@pytest.mark.asyncio
async def test_moderator_lifecycle_and_persistent_user_id(
    ctx: AppContext, store: InMemoryStore
) -> None:
    add_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"mod add {MOD_USER.username}"
    )
    assert add_msg is not None
    assert "appointed" in add_msg.lower()
    assert MOD_USER.id in store.moderators

    # Moderator permissions still resolve by permanent ID even if username changes.
    renamed_mod = User(id=MOD_USER.id, username="RenamedAlice")
    mod_auth = await ctx.permissions.authorize(renamed_mod.id, Role.MODERATOR)
    assert mod_auth.allowed is True
    assert mod_auth.role == Role.MODERATOR

    list_msg = await ctx.router.dispatch(user=OWNER_USER, raw_message="mods")
    assert list_msg is not None
    assert MOD_USER.username in list_msg

    remove_msg = await ctx.router.dispatch(
        user=OWNER_USER, raw_message=f"mod remove {MOD_USER.username}"
    )
    assert remove_msg is not None
    assert "removed" in remove_msg.lower()
    assert MOD_USER.id not in store.moderators


@pytest.mark.asyncio
async def test_moderator_allowed_and_forbidden_commands(
    ctx: AppContext, highrise_client: FakeHighriseClient
) -> None:
    await ctx.router.dispatch(user=OWNER_USER, raw_message=f"mod add {MOD_USER.username}")

    # Allowed moderator commands
    modhelp = await ctx.router.dispatch(user=MOD_USER, raw_message="modhelp")
    assert modhelp is not None
    assert "kick" in modhelp.lower()

    mute_msg = await ctx.router.dispatch(
        user=MOD_USER, raw_message=f"mute {PLAYER_ONE.username} 120"
    )
    assert mute_msg is not None
    assert "muted" in mute_msg.lower()
    assert ctx.moderation.is_muted(PLAYER_ONE.id) is True

    unmute_msg = await ctx.router.dispatch(
        user=MOD_USER, raw_message=f"unmute {PLAYER_ONE.username}"
    )
    assert unmute_msg is not None
    assert "unmuted" in unmute_msg.lower()
    assert ctx.moderation.is_muted(PLAYER_ONE.id) is False

    kick_msg = await ctx.router.dispatch(
        user=MOD_USER, raw_message=f"kick {PLAYER_ONE.username}"
    )
    assert kick_msg is not None
    assert "kicked" in kick_msg.lower()
    assert (PLAYER_ONE.id, "kick", None) in highrise_client.moderations

    # Moderator cannot kick the owner or another moderator or the bot
    kick_owner = await ctx.router.dispatch(
        user=MOD_USER, raw_message=f"kick {OWNER_USER.username}"
    )
    assert kick_owner is not None
    assert "cannot kick" in kick_owner.lower()

    # Forbidden owner-only commands for moderators
    owner_only_cmds = [
        "kickall",
        "kickall confirm",
        f"mod add {PLAYER_TWO.username}",
        f"mod remove {MOD_USER.username}",
        f"give {PLAYER_ONE.username} 100",
        f"remove {PLAYER_ONE.username} 50",
        f"setcoins {PLAYER_ONE.username} 500",
        "superman on",
        "start quiz",
        "stop",
        "announce Hello",
        "shutdown",
    ]
    for raw_cmd in owner_only_cmds:
        denied = await ctx.router.dispatch(user=MOD_USER, raw_message=raw_cmd)
        assert denied is not None
        assert "denied" in denied.lower(), f"Expected denial for mod running '{raw_cmd}'"


@pytest.mark.asyncio
async def test_player_cannot_run_moderation_or_owner_commands(ctx: AppContext) -> None:
    for cmd in (
        f"kick {PLAYER_TWO.username}",
        f"mute {PLAYER_TWO.username}",
        f"unmute {PLAYER_TWO.username}",
        "modhelp",
        "kickall",
        "kickall confirm",
        "superman on",
        "start quiz",
        f"give {PLAYER_ONE.username} 100",
        "shutdown",
    ):
        resp = await ctx.router.dispatch(user=PLAYER_ONE, raw_message=cmd)
        assert resp is not None
        assert "denied" in resp.lower()


@pytest.mark.asyncio
async def test_kickall_confirmation_protection_and_error_reporting(
    ctx: AppContext,
    highrise_client: FakeHighriseClient,
    store: InMemoryStore,
) -> None:
    # Cannot confirm without initiating first
    early = await ctx.router.dispatch(user=OWNER_USER, raw_message="kickall confirm")
    assert early is not None
    assert "no pending kickall" in early.lower()

    # Request confirmation lists 3 eligible users (bot + owner excluded)
    prep = await ctx.router.dispatch(user=OWNER_USER, raw_message="kickall")
    assert prep is not None
    assert "3 eligible" in prep.lower()
    assert "kickall confirm" in prep.lower()

    # Non-owner cannot hijack pending kickall confirm
    hijack = await ctx.router.dispatch(user=PLAYER_ONE, raw_message="kickall confirm")
    assert hijack is not None
    assert "denied" in hijack.lower()

    # Simulate partial API failure for PLAYER_TWO
    highrise_client.fail_kick_ids.add(PLAYER_TWO.id)
    confirm_msg = await ctx.router.dispatch(user=OWNER_USER, raw_message="kickall confirm")
    assert confirm_msg is not None
    assert "2 kicked" in confirm_msg.lower()
    assert "1 failed" in confirm_msg.lower()
    assert "2 protected" in confirm_msg.lower()

    # Verify owner and bot were never kicked
    kicked_ids = {uid for uid, action, _ in highrise_client.moderations if action == "kick"}
    assert kicked_ids == {MOD_USER.id, PLAYER_ONE.id}
    assert OWNER_USER.id not in kicked_ids
    assert BOT_USER.id not in kicked_ids

    # Audit log captures both successes and failure accurately
    failed_logs = [log for log in store.mod_logs if not log.success and log.action == "kickall"]
    assert len(failed_logs) == 1
    assert failed_logs[0].target_user_id == PLAYER_TWO.id
