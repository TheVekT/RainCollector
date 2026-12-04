"""Model pairing a browser extension WebSocket client with its OS window."""
import logging
from typing import Optional

from raincollector.models.websocket_client import Websocket_client
from raincollector.models.window import pygetWindow


class AccountWindow:
    """Represents one browser profile ready for rain collection."""

    def __init__(
        self,
        extension: Websocket_client,
        window: pygetWindow,
        logger_instance: Optional[logging.Logger] = None,
    ) -> None:
        self.extension = extension
        self.window = window
        self.rain_connected = False
        self.logger = logger_instance or logging.getLogger("raincollector.account")
