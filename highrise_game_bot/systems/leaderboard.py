"""Leaderboard and global game statistics formatting."""

from __future__ import annotations

from database.repositories import GameRepository, PlayerRepository


class LeaderboardSystem:
    """Builds richest players and game statistics leaderboards."""

    def __init__(
        self,
        *,
        player_repo: PlayerRepository,
        game_repo: GameRepository,
    ) -> None:
        self._player_repo = player_repo
        self._game_repo = game_repo

    async def format_top_richest(self, limit: int = 5) -> str:
        players = await self._player_repo.get_top_richest(limit=limit)
        if not players:
            return "No registered players yet."
        lines = ["TOP RICHEST PLAYERS"]
        for idx, player in enumerate(players, start=1):
            lines.append(
                f"{idx}. {player.username} — {player.coins} Coins ({player.rank}, {player.wins}W)"
            )
        return "\n".join(lines)

    async def format_stats(self) -> str:
        stats = await self._game_repo.get_global_stats()
        top_winners = await self._player_repo.get_top_winners(limit=3)
        lines = [
            "GAME STATISTICS",
            f"Registered Players: {stats['total_players']}",
            f"Completed Games: {stats['completed_games']}",
            f"Total Coins in Circulation: {stats['total_coins']}",
        ]
        if top_winners:
            lines.append("Top Winners:")
            for idx, player in enumerate(top_winners, start=1):
                lines.append(
                    f"{idx}. {player.username} — {player.wins} wins / {player.games_played} games"
                )
        return "\n".join(lines)
