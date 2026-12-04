"""Async HTTPS Server-Sent Events (SSE) client for the RainBot public API."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from typing import Callable, List, Optional, Tuple

import httpx

from raincollector.utils.utils import Signal, rand_float

logger = logging.getLogger("raincollector.sse")


@dataclass(frozen=True)
class RainEvent:
    """Normalized rain event payload received from the RainBot SSE stream."""

    event: str
    scrap: float
    users: int


def parse_sse_payload(raw_data: str) -> Optional[RainEvent]:
    """Parse a JSON data payload from the RainBot SSE stream into a RainEvent."""
    text = raw_data.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("Failed to decode SSE JSON payload '%s': %s", text[:200], exc)
        return None

    if not isinstance(payload, dict):
        logger.warning("Unexpected SSE payload type: %s", type(payload).__name__)
        return None

    event_name = payload.get("event")
    if event_name not in ("rain_start", "rain_now", "rain_ended"):
        logger.debug("Ignoring unknown SSE event type: %s", event_name)
        return None

    try:
        scrap = float(payload.get("scrap", 0.0))
        users = int(payload.get("users", 0))
    except (TypeError, ValueError) as exc:
        logger.warning("Invalid numeric fields in SSE payload %s: %s", payload, exc)
        return None

    return RainEvent(event=str(event_name), scrap=scrap, users=users)


class RainSSEClient:
    """Persistent SSE stream consumer with heartbeat timeout detection and backoff."""

    def __init__(
        self,
        url: str = "https://rainbot.duckdns.org/api/v1/rain/stream/",
        heartbeat_timeout_s: float = 45.0,
        connect_timeout_s: float = 10.0,
        reconnect_min_delay_s: float = 1.0,
        reconnect_max_delay_s: float = 60.0,
        client_factory: Optional[Callable[[], httpx.AsyncClient]] = None,
    ) -> None:
        self.url = url
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.connect_timeout_s = connect_timeout_s
        self.reconnect_min_delay_s = reconnect_min_delay_s
        self.reconnect_max_delay_s = reconnect_max_delay_s
        self._client_factory = client_factory

        self.rain_start = Signal()
        self.rain_now = Signal()
        self.rain_ended = Signal()

        self._stop_event = asyncio.Event()
        self._connected = False
        self._task: Optional[asyncio.Task[None]] = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def update_settings(
        self,
        url: str,
        heartbeat_timeout_s: float,
        connect_timeout_s: float,
        reconnect_min_delay_s: float,
        reconnect_max_delay_s: float,
    ) -> None:
        """Update connection parameters dynamically (takes effect on next stream cycle)."""
        self.url = url
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.connect_timeout_s = connect_timeout_s
        self.reconnect_min_delay_s = reconnect_min_delay_s
        self.reconnect_max_delay_s = reconnect_max_delay_s

    def _build_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        timeout = httpx.Timeout(
            connect=self.connect_timeout_s,
            read=self.heartbeat_timeout_s,
            write=10.0,
            pool=10.0,
        )
        return httpx.AsyncClient(
            timeout=timeout,
            headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"},
            follow_redirects=True,
        )

    def _dispatch_event(self, event: RainEvent) -> None:
        if event.event == "rain_start":
            logger.info("SSE rain_start: scrap=%.2f, users=%d", event.scrap, event.users)
            self.rain_start.emit(event)
        elif event.event == "rain_now":
            logger.info("SSE rain_now: scrap=%.2f, users=%d", event.scrap, event.users)
            self.rain_now.emit(event)
        elif event.event == "rain_ended":
            logger.info("SSE rain_ended: scrap=%.2f, users=%d", event.scrap, event.users)
            self.rain_ended.emit(event)

    async def consume_lines(self, lines) -> None:
        """Parse an async iterator of SSE lines and dispatch completed events."""
        data_buffer: List[str] = []

        def _flush() -> None:
            if not data_buffer:
                return
            joined = "\n".join(data_buffer)
            data_buffer.clear()
            parsed = parse_sse_payload(joined)
            if parsed is not None:
                self._dispatch_event(parsed)

        async for raw_line in lines:
            if self._stop_event.is_set():
                break
            line = raw_line.rstrip("\r\n")
            if line == "":
                _flush()
                continue
            if line.startswith(":"):
                comment = line[1:].strip()
                if comment == "connected":
                    logger.info("SSE stream handshake confirmed (: connected).")
                elif comment == "ping":
                    logger.debug("SSE heartbeat received (: ping).")
                else:
                    logger.debug("SSE comment: %s", comment)
                continue
            if line.startswith("data:"):
                data_buffer.append(line[5:].lstrip(" "))
            elif line.startswith(("event:", "id:", "retry:")):
                # Standard SSE metadata fields; payload type is carried inside JSON `event`.
                logger.debug("SSE metadata line: %s", line)

        _flush()

    async def run_forever(self) -> None:
        """Maintain a persistent SSE connection with exponential backoff reconnects."""
        attempt = 0
        while not self._stop_event.is_set():
            try:
                logger.info("Connecting to RainBot SSE stream: %s", self.url)
                async with self._build_client() as client:
                    async with client.stream("GET", self.url) as response:
                        response.raise_for_status()
                        self._connected = True
                        attempt = 0
                        logger.info("Connected to RainBot SSE stream (HTTP %d).", response.status_code)
                        await self.consume_lines(response.aiter_lines())

                if not self._stop_event.is_set():
                    logger.warning("SSE stream closed by server; reconnecting...")
            except asyncio.CancelledError:
                logger.info("SSE client task cancelled.")
                raise
            except httpx.ReadTimeout:
                logger.warning(
                    "SSE heartbeat/read timeout (no data or ping for %.1fs); reconnecting...",
                    self.heartbeat_timeout_s,
                )
            except httpx.HTTPStatusError as exc:
                logger.error(
                    "SSE HTTP error %d from %s: %s",
                    exc.response.status_code,
                    self.url,
                    exc,
                )
            except httpx.HTTPError as exc:
                logger.warning("SSE network error (%s): %s", type(exc).__name__, exc)
            except Exception as exc:
                logger.exception("Unexpected error in SSE stream loop: %s", exc)
            finally:
                self._connected = False

            if self._stop_event.is_set():
                break

            attempt += 1
            base_delay = min(
                self.reconnect_max_delay_s,
                self.reconnect_min_delay_s * (2 ** (attempt - 1)),
            )
            jitter = rand_float(0.0, min(1.5, base_delay * 0.25))
            delay = round(min(self.reconnect_max_delay_s, base_delay + jitter), 2)
            logger.info("Reconnecting to SSE stream in %.2fs (attempt #%d)...", delay, attempt)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def start(self) -> asyncio.Task[None]:
        """Start the background SSE reader loop."""
        self._stop_event.clear()
        self._task = asyncio.create_task(self.run_forever(), name="rain_sse_client")
        return self._task

    async def stop(self) -> None:
        """Signal the SSE client to stop and wait for task cleanup."""
        self._stop_event.set()
        self._connected = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None


async def check_sse_stream(url: str, timeout_s: float = 10.0) -> Tuple[bool, str]:
    """Probe the SSE endpoint once and verify HTTP 200 and initial stream handshake."""
    timeout = httpx.Timeout(connect=timeout_s, read=timeout_s, write=timeout_s, pool=timeout_s)
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"},
            follow_redirects=True,
        ) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    return False, f"Unexpected HTTP status {response.status_code}"
                content_type = response.headers.get("content-type", "")
                if "text/event-stream" not in content_type.lower():
                    return False, f"Unexpected Content-Type: '{content_type}'"
                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if line:
                        return True, f"HTTP 200 ({content_type}), first frame: {line[:120]}"
                return False, "Stream closed immediately without data"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
