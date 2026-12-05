"""Player profile registration, retrieval, and rank helpers."""

from __future__ import annotations

from database.models import PlayerRecord
from database.repositories import PlayerRepository
from utils.messages import format_profile_card


class ProfileSystem:
    """Manages persistent player profiles and rank presentation."""

    def __init__(self, player_repo: PlayerRepository) -> None:
        self._player_repo = player_repo

    async def register_or_refresh(self, user_id: str, username: str) -> PlayerRecord:
        return await self._player_repo.ensure_player(user_id, username)

    async def get_profile(self, user_id: str, username: str) -> PlayerRecord:
        return await self._player_repo.ensure_player(user_id, username)

    async def format_profile_message(self, user_id: str, username: str) -> str:
        profile = await self.get_profile(user_id, username)
        return format_profile_card(profile)

    async def format_rank_message(self, user_id: str, username: str) -> str:
        profile = await self.get_profile(user_id, username)
        return (
            f"{profile.username} — Rank: {profile.rank} | "
            f"Wins: {profile.wins} | Games: {profile.games_played} | Coins: {profile.coins}"
        )
