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


def test_private_discrepancy_logs(caplog) -> None:
    """Matching updates stay quiet, only the last five safe values are printed."""
    from custom_components.livebox.push_stats import PushStats

    stats = PushStats()
    key = "AA:BB:CC:DD:EE:FF"
    for i in range(1, 7):
        stats.observe(
            {
                "data": {
                    "handler": f"Devices.Device.{key}",
                    "object": {
                        "reason": "changed",
                        "attributes": {"IPAddress": f"192.0.2.{i}"},
                    },
                }
            },
            i,
        )
    stats.pending[key, "IPAddress"] = ("192.0.2.6", 6)
    stats.compare({key: {"IPAddress": "192.0.2.6"}}, 7, 8, "regular")
    assert not caplog.records
    stats.pending[key, "IPAddress"] = ("192.0.2.6", 9)
    stats.compare({key: {"IPAddress": "192.0.2.7"}}, 10, 11, "fallback")
    assert "expected=ip_6 observed=ip_7" in caplog.text
    assert "source=fallback" in caplog.text
    assert "ip_1" not in caplog.text and "ip_2" in caplog.text
    assert key not in caplog.text and "192.0.2" not in caplog.text


def test_late_signal(caplog) -> None:
    """A matching event after a snapshot is distinguished from silence."""
    from custom_components.livebox.push_stats import PushStats

    stats = PushStats()
    key = "AA:BB:CC:DD:EE:FF"
    devices = {key: {"Active": True, "Tags": "wifi"}}
    stats.compare(devices, 1, 2, "regular")
    stats.observe(
        {
            "data": {
                "handler": f"Devices.Device.{key}",
                "object": {"reason": "changed", "attributes": {"Active": "1"}},
            }
        },
        3,
    )
    stats.compare(devices, 4, 5, "regular")
    assert stats.counts["Active.late_match"] == 1
    assert stats.counts["device_updated.unresolved"] == 1
    assert "kind=late_match" in caplog.text
    assert key not in caplog.text
