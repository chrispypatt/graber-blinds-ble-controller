"""Service entry point.  No live operation occurs until explicit config loads."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from functools import partial
from pathlib import Path

from graber.bluetooth.adapter_manager import AdapterManager
from graber.bluetooth.adapter_recovery import recover_adapter_power
from graber.bluetooth.ble_transport import BleakTransport
from graber.control.battery import BatteryHistory
from graber.control.blind import BlindController
from graber.control.commands import CommandProgress, WriteAcknowledgement
from graber.config import config_paths_from_env, load_config
from graber.control.dispatcher import BlindDispatcher
from graber.control.group_controller import BluetoothMaintenance, Controller
from graber.diagnostics.events import TelemetryEvent
from graber.integrations.mqtt_service import start_mqtt
from graber.util.logging import LOG

# Even if a local config is accidentally set too low, background battery work
# must remain low-frequency in production. Tests can inject a smaller floor.
MINIMUM_BATTERY_REFRESH_S = 60.0


def publish_command_lifecycle(controller: Controller, acknowledgement: WriteAcknowledgement) -> None:
    """Publish write progress independently of diagnostic sinks."""
    if acknowledgement.internal:
        return
    blind_id, command_id = acknowledgement.blind_id, acknowledgement.command_id
    controller.record_lifecycle(blind_id, CommandProgress.WRITE_ACKNOWLEDGED, command_id)
    if acknowledgement.step == acknowledgement.steps:
        controller.record_lifecycle(blind_id, CommandProgress.AWAITING_FEEDBACK, command_id)


def telemetry(event: TelemetryEvent, fields: dict[str, object]) -> None:
    if LOG.isEnabledFor(logging.INFO):
        LOG.info("%s %s", event, json.dumps(fields, sort_keys=True, default=str))


async def refresh_battery_periodically(
    blind: BlindController,
    report=telemetry,
    *,
    minimum_interval_s: float = MINIMUM_BATTERY_REFRESH_S,
    refresh=None,
) -> None:
    """Refresh one blind's status without movement writes or rapid retries."""
    interval_s = max(minimum_interval_s, blind.config.battery_interval_s)
    if blind.battery_read_since_start:
        await asyncio.sleep(interval_s)
    refresh = refresh or blind.refresh_status
    while True:
        try:
            await refresh()
        except asyncio.CancelledError:
            raise
        except BluetoothMaintenance:
            await asyncio.sleep(minimum_interval_s)
            continue
        except Exception as exc:
            report(TelemetryEvent.BATTERY_REFRESH_FAILED, {
                "blind_id": blind.config.id,
                "error": f"{type(exc).__name__}: {exc}",
            })
        await asyncio.sleep(interval_s)


