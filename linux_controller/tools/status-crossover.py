"""Compare single cold status reads across two selected USB adapters."""

import argparse
import asyncio

from graber.bluetooth.adapter_manager import AdapterHealthStatus, AdapterManager
from graber.bluetooth.ble_transport import BleakTransport
from graber.config import load_config
from graber.diagnostics import resolve_configured_adapters
from graber.diagnostics.events import TelemetryEvent
from graber.diagnostics.status_trials import (
    prepare_trial, require_controller_stopped, run_trial, write_record,
)


async def run(args: argparse.Namespace) -> None:
    require_controller_stopped()
    config = load_config(args.config, args.secrets)
    blinds = {blind.id: blind for blind in config.blinds}
    first, second = args.blinds
    left, right = args.adapters
    if first == second or left == right:
        raise ValueError("choose two distinct blinds and adapters")
    selected_blinds = {blind_id: blinds[blind_id] for blind_id in (first, second)}
    adapters = {adapter.id: adapter for adapter in config.adapters}
    manager = AdapterManager((adapters[left], adapters[right]), resolve_configured_adapters)
    await manager.refresh()
    if any(item["status"] != AdapterHealthStatus.ONLINE for item in manager.health().values()):
        raise RuntimeError("both test adapters must resolve and be powered")
    transport = BleakTransport()
    pairs = [(first, left), (second, right), (first, right), (second, left)]
    for round_number in range(1, args.rounds + 1):
        order = pairs if round_number % 2 else reversed(pairs)
        for blind_id, adapter_id in order:
            trial = await prepare_trial(manager, selected_blinds[blind_id], adapter_id, round_number)
            await run_trial(manager, transport, config.retry, trial)
            await asyncio.sleep(1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--secrets", required=True)
    parser.add_argument("--rounds", type=int, choices=(2, 3), default=2)
    parser.add_argument("--blinds", nargs=2, required=True, metavar="BLIND_ID")
    parser.add_argument("--adapters", nargs=2, required=True, metavar="ADAPTER_ID")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception as exc:
        write_record(event=TelemetryEvent.CROSSOVER_ABORTED, error_type=type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
