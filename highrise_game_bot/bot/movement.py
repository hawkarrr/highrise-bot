"""Movement event handler connecting Highrise movement events to Superman mode."""

from __future__ import annotations

from typing import Any

from highrise.models import AnchorPosition, Position, User

from systems.superman import SupermanSystem
from utils.logger import get_logger

logger = get_logger(__name__)


class MovementController:
    """Coordinates room avatar position tracking and Superman follow behavior."""

    def __init__(self, superman: SupermanSystem) -> None:
        self._superman = superman
        self._last_positions: dict[str, Position | AnchorPosition] = {}

    def record_position(self, user_id: str, position: Position | AnchorPosition) -> None:
        """Cache latest reported position for room users."""
        self._last_positions[user_id] = position

    def clear_user(self, user_id: str) -> None:
        self._last_positions.pop(user_id, None)

    def get_position(self, user_id: str) -> Position | AnchorPosition | None:
        return self._last_positions.get(user_id)

    async def on_user_move(
        self,
        *,
        user: User,
        destination: Position | AnchorPosition,
        highrise_client: Any,
        bot_id: str | None,
    ) -> None:
        """Handle Highrise `on_user_move` events safely."""
        self.record_position(user.id, destination)
        await self._superman.handle_user_move(
            user_id=user.id,
            destination=destination,
            highrise_client=highrise_client,
            bot_id=bot_id,
        )
