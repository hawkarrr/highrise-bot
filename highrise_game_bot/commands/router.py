"""No-prefix command parser and centrally authorized command router."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from highrise.models import User

from commands import games as game_cmds
from commands import moderator as mod_cmds
from commands import owner as owner_cmds
from commands import player as player_cmds
from games.quiz import QuizGame
from systems.permissions import Role
from utils.helpers import collapse_whitespace
from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class ParsedCommand:
    """Structured result of parsing a raw chat message without prefixes."""

    name: str
    required_role: Role
    args: tuple[str, ...] = ()
    malformed_error: str | None = None


class CommandRouter:
    """
    Parses and routes prefix-free commands safely.

    Key guarantees:
    - Commands require NO prefix (!, /, .).
    - Ordinary conversational text is ignored without side effects or spam.
    - Malformed command attempts return clear usage errors.
    - Centralized `permissions.authorize(...)` check always runs before execution.
    """

    _EXACT_COMMANDS: dict[str, tuple[str, Role]] = {
        # Player commands
        "help": ("help", Role.PLAYER),
        "games": ("games", Role.PLAYER),
        "rules": ("rules", Role.PLAYER),
        "profile": ("profile", Role.PLAYER),
        "balance": ("balance", Role.PLAYER),
        "daily": ("daily", Role.PLAYER),
        "top": ("top", Role.PLAYER),
        "stats": ("stats", Role.PLAYER),
        "join": ("join", Role.PLAYER),
        "leave": ("leave", Role.PLAYER),
        "truth": ("truth", Role.PLAYER),
        "dare": ("dare", Role.PLAYER),
        "challenge": ("challenge", Role.PLAYER),
        "rank": ("rank", Role.PLAYER),
        "online": ("online", Role.PLAYER),
        # Moderator commands
        "modhelp": ("modhelp", Role.MODERATOR),
        # Owner commands
        "kickall": ("kickall", Role.OWNER),
        "kickall confirm": ("kickall_confirm", Role.OWNER),
        "mods": ("mods", Role.OWNER),
        "startnow": ("startnow", Role.OWNER),
        "stop": ("stop", Role.OWNER),
        "shutdown": ("shutdown", Role.OWNER),
        "superman on": ("superman_on", Role.OWNER),
        "superman off": ("superman_off", Role.OWNER),
        "superman status": ("superman_status", Role.OWNER),
        "start quiz": ("start_quiz", Role.OWNER),
        "start truth": ("start_truth", Role.OWNER),
        "start dare": ("start_dare", Role.OWNER),
        "start elimination": ("start_elimination", Role.OWNER),
        "start guessing": ("start_guessing", Role.OWNER),
        "start guess": ("start_guessing", Role.OWNER),
        "start challenge": ("start_challenge", Role.OWNER),
        "start challenges": ("start_challenge", Role.OWNER),
    }

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    def parse(self, raw_message: str) -> ParsedCommand | None:
        """
        Parse raw chat text into a `ParsedCommand`, or return `None` if the text
        is ordinary conversation or prefixed text.
        """
        stripped = raw_message.strip()
        if not stripped:
            return None

        # Reject prefixed inputs explicitly so prefixes are never required or treated as valid syntax.
        if stripped[0] in {"!", "/", "."}:
            return None

        normalized = collapse_whitespace(stripped)
        lowered = normalized.lower()

        if lowered in self._EXACT_COMMANDS:
            name, role = self._EXACT_COMMANDS[lowered]
            return ParsedCommand(name=name, required_role=role)

        tokens = normalized.split(" ")
        head = tokens[0].lower()
        two_word = f"{tokens[0].lower()} {tokens[1].lower()}" if len(tokens) >= 2 else ""

        # Multi-word owner/mod prefix phrases checked before single-word heads.
        if two_word in {"mod add", "mod remove"}:
            cmd_name = "mod_add" if two_word == "mod add" else "mod_remove"
            if len(tokens) == 3:
                return ParsedCommand(name=cmd_name, required_role=Role.OWNER, args=(tokens[2],))
            if len(tokens) == 2:
                return ParsedCommand(
                    name=cmd_name,
                    required_role=Role.OWNER,
                    malformed_error=f"Usage: {two_word} <username>",
                )
            return None

        if head == "kickall":
            if len(tokens) == 2:
                return ParsedCommand(
                    name="kickall",
                    required_role=Role.OWNER,
                    malformed_error="Usage: kickall | kickall confirm",
                )
            return None

        if head == "start":
            if len(tokens) == 2:
                return ParsedCommand(
                    name="start_unknown",
                    required_role=Role.OWNER,
                    args=(tokens[1],),
                    malformed_error=(
                        f"Unknown game '{tokens[1]}'. Use: start quiz | start truth | "
                        "start dare | start elimination | start guessing | start challenge"
                    ),
                )
            if len(tokens) == 1:
                return ParsedCommand(
                    name="start_unknown",
                    required_role=Role.OWNER,
                    malformed_error=(
                        "Usage: start quiz | start truth | start dare | start elimination | start guessing"
                    ),
                )
            return None

        if head == "superman":
            if len(tokens) <= 2:
                return ParsedCommand(
                    name="superman_invalid",
                    required_role=Role.OWNER,
                    malformed_error="Usage: superman on | superman off | superman status",
                )
            return None

        if head == "announce":
            # Preserve exact casing and spacing after the 'announce' keyword.
            remainder = stripped[len(tokens[0]) :].strip()
            if remainder:
                return ParsedCommand(
                    name="announce",
                    required_role=Role.OWNER,
                    args=(remainder,),
                )
            return ParsedCommand(
                name="announce",
                required_role=Role.OWNER,
                malformed_error="Usage: announce <message>",
            )

        if head == "answer":
            active_game = self._ctx.game_manager.active_game
            remainder = stripped[len(tokens[0]) :].strip()
            if isinstance(active_game, QuizGame):
                if remainder:
                    return ParsedCommand(
                        name="answer",
                        required_role=Role.PLAYER,
                        args=(remainder,),
                    )
                return ParsedCommand(
                    name="answer",
                    required_role=Role.PLAYER,
                    malformed_error="Usage: answer <choice>",
                )
            return None

        if head == "guess":
            if len(tokens) == 2:
                if self._looks_like_number_or_short_attempt(tokens[1]):
                    return ParsedCommand(
                        name="guess",
                        required_role=Role.PLAYER,
                        args=(tokens[1],),
                    )
            return None

        if head == "kick":
            if len(tokens) == 2:
                return ParsedCommand(
                    name="kick",
                    required_role=Role.MODERATOR,
                    args=(tokens[1],),
                )
            return None

        if head == "unmute":
            if len(tokens) == 2:
                return ParsedCommand(
                    name="unmute",
                    required_role=Role.MODERATOR,
                    args=(tokens[1],),
                )
            return None

        if head == "mute":
            if len(tokens) in {2, 3}:
                if len(tokens) == 3 and not self._is_int_token(tokens[2]):
                    return ParsedCommand(
                        name="mute",
                        required_role=Role.MODERATOR,
                        malformed_error="Usage: mute <username> [seconds]",
                    )
                return ParsedCommand(
                    name="mute",
                    required_role=Role.MODERATOR,
                    args=tuple(tokens[1:]),
                )
            return None

        if head == "complete":
            if len(tokens) == 2:
                return ParsedCommand(
                    name="complete",
                    required_role=Role.OWNER,
                    args=(tokens[1],),
                )
            return None

        if head in {"give", "remove", "setcoins"}:
            if len(tokens) == 3 and self._is_int_token(tokens[2]):
                return ParsedCommand(
                    name=head,
                    required_role=Role.OWNER,
                    args=(tokens[1], tokens[2]),
                )
            if len(tokens) == 3 and (tokens[1].startswith("@") or head == "setcoins"):
                return ParsedCommand(
                    name=head,
                    required_role=Role.OWNER,
                    malformed_error=f"Usage: {head} <username> <amount>",
                )
            return None

        return None

    @staticmethod
    def _is_int_token(token: str) -> bool:
        try:
            int(token)
            return True
        except ValueError:
            return False

    def _looks_like_number_or_short_attempt(self, token: str) -> bool:
        if self._is_int_token(token):
            return True
        active = self._ctx.game_manager.active_game
        return active is not None and active.game_type == "guessing"

    async def dispatch(
        self,
        *,
        user: User,
        raw_message: str,
        is_whisper: bool = False,
    ) -> str | None:
        """Parse message, enforce centralized permissions, and execute the matched command."""
        parsed = self.parse(raw_message)
        if parsed is None:
            return None

        auth = await self._ctx.permissions.authorize(user.id, parsed.required_role)
        if not auth.allowed:
            logger.warning(
                "Unauthorized command '%s' by %s (%s, role=%s).",
                parsed.name,
                user.username,
                user.id,
                auth.role.name,
            )
            return auth.reason

        if parsed.malformed_error:
            return parsed.malformed_error

        logger.info(
            "Executing command '%s' by %s (%s, role=%s, whisper=%s).",
            parsed.name,
            user.username,
            user.id,
            auth.role.name,
            is_whisper,
        )

        name = parsed.name
        args = parsed.args

        # Player commands
        if name == "help":
            return await player_cmds.handle_help(self._ctx, user)
        if name == "games":
            return await player_cmds.handle_games(self._ctx, user)
        if name == "rules":
            return await player_cmds.handle_rules(self._ctx, user)
        if name == "profile":
            return await player_cmds.handle_profile(self._ctx, user)
        if name == "balance":
            return await player_cmds.handle_balance(self._ctx, user)
        if name == "daily":
            return await player_cmds.handle_daily(self._ctx, user)
        if name == "top":
            return await player_cmds.handle_top(self._ctx, user)
        if name == "stats":
            return await player_cmds.handle_stats(self._ctx, user)
        if name == "rank":
            return await player_cmds.handle_rank(self._ctx, user)
        if name == "online":
            return await player_cmds.handle_online(self._ctx, user)

        # Game player commands
        if name == "join":
            return await game_cmds.handle_join(self._ctx, user)
        if name == "leave":
            return await game_cmds.handle_leave(self._ctx, user)
        if name == "truth":
            return await game_cmds.handle_truth(self._ctx, user)
        if name == "dare":
            return await game_cmds.handle_dare(self._ctx, user)
        if name == "challenge":
            return await game_cmds.handle_challenge(self._ctx, user)
        if name == "guess":
            return await game_cmds.handle_guess(self._ctx, user, args[0])
        if name == "answer":
            return await game_cmds.handle_answer(self._ctx, user, args[0])

        # Moderator commands
        if name == "modhelp":
            return await mod_cmds.handle_modhelp(self._ctx, user)
        if name == "kick":
            return await mod_cmds.handle_kick(self._ctx, user, args[0])
        if name == "mute":
            dur = args[1] if len(args) > 1 else None
            return await mod_cmds.handle_mute(self._ctx, user, args[0], dur)
        if name == "unmute":
            return await mod_cmds.handle_unmute(self._ctx, user, args[0])

        # Owner commands
        if name == "kickall":
            return await owner_cmds.handle_kickall(self._ctx, user)
        if name == "kickall_confirm":
            return await owner_cmds.handle_kickall_confirm(self._ctx, user)
        if name == "mod_add":
            return await owner_cmds.handle_mod_add(self._ctx, user, args[0])
        if name == "mod_remove":
            return await owner_cmds.handle_mod_remove(self._ctx, user, args[0])
        if name == "mods":
            return await owner_cmds.handle_mods_list(self._ctx, user)
        if name == "give":
            return await owner_cmds.handle_give(self._ctx, user, args[0], args[1])
        if name == "remove":
            return await owner_cmds.handle_remove_coins(self._ctx, user, args[0], args[1])
        if name == "setcoins":
            return await owner_cmds.handle_setcoins(self._ctx, user, args[0], args[1])
        if name == "announce":
            return await owner_cmds.handle_announce(self._ctx, user, args[0])
        if name == "superman_on":
            return await owner_cmds.handle_superman(self._ctx, user, "on")
        if name == "superman_off":
            return await owner_cmds.handle_superman(self._ctx, user, "off")
        if name == "superman_status":
            return await owner_cmds.handle_superman(self._ctx, user, "status")
        if name == "start_quiz":
            return await owner_cmds.handle_start_game(self._ctx, user, "quiz")
        if name == "start_truth":
            return await owner_cmds.handle_start_game(self._ctx, user, "truth")
        if name == "start_dare":
            return await owner_cmds.handle_start_game(self._ctx, user, "dare")
        if name == "start_elimination":
            return await owner_cmds.handle_start_game(self._ctx, user, "elimination")
        if name == "start_guessing":
            return await owner_cmds.handle_start_game(self._ctx, user, "guessing")
        if name == "start_challenge":
            return await owner_cmds.handle_start_game(self._ctx, user, "challenge")
        if name == "startnow":
            return await owner_cmds.handle_startnow(self._ctx, user)
        if name == "stop":
            return await owner_cmds.handle_stop_game(self._ctx, user)
        if name == "complete":
            return await owner_cmds.handle_complete_challenge(self._ctx, user, args[0])
        if name == "shutdown":
            return await owner_cmds.handle_shutdown(self._ctx, user)

        return None
