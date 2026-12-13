"""Compare cold, status-only reads with the selected radio scanning or idle."""

import argparse
import asyncio

from graber.bluetooth.adapter_manager import AdapterHealthStatus, AdapterManager
from graber.bluetooth.ble_transport import BleakTransport
from graber.config import RetryConfig, load_config
from graber.diagnostics import resolve_configured_adapters
from graber.diagnostics.events import TelemetryEvent
from graber.diagnostics.status_trials import (
    StatusTrial, is_discovering, prepare_trial, require_controller_stopped, run_trial, write_record,
)


class TrialTransport(BleakTransport):
    def __init__(self, bus, scanning):
        super().__init__()
        self.bus = bus
        self.scanning = scanning
        self.scan_checks = []

    async def connect(self, device, adapter, timeout_s):
        observed = await is_discovering(self.bus, adapter)
        self.scan_checks.append(observed == self.scanning)
        if observed != self.scanning:
            raise RuntimeError("adapter scan mode differs from requested treatment")
        return await super().connect(device, adapter, timeout_s)


async def run_treatment(bus, manager: AdapterManager, retry: RetryConfig,
                        trial: StatusTrial, scanning: bool) -> None:
    from bleak import BleakScanner

    transport = TrialTransport(bus, scanning)
    fresh = asyncio.Event()
    wanted = trial.blind.address.upper()

    def detected(device, advertisement):
        if device.address.upper() == wanted:
            transport.remember_advertisement(trial.hci_name, device, advertisement)
            fresh.set()

    scanner = BleakScanner(detection_callback=detected, adapter=trial.hci_name)
    trial.record(TelemetryEvent.SCAN_TRIAL_START, scanning=scanning)
    await asyncio.wait_for(scanner.start(), 8)
    stopped = False
    try:
        await asyncio.wait_for(fresh.wait(), 10)
        if not scanning:
            await asyncio.wait_for(scanner.stop(), 8)
            stopped = True
        await run_trial(manager, transport, retry, trial)
        trial.record(TelemetryEvent.SCAN_TRIAL_END, scanning=scanning,
                     scan_verified=bool(transport.scan_checks) and all(transport.scan_checks))
    finally:
        if not stopped:
            await asyncio.wait_for(scanner.stop(), 8)


async def run(args: argparse.Namespace) -> None:
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus

    require_controller_stopped()
    config = load_config(args.config, args.secrets)
    blinds = {blind.id: blind for blind in config.blinds}
    selected_blinds = [blinds[blind_id] for blind_id in args.blinds]
    adapters = {adapter.id: adapter for adapter in config.adapters}
    manager = AdapterManager((adapters[args.adapter],), resolve_configured_adapters)
    await manager.refresh()
    if manager.health()[args.adapter]["status"] != AdapterHealthStatus.ONLINE:
        raise RuntimeError("test adapter must resolve and be powered")
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        for round_number in range(1, args.rounds + 1):
            for blind in selected_blinds:
                for scanning in ((True, False) if round_number % 2 else (False, True)):
                    trial = await prepare_trial(manager, blind, args.adapter, round_number)
                    await run_treatment(bus, manager, config.retry, trial, scanning)
                    await asyncio.sleep(1)
    finally:
        bus.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--secrets", required=True)
    parser.add_argument("--rounds", type=int, choices=(2, 3, 4), default=4)
    parser.add_argument("--blinds", nargs="+", required=True, metavar="BLIND_ID")
    parser.add_argument("--adapter", required=True, metavar="ADAPTER_ID")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception as exc:
        write_record(event=TelemetryEvent.SCAN_ABORTED, error_type=type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
