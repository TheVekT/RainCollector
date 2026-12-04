"""WebSocket client model representing a connected Chrome extension profile."""
import json
import logging
from typing import Any, Dict, Optional

default_logger = logging.getLogger("raincollector.ws_client")


class Websocket_client:
    """Represents a connected RainAssistant browser extension instance."""

    def __init__(self, client_id: str, websocket: Any, logger_instance: Optional[logging.Logger] = None) -> None:
        self.client_id = client_id
        self.websocket = websocket
        self.profile_name: Optional[str] = None
        self.is_paired = False
        self.info: Dict[str, Any] = {}
        self.logger = logger_instance or default_logger

    async def send(self, data: Any) -> None:
        """Send a JSON or text payload to this extension client."""
        label = self.profile_name or self.client_id
        try:
            if hasattr(self.websocket, "state"):
                from websockets.protocol import State

                if self.websocket.state != State.OPEN:
                    self.logger.warning(
                        "WebSocket for %s is not open (state=%s); skipping send.",
                        label,
                        self.websocket.state.name,
                    )
                    return

            message = json.dumps(data, ensure_ascii=False) if isinstance(data, (dict, list)) else str(data)
            self.logger.debug("Sending to %s: %s", label, data)
            await self.websocket.send(message)
        except Exception as exc:
            self.logger.error("Failed sending to %s: %s", label, exc)

    async def open_tab(self, url: Optional[str] = None) -> None:
        """Open a new browser tab in the client window."""
        command: Dict[str, Any] = {"type": "OPEN_TAB"}
        if url:
            command["url"] = url
        await self.send(command)

    async def get_tabs(self) -> None:
        """Request the list of currently open tabs from the extension."""
        await self.send({"type": "GET_TABS"})

    async def switch_tab(self, tab_id: int) -> None:
        """Activate a specific browser tab by ID."""
        await self.send({"type": "SWITCH_TAB", "tabId": tab_id})

    async def close_tab(self, tab_id: int) -> None:
        """Close a specific browser tab by ID."""
        await self.send({"type": "CLOSE_TAB", "tabId": tab_id})

    async def pair_successful(self) -> None:
        """Confirm pairing so the extension closes its temporary profile tab."""
        await self.send({"type": "PAIR_SUCCESSFUL"})
        self.is_paired = True

    def __repr__(self) -> str:
        return f"<Websocket_client id={self.client_id} profile={self.profile_name} paired={self.is_paired}>"
