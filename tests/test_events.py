"""Tests for the events pushed by the Livebox."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiosysbus import EventChannel
from aiosysbus.exceptions import RetrieveFailed
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.livebox.const import CONF_PUSH_EVENTS, CONF_TRACKING_TIMEOUT

from .helpers import load_fixture

PHONE = "AA:AA:AA:AA:AA:01"
TABLET = "AA:AA:AA:AA:AA:02"


def _device(key: str, name: str) -> dict[str, Any]:
    """Return a connected wireless device."""
    return {
        "Key": key,
        "PhysAddress": key,
        "Name": name,
        "Active": True,
        "Tags": "lan edev mac physical wifi",
    }


def _changed(key: str, **attributes: Any) -> dict[str, Any]:
    """Return an event as sent by the router."""
    return {
        "data": {
            "handler": f"Devices.Device.{key}",
            "object": {"reason": "changed", "attributes": attributes},
        }
    }


class FakeChannel(EventChannel):
    """Event channel whose responses come from the test."""

    def __init__(self) -> None:
        """Init."""
        super().__init__(MagicMock())
        self.responses: asyncio.Queue[list[dict[str, Any]] | Exception] = (
            asyncio.Queue()
        )
        self.polling = 0
        self.timeout: float = 0

    async def async_poll(
        self, handlers: list[str], timeout: float = 30
    ) -> list[dict[str, Any]]:
        """Wait for the next response."""
        self.polling += 1
        self.timeout = timeout
        try:
            async with asyncio.timeout(timeout):
                response = await self.responses.get()
        finally:
            self.polling -= 1
        if isinstance(response, Exception):
            raise response
        return response

    async def push(
        self, hass: HomeAssistant, response: list[dict[str, Any]] | Exception
    ) -> None:
        """Send a response, and wait until it is handled."""
        self.responses.put_nowait(response)
        await asyncio.sleep(0.05)
        await hass.async_block_till_done(wait_background_tasks=False)


@pytest.fixture(name="channel")
def mock_channel(AIOSysbus: MagicMock) -> Iterator[FakeChannel]:
    """Replace the event channel, without the delays."""
    AIOSysbus.event_channel = FakeChannel()
    AIOSysbus.__devices["status"].append(_device(PHONE, "Phone"))
    with (
        patch("custom_components.livebox.coordinator.EVENTS_COOLDOWN", 0),
        patch("custom_components.livebox.coordinator.EVENTS_RETRY_DELAY", 0),
        patch("aiosysbus.events.EMPTY_RESPONSE_DELAY", 0),
    ):
        yield AIOSysbus.event_channel


async def _setup(
    hass: HomeAssistant, config_entry: ConfigEntry, timeout: int = 0
) -> None:
    """Set up the integration with the option on."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_PUSH_EVENTS: True,
            CONF_TRACKING_TIMEOUT: timeout,
        },
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


