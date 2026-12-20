"""Bleak transport boundary and fake-friendly interfaces."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import AsyncIterator, Callable, Protocol

from .bluez_observer import BluezPhaseObserver
from .errors import ADAPTER_UNAVAILABLE_DBUS_ERRORS, BleErrorCategory, categorize_ble_error


Notification = Callable[[bytes], None]
BLUEZ_CLEANUP_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class DiscoveredDevice:
    device: object
    address: str
    name: str | None
    rssi: int | None
    manufacturer_data: dict[int, bytes]


@dataclass(frozen=True, slots=True)
class _AdvertisementCacheEntry:
    observed_at: float
    device: DiscoveredDevice


class ScannerPhase(StrEnum):
    START = "start"
    STOP = "stop"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class ScannerHealthEvent:
    adapter: str
    phase: ScannerPhase
    error: BaseException | None = None


class ScannerQuarantined(RuntimeError):
    """The previous scan may still belong to this D-Bus client."""

    def __init__(self, adapter: str, error: BaseException) -> None:
        super().__init__(f"BlueZ scan on {adapter} requires recovery after {type(error).__name__}: {error}")
        self.dbus_error = getattr(error, "dbus_error", None)


@dataclass(slots=True)
class _ScanSession:
    accepting_advertisements: bool = True
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    waiters: dict[str, set[asyncio.Future[None]]] = field(default_factory=dict)

    def wake(self, address: str) -> None:
        for waiter in self.waiters.get(address, ()):
            if not waiter.done():
                waiter.set_result(None)

    async def wait(self, address: str) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiters = self.waiters.setdefault(address, set())
        waiters.add(future)
        try:
            await future
        finally:
            waiters.remove(future)
            if not waiters:
                self.waiters.pop(address)


class BleConnection(Protocol):
    @property
    def connected(self) -> bool: ...
    async def start_notify(self, characteristic: str, callback: Notification) -> None: ...
    async def write(self, characteristic: str, value: bytes) -> None: ...
    async def read(self, characteristic: str) -> bytes: ...
    async def disconnect(self) -> None: ...
    def has_characteristic(self, characteristic: str) -> bool: ...


class BleTransport(Protocol):
    async def discover(self, address: str, adapter: str, timeout_s: float) -> DiscoveredDevice: ...
    async def connect(self, device: DiscoveredDevice, adapter: str, timeout_s: float) -> BleConnection: ...


class BleakConnection:
    def __init__(self, client: object, connection_phase_metrics: dict[str, float | int] | None = None):
        self._client = client
        self.connection_phase_metrics = connection_phase_metrics or {}

    @property
    def connected(self) -> bool:
        return bool(self._client.is_connected)  # type: ignore[attr-defined]

    async def start_notify(self, characteristic: str, callback: Notification) -> None:
        def adapt(_sender: object, data: bytearray) -> None:
            callback(bytes(data))
        await self._client.start_notify(characteristic, adapt)  # type: ignore[attr-defined]

    async def write(self, characteristic: str, value: bytes) -> None:
        # response=True is essential: acknowledgement defines the no-replay boundary.
        await self._client.write_gatt_char(characteristic, value, response=True)  # type: ignore[attr-defined]

    async def read(self, characteristic: str) -> bytes:
        return bytes(await self._client.read_gatt_char(characteristic))  # type: ignore[attr-defined]

    async def disconnect(self) -> None:
        if self.connected:
            await asyncio.wait_for(
                self._client.disconnect(), BLUEZ_CLEANUP_TIMEOUT_S  # type: ignore[attr-defined]
            )

    def has_characteristic(self, characteristic: str) -> bool:
        services = getattr(self._client, "services", None)
        return bool(services and services.get_characteristic(characteristic))


class BleakTransport:
    """Linux Bleak implementation; imports Bleak only when instantiated."""

    def __init__(self, *, scanner_health: Callable[[ScannerHealthEvent], None] | None = None) -> None:
        try:
            from bleak import BleakClient, BleakScanner
        except ImportError as exc:  # pragma: no cover - deployment dependency
            raise RuntimeError("Bleak is required for live Bluetooth operation") from exc
        self._client_type, self._scanner_type = BleakClient, BleakScanner
        self._advertisements: dict[tuple[str, str], _AdvertisementCacheEntry] = {}
        self._scans: dict[str, _ScanSession] = {}
        self._quarantined: dict[str, BaseException] = {}
        self._scanner_health = scanner_health or (lambda _event: None)
        self._phase_observer = BluezPhaseObserver()

    @staticmethod
    def _discovered(device: object, advertisement: object) -> DiscoveredDevice:
        return DiscoveredDevice(
            device=device,
            address=str(device.address),  # type: ignore[attr-defined]
            name=getattr(advertisement, "local_name", None) or getattr(device, "name", None),
            rssi=getattr(advertisement, "rssi", None),
            manufacturer_data=dict(getattr(advertisement, "manufacturer_data", {})),
        )

    def _remember(self, adapter: str, discovered: DiscoveredDevice) -> None:
        key = (adapter, discovered.address.upper())
        self._advertisements[key] = _AdvertisementCacheEntry(time.monotonic(), discovered)
        scan = self._scans.get(adapter)
        if scan is not None:
            scan.wake(key[1])

    def remember_advertisement(self, adapter: str, device: object, advertisement: object) -> None:
        """Share an observation made by a scanner owned by a diagnostic trial."""
        self._remember(adapter, self._discovered(device, advertisement))

    def invalidate_adapter(self, adapter: str) -> None:
        """Drop BLEDevice objects tied to a vanished BlueZ controller."""
        stale = [key for key in self._advertisements if key[0] == adapter]
        for key in stale:
            self._advertisements.pop(key, None)

    def reset_discovery(self) -> None:
        """Discard scan state after BlueZ owner turnover and scanner shutdown."""
        if self._scans:
            raise RuntimeError("cannot reset Bluetooth discovery while a scanner is running")
        self._advertisements.clear()
        self._quarantined.clear()

    def discovery_blocked(self, adapter: str) -> BaseException | None:
        return self._quarantined.get(adapter)

    def _require_discovery_available(self, adapter: str) -> None:
        error = self.discovery_blocked(adapter)
        if error is not None:
            self._scanner_health(ScannerHealthEvent(adapter, ScannerPhase.BLOCKED, error))
            raise ScannerQuarantined(adapter, error) from error

    def _scan_failed(self, adapter: str, phase: ScannerPhase, error: BaseException) -> None:
        self.invalidate_adapter(adapter)
        category = categorize_ble_error(error)
        dbus_error = getattr(error, "dbus_error", None)
        # UnknownObject here names an Adapter1 object, so a removed controller
        # can reappear normally on the next scan after its path resolves again.
        adapter_gone = (
            category is BleErrorCategory.ADAPTER_UNAVAILABLE
            or dbus_error == "org.freedesktop.DBus.Error.UnknownObject"
        )
        if not adapter_gone and (
            phase is ScannerPhase.STOP
            or category in (BleErrorCategory.TIMEOUT, BleErrorCategory.CANCELLED)
        ):
            # Bleak clears its stop handle before awaiting teardown. A timeout
            # can leave discovery active for our BlueZ D-Bus client.
            self._quarantined[adapter] = error
        # StartDiscovery may return InProgress after a failed BlueZ management
        # request. That reply alone does not prove a session was left behind.
        self._scanner_health(ScannerHealthEvent(adapter, phase, error))

    @asynccontextmanager
    async def _scan(self, adapter: str, addresses: set[str] | None,
                    callback: Callable[[DiscoveredDevice], None] | None = None) -> AsyncIterator[_ScanSession]:
        session = _ScanSession()

        def detected(device: object, advertisement: object) -> None:
            if not session.accepting_advertisements:
                return
            address = str(device.address).upper()  # type: ignore[attr-defined]
            matches = addresses is None or address in addresses
            if matches or address in session.waiters:
                discovered = self._discovered(device, advertisement)
                self._remember(adapter, discovered)
                if matches and callback is not None:
                    callback(discovered)

        scanner = self._scanner_type(detection_callback=detected, adapter=adapter)
        self._scans[adapter] = session
        started = failed = False
        try:
            try:
                await asyncio.wait_for(scanner.start(), BLUEZ_CLEANUP_TIMEOUT_S)
            except (Exception, asyncio.CancelledError) as error:
                self._scan_failed(adapter, ScannerPhase.START, error)
                raise
            started = True
            self._scanner_health(ScannerHealthEvent(adapter, ScannerPhase.START))
            yield session
        except BaseException:
            failed = True
            raise
        finally:
            session.accepting_advertisements = False
            try:
                await asyncio.wait_for(scanner.stop(), BLUEZ_CLEANUP_TIMEOUT_S)
            except (Exception, asyncio.CancelledError) as error:
                self._scan_failed(adapter, ScannerPhase.STOP, error)
                if not failed or isinstance(error, asyncio.CancelledError):
                    raise
            else:
                if started:
                    self._scanner_health(ScannerHealthEvent(adapter, ScannerPhase.STOP))
            finally:
                del self._scans[adapter]
                session.finished.set()
                for address in session.waiters:
                    session.wake(address)

    async def monitor_advertisements(
        self, adapter: str, callback: Callable[[DiscoveredDevice], None], duration_s: float = 30.0,
        addresses: set[str] | None = None,
    ) -> None:
        """Observe advertisements on one configured adapter for a bounded window.

        Bounded windows are restarted by the service so a lost/reappearing USB
        controller is recovered without restarting the Raspberry Pi. No GATT
        connection is opened by this path.
        """
        while (scan := self._scans.get(adapter)) is not None:
            await scan.finished.wait()
        self._require_discovery_available(adapter)
        wanted = {address.upper() for address in addresses} if addresses is not None else None
        async with self._scan(adapter, wanted, callback):
            await asyncio.sleep(duration_s)

    def _cached(self, adapter: str, address: str, timeout_s: float) -> DiscoveredDevice | None:
        entry = self._advertisements.get((adapter, address))
        if entry is not None and time.monotonic() - entry.observed_at <= max(15.0, timeout_s):
            return entry.device
        return None

    async def discover(self, address: str, adapter: str, timeout_s: float) -> DiscoveredDevice:
        wanted = address.upper()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            self._require_discovery_available(adapter)
            if (device := self._cached(adapter, wanted, timeout_s)) is not None:
                return device
            if loop.time() >= deadline:
                raise TimeoutError(f"no advertisement on {adapter}")
            scan = self._scans.get(adapter)
            if scan is None:
                first: asyncio.Future[DiscoveredDevice] = loop.create_future()

                def found(device: DiscoveredDevice) -> None:
                    if not first.done():
                        first.set_result(device)

                async with self._scan(adapter, {wanted}, found):
                    async with asyncio.timeout_at(deadline):
                        return await first
            async with asyncio.timeout_at(deadline):
                if scan.accepting_advertisements:
                    await scan.wait(wanted)
                else:
                    await scan.finished.wait()

    async def connect(self, device: DiscoveredDevice, adapter: str, timeout_s: float) -> BleConnection:
        self._require_discovery_available(adapter)
        # Passing the scanned BLEDevice avoids Bleak's implicit discovery path.
        details = getattr(device.device, "details", None)
        path = details.get("path") if isinstance(details, dict) else None
        async with self._phase_observer.track(path if isinstance(path, str) else None) as phases:
            try:
                client = self._client_type(device.device, adapter=adapter, timeout=timeout_s)
                await asyncio.wait_for(client.connect(), timeout_s)
            except Exception as exc:
                if getattr(exc, "dbus_error", None) in ADAPTER_UNAVAILABLE_DBUS_ERRORS:
                    self.invalidate_adapter(adapter)
                else:
                    # Losing a single Device1 object leaves the other cached peers valid.
                    self._advertisements.pop((adapter, device.address.upper()), None)
                raise
            return BleakConnection(client, phases.metrics() if phases is not None else None)
