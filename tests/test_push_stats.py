"""Measure request classes using the same HTTP transport as the integration."""

from collections import Counter

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.livebox.push_stats import traffic_trace


async def test_traffic_trace() -> None:
    """Count event, device and other bodies separately without storing payloads."""
    stats: Counter[str] = Counter()

    async def echo(request: web.Request) -> web.Response:
        return web.Response(body=await request.read())

    app = web.Application()
    app.router.add_post("/", echo)
    async with (
        TestServer(app) as server,
        ClientSession(trace_configs=[traffic_trace(stats)]) as session,
    ):
        for kind, body in (
            ("events", {"events": ["Devices.Device"]}),
            ("devices", {"service": "Devices", "method": "get"}),
            ("other", {"service": "Network"}),
        ):
            async with session.post(server.make_url("/"), json=body) as response:
                size = len(await response.read())
            assert stats[f"http.{kind}.requests"] == 1
            assert stats[f"http.{kind}.tx"] == stats[f"http.{kind}.rx"] == size
