"""Aggregate Livebox traffic and compare presence signals without storing payloads."""

import json
from collections import Counter
from types import SimpleNamespace
from typing import Any

from aiohttp import ClientSession, TraceConfig

REASONS = {
    "changed",
    "device_updated",
    "wifi_device_updated",
    "Statistics",
    "add",
    "delete",
    "device_added",
    "wifi_device_added",
    "device_deleted",
    "wifi_device_deleted",
    "topology_changed",
}


def traffic_trace(stats: Counter[str]) -> TraceConfig:
    """Count outgoing Sysbus JSON requests and decoded body bytes, excluding headers."""
    trace = TraceConfig()

    async def sent(session: ClientSession, ctx: SimpleNamespace, params: Any) -> None:
        if not hasattr(ctx, "kind"):
            ctx.kind = "other"
            try:
                payload = json.loads(params.chunk)
            except ValueError, UnicodeError:
                stats["http.unclassified"] += 1
            else:
                if isinstance(payload, dict):
                    if "events" in payload:
                        ctx.kind = "events"
                    elif (
                        payload.get("service") == "Devices"
                        and payload.get("method") == "get"
                    ):
                        ctx.kind = "devices"
            stats[f"http.{ctx.kind}.requests"] += 1
        stats[f"http.{ctx.kind}.tx"] += len(params.chunk)

    async def received(
        session: ClientSession, ctx: SimpleNamespace, params: Any
    ) -> None:
        stats[f"http.{getattr(ctx, 'kind', 'other')}.rx"] += len(params.chunk)

    trace.on_request_chunk_sent.append(sent)
    trace.on_response_chunk_received.append(received)
    return trace


class PushStats:
    """Compare final values per device and stream at the next snapshot."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.aliases: dict[str, str] = {}
        self.pending: dict[tuple[str, str], tuple[Any, float]] = {}
        self.departures: dict[str, float] = {}
        self.active: set[str] = set()
        self.snapshot_at = -1.0

    def baseline(self, devices: dict[str, Any]) -> None:
        """Track Wi-Fi transitions even if an event stream is silent."""
        self.active = {
            key
            for key, row in devices.items()
            if row.get("Active") and "wifi" in str(row.get("Tags", "")).split()
        }

    def alias(self, key: str) -> str:
        """Return a run-local label."""
        if key not in self.aliases and len(self.aliases) >= 256:
            return "other"
        return self.aliases.setdefault(key, f"device_{len(self.aliases) + 1}")

    def observe(self, event: dict[str, Any], now: float) -> None:
        """Observe nested events without feeding them into presence decisions."""
        data = event.get("data")
        obj = data.get("object") if isinstance(data, dict) else None
        if not isinstance(obj, dict):
            self.counts["event.malformed"] += 1
            return
        reason = str(obj.get("reason", ""))
        self.counts[f"event.{reason if reason in REASONS else 'other'}"] += 1
        attrs = obj.get("attributes")
        if reason not in ("device_updated", "wifi_device_updated") or not isinstance(
            attrs, dict
        ):
            return
        for key, fields in attrs.items():
            if isinstance(fields, dict) and isinstance(fields.get("Active"), bool):
                self.pending[key.upper(), reason] = (fields["Active"], now)
                self.counts[f"{reason}.signals"] += 1

    def compare(self, devices: dict[str, Any], started: float, now: float) -> None:
        """Exclude observations that raced the snapshot request."""
        if started < self.snapshot_at:
            self.counts["stale_comparisons"] += 1
            return
        self.snapshot_at = started
        previous = self.active
        self.baseline(devices)
        for key in previous ^ self.active:
            self.counts["wifi_transitions"] += 1
            for source in ("Active", "device_updated", "wifi_device_updated"):
                signal = self.pending.get((key, source))
                if signal is None:
                    self.counts[f"{source}.missing"] += 1
                elif signal[1] >= started:
                    self.counts[f"{source}.raced"] += 1
                elif signal[0] == (key in self.active):
                    self.counts[f"{source}.matched"] += 1
                else:
                    self.counts[f"{source}.conflict"] += 1
        for (key, field), (expected, at) in list(self.pending.items()):
            if at >= started:
                continue
            del self.pending[key, field]
            if field == "IPAddress" and key not in devices:
                continue
            actual = devices.get(key, {}).get(
                "IPAddress" if field == "IPAddress" else "Active"
            )
            if field != "IPAddress":
                actual = bool(actual)
            self.counts[f"{field}_checked"] += 1
            if expected != actual:
                self.counts[f"{field}_mismatch"] += 1
                direction = (
                    "different"
                    if field == "IPAddress"
                    else ("missed_departure" if expected else "missed_arrival")
                )
                self.counts[f"mismatch.{field}.{direction}.{self.alias(key)}"] += 1
                self.counts[f"{field}_mismatch_age_ms"] += int(1000 * (now - at))

    def presence(self, key: str, active: bool, now: float) -> None:
        """Bucket reconnects by time since the first debounced disconnect."""
        if not active:
            self.departures.setdefault(key, now)
        elif (start := self.departures.pop(key, None)) is not None:
            duration = now - start
            bucket = next((str(t) for t in (10, 20, 30, 60) if duration <= t), "over60")
            self.counts[f"reconnect.{bucket}.{self.alias(key)}"] += 1
