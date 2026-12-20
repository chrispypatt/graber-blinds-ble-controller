import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from graber.bluetooth.ble_transport import ScannerHealthEvent, ScannerPhase
from graber.bluetooth.discovery_recovery import DiscoveryRecovery


def fixture(*, enabled=True, permit=True, restart_succeeds=True, healthy=False):
    sample = SimpleNamespace(now=0.0, owner=":1.1", actions=[])

    @asynccontextmanager
    async def maintenance():
        sample.actions.append("drain")
        yield permit

    @asynccontextmanager
    async def paused():
        sample.actions.append("pause")
        yield
        sample.actions.append("resume")

    async def probe(blind, radio):
        sample.actions.append(("read", blind, radio))
        if sample.owner == ":1.1" and not healthy:
            raise TimeoutError

    async def owner():
        return sample.owner

    async def restart():
        sample.actions.append("restart")
        if restart_succeeds:
            sample.owner = ":1.2"
        return restart_succeeds

    async def close():
        sample.actions.append("close_idle")

    async def refresh():
        sample.actions.append("resolve")

    engine = DiscoveryRecovery(
        SimpleNamespace(resolved_devices=lambda: {"left": "hci1", "right": "hci2"}),
        SimpleNamespace(bluetooth_maintenance=maintenance, close_idle_sessions=close, probe_status=probe),
        SimpleNamespace(reset_discovery=lambda: sample.actions.append("clear")),
        {"left": "one", "right": "two"}, paused, refresh, lambda *_: None,
        owner=owner, restart=restart, enabled=lambda: enabled, clock=lambda: sample.now,
    )
    return sample, engine


async def feed_stall(sample, engine, devices=("hci1", "hci2"), error=None):
    await engine.check()
    for moment in (1, 32, 63, 94, 125):
        sample.now = moment
        for device in devices:
            engine.scanner_event(ScannerHealthEvent(
                device, ScannerPhase.BLOCKED, error or TimeoutError(),
            ))
        await engine.check()


def test_incident_recovers_once_and_verifies_both_radios_after_owner_turnover():
    async def scenario():
        sample, engine = fixture()
        await feed_stall(sample, engine)
        assert engine.state == "recovered"
        assert sample.actions == [
            "drain", ("read", "one", "left"), ("read", "two", "right"), "pause",
            "close_idle", "restart", "clear", "resolve", "resume",
            ("read", "one", "left"), ("read", "two", "right"),
        ]
        await engine.check()
        assert sample.actions.count("restart") == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["one_radio", "healthy_probe", "drain_busy", "disabled"])
def test_no_restart_for_single_radio_healthy_probe_busy_or_disabled(case):
    async def scenario():
        sample, engine = fixture(
            enabled=case != "disabled", permit=case != "drain_busy", healthy=case == "healthy_probe",
        )
        await feed_stall(sample, engine, ("hci1",) if case == "one_radio" else ("hci1", "hci2"))
        assert "restart" not in sample.actions
        assert "clear" not in sample.actions
        if case == "disabled":
            assert engine.state == "restart_disabled"
        if case == "drain_busy":
            assert sample.actions == ["drain"]
    asyncio.run(scenario())


def test_external_bluez_restart_recovers_quarantined_scans_without_helper():
    async def scenario():
        sample, engine = fixture(enabled=False)
        await engine.check()
        sample.owner = ":1.2"
        await engine.check()
        assert engine.state == "recovered"
        assert "clear" in sample.actions
        assert "restart" not in sample.actions
    asyncio.run(scenario())


def test_missing_owner_turnover_latches_failed_restart():
    async def scenario():
        sample, engine = fixture(restart_succeeds=False)
        async def no_turnover(_owner):
            return None
        engine._wait_for_owner = no_turnover
        await feed_stall(sample, engine)
        assert engine.state == "restart_unverified"
        assert "clear" not in sample.actions
        sample.now += 31
        await engine.check()
        assert sample.actions.count("restart") == 1
    asyncio.run(scenario())


def test_structured_dbus_timeout_qualifies():
    class NoReply(Exception):
        dbus_error = "org.freedesktop.DBus.Error.NoReply"

    async def scenario():
        sample, engine = fixture()
        await feed_stall(sample, engine, error=NoReply())
        assert engine.state == "recovered"
    asyncio.run(scenario())


def test_probe_that_authenticates_but_cannot_read_suppresses_reset():
    async def scenario():
        sample, engine = fixture()

        async def auth_only(_blind, _radio):
            engine.authenticated_contact()
            raise TimeoutError

        engine.controller.probe_status = auth_only
        await feed_stall(sample, engine)
        assert "restart" not in sample.actions
    asyncio.run(scenario())
