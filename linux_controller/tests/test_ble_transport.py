import asyncio
from types import SimpleNamespace

import pytest

import graber.bluetooth.ble_transport as ble_transport
from graber.bluetooth.adapter_manager import AdapterUnavailable
from graber.bluetooth.ble_transport import BleakConnection, BleakTransport
from graber.bluetooth.bluez_observer import BluezConnectPhases, BluezPhaseObserver
from graber.bluetooth.errors import BleErrorCategory, categorize_ble_error


class FakeDevice:
    def __init__(self, address="11:22:33:44:55:66", name="RRBZ_TEST"):
        self.address = address
        self.name = name


class FakeAdvertisement:
    local_name = "RRBZ_TEST"
    rssi = -52
    manufacturer_data = {1: b"\x00\x00\x2a\x64"}


class FakeScanner:
    instances = []

    def __init__(self, detection_callback, adapter):
        self.callback = detection_callback
        self.adapter = adapter
        self.started = False
        self.stopped = False
        self.__class__.instances.append(self)

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_exc):
        await self.stop()

    def emit(self, device=None, advertisement=None):
        self.callback(device or FakeDevice(), advertisement or FakeAdvertisement())


def make_transport():
    transport = object.__new__(BleakTransport)
    transport._phase_observer = BluezPhaseObserver()
    transport._client_type = object
    transport._scanner_type = FakeScanner
    transport._advertisements = {}
    transport._advertisement_events = {}
    transport._monitored_adapters = set()
    FakeScanner.instances.clear()
    return transport


def test_monitor_updates_callback_and_discover_reuses_scanned_device():
    async def scenario():
        transport = make_transport()
        observed = []
        monitor = asyncio.create_task(
            transport.monitor_advertisements(
                "hci9", observed.append, 30, {"11:22:33:44:55:66"}
            )
        )
        await asyncio.sleep(0)
        scanner = FakeScanner.instances[0]
        scanner.emit(FakeDevice("AA:BB:CC:DD:EE:FF"))
        assert observed == []
        device = FakeDevice()
        scanner.emit(device)

        discovered = await transport.discover(device.address, "hci9", 0.1)
        assert discovered.device is device
        assert discovered.rssi == -52
        assert observed == [discovered]
        assert len(FakeScanner.instances) == 1

        monitor.cancel()
        try:
            await monitor
        except asyncio.CancelledError:
            pass
        assert scanner.stopped is True

    asyncio.run(scenario())


def test_discover_waits_for_active_monitor_instead_of_starting_another_scan():
    async def scenario():
        transport = make_transport()
        monitor = asyncio.create_task(
            transport.monitor_advertisements("hci9", lambda _device: None, 30)
        )
        await asyncio.sleep(0)
        discovery = asyncio.create_task(
            transport.discover("11:22:33:44:55:66", "hci9", 0.2)
        )
        await asyncio.sleep(0)
        FakeScanner.instances[0].emit()
        found = await discovery
        assert found.address == "11:22:33:44:55:66"
        assert len(FakeScanner.instances) == 1
        monitor.cancel()
        try:
            await monitor
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


def test_discover_without_monitor_returns_first_matching_advertisement():
    async def scenario():
        transport = make_transport()
        discovery = asyncio.create_task(
            transport.discover("11:22:33:44:55:66", "hci9", 0.2)
        )
        await asyncio.sleep(0)
        scanner = FakeScanner.instances[0]
        scanner.emit(FakeDevice("AA:BB:CC:DD:EE:FF"))
        assert not discovery.done()
        matching = FakeDevice()
        scanner.emit(matching)
        scanner.emit(FakeDevice())
        assert (await discovery).device is matching
        assert scanner.stopped

    asyncio.run(scenario())


def test_connection_error_category_prefers_structured_causes():
    error = RuntimeError("characteristic unavailable")
    error.dbus_error = "org.bluez.Error.NotReady"
    assert categorize_ble_error(error) is BleErrorCategory.ADAPTER_UNAVAILABLE
    assert categorize_ble_error(AdapterUnavailable("radio missing")) is BleErrorCategory.ADAPTER_UNAVAILABLE
    assert categorize_ble_error(TimeoutError("not connected")) is BleErrorCategory.TIMEOUT
    assert categorize_ble_error(RuntimeError("not connected")) is BleErrorCategory.DISCONNECTED


