"""Detect a shared BLE discovery outage and recover without issuing movement."""
from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from graber.diagnostics.events import TelemetryEvent

from .ble_transport import ScannerHealthEvent, ScannerPhase
from .bluez import BLUEZ_SERVICE
from .errors import BleErrorCategory, categorize_ble_error

FAILURE_SPAN_S = 120.0
PROBE_TIMEOUT_S = 22.0
VERIFY_TIMEOUT_S = 48.0
HELPER_UNIT = Path("/etc/systemd/system/graber-bluez-recovery.service")


def helper_enabled() -> bool:
    """The root-owned opt-in unit is installed separately from Graber."""
    try:
        status = HELPER_UNIT.stat()
    except OSError:
        return False
    return status.st_uid == 0 and not status.st_mode & 0o022 and HELPER_UNIT.is_file()


async def bluez_owner() -> str | None:
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

    bus = MessageBus(bus_type=BusType.SYSTEM)
    try:
        async with asyncio.timeout(3):
            await bus.connect()
            reply = await bus.call(Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="GetNameOwner",
                signature="s",
                body=[BLUEZ_SERVICE],
            ))
        if reply is not None and reply.message_type == MessageType.METHOD_RETURN:
            return str(reply.body[0])
    finally:
        if bus.connected:
            bus.disconnect()
    return None


async def restart_bluez() -> bool:
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/sudo", "-n", "/usr/bin/systemctl", "--system", "start", HELPER_UNIT.name,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(process.wait(), 50) == 0
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


@dataclass(slots=True)
class _Failures:
    first: float
    last: float
    count: int
    phase: ScannerPhase
    error: str


