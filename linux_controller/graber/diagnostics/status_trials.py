"""Shared safety checks and collection for opt-in, status-only BLE diagnostics."""

from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ..bluetooth.bluez import (
    BLUEZ_ADAPTER_INTERFACE, BLUEZ_DEVICE_INTERFACE, BLUEZ_SERVICE,
    DBUS_OBJECT_MANAGER_INTERFACE, DBUS_PROPERTIES_INTERFACE, adapter_path, device_path,
)
from ..bluetooth.errors import BleErrorCategory, ConnectionPhase
from .events import TelemetryEvent

if TYPE_CHECKING:
    from ..bluetooth.adapter_manager import AdapterManager
    from ..bluetooth.ble_transport import BleTransport
    from ..config import BlindConfig, RetryConfig


UNIT = "graber-controller.service"
PROCESS_PATTERN = r"(^|[[:space:]])graber\.(main|portal)([[:space:]]|$)"
EVENTS = {
    TelemetryEvent.CONNECTION_READY,
    TelemetryEvent.CONNECTION_PHASE_FAILED,
    TelemetryEvent.STATUS_REFRESHED,
    TelemetryEvent.STATUS_REFRESH_FAILED,
    TelemetryEvent.DISCONNECT_CLEANUP_FAILED,
    TelemetryEvent.DISCONNECTED,
}
NUMERIC_FIELDS = {
    "active_queue_ms", "cold_queue_ms", "discovery_ms", "connect_ms",
    "advertisement_rssi", "bluez_first_link_ms", "bluez_last_link_ms",
    "bluez_services_resolved_ms", "bluez_service_resolution_ms",
    "bluez_link_up_count", "bluez_link_drop_count", "notify_setup_ms", "auth_ms",
    "gatt_setup_ms", "rail_read_ms", "battery_read_ms", "total_latency_ms",
    "phase_elapsed_ms",
}
PHASE_FIELDS = frozenset(ConnectionPhase)
ERROR_CATEGORIES = frozenset(BleErrorCategory)


def require_controller_stopped() -> None:
    for scope in ("user", "system"):
        state = subprocess.run(
            ["systemctl", f"--{scope}", "show", UNIT, "-p", "ActiveState", "--value"],
            check=True, capture_output=True, text=True, timeout=5,
        )
        if state.stdout.strip() != "inactive":
            raise RuntimeError(f"controller {scope} unit must be inactive")
    # Custom unit names and standalone processes can run under a different account.
    process = subprocess.run(
        ["pgrep", "-f", PROCESS_PATTERN],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )
    if process.returncode != 1:
        raise RuntimeError("could not establish that the standalone controller is stopped")


def write_record(**fields: object) -> None:
    print(json.dumps(fields, sort_keys=True, allow_nan=False), flush=True)


async def wait_for_disconnect(path: str) -> None:
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        async with asyncio.timeout(10):
            while True:
                reply = await bus.call(Message(
                    destination=BLUEZ_SERVICE,
                    path="/",
                    interface=DBUS_OBJECT_MANAGER_INTERFACE,
                    member="GetManagedObjects",
                ))
                if reply is None or reply.message_type != MessageType.METHOD_RETURN:
                    raise RuntimeError("unable to verify Bluetooth link state")
                device = reply.body[0].get(path, {}).get(BLUEZ_DEVICE_INTERFACE)
                if device is None or not device["Connected"].value:
                    return
                await asyncio.sleep(0.25)
    finally:
        bus.disconnect()


async def is_discovering(bus: Any, adapter: str) -> bool:
    from dbus_fast import Message, MessageType

    reply = await bus.call(Message(
        destination=BLUEZ_SERVICE,
        path=adapter_path(adapter),
        interface=DBUS_PROPERTIES_INTERFACE,
        member="Get",
        signature="ss",
        body=[BLUEZ_ADAPTER_INTERFACE, "Discovering"],
    ))
    if reply is None or reply.message_type != MessageType.METHOD_RETURN:
        raise RuntimeError("unable to verify adapter scan state")
    return bool(reply.body[0].value)


@dataclass(slots=True)
class StatusTrial:
    blind: BlindConfig
    adapter_id: str
    hci_name: str
    round_number: int
    cleanup_failed: bool = False

    @property
    def path(self) -> str:
        return device_path(self.hci_name, self.blind.address)

    def record(self, event: TelemetryEvent, **fields: object) -> None:
        write_record(event=event, round=self.round_number, blind_id=self.blind.id,
                     adapter_id=self.adapter_id, **fields)

    def collect(self, event: TelemetryEvent, fields: dict[str, object]) -> None:
        if event not in EVENTS:
            return
        if event == TelemetryEvent.DISCONNECT_CLEANUP_FAILED:
            self.cleanup_failed = True
        safe: dict[str, object] = {
            key: value for key in NUMERIC_FIELDS
            if isinstance(value := fields.get(key), (int, float)) and not isinstance(value, bool)
        }
        phase = fields.get("phase")
        if isinstance(phase, str) and phase in PHASE_FIELDS:
            safe["phase"] = phase
        category = fields.get("error_category")
        if isinstance(category, str) and category in ERROR_CATEGORIES:
            safe["error_category"] = category
        self.record(event, **safe)


async def prepare_trial(
    manager: AdapterManager, blind: BlindConfig, adapter_id: str, round_number: int,
) -> StatusTrial:
    require_controller_stopped()
    forced = replace(blind, preferred_adapter=adapter_id, fallback_adapters=())
    (runtime,) = await manager.candidates(forced)
    if runtime.resolved is None:
        raise RuntimeError("test adapter is unavailable")
    trial = StatusTrial(forced, adapter_id, runtime.resolved.device, round_number)
    await wait_for_disconnect(trial.path)
    return trial


async def run_trial(
    manager: AdapterManager, transport: BleTransport, retry: RetryConfig, trial: StatusTrial,
) -> None:
    from ..control.blind import BlindController
    from ..control.commands import Outcome

    require_controller_stopped()
    controller = BlindController(trial.blind, manager, transport, retry, telemetry=trial.collect)
    positions: dict[str, int | None] = {}
    outcome = Outcome.FAILED
    try:
        state = await controller.refresh_status()
        positions["bottom"] = state.bottom
        if trial.blind.dual_rail:
            positions["top"] = state.top
        outcome = Outcome.COMPLETED
    except Exception:
        # The allowlisted telemetry records a safe error category.
        pass
    finally:
        await controller.close()
    trial.record(TelemetryEvent.CROSSOVER_RESULT, outcome=outcome, **positions)
    if trial.cleanup_failed:
        await wait_for_disconnect(trial.path)
    require_controller_stopped()