@pytest.mark.parametrize(
    ("dbus_error", "peer_retained"),
    [
        ("org.freedesktop.DBus.Error.UnknownObject", True),
        ("org.bluez.Error.Failed", True),
        ("org.bluez.Error.NotReady", False),
    ],
)
def test_connect_failure_discards_only_affected_advertisements(dbus_error, peer_retained):
    class ConnectError(RuntimeError):
        pass

    class FailingClient:
        def __init__(self, _device, **_kwargs):
            pass

        async def connect(self):
            error = ConnectError(dbus_error)
            error.dbus_error = dbus_error
            raise error

    async def scenario():
        transport = make_transport()
        transport._client_type = FailingClient
        discovered = transport._discovered(FakeDevice(), FakeAdvertisement())
        peer = transport._discovered(FakeDevice("AA:BB:CC:DD:EE:FF"), FakeAdvertisement())
        transport._remember("hci9", discovered)
        transport._remember("hci9", peer)
        transport._remember("hci8", discovered)
        with pytest.raises(ConnectError):
            await transport.connect(discovered, "hci9", 0.1)
        assert ("hci9", discovered.address) not in transport._advertisements
        assert await transport.discover(discovered.address, "hci8", 0.1) is discovered
        if peer_retained:
            assert await transport.discover(peer.address, "hci9", 0.1) is peer
        else:
            assert ("hci9", peer.address) not in transport._advertisements

    asyncio.run(scenario())


def test_connect_metrics_track_only_attempt_device_and_count_hidden_reconnects():
    async def scenario():
        transport = make_transport()
        observer = BluezPhaseObserver()
        transport._phase_observer = observer
        device = FakeDevice()
        device.details = {"path": "/org/bluez/hci9/dev_11_22_33_44_55_66"}
        path = device.details["path"]

        async def subscribe():
            return True

        def signal(signal_path, **properties):
            observer._on_message(SimpleNamespace(
                path=signal_path,
                message_type=SimpleNamespace(name="SIGNAL"),
                interface="org.freedesktop.DBus.Properties",
                member="PropertiesChanged",
                signature="sa{sv}as",
                body=["org.bluez.Device1", {
                    key: SimpleNamespace(value=value) for key, value in properties.items()
                }, []],
            ))

        class Client:
            def __init__(self, _device, **_kwargs):
                pass

            async def connect(self):
                signal("/org/bluez/hci8/dev_11_22_33_44_55_66", Connected=True)
                signal(path, Connected=True)
                signal(path, Connected=False)
                signal(path, Connected=True)
                signal(path, ServicesResolved=True)

        observer.ensure_subscribed = subscribe
        transport._client_type = Client
        found = transport._discovered(device, FakeAdvertisement())
        connection = await transport.connect(found, "hci9", 0.1)
        metrics = connection.connection_phase_metrics
        assert metrics["bluez_link_up_count"] == 2
        assert metrics["bluez_link_drop_count"] == 1
        assert 0 <= metrics["bluez_first_link_ms"] <= metrics["bluez_last_link_ms"]
        assert 0 <= metrics["bluez_service_resolution_ms"]
        assert metrics["bluez_last_link_ms"] <= metrics["bluez_services_resolved_ms"]
        assert all(isinstance(value, (int, float)) for value in metrics.values())
        assert observer.pending == {}

    asyncio.run(scenario())


def test_monitor_failure_discards_cached_devices():
    class FailingScanner(FakeScanner):
        async def start(self):
            raise RuntimeError("adapter is not available")

    async def scenario():
        transport = make_transport()
        transport._scanner_type = FailingScanner
        discovered = transport._discovered(FakeDevice(), FakeAdvertisement())
        transport._remember("hci9", discovered)
        try:
            await transport.monitor_advertisements("hci9", lambda _device: None, 30)
        except RuntimeError:
            pass
        else:
            raise AssertionError("monitor should fail")
        assert transport._advertisements == {}
        assert "hci9" not in transport._monitored_adapters

    asyncio.run(scenario())


def test_bluez_cleanup_operations_are_bounded(monkeypatch):
    monkeypatch.setattr(ble_transport, "BLUEZ_CLEANUP_TIMEOUT_S", 0.01)

    class HangingClient:
        is_connected = True

        async def disconnect(self):
            await asyncio.Event().wait()

    class HangingScanner(FakeScanner):
        async def start(self):
            await asyncio.Event().wait()

    async def scenario():
        connection = BleakConnection(HangingClient())
        try:
            await connection.disconnect()
        except TimeoutError:
            pass
        else:
            raise AssertionError("disconnect cleanup should time out")

        transport = make_transport()
        transport._scanner_type = HangingScanner
        try:
            await transport.monitor_advertisements("hci9", lambda _device: None, 30)
        except TimeoutError:
            pass
        else:
            raise AssertionError("scanner startup should time out")
        assert "hci9" not in transport._monitored_adapters

    asyncio.run(scenario())


def test_bluez_service_discovery_stays_cleared_until_link_returns():
    phases = BluezConnectPhases(started_at=0)
    up = SimpleNamespace(value=True)
    down = SimpleNamespace(value=False)
    phases.update({"Connected": up, "ServicesResolved": up}, 1)
    assert phases.services_resolved_at == 1

    phases.update({"Connected": down, "ServicesResolved": up}, 2)
    assert phases.services_resolved_at is None
    phases.update({"ServicesResolved": up}, 3)
    assert "bluez_services_resolved_ms" not in phases.metrics()

    phases.update({"Connected": up}, 4)
    phases.update({"ServicesResolved": up}, 5)
    assert phases.metrics()["bluez_service_resolution_ms"] == 1000
