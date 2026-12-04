"""Tests for RainBot SSE stream parsing and event dispatching."""
import asyncio

from raincollector.api.sse_client import RainEvent, RainSSEClient, parse_sse_payload


def test_parse_sse_payload_variants():
    ev = parse_sse_payload('{"event": "rain_start", "scrap": 32.34, "users": 17}')
    assert ev == RainEvent(event="rain_start", scrap=32.34, users=17)

    ev2 = parse_sse_payload('{"event": "rain_now", "scrap": 45.67, "users": 304}')
    assert ev2 == RainEvent(event="rain_now", scrap=45.67, users=304)

    ev3 = parse_sse_payload('{"event": "rain_ended", "scrap": 45.67, "users": 304}')
    assert ev3 == RainEvent(event="rain_ended", scrap=45.67, users=304)

    assert parse_sse_payload('{"event": "other"}') is None
    assert parse_sse_payload("not-json") is None
    assert parse_sse_payload("") is None


def test_consume_lines_dispatches_all_events():
    client = RainSSEClient()
    started = []
    now_events = []
    ended = []

    client.rain_start.connect(started.append)
    client.rain_now.connect(now_events.append)
    client.rain_ended.connect(ended.append)

    sample_lines = [
        ": connected",
        "",
        ": ping",
        "",
        'data: {"event": "rain_start", "scrap": 32.34, "users": 17}',
        "",
        ": ping",
        "",
        'data: {"event": "rain_now",',
        'data:  "scrap": 45.67, "users": 304}',
        "",
        'data: {"event": "rain_ended", "scrap": 45.67, "users": 304}',
        "",
    ]

    async def _aiter(items):
        for item in items:
            yield item

    asyncio.run(client.consume_lines(_aiter(sample_lines)))

    assert started == [RainEvent(event="rain_start", scrap=32.34, users=17)]
    assert now_events == [RainEvent(event="rain_now", scrap=45.67, users=304)]
    assert ended == [RainEvent(event="rain_ended", scrap=45.67, users=304)]
