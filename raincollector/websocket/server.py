"""Local WebSocket server for communicating with the RainAssistant browser extension."""
import asyncio
import errno
import json
import logging
import traceback
from typing import Any, Callable, Dict, Optional
import uuid

import websockets

from raincollector.models.websocket_client import Websocket_client

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 42332

logger = logging.getLogger("raincollector.ws_server")


class WebSocketServer:
    """Async WebSocket server managing connected browser extension profiles."""

    def __init__(
        self,
        logger_instance: Optional[logging.Logger] = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
    ) -> None:
        self.host = host
        self.port = port
        self._server: Optional[Any] = None
        self._started = False
        self.logger = logger_instance or logger

        self._clients: Dict[str, Websocket_client] = {}
        self.on_connect: Optional[Callable[[Websocket_client], Any]] = None
        self.on_disconnect: Optional[Callable[[Websocket_client], Any]] = None
        self.on_client_init: Optional[Callable[[Websocket_client], Any]] = None
        self.on_tabs_list: Optional[Callable[[str, list], Any]] = None

    async def _invoke_callback(self, callback: Optional[Callable[..., Any]], *args: Any) -> None:
        if callback is None:
            return
        result = callback(*args)
        if asyncio.iscoroutine(result):
            await result

    async def _handler(self, ws: Any) -> None:
        """Handle a single extension WebSocket connection."""
        client_id = str(uuid.uuid4())
        client = Websocket_client(client_id, ws, self.logger)
        self._clients[client_id] = client

        self.logger.info("Extension client connected: %s (total: %d)", client_id, len(self._clients))

        try:
            try:
                await self._invoke_callback(self.on_connect, client)
            except Exception as exc:
                self.logger.error("Error in on_connect callback: %s", exc)

            async for message in ws:
                try:
                    if not isinstance(message, str):
                        self.logger.debug(
                            "Received binary frame from %s (%d bytes)",
                            client.profile_name or client_id,
                            len(message),
                        )
                        continue

                    data = json.loads(message)
                    msg_type = data.get("type")

                    if msg_type == "INIT":
                        profile_name = data.get("profileName")
                        if profile_name:
                            client.profile_name = str(profile_name)
                            self.logger.info("Extension client identified as profile '%s'", profile_name)
                            try:
                                await self._invoke_callback(self.on_client_init, client)
                            except Exception as exc:
                                self.logger.error(
                                    "Error in on_client_init for '%s': %s", profile_name, exc
                                )
                    elif msg_type == "PING":
                        self.logger.debug("PING from %s -> sending PONG", client.profile_name or client_id)
                        await client.send({"type": "PONG"})
                    elif msg_type == "PONG":
                        self.logger.debug("PONG from %s", client.profile_name or client_id)
                    elif msg_type == "TAB_OPENED":
                        self.logger.info(
                            "Tab opened for %s: id=%s url=%s",
                            client.profile_name or client_id,
                            data.get("tabId"),
                            data.get("url"),
                        )
                    elif msg_type == "TABS_LIST":
                        tabs = data.get("tabs", [])
                        self.logger.debug(
                            "Received %d tabs for %s", len(tabs), client.profile_name or client_id
                        )
                        if self.on_tabs_list and client.profile_name:
                            try:
                                await self._invoke_callback(self.on_tabs_list, client.profile_name, tabs)
                            except Exception as exc:
                                self.logger.error(
                                    "Error in on_tabs_list for '%s': %s", client.profile_name, exc
                                )
                    elif msg_type == "TAB_SWITCHED":
                        self.logger.debug(
                            "Switched to tab id=%s for %s",
                            data.get("tabId"),
                            client.profile_name or client_id,
                        )
                    elif msg_type == "TAB_CLOSED":
                        self.logger.debug(
                            "Closed tab id=%s for %s",
                            data.get("tabId"),
                            client.profile_name or client_id,
                        )
                    elif msg_type == "ERROR":
                        self.logger.error(
                            "Extension error from %s: %s",
                            client.profile_name or client_id,
                            data.get("message"),
                        )
                    else:
                        self.logger.debug(
                            "Unknown message type '%s' from %s",
                            msg_type,
                            client.profile_name or client_id,
                        )
                except json.JSONDecodeError:
                    self.logger.warning(
                        "Invalid JSON from %s: %s",
                        client.profile_name or client_id,
                        message[:120],
                    )
                except Exception as exc:
                    self.logger.error(
                        "Error processing message from %s: %s",
                        client.profile_name or client_id,
                        exc,
                    )
        except websockets.exceptions.ConnectionClosed as cc:
            self.logger.info(
                "Extension client disconnected: %s (code=%s)",
                client.profile_name or client_id,
                cc.code,
            )
        except Exception as exc:
            self.logger.error(
                "Unhandled exception in WS handler for %s: %s\n%s",
                client.profile_name or client_id,
                exc,
                traceback.format_exc(),
            )
        finally:
            self._clients.pop(client_id, None)
            self.logger.debug(
                "Removed client %s (remaining: %d)",
                client.profile_name or client_id,
                len(self._clients),
            )
            try:
                await self._invoke_callback(self.on_disconnect, client)
            except Exception as exc:
                self.logger.error("Error in on_disconnect callback: %s", exc)

    async def start(self) -> None:
        """Start listening for local browser extension WebSocket connections."""
        if self._started:
            self.logger.warning("WebSocket server already running on %s:%d", self.host, self.port)
            return

        try:
            self._server = await websockets.serve(
                self._handler,
                self.host,
                self.port,
                ping_interval=20,
                ping_timeout=10,
                close_timeout=10,
            )
            self._started = True
            self.logger.info("WebSocket server listening on ws://%s:%d", self.host, self.port)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                self.logger.error(
                    "Port %d is already in use; stop the other instance or change browser.ws_port.",
                    self.port,
                )
            else:
                self.logger.error("Failed to start WebSocket server: %s", exc)
            raise

    async def stop(self) -> None:
        """Stop the WebSocket server and close all active client sockets."""
        if not self._started or not self._server:
            return

        self.logger.info("Stopping WebSocket server (%d active clients)...", len(self._clients))
        for client_id, client in list(self._clients.items()):
            try:
                await client.websocket.close(code=1001, reason="Server shutdown")
            except Exception as exc:
                self.logger.debug("Error closing client %s: %s", client_id, exc)

        self._server.close()
        await self._server.wait_closed()
        self._server = None
        self._started = False
        self._clients.clear()
        self.logger.info("WebSocket server stopped.")

    async def send(self, client_id: str, data: Any) -> bool:
        """Send a payload to a specific client by client_id."""
        client = self._clients.get(client_id)
        if not client:
            self.logger.warning("WebSocket client %s not found", client_id)
            return False
        await client.send(data)
        return True

    async def broadcast(self, data: Any) -> int:
        """Broadcast a payload to all connected clients."""
        sent_count = 0
        for client_id, client in list(self._clients.items()):
            try:
                await client.send(data)
                sent_count += 1
            except Exception as exc:
                self.logger.error("Broadcast error for client %s: %s", client_id, exc)
        return sent_count

    def list_clients(self) -> Dict[str, Websocket_client]:
        return self._clients.copy()

    def get_client_by_profile(self, profile_name: str) -> Optional[Websocket_client]:
        for client in self._clients.values():
            if client.profile_name == profile_name:
                return client
        return None

    def list_profiles(self) -> Dict[str, Websocket_client]:
        return {
            client.profile_name: client
            for client in self._clients.values()
            if client.profile_name
        }

    def num_clients(self) -> int:
        return len(self._clients)