def _state(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return the state of an entity."""
    state = hass.states.get(entity_id)
    return state.state if state else None


async def test_no_listener_by_default(
    hass: HomeAssistant, config_entry: ConfigEntry, channel: FakeChannel
) -> None:
    """The channel is not used while the option is off."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert channel.polling == 0


async def test_events_refresh_devices(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """Departures, returns and new devices are seen without a full update."""
    await _setup(hass, config_entry)
    assert _state(hass, "device_tracker.phone") == "home"
    count = config_entry.runtime_data.data["count_wireless_devices"]
    AIOSysbus.deviceinfo.async_get_deviceinfo.reset_mock()
    phone = AIOSysbus.__devices["status"][-1]

    phone["Active"] = False
    AIOSysbus.__devices["status"].append(_device(TABLET, "Tablet"))
    await channel.push(
        hass, [_changed(PHONE, Active="0"), _changed(TABLET, Active="1")]
    )
    assert _state(hass, "device_tracker.phone") == "not_home"
    assert _state(hass, "device_tracker.tablet") == "home"
    assert config_entry.runtime_data.data["count_wireless_devices"] == count

    phone["Active"] = True
    await channel.push(hass, [_changed(PHONE, Active="1")])
    assert _state(hass, "device_tracker.phone") == "home"
    assert config_entry.runtime_data.data["count_wireless_devices"] == count + 1
    AIOSysbus.deviceinfo.async_get_deviceinfo.assert_not_awaited()


async def test_events_are_grouped_and_filtered(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """Band changes and unrelated events require no device reads."""
    await _setup(hass, config_entry)
    get_devices = AIOSysbus.devices.async_get_devices
    get_devices.reset_mock()

    statistics = _changed(PHONE, Active="1")
    statistics["data"]["object"]["reason"] = "Statistics"
    await channel.push(
        hass,
        [
            {},
            {"data": {"handler": "Devices.Device", "object": None}},
            _changed(PHONE, SignalStrength=-50),
            statistics,
        ],
    )
    get_devices.assert_not_awaited()

    await channel.push(hass, [_changed(PHONE, Active="0"), _changed(PHONE, Active="1")])
    get_devices.assert_not_awaited()
    assert _state(hass, "device_tracker.phone") == "home"

    get_devices.reset_mock()
    added = _changed(TABLET)
    added["data"]["object"]["reason"] = "wifi_device_added"
    await channel.push(hass, [added])
    get_devices.assert_awaited_once()


async def test_failed_refresh_keeps_devices(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A refresh that fails does not mark every device as away."""
    await _setup(hass, config_entry)
    AIOSysbus.devices.async_get_devices.side_effect = RetrieveFailed("boom")

    await channel.push(hass, [_changed(PHONE, Active="unknown")])

    assert _state(hass, "device_tracker.phone") == "home"


async def test_event_during_update(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A regular update does not restore devices older than an event."""
    await _setup(hass, config_entry)
    wan_status = AIOSysbus.nmc.async_get_wan_status.return_value

    async def _leave_during_update() -> dict[str, Any]:
        AIOSysbus.__devices["status"][-1]["Active"] = False
        await channel.push(hass, [_changed(PHONE, Active="0")])
        return wan_status

    AIOSysbus.nmc.async_get_wan_status.side_effect = _leave_during_update
    await asyncio.create_task(config_entry.runtime_data.async_refresh())

    assert PHONE not in config_entry.runtime_data.data["devices"]
    assert _state(hass, "device_tracker.phone") == "not_home"


async def test_listener_recovers_then_stops(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """The channel is opened again after an error, and closed before the logout."""
    await _setup(hass, config_entry)
    await channel.push(hass, RetrieveFailed("expired"))
    assert channel.polling == 1

    AIOSysbus.__devices["status"][-1]["Active"] = False
    await channel.push(hass, [_changed(PHONE, Active="0")])
    assert _state(hass, "device_tracker.phone") == "not_home"

    polling_at_logout = []
    AIOSysbus.async_logout.side_effect = lambda: polling_at_logout.append(
        channel.polling
    )
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert polling_at_logout == [0]


async def test_cancel_turned_into_error(
    hass: HomeAssistant, config_entry: ConfigEntry, channel: FakeChannel
) -> None:
    """The listener stops even when aiosysbus hides the cancellation."""
    calls = 0

    async def _poll(handlers: list[str], timeout: float = 30) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as error:
            raise RetrieveFailed("login failed") from error
        return []

    with patch.object(channel, "async_poll", _poll):
        await _setup(hass, config_entry)
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await asyncio.sleep(0.05)

    assert calls == 1


async def test_diagnostics_pause_the_listener(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    channel: FakeChannel,
) -> None:
    """The diagnostics get every event, then the integration listens again."""
    await _setup(hass, config_entry)
    listen_timeout = channel.timeout
    download = asyncio.create_task(
        get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    )
    async with asyncio.timeout(5):
        while channel.timeout == listen_timeout:
            await asyncio.sleep(0.01)
    assert channel.polling == 1
    channel.responses.put_nowait([_changed(PHONE, Active="0")])
    channel.responses.put_nowait(RetrieveFailed("end of the capture"))
    result = await download

    assert len(result["events"][0]["events"]) == 1
    assert result["events"][1]["error"] == "end of the capture"
    await asyncio.sleep(0)
    assert channel.polling == 1


async def test_livebox_6_capture(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A phone leaves, returns on 2.4 GHz, then moves to 5 GHz (issue #419)."""
    await _setup(hass, config_entry)
    phone = AIOSysbus.__devices["status"][-1]
    get_devices = AIOSysbus.devices.async_get_devices
    get_devices.reset_mock()
    states = []

    capture = load_fixture("issue_419_livebox6_events_sanitized.json")
    for poll in capture["events"]:
        events = poll.get("events", [])
        for event in events:
            active = event["data"]["object"]["attributes"].get("Active")
            if active is not None:
                phone["Active"] = active == "1"
        reads = config_entry.runtime_data.event_stats["avoided_reads"]
        await channel.push(hass, events)
        if config_entry.runtime_data.event_stats["avoided_reads"] > reads:
            states.append(_state(hass, "device_tracker.phone"))

    # Statistics and other updates never read the devices.
    assert states == ["not_home", "home", "not_home", "home"]
    get_devices.assert_not_awaited()


async def test_local_changes_and_reconciliation(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A known phone returns after a poll and stale IP data is corrected."""
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    phone = AIOSysbus.__devices["status"][-1]
    count = coordinator.data["count_wireless_devices"]
    reads = AIOSysbus.devices.async_get_devices
    reads.reset_mock()
    await channel.push(hass, [_changed(PHONE, Active="0")])
    assert coordinator.data["count_wireless_devices"] == count - 1
    reads.assert_not_awaited()
    phone["Active"] = False
    await coordinator.async_refresh()
    assert coordinator.event_stats["Active_checked"] == 1
    reads.reset_mock()
    await channel.push(
        hass,
        [
            _changed(PHONE, IPAddress="192.0.2.1"),
            _changed(PHONE, Active=True),
        ],
    )
    reads.assert_not_awaited()
    assert coordinator.data["devices"][PHONE]["IPAddress"] == "192.0.2.1"
    assert coordinator.data["count_wireless_devices"] == count
    assert _state(hass, "device_tracker.phone") == "home"
    phone.update(Active=True, IPAddress="192.0.2.2")
    await coordinator.async_refresh()
    assert coordinator.data["devices"][PHONE]["IPAddress"] == "192.0.2.2"
    assert coordinator.event_stats["IPAddress_mismatch"] == 1
    assert coordinator.event_stats["Active_mismatch"] == 0
    assert coordinator.event_stats["avoided_reads"] == 2


@pytest.mark.parametrize("reconnect", [True, False])
async def test_departure_timer(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    channel: FakeChannel,
    reconnect: bool,
) -> None:
    """A disconnect expires without polling unless a reconnect cancels it."""
    await _setup(hass, config_entry, timeout=10)
    await channel.push(hass, [_changed(PHONE, Active="0")])
    now = datetime.now(UTC)
    async_fire_time_changed(hass, now + timedelta(seconds=8))
    await hass.async_block_till_done()
    assert _state(hass, "device_tracker.phone") == "home"
    if reconnect:
        await channel.push(hass, [_changed(PHONE, Active="1")])
    async_fire_time_changed(hass, now + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert _state(hass, "device_tracker.phone") == ("home" if reconnect else "not_home")


async def test_fallback_reasons(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    channel: FakeChannel,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Count each reason once per read and keep device labels anonymous."""
    await _setup(hass, config_entry)
    reads = AIOSysbus.devices.async_get_devices
    reads.reset_mock()
    bad = _changed(PHONE, Active="?", IPAddress="malformed")
    await channel.push(hass, [bad, bad, _changed(TABLET, Active="1")])
    reads.assert_awaited_once()
    stats = config_entry.runtime_data.event_stats
    assert stats["fallback_reads"] == 1
    assert stats["fallback.invalid_active"] == stats["fallback.invalid_ip"] == 1
    assert stats["fallback.invalid_active.device_1"] == 1
    assert stats["fallback.unknown_device.device_2"] == 1
    await channel.push(hass, [_changed(PHONE, IPAddress="invalid")])
    assert stats["fallback.invalid_ip.device_1"] == 2
    assert stats["fallback_reads"] == 2
    assert PHONE not in str(stats) and TABLET not in str(stats)
    await channel.push(hass, [_changed(PHONE, Active="0")])
    assert reads.await_count == 2
    assert _state(hass, "device_tracker.phone") == "not_home"


async def test_independent_snapshot_rows(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    channel: FakeChannel,
) -> None:
    """An event during polling cannot suppress another device's departure."""
    tablet = _device(TABLET, "Tablet")
    AIOSysbus.__devices["status"].append(tablet)
    await _setup(hass, config_entry)
    tablet["Active"] = False
    wan = AIOSysbus.nmc.async_get_wan_status
    status = wan.return_value

    async def leave() -> dict[str, Any]:
        await channel.push(hass, [_changed(PHONE, Active="0")])
        return status

    wan.side_effect = leave
    await config_entry.runtime_data.async_refresh()
    assert _state(hass, "device_tracker.phone") == "not_home"
    assert _state(hass, "device_tracker.tablet") == "not_home"
    assert config_entry.runtime_data.event_stats["protected_rows"] == 1
    reads = AIOSysbus.devices.async_get_devices
    reads.reset_mock()
    added = _changed(TABLET)
    added["data"]["object"]["reason"] = "wifi_device_added"
    await channel.push(hass, [added, _changed(TABLET, Active="1", IPAddress="")])
    assert _state(hass, "device_tracker.tablet") == "home"
    await channel.push(hass, [added, _changed(TABLET, Active="1")])
    reads.assert_not_awaited()
    assert config_entry.runtime_data.event_stats["duplicates"] == 1


async def test_shadow_only(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    channel: FakeChannel,
) -> None:
    """A contradictory nested event is measured without affecting presence."""
    await _setup(hass, config_entry)
    event = _changed(PHONE)
    event["data"]["object"] = {
        "reason": "device_updated",
        "attributes": {PHONE: {"Active": False}},
    }
    await channel.push(hass, [event])
    assert _state(hass, "device_tracker.phone") == "home"
    await config_entry.runtime_data.async_refresh()
    stats = config_entry.runtime_data.event_stats
    assert stats["device_updated_checked"] == 1
    assert stats["device_updated_mismatch"] == 1
    assert stats["mismatch.device_updated.missed_arrival.device_1"] == 1
    assert PHONE not in str(stats)


async def test_missing_shadow_signal(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    channel: FakeChannel,
) -> None:
    """Track silent streams separately from conflicting predictions."""
    await _setup(hass, config_entry)
    event = _changed(PHONE)
    event["data"]["object"] = {
        "reason": "device_updated",
        "attributes": {PHONE: {"Active": False}},
    }
    await channel.push(hass, [event])
    AIOSysbus.__devices["status"][-1]["Active"] = False
    await config_entry.runtime_data.async_refresh()
    stats = config_entry.runtime_data.event_stats
    assert stats["wifi_transitions"] == 1
    assert stats["device_updated.matched"] == 1
    assert stats["wifi_device_updated.missing"] == stats["Active.missing"] == 1
    assert _state(hass, "device_tracker.phone") == "not_home"


async def test_disconnect_is_not_an_ip_prediction(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    channel: FakeChannel,
) -> None:
    """Clearing a cached IP locally must not count as a router IP event."""
    AIOSysbus.__devices["status"][-1]["IPAddress"] = "192.0.2.1"
    await _setup(hass, config_entry)
    await channel.push(hass, [_changed(PHONE, Active="0")])
    await channel.push(hass, [_changed(PHONE, Active="1")])
    await config_entry.runtime_data.async_refresh()
    stats = config_entry.runtime_data.event_stats
    assert stats["inferred_ip_clear"] == 1
    assert stats["IPAddress_checked"] == 0
    await channel.push(hass, [_changed(PHONE, IPAddress="")])
    await config_entry.runtime_data.async_refresh()
    assert stats["IPAddress_checked"] == stats["IPAddress_mismatch"] == 1
    assert stats["mismatch.IPAddress.missing_push.device_1"] == 1
