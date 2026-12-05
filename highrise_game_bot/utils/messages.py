"""Formatted chat/whisper message builders and safe messaging helpers."""

from __future__ import annotations

from typing import Any

from utils.helpers import chunk_message
from utils.logger import get_logger

logger = get_logger(__name__)

ROOM_RULES = (
    "Room Rules:\n"
    "1. Respect all players, moderators, and the owner.\n"
    "2. No spamming, harassment, or hate speech.\n"
    "3. Play games fairly without exploiting bugs.\n"
    "4. Follow moderator instructions."
)


async def send_room_chat(highrise_client: Any, message: str) -> bool:
    """Send a room-wide chat message chunked safely for Highrise limits."""
    ok = True
    for part in chunk_message(message):
        try:
            await highrise_client.chat(part)
        except Exception as exc:
            logger.warning("Failed to send chat message: %s", exc)
            ok = False
    return ok


async def send_user_reply(
    highrise_client: Any,
    user_id: str,
    message: str,
    *,
    prefer_whisper: bool = False,
) -> None:
    """Reply via whisper when appropriate, falling back cleanly to room chat."""
    for part in chunk_message(message):
        if prefer_whisper:
            try:
                await highrise_client.send_whisper(user_id, part)
                continue
            except Exception as exc:
                logger.debug("Whisper to %s failed (%s), falling back to chat.", user_id, exc)
        try:
            await highrise_client.chat(part)
        except Exception as exc:
            logger.warning("Failed to send reply to %s: %s", user_id, exc)


def format_profile_card(profile: Any) -> str:
    """Format player profile matching the requested layout."""
    return (
        "PLAYER PROFILE\n"
        f"Username: {profile.username}\n"
        f"Rank: {profile.rank}\n"
        f"Coins: {profile.coins}\n"
        f"Games Played: {profile.games_played}\n"
        f"Wins: {profile.wins}\n"
        f"Losses: {profile.losses}\n"
        f"Challenges: {profile.challenges_completed}"
    )


def format_help_text(role_name: str) -> str:
    """Generate role-aware no-prefix command help."""
    player_cmds = (
        "Player Commands (no prefix needed):\n"
        "help | games | rules | profile | balance | daily | top | stats\n"
        "join | leave | truth | dare | guess <number> | answer <text>\n"
        "rank | online | challenge"
    )
    mod_cmds = (
        "\nModerator Commands:\n"
        "kick <user> | mute <user> [sec] | unmute <user> | modhelp"
    )
    owner_cmds = (
        "\nOwner Commands:\n"
        "start quiz | start truth | start dare | start elimination | start challenge\n"
        "startnow | stop | complete <user>\n"
        "kickall | kickall confirm | mod add <user> | mod remove <user> | mods\n"
        "give <user> <amt> | remove <user> <amt> | setcoins <user> <amt>\n"
        "announce <msg> | superman on|off|status | shutdown"
    )
    if role_name == "OWNER":
        return player_cmds + mod_cmds + owner_cmds
    if role_name == "MODERATOR":
        return player_cmds + mod_cmds
    return player_cmds