async def run_service(config_path: str, secrets_path: str, *, web_override=None) -> None:
    # Import deployment-only modules lazily so offline protocol tests stay light.
    from graber.diagnostics import JsonlMetricsWriter, resolve_configured_adapters
    from graber.bluetooth.discovery_recovery import DiscoveryRecovery

    config = load_config(config_path, secrets_path)
    metrics = JsonlMetricsWriter(config.metrics_path, config.metrics_max_bytes) if config.metrics_path else None
    controller: Controller | None = None
    recovery: DiscoveryRecovery | None = None

    def service_telemetry(event: TelemetryEvent, fields: dict[str, object]) -> None:
        if recovery is not None and event in (TelemetryEvent.CONNECTION_READY, TelemetryEvent.STATUS_REFRESHED):
            recovery.authenticated_contact()
        telemetry(event, fields)
        if metrics:
            try:
                metrics.record(event, fields)
            except OSError as exc:
                LOG.warning("Could not persist controller metrics: %s", type(exc).__name__)

    def write_acknowledged(acknowledgement: WriteAcknowledgement) -> None:
        if controller is not None:
            publish_command_lifecycle(controller, acknowledgement)

    manager = AdapterManager(config.adapters, resolve_configured_adapters)
    recovery_resolver = partial(resolve_configured_adapters, recover_power=recover_adapter_power)
    await manager.refresh()
    def scanner_health(event) -> None:
        if recovery is not None:
            recovery.scanner_event(event)

    transport = BleakTransport(scanner_health=scanner_health)
    dispatchers: dict[str, BlindDispatcher] = {}
    mqtt_service = None

    def state_changed(blind_id, state) -> None:
        if mqtt_service is not None:
            mqtt_service.publish_state(blind_id, state)

    user_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    state_dir = Path(os.environ.get("GRABER_PORTAL_STATE_DIR") or user_state / "graber-controller")
    battery_history = BatteryHistory(state_dir / "battery-history.json")
    for blind_config in config.blinds:
        blind = BlindController(blind_config, manager, transport, config.retry,
                                config.warm_connection_s, telemetry=service_telemetry,
                                state_listener=state_changed, battery_history=battery_history,
                                write_ack_listener=write_acknowledged)
        dispatchers[blind_config.id] = BlindDispatcher(
            blind, telemetry=service_telemetry
        )
    def adapter_health() -> dict[str, dict[str, object]]:
        health = manager.health()
        if recovery is not None:
            devices = manager.resolved_devices()
            for adapter_id, fields in health.items():
                fields.update(recovery.diagnostics(devices.get(adapter_id)))
        return health

    controller = Controller(dispatchers, config.groups, adapter_health, telemetry=service_telemetry)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stop.set)

    blinds_by_address = {
        dispatcher.blind.config.address.upper(): dispatcher.blind
        for dispatcher in dispatchers.values()
    }

    def advertisement_observed(device) -> None:
        blind = blinds_by_address.get(device.address.upper())
        if blind is not None:
            blind.observe_advertisement(device)

    async def monitor_advertisements() -> None:
        last_resolution_error: str | None = None
        while True:
            adapters: dict[str, str] = {}
            resolution_error: Exception | None = None
            for blind_config in config.blinds:
                try:
                    for runtime in await manager.candidates(blind_config):
                        if runtime.resolved is not None:
                            adapters[runtime.config.id] = runtime.resolved.device
                except Exception as exc:
                    resolution_error = exc
            if not adapters:
                if resolution_error is not None:
                    error = f"{type(resolution_error).__name__}: {resolution_error}"
                    if error != last_resolution_error:
                        service_telemetry(TelemetryEvent.ADVERTISEMENT_ADAPTERS_UNAVAILABLE, {"error": error})
                    last_resolution_error = error
                await asyncio.sleep(5)
                continue
            last_resolution_error = None
            results = await asyncio.gather(*(
                transport.monitor_advertisements(
                    device, advertisement_observed, 30, set(blinds_by_address)
                )
                for device in adapters.values()
            ), return_exceptions=True)
            for adapter_id, result in zip(adapters, results):
                if (isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError)
                        and transport.discovery_blocked(adapters[adapter_id]) is None):
                    service_telemetry(TelemetryEvent.ADVERTISEMENT_MONITOR_FAILED, {
                        "adapter_id": adapter_id,
                        "error": f"{type(result).__name__}: {result}",
                    })
            await asyncio.sleep(0.25)

    @asynccontextmanager
    async def paused_scanners():
        nonlocal advertisement_task
        advertisement_task.cancel()
        try:
            await asyncio.gather(advertisement_task, return_exceptions=True)
            yield
        finally:
            if not stop.is_set():
                advertisement_task = asyncio.create_task(
                    monitor_advertisements(), name="advertisement-monitor",
                )

    # A forced probe must use a configured blind without fallback.
    probe_blinds = {}
    for adapter in config.adapters:
        candidate = next((blind for blind in config.blinds if blind.preferred_adapter == adapter.id), None)
        if candidate is None:
            candidate = next((
                blind for blind in config.blinds
                if adapter.id in blind.fallback_adapters
                or not (blind.preferred_adapter or blind.fallback_adapters)
            ), None)
        if candidate is not None:
            probe_blinds[adapter.id] = candidate.id

    recovery = DiscoveryRecovery(
        manager, controller, transport, probe_blinds, paused_scanners,
        partial(manager.refresh, resolver=recovery_resolver), service_telemetry,
    )

    async def refresh_adapter_health() -> None:
        while True:
            await asyncio.sleep(30)
            await manager.refresh(resolver=recovery_resolver)
            if mqtt_service is not None:
                mqtt_service.publish_adapter_health()

    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(controller.close)
        if config.mqtt.enabled:
            mqtt_service = start_mqtt(config, controller, adapter_health, service_telemetry)
            cleanup.callback(mqtt_service.close)
        if config.web.enabled or web_override is not None:
            from graber.webapp.web import WebSettings, start_web
            if web_override is None:
                allowed_networks = config.web.allowed_networks or WebSettings().allowed_networks
                web_override = WebSettings(
                    host=config.web.host, port=config.web.port,
                    live_controls=config.web.allow_live_commands,
                    allowed_networks=allowed_networks, control_token=config.web.control_token,
                )
            web_runner = await start_web(controller, web_override)
            cleanup.push_async_callback(web_runner.cleanup)
        health_task = asyncio.create_task(refresh_adapter_health(), name="adapter-health")
        advertisement_task = asyncio.create_task(
            monitor_advertisements(), name="advertisement-monitor"
        )
        recovery_task = asyncio.create_task(recovery.run(), name="discovery-recovery")
        battery_tasks = tuple(
            asyncio.create_task(
                refresh_battery_periodically(
                    dispatcher.blind, service_telemetry,
                    refresh=partial(controller.refresh_status, blind_id),
                ),
                name=f"battery-refresh-{blind_id}",
            )
            for blind_id, dispatcher in dispatchers.items()
        )
        LOG.info("controller_ready blinds=%d adapters=%d", len(config.blinds), len(config.adapters))
        try:
            await stop.wait()
        finally:
            stop.set()
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
            background_tasks = (advertisement_task, health_task, *battery_tasks)
            for task in background_tasks:
                task.cancel()
            for task in background_tasks:
                with suppress(asyncio.CancelledError):
                    await task


def main() -> None:
    default_config, default_secrets = config_paths_from_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=default_config)
    parser.add_argument("--secrets", default=default_secrets)
    parser.add_argument("--check-config", action="store_true",
                        help="validate local files only; do not inspect Bluetooth or start services")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--portal-host")
    parser.add_argument("--portal-port", type=int)
    parser.add_argument("--portal-allowed-network", action="append", default=[])
    parser.add_argument("--portal-control-token-file")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level.upper()),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.check_config:
        config = load_config(args.config, args.secrets)
        print(f"configuration valid: {len(config.blinds)} blind(s), {len(config.adapters)} adapter(s)")
        return
    web_override = None
    if args.portal_host or args.portal_port or args.portal_control_token_file:
        if not (args.portal_host and args.portal_port and args.portal_control_token_file):
            parser.error("portal web override requires host, port, and control token file")
        from graber.webapp.web import WebSettings
        token = Path(args.portal_control_token_file).read_text(encoding="utf-8").strip()
        if not token:
            parser.error("portal control token file is empty")
        web_override = WebSettings(
            host=args.portal_host,
            port=args.portal_port,
            live_controls=True,
            allowed_networks=tuple(args.portal_allowed_network or ("127.0.0.0/8", "::1/128")),
            control_token=token,
        )
    asyncio.run(run_service(args.config, args.secrets, web_override=web_override))


if __name__ == "__main__":
    main()