class DiscoveryRecovery:
    def __init__(
        self, adapters, controller, transport, probe_blinds, paused_scanners,
        refresh_adapters, telemetry, *, owner=bluez_owner, restart=restart_bluez,
        enabled=helper_enabled, clock=time.monotonic,
    ):
        self.adapters = adapters
        self.controller = controller
        self.transport = transport
        self.probe_blinds = probe_blinds
        self.paused_scanners = paused_scanners
        self.refresh_adapters = refresh_adapters
        self.telemetry = telemetry
        self.owner = owner
        self.restart = restart
        self.enabled = enabled
        self.clock = clock
        self._failures: dict[str, _Failures] = {}
        self._last_gatt = clock()
        self._known_owner: str | None = None
        self._attempted = False
        self._next_probe_at = 0.0
        self._last_blocked_log: dict[str, float] = {}
        self.state = "monitoring"

    def scanner_event(self, event: ScannerHealthEvent) -> None:
        if event.error is None:
            if event.phase is ScannerPhase.START:
                self._failures.pop(event.adapter, None)
            return

        dbus_error = getattr(event.error, "dbus_error", None)
        error = dbus_error or type(event.error).__name__
        now = self.clock()
        if (event.phase is not ScannerPhase.BLOCKED
                or now - self._last_blocked_log.get(event.adapter, float("-inf")) >= 30):
            self.telemetry(TelemetryEvent.SCANNER_FAILURE, {
                "device": event.adapter, "phase": event.phase.value, "error_category": error,
            })
            if event.phase is ScannerPhase.BLOCKED:
                self._last_blocked_log[event.adapter] = now
        if (categorize_ble_error(event.error) is not BleErrorCategory.TIMEOUT
                and dbus_error != "org.bluez.Error.InProgress"):
            self._failures.pop(event.adapter, None)
            return

        failure = self._failures.get(event.adapter)
        if failure is None or now - failure.last > 60:
            self._failures[event.adapter] = _Failures(now, now, 1, event.phase, error)
        else:
            failure.last = now
            failure.count += 1
            failure.phase = event.phase
            failure.error = error

    def authenticated_contact(self) -> None:
        self._last_gatt = self.clock()
        if self.state != "recovering":
            self._attempted = False
            self.state = "monitoring"

    def diagnostics(self, device: str | None) -> dict[str, object]:
        fault = self._failures.get(device) if device else None
        return {
            "discovery_failures": fault.count if fault else 0,
            "discovery_error": fault.error if fault else None,
            "discovery_recovery": self.state,
        }

    def affected_radios(self, radios: dict[str, str]) -> list[str]:
        now = self.clock()
        if now - self._last_gatt < FAILURE_SPAN_S:
            return []
        return [
            adapter_id for adapter_id, device in radios.items()
            if (fault := self._failures.get(device)) is not None
            and fault.count >= 3 and fault.last - fault.first >= FAILURE_SPAN_S
            and now - fault.last <= 45
        ]

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception as exc:
                self.telemetry(TelemetryEvent.DISCOVERY_RECOVERY, {
                    "state": "check_failed", "error": type(exc).__name__,
                })
            await asyncio.sleep(10)

    async def check(self) -> None:
        owner = await self.owner()
        if owner is None:
            return
        radios = self.adapters.resolved_devices()
        if self._known_owner is None:
            self._known_owner = owner
        if owner != self._known_owner:
            async with self.controller.bluetooth_maintenance() as acquired:
                if acquired:
                    await self._recover(owner, list(radios), request_restart=False)
            return

        affected = self.affected_radios(radios)
        if len(affected) < 2 or self._attempted or self.clock() < self._next_probe_at:
            return
        self._next_probe_at = self.clock() + 30
        async with self.controller.bluetooth_maintenance() as acquired:
            if not acquired:
                self._report("waiting_for_idle", affected)
                return
            if self.affected_radios(self.adapters.resolved_devices()) != affected:
                return
            if any(adapter not in self.probe_blinds for adapter in affected):
                self._report("no_probe_blind", affected)
                return
            if await self._probe(affected) or self.affected_radios(self.adapters.resolved_devices()) != affected:
                return
            if not self.enabled():
                self._attempted = True
                self._report("restart_disabled", affected)
                return
            await self._recover(owner, affected, request_restart=True)

    async def _recover(self, old_owner: str, radios: list[str], *, request_restart: bool) -> None:
        self._attempted = True
        self._report("recovering", radios)
        completed = False
        try:
            async with self.paused_scanners():
                await self.controller.close_idle_sessions()
                owner = await self.owner()
                if request_restart and owner == old_owner:
                    try:
                        await self.restart()
                    except OSError:
                        pass
                    owner = await self._wait_for_owner(old_owner)
                if owner is None or owner == self._known_owner:
                    self._report("restart_unverified", radios)
                    completed = True
                    return
                self.transport.reset_discovery()
                self._known_owner = owner
                self._failures.clear()
                self._last_blocked_log.clear()
                await self.refresh_adapters()

            verified = await self._verify(radios)
            if verified and len(verified) == len(radios):
                self._report("recovered", radios)
                self._attempted = False
            else:
                self._report("verification_failed", radios, verified=sorted(verified))
            completed = True
        finally:
            if not completed:
                self.state = "recovery_interrupted"

    async def _wait_for_owner(self, before: str) -> str | None:
        for _ in range(6):
            owner = await self.owner()
            if owner is not None and owner != before:
                return owner
            await asyncio.sleep(2)
        return None

    async def _verify(self, radios: list[str]) -> set[str]:
        verified: set[str] = set()
        try:
            async with asyncio.timeout(VERIFY_TIMEOUT_S):
                while len(verified) < len(radios):
                    # The new D-Bus owner may appear before BlueZ powers and
                    # enumerates the USB controllers.
                    available = self.adapters.resolved_devices()
                    verified.update(await self._probe([
                        radio for radio in radios if radio in available and radio not in verified
                    ]))
                    if len(verified) < len(radios):
                        await asyncio.sleep(2)
                        await self.refresh_adapters()
        except TimeoutError:
            pass
        return verified

    async def _probe(self, radios: list[str]) -> set[str]:
        async def read(adapter_id: str, blind_id: str) -> str | None:
            try:
                async with asyncio.timeout(PROBE_TIMEOUT_S):
                    await self.controller.probe_status(blind_id, adapter_id)
                return adapter_id
            except Exception as exc:
                self.telemetry(TelemetryEvent.DISCOVERY_RECOVERY, {
                    "state": "probe_failed", "adapter_id": adapter_id,
                    "error": type(exc).__name__,
                })
                return None

        probes = [(adapter, self.probe_blinds.get(adapter)) for adapter in radios]
        results = await asyncio.gather(*(read(adapter, blind) for adapter, blind in probes if blind))
        return {adapter for adapter in results if adapter is not None}

    def _report(self, state: str, radios: list[str], **fields: object) -> None:
        self.state = state
        self.telemetry(TelemetryEvent.DISCOVERY_RECOVERY, {
            "state": state, "adapters": radios, **fields,
        })
