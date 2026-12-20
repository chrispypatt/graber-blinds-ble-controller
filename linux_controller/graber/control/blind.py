"""Independent state machine for one Graber motor."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Callable

from graber.bluetooth.adapter_manager import AdapterManager, AdapterRuntime
from graber.bluetooth.ble_transport import BleConnection, BleTransport, DiscoveredDevice
from graber.bluetooth.errors import BleErrorCategory, ConnectionPhase, categorize_ble_error
from graber.config import BlindConfig, RetryConfig
from graber.diagnostics.events import Telemetry, TelemetryEvent
from graber.bluetooth.protocol import (
    AUTH_CHARACTERISTIC, BATTERY_CHARACTERISTIC, BOTTOM_POSITION_CHARACTERISTIC,
    EXECUTE_CHARACTERISTIC, POSITION_CHARACTERISTICS, TOP_POSITION_CHARACTERISTIC, CommandKind,
    Rail, auth_payload, battery_from_read, build_command, parse_manufacturer_data,
    position_from_notification,
)

from .battery import BatteryHistory
from .commands import (
    BlindCommand, CommandFailure, CommandMetrics, CommandResult, CompletionUnconfirmed,
    ConnectionTimings, Outcome, PositionState, WriteAcknowledgement,
)
from .feedback import CommandFeedback, PositionFeedback


StateListener = Callable[[str, PositionState], None]
MINIMUM_MOVEMENT_SETTLE_S = 90.0


@dataclass
class _Attempt:
    connection_ready: bool = False
    effectful_write_acked: bool = False
    feedback: CommandFeedback | None = None


@dataclass
class _Session:
    connection: BleConnection
    adapter: AdapterRuntime
    last_used: float
    connected_at: float = field(default_factory=time.monotonic)
    command_count: int = 0
    battery_read_attempted: bool = False
    close_task: asyncio.Task[None] | None = None


@dataclass(frozen=True, slots=True)
class _SessionAcquisition:
    session: _Session
    timings: ConnectionTimings


class BlindController:
    def __init__(
        self, config: BlindConfig, adapters: AdapterManager, transport: BleTransport,
        retry: RetryConfig, warm_connection_s: float = 30.0,
        telemetry: Telemetry | None = None, state_listener: StateListener | None = None,
        battery_history: BatteryHistory | None = None,
        write_ack_listener: Callable[[WriteAcknowledgement], None] | None = None,
    ) -> None:
        self.config, self._adapters, self._transport = config, adapters, transport
        self._retry, self._warm_s = retry, warm_connection_s
        self._telemetry = telemetry or (lambda _event, _fields: None)
        self._write_ack_listener = write_ack_listener or (lambda _acknowledgement: None)
        self._state_listener = state_listener or (lambda _blind_id, _state: None)
        self.state = PositionState()
        self.battery_read_since_start = False
        self._battery_history = battery_history
        if battery_history is not None:
            battery_history.restore(config.address, self.state)
        self._lock = asyncio.Lock()
        self._session: _Session | None = None
        self._possible_movement_until = 0.0
        self._feedback = PositionFeedback(
            self.state, self.config, self._retry, self._state_listener, self._emit,
        )
        self._closed = False

    def _emit(self, event: TelemetryEvent, **fields: object) -> None:
        safe = {"blind_id": self.config.id, **fields}
        self._telemetry(event, safe)

    @staticmethod
    def _error_category(error: BaseException) -> BleErrorCategory:
        if isinstance(error, CompletionUnconfirmed):
            return BleErrorCategory.COMPLETION_UNCONFIRMED
        return categorize_ble_error(error)

    def observe_advertisement(self, device: DiscoveredDevice) -> None:
        parsed = parse_manufacturer_data(device.manufacturer_data, tdbu=self.config.dual_rail)
        self.state.rssi = device.rssi
        if parsed:
            self._feedback.update_position(Rail.BOTTOM, parsed.bottom, verified=False)
            if parsed.top is not None:
                self._feedback.update_position(Rail.TOP, parsed.top, verified=False)

    def _notification(self, rail: Rail, connection: BleConnection) -> Callable[[bytes], None]:
        def callback(value: bytes) -> None:
            # Ignore samples until authentication and after dropping the session.
            if self._session is None or self._session.connection is not connection:
                return
            try:
                self._feedback.update_position(rail, position_from_notification(value))
            except ValueError as exc:
                self._emit(TelemetryEvent.INVALID_NOTIFICATION, rail=rail.value, error=str(exc))
        return callback

    async def execute(self, command: BlindCommand) -> CommandResult:
        async with self._lock:
            controller_queue_ms = max(0.0, (time.time() - command.received_at) * 1000)
            await self._discard_stale_session()
            self._emit(TelemetryEvent.COMMAND_RECEIVED, command_id=command.id, kind=command.kind.value,
                       received_at=command.received_at,
                       controller_queue_ms=controller_queue_ms)
            result = CommandResult(
                command.id, self.config.id, Outcome.RECEIVED,
                received_at=command.received_at,
                metrics=CommandMetrics(controller_queue_ms=controller_queue_ms),
            )
            last_error: BaseException | None = None
            candidates = await self._session_candidates()
            for attempt in range(1, self._retry.attempts + 1):
                runtime = candidates[(attempt - 1) % len(candidates)]
                result.attempts = attempt
                result.adapter_id = runtime.config.id
                progress = _Attempt()
                try:
                    await self._execute_attempt(command, runtime, result, progress)
                    return result
                except CompletionUnconfirmed as exc:
                    result.outcome = Outcome.COMPLETION_UNCONFIRMED
                    result.error_category = self._error_category(exc)
                    result.error = str(exc)
                    result.finished_at = time.time()
                    await self._drop_session("completion_unconfirmed")
                    self._emit(TelemetryEvent.COMMAND_COMPLETION_UNCONFIRMED, **result.telemetry_fields())
                    return result
                except Exception as exc:
                    last_error = exc
                    error_category = self._error_category(exc)
                    await self._record_attempt_failure(runtime, result, progress, exc, error_category)
                    if progress.effectful_write_acked:
                        result.outcome = Outcome.COMPLETION_UNCONFIRMED
                        result.error_category = error_category
                        result.error = f"{type(exc).__name__}: {exc}"
                        result.finished_at = time.time()
                        self._emit(TelemetryEvent.COMMAND_COMPLETION_UNCONFIRMED, **result.telemetry_fields())
                        return result
                    if attempt < self._retry.attempts:
                        await self._wait_before_retry(result, error_category)
                        candidates = await self._adapters.candidates(self.config)
            result.outcome = Outcome.FAILED
            if last_error is not None:
                result.error_category = self._error_category(last_error)
            result.error = f"{type(last_error).__name__}: {last_error}" if last_error else "unknown failure"
            result.finished_at = time.time()
            self._emit(TelemetryEvent.COMMAND_FAILED, **result.telemetry_fields())
            return result

    async def _execute_attempt(
        self, command: BlindCommand, runtime: AdapterRuntime, result: CommandResult, progress: _Attempt,
    ) -> None:
        acquired = await self._ensure_session(runtime, command.id, result.attempts)
        session = acquired.session
        progress.connection_ready = True
        result.record_connection_timings(acquired.timings)
        session.command_count += 1
        try:
            result.metrics.command_ack_ms = await self._write_command(command, session, progress)
            result.outcome = Outcome.WRITE_ACKNOWLEDGED
            assert progress.feedback is not None
            feedback_start = time.monotonic()
            try:
                feedback = await self._feedback.wait_for_completion(progress.feedback, session.connection)
            finally:
                result.metrics.feedback_ms = (time.monotonic() - feedback_start) * 1000
            result.metrics.movement_observed = feedback.movement_observed
            result.metrics.movement_start_ms = feedback.movement_start_ms
            result.metrics.feedback_first_sample_ms = feedback.first_sample_ms
            if not feedback.confirmed:
                raise CompletionUnconfirmed("GATT writes acknowledged but fresh completion feedback timed out")
        finally:
            self._feedback.end_command()
        result.outcome = Outcome.COMPLETED
        self._possible_movement_until = 0.0
        result.finished_at = time.time()
        session.last_used = time.monotonic()
        self._emit(
            TelemetryEvent.FEEDBACK_COMPLETED, command_id=command.id,
            adapter_id=runtime.config.id, feedback_ms=result.metrics.feedback_ms,
            feedback_first_sample_ms=result.metrics.feedback_first_sample_ms,
            movement_observed=result.metrics.movement_observed,
        )
        self._emit(TelemetryEvent.COMMAND_COMPLETED, **result.telemetry_fields())
        await self._maybe_read_battery(session, command.id)
        self._schedule_close(session)

    async def _write_command(self, command: BlindCommand, session: _Session, progress: _Attempt) -> float:
        started = time.monotonic()
        connection = session.connection
        steps = build_command(
            command.kind, rail=command.rail,
            position=command.preset_index if command.kind is CommandKind.PRESET else command.position,
            dual_rail=self.config.dual_rail,
            has_execute_characteristic=connection.has_characteristic(EXECUTE_CHARACTERISTIC),
        )
        for index, step in enumerate(steps, 1):
            sent_at = time.monotonic()
            if step.effectful and progress.feedback is None:
                # Feedback can arrive before the write acknowledgment.
                progress.feedback = self._feedback.begin_command(command)
            if step.effectful:
                # The motor can receive a write even if its reply is lost or the task is cancelled.
                settle_s = max(self._retry.feedback_timeout_s, MINIMUM_MOVEMENT_SETTLE_S)
                self._possible_movement_until = sent_at + self._retry.gatt_timeout_s + settle_s
            await asyncio.wait_for(connection.write(step.characteristic, step.value), self._retry.gatt_timeout_s)
            # Record the no-replay boundary before telemetry, inter-write delays, or the next write.
            if step.effectful:
                progress.effectful_write_acked = True
            self._write_ack_listener(WriteAcknowledgement(
                self.config.id, command.id, index, len(steps), command.internal,
            ))
            self._emit(
                TelemetryEvent.GATT_WRITE_ACKNOWLEDGED, command_id=command.id, step=index, steps=len(steps),
                adapter_id=session.adapter.config.id, write_ack_ms=(time.monotonic() - sent_at) * 1000,
                effectful=step.effectful, internal=command.internal,
            )
            if step.delay_after_s:
                await asyncio.sleep(max(0.0, sent_at + step.delay_after_s - time.monotonic()))
        return (time.monotonic() - started) * 1000

    async def _record_attempt_failure(
        self, runtime: AdapterRuntime, result: CommandResult, progress: _Attempt,
        exc: Exception, error_category: BleErrorCategory,
    ) -> None:
        self._adapters.record_failure(runtime, exc)
        fields = {
            "command_id": result.command_id, "attempt": result.attempts,
            "adapter_id": result.adapter_id, "error": f"{type(exc).__name__}: {exc}",
            "error_category": error_category,
        }
        self._emit(TelemetryEvent.COMMAND_ATTEMPT_FAILED, **fields, effectful_write_acked=progress.effectful_write_acked)
        if not progress.connection_ready:
            self._emit(TelemetryEvent.CONNECTION_ATTEMPT_FAILED, **fields)
        await self._drop_session("command_attempt_failed")

    async def _wait_before_retry(self, result: CommandResult, error_category: BleErrorCategory) -> None:
        attempt = result.attempts
        delay = self._retry.backoff_s * 2 ** (attempt - 1) + random.uniform(0, self._retry.jitter_s)
        self._emit(
            TelemetryEvent.COMMAND_RETRY_SCHEDULED, command_id=result.command_id, attempt=attempt, next_attempt=attempt + 1,
            adapter_id=result.adapter_id, backoff_ms=delay * 1000, error_category=error_category,
        )
        await asyncio.sleep(delay)

    async def _discard_stale_session(self) -> None:
        if self._closed:
            raise RuntimeError("blind controller is shutting down")
        if self._session and not self._session.connection.connected:
            await self._drop_session("stale_connection")

    async def _session_candidates(self) -> list[AdapterRuntime]:
        # A warm session stays bound to its adapter; otherwise use the preferred and fallback order.
        if self._session is not None:
            return [self._session.adapter]
        return await self._adapters.candidates(self.config)

    async def prepare(self, *, command_id: str | None = None) -> None:
        """Prepare and authenticate a connection without issuing a movement command."""
        async with self._lock:
            await self._discard_stale_session()
            candidates = await self._session_candidates()
            last_error: BaseException | None = None
            for attempt, runtime in enumerate(candidates, 1):
                prepare_started = time.monotonic()
                try:
                    acquired = await self._ensure_session(
                        runtime, command_id=command_id, attempt=attempt, operation="group_prepare"
                    )
                    session, timings = acquired.session, acquired.timings
                    session.last_used = time.monotonic()
                    self._schedule_close(session)
                    self._emit(
                        TelemetryEvent.PREPARED, command_id=command_id, attempt=attempt,
                        adapter_id=session.adapter.config.id,
                        cold_queue_ms=timings.cold_queue_ms,
                        discovery_ms=timings.discovery_ms,
                        connect_ms=timings.connect_ms,
                        notify_setup_ms=timings.notify_setup_ms,
                        auth_ms=timings.auth_ms,
                        gatt_setup_ms=timings.gatt_setup_ms,
                        warm_connection=bool(timings.warm_connection),
                        total_latency_ms=(time.monotonic() - prepare_started) * 1000,
                    )
                    return
                except Exception as exc:
                    last_error = exc
                    self._adapters.record_failure(runtime, exc)
                    self._emit(
                        TelemetryEvent.PREPARE_FAILED, command_id=command_id, attempt=attempt,
                        adapter_id=runtime.config.id,
                        total_latency_ms=(time.monotonic() - prepare_started) * 1000,
                        error_category=self._error_category(exc),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    await self._drop_session("prepare_failed")
            raise CommandFailure(f"preparation failed: {last_error}")

    @property
    def recovery_idle(self) -> bool:
        return not self._lock.locked() and time.monotonic() >= self._possible_movement_until

    async def close_idle_session(self) -> None:
        async with self._lock:
            await self._drop_session("bluetooth_maintenance")

    async def refresh_status(self, *, adapter_id: str | None = None) -> PositionState:
        """Read current rails and battery through one bounded, non-movement session."""
        async with self._lock:
            await self._discard_stale_session()
            if adapter_id is not None:
                # A diagnostic probe needs a cold link on the selected radio.
                await self._drop_session("status_probe")
            candidates = await self._session_candidates()
            if adapter_id is not None:
                candidates = [runtime for runtime in candidates if runtime.config.id == adapter_id]
                if not candidates:
                    raise CommandFailure(f"adapter {adapter_id} unavailable for a status probe")
            last_error: BaseException | None = None
            for runtime in candidates:
                refresh_started = time.monotonic()
                session_to_keep = self._session
                disconnect_reason = "status_refresh_finished"
                try:
                    acquired = await self._ensure_session(
                        runtime, operation="status_refresh"
                    )
                    session, timings = acquired.session, acquired.timings
                    rail_read_started = time.monotonic()
                    rails = (Rail.BOTTOM, Rail.TOP) if self.config.dual_rail else (Rail.BOTTOM,)
                    for rail in rails:
                        value = await asyncio.wait_for(
                            session.connection.read(POSITION_CHARACTERISTICS[rail]),
                            self._retry.gatt_timeout_s,
                        )
                        self._feedback.update_position(rail, position_from_notification(value))
                    rail_read_ms = (time.monotonic() - rail_read_started) * 1000
                    battery_read_ms: float | None = None
                    try:
                        battery_read_ms = await self._read_session_battery(session, "status_refresh")
                    except Exception as exc:
                        self._emit(TelemetryEvent.BATTERY_READ_FAILED, source="status_refresh",
                                   error_category=self._error_category(exc),
                                   error=f"{type(exc).__name__}: {exc}")
                    self._emit(TelemetryEvent.STATUS_REFRESHED, adapter_id=runtime.config.id,
                               battery_available=self.state.battery.accepted_percentage is not None,
                               cold_queue_ms=timings.cold_queue_ms,
                               discovery_ms=timings.discovery_ms,
                               connect_ms=timings.connect_ms,
                               notify_setup_ms=timings.notify_setup_ms,
                               auth_ms=timings.auth_ms,
                               gatt_setup_ms=timings.gatt_setup_ms,
                               warm_connection=bool(timings.warm_connection),
                               rail_read_ms=rail_read_ms,
                               battery_read_ms=battery_read_ms,
                               total_latency_ms=(time.monotonic() - refresh_started) * 1000)
                    return self.state
                except Exception as exc:
                    last_error = exc
                    self._adapters.record_failure(runtime, exc)
                    self._emit(
                        TelemetryEvent.STATUS_REFRESH_FAILED, adapter_id=runtime.config.id,
                        total_latency_ms=(time.monotonic() - refresh_started) * 1000,
                        error_category=self._error_category(exc),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    session_to_keep = None
                    disconnect_reason = "status_refresh_failed"
                finally:
                    if self._session is not None and self._session is not session_to_keep:
                        cleanup = asyncio.create_task(self._drop_session(disconnect_reason))
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            # Keep the blind locked until the in-flight disconnect finishes.
                            await cleanup
                            raise
            raise CommandFailure(f"status refresh failed: {last_error}")

    async def _ensure_session(self, runtime: AdapterRuntime, command_id: str | None = None,
                              attempt: int | None = None,
                              operation: str = "command") -> _SessionAcquisition:
        if self._session and self._session.connection.connected:
            # A status read borrows a warm link without extending its idle hold.
            if self._session.close_task and operation != "status_refresh":
                self._session.close_task.cancel()
                self._session.close_task = None
            connection_age_ms = (time.monotonic() - self._session.connected_at) * 1000
            self._emit(
                TelemetryEvent.CONNECTION_REUSED, command_id=command_id, attempt=attempt,
                adapter_id=self._session.adapter.config.id,
                connection_age_ms=connection_age_ms, operation=operation,
            )
            return _SessionAcquisition(self._session, ConnectionTimings(
                warm_connection=True, connection_age_ms=connection_age_ms,
            ))
        context = {
            "command_id": command_id, "attempt": attempt, "adapter_id": runtime.config.id,
            "operation": operation, "max_connections": runtime.config.max_connections,
            "max_cold_connections": runtime.config.max_cold_connections,
            "cold_start_spacing_s": runtime.config.cold_start_spacing_s,
        }
        phase = ConnectionPhase.ACTIVE_SLOT
        phase_started = time.monotonic()
        if command_id is not None:
            self._emit(TelemetryEvent.CONNECTION_ATTEMPT_STARTED, **context)
        active_slot = False
        connection: BleConnection | None = None
        timings = ConnectionTimings()
        bluez: dict[str, object] = {}
        try:
            if runtime.resolved is None:
                raise CommandFailure(f"adapter {runtime.config.id} is unavailable")
            await runtime.connection_slots.acquire()
            active_slot = True
            timings.active_queue_ms = (time.monotonic() - phase_started) * 1000
            phase = ConnectionPhase.COLD_SLOT
            phase_started = time.monotonic()
            async with self._adapters.cold_connection(runtime) as cold_queue_ms:
                timings.cold_queue_ms = cold_queue_ms
                if command_id is not None:
                    self._emit(TelemetryEvent.COLD_CONNECTION_SLOT_ACQUIRED, **context, **timings.observed_fields())
                phase = ConnectionPhase.DISCOVERY
                phase_started = time.monotonic()
                device = await self._transport.discover(self.config.address, runtime.resolved.device,
                                                        self._retry.connect_timeout_s)
                timings.discovery_ms = (time.monotonic() - phase_started) * 1000
                self.observe_advertisement(device)
                phase = ConnectionPhase.CONNECT
                phase_started = time.monotonic()
                connection = await self._transport.connect(device, runtime.resolved.device,
                                                            self._retry.connect_timeout_s)
                timings.connect_ms = (time.monotonic() - phase_started) * 1000
                bluez = getattr(connection, "connection_phase_metrics", {}) or {}
                if command_id is not None:
                    self._emit(
                        TelemetryEvent.CONNECTION_ATTEMPT_SUCCEEDED, **context, **timings.observed_fields(), **bluez,
                        advertisement_rssi=device.rssi,
                    )
            setup_started = time.monotonic()
            notify_started = setup_started
            phase = ConnectionPhase.NOTIFY_BOTTOM
            phase_started = notify_started
            await asyncio.wait_for(
                connection.start_notify(
                    BOTTOM_POSITION_CHARACTERISTIC, self._notification(Rail.BOTTOM, connection),
                ),
                self._retry.gatt_timeout_s,
            )
            if self.config.dual_rail:
                phase = ConnectionPhase.NOTIFY_TOP
                phase_started = time.monotonic()
                await asyncio.wait_for(
                    connection.start_notify(
                        TOP_POSITION_CHARACTERISTIC, self._notification(Rail.TOP, connection),
                    ),
                    self._retry.gatt_timeout_s,
                )
            timings.notify_setup_ms = (time.monotonic() - notify_started) * 1000
            phase = ConnectionPhase.AUTH
            phase_started = time.monotonic()
            await asyncio.wait_for(connection.write(AUTH_CHARACTERISTIC, auth_payload(self.config.access_code)),
                                   self._retry.gatt_timeout_s)
            timings.auth_ms = (time.monotonic() - phase_started) * 1000
            timings.gatt_setup_ms = (time.monotonic() - setup_started) * 1000
            self._session = _Session(connection, runtime, time.monotonic())
            self._adapters.record_success(runtime)
            self._emit(
                TelemetryEvent.CONNECTION_READY, **context, **timings.observed_fields(), **bluez,
                advertisement_rssi=device.rssi, warm_connection=False,
            )
            timings.warm_connection = False
            timings.connection_age_ms = 0.0
            return _SessionAcquisition(self._session, timings)
        except BaseException as exc:
            phase_elapsed_ms = (time.monotonic() - phase_started) * 1000
            if connection:
                try:
                    await connection.disconnect()
                except BaseException:
                    pass
            if active_slot:
                runtime.connection_slots.release()
            self._emit(
                TelemetryEvent.CONNECTION_PHASE_FAILED, **context, **timings.observed_fields(),
                **(getattr(exc, "connection_phase_metrics", None) or bluez),
                phase=phase, phase_elapsed_ms=phase_elapsed_ms,
                error_category=self._error_category(exc),
            )
            raise

    async def _read_session_battery(self, session: _Session, source: str, **context: object) -> float:
        started = time.monotonic()
        raw = await asyncio.wait_for(session.connection.read(BATTERY_CHARACTERISTIC),
                                     self._retry.gatt_timeout_s)
        value = battery_from_read(raw)
        duration_ms = (time.monotonic() - started) * 1000
        session.battery_read_attempted = True
        self.battery_read_since_start = True
        self.state.observe_battery(value, time.time())
        self._emit(
            TelemetryEvent.BATTERY_READ, value=value, accepted_value=self.state.battery.accepted_percentage,
            battery_status=self.state.battery.status.value, source=source,
            battery_read_ms=duration_ms, **context,
        )
        if self._battery_history is not None:
            self._battery_history.record(self.config.address, self.state)
        self._state_listener(self.config.id, self.state)
        return duration_ms

    async def read_battery(self) -> int | None:
        """Read an existing warm connection and return the accepted percentage."""
        async with self._lock:
            if not self._session or not self._session.connection.connected:
                return None
            await self._read_session_battery(self._session, "warm_connection")
            return self.state.battery.accepted_percentage

    async def _maybe_read_battery(self, session: _Session, command_id: str) -> None:
        if session.battery_read_attempted:
            return
        # Battery work is low priority and occurs only on an already-open link.
        # A failure never changes an otherwise completed movement result.
        session.battery_read_attempted = True
        try:
            await self._read_session_battery(session, "post_command", command_id=command_id)
        except Exception as exc:
            self._emit(
                TelemetryEvent.BATTERY_READ_FAILED, source="post_command", command_id=command_id,
                error_category=self._error_category(exc),
                error=f"{type(exc).__name__}: {exc}",
            )

    def _schedule_close(self, session: _Session) -> None:
        if session.close_task:
            session.close_task.cancel()
        async def later() -> None:
            try:
                await asyncio.sleep(self._warm_s)
                async with self._lock:
                    if self._session is session and time.monotonic() - session.last_used >= self._warm_s:
                        await self._drop_session("warm_timeout")
            except asyncio.CancelledError:
                pass
        session.close_task = asyncio.create_task(later())

    async def _drop_session(self, reason: str = "cleanup") -> None:
        session, self._session = self._session, None
        self._feedback.reset_verified_positions()
        if not session:
            return
        if session.close_task and session.close_task is not asyncio.current_task():
            session.close_task.cancel()
        try:
            await session.connection.disconnect()
        except Exception as exc:
            # Disconnect is cleanup. BlueZ may already have torn down the D-Bus
            # connection; that must not replace a completed command result.
            self._emit(TelemetryEvent.DISCONNECT_CLEANUP_FAILED, adapter_id=session.adapter.config.id,
                       error=f"{type(exc).__name__}: {exc}")
        finally:
            session.adapter.connection_slots.release()
            self._emit(TelemetryEvent.DISCONNECTED, adapter_id=session.adapter.config.id,
                       reason=reason, command_count=session.command_count,
                       connection_duration_ms=(time.monotonic() - session.connected_at) * 1000)

    async def close(self) -> None:
        self._closed = True
        async with self._lock:
            await self._drop_session("shutdown")
        if self._battery_history is not None:
            await self._battery_history.flush()
