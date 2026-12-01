"""Authenticated rail observations and command-specific completion criteria."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from graber.bluetooth.ble_transport import BleConnection
from graber.bluetooth.protocol import (
    POSITION_CHARACTERISTICS, CommandKind, Rail, position_from_notification,
)
from graber.config import BlindConfig, RetryConfig
from graber.diagnostics.events import TelemetryEvent

from .commands import BlindCommand, PositionState


ENDPOINT_RECHECK_INTERVAL_S = 3.0
STOP_QUIET_S = 2.0
UNKNOWN_TARGET_QUIET_S = 2.0
STACK_QUIET_S = 0.6
MOTION_BASELINE_MAX_AGE_S = 2.0


@dataclass(frozen=True, slots=True)
class _CompletionTarget:
    command: BlindCommand
    rails: tuple[Rail, ...]
    endpoints: dict[Rail, int]

    @classmethod
    def for_command(cls, command: BlindCommand, dual_rail: bool) -> _CompletionTarget:
        if command.kind is CommandKind.SET_POSITION:
            # The encoder validates both values before the effectful write.
            assert command.rail is not None
            rails = (command.rail,)
        else:
            rails = (Rail.BOTTOM, Rail.TOP) if dual_rail else (Rail.BOTTOM,)
        endpoints = {}
        if command.kind in {CommandKind.FULL_OPEN, CommandKind.FULL_CLOSE}:
            endpoints[Rail.BOTTOM] = 100 if command.kind is CommandKind.FULL_OPEN else 0
            if dual_rail:
                endpoints[Rail.TOP] = 100
        return cls(command, rails, endpoints)

    def reached(self, current: dict[Rail, int | None], quiet_s: float, movement: bool) -> bool:
        if self.command.kind is CommandKind.SET_POSITION:
            assert self.command.rail is not None and self.command.position is not None
            value = current[self.command.rail]
            return value is not None and abs(value - self.command.position) <= 1
        if self.endpoints:
            return all(current[rail] == target for rail, target in self.endpoints.items())
        required_s = self.quiet_interval_s(movement)
        return required_s is not None and quiet_s >= required_s

    def quiet_interval_s(self, movement: bool) -> float | None:
        if self.command.kind is CommandKind.STOP:
            return STOP_QUIET_S
        if self.requires_movement and movement:
            return UNKNOWN_TARGET_QUIET_S
        if self.command.kind in {CommandKind.STACK_UP, CommandKind.STACK_DOWN}:
            return STACK_QUIET_S
        return None

    @property
    def requires_movement(self) -> bool:
        return self.command.kind in {CommandKind.FAVORITE, CommandKind.PRESET}


@dataclass(slots=True)
class _RailFeedback:
    position: int | None
    stable_since_s: float
    sample_count: int = 0


class CommandFeedback:
    """Collect fresh samples starting immediately before the first effectful write."""

    def __init__(self, target: _CompletionTarget, initial: dict[Rail, int | None]) -> None:
        self.target = target
        self.sample_event = asyncio.Event()
        self.movement_start_ms: float | None = None
        self._started_s = time.monotonic()
        self._delay_before_start_ms = max(0.0, (time.time() - target.command.received_at) * 1000)
        self.rails = {rail: _RailFeedback(initial.get(rail), self._started_s) for rail in target.rails}

    def record(self, rail: Rail, position: int, observed_at_s: float) -> None:
        if rail not in self.rails:
            return
        evidence = self.rails[rail]
        changed = evidence.position is not None and evidence.position != position
        if evidence.sample_count == 0 or changed:
            evidence.stable_since_s = observed_at_s
        if changed and self.movement_start_ms is None:
            self.movement_start_ms = self._delay_before_start_ms + (observed_at_s - self._started_s) * 1000
        evidence.position = position
        evidence.sample_count += 1
        self.sample_event.set()

    @property
    def last_activity_s(self) -> float:
        return max(e.stable_since_s for e in self.rails.values())


@dataclass(frozen=True, slots=True)
class FeedbackResult:
    confirmed: bool
    movement_start_ms: float | None
    first_sample_ms: float | None

    @property
    def movement_observed(self) -> bool:
        return self.movement_start_ms is not None


class _ReadMode(Enum):
    MISSING = "missing"
    ENDPOINT = "endpoint"


@dataclass(frozen=True, slots=True)
class _VerifiedPosition:
    value: int
    observed_at_s: float


@dataclass(frozen=True, slots=True)
class _RailSample:
    rail: Rail
    position: int
    observed_at_s: float
    previous_count: int


@dataclass(frozen=True, slots=True)
class _RailReads:
    samples: tuple[_RailSample, ...]
    complete: bool

    @property
    def positions(self) -> dict[Rail, int]:
        return {sample.rail: sample.position for sample in self.samples}


class PositionFeedback:
    def __init__(
        self, state: PositionState, config: BlindConfig, retry: RetryConfig,
        state_listener: Callable[[str, PositionState], None], emit: Callable[..., None],
    ) -> None:
        self.state = state
        self.config = config
        self._retry = retry
        self._state_listener = state_listener
        self._emit = emit
        self._command: CommandFeedback | None = None
        self._verified_positions: dict[Rail, _VerifiedPosition] = {}

    def begin_command(self, command: BlindCommand) -> CommandFeedback:
        target = _CompletionTarget.for_command(command, self.config.dual_rail)
        initial: dict[Rail, int | None] = {Rail.BOTTOM: self.state.bottom, Rail.TOP: self.state.top}
        if target.requires_movement:
            # An older advertisement can disagree with the first GATT sample
            # even if a Favorite/Preset did not move. Require a recent verified
            # baseline or two distinct authenticated samples within this command.
            now = time.monotonic()
            initial = {
                rail: sample.value for rail, sample in self._verified_positions.items()
                if now - sample.observed_at_s <= MOTION_BASELINE_MAX_AGE_S
            }
        self._command = CommandFeedback(target, initial)
        return self._command

    def end_command(self) -> None:
        self._command = None

    def reset_verified_positions(self) -> None:
        self._verified_positions.clear()

    def _store_position(self, rail: Rail, value: int, observed_at_s: float, *, verified: bool) -> None:
        if rail is Rail.BOTTOM:
            self.state.bottom = value
        else:
            self.state.top = value
        if verified:
            self._verified_positions[rail] = _VerifiedPosition(value, observed_at_s)
            if self._command is not None:
                self._command.record(rail, value, observed_at_s)
        else:
            last_verified = self._verified_positions.get(rail)
            if last_verified is not None and last_verified.value != value:
                del self._verified_positions[rail]

    def update_position(self, rail: Rail, value: int, *, verified: bool = True) -> None:
        # Advertisements update display state but cannot move the command's
        # quiet clock or establish fresh completion evidence.
        self._store_position(rail, value, time.monotonic(), verified=verified)
        self.state.updated_at = time.time()
        self._state_listener(self.config.id, self.state)

    async def wait_for_completion(
        self, observation: CommandFeedback, connection: BleConnection,
    ) -> FeedbackResult:
        target = observation.target
        command = target.command
        feedback_started = time.monotonic()
        deadline = feedback_started + self._retry.feedback_timeout_s
        final_recheck_at = deadline - min(
            self._retry.gatt_timeout_s * len(target.endpoints), self._retry.feedback_timeout_s / 3,
        )
        last_endpoint_recheck = feedback_started
        endpoint_read: dict[Rail, int] = {}
        applied_endpoint_read = False
        first_sample_ms: float | None = None
        movement_reported = False
        while (now := time.monotonic()) < deadline:
            observation.sample_event.clear()
            missing = tuple(rail for rail, evidence in observation.rails.items() if not evidence.sample_count)
            if not missing and first_sample_ms is None:
                first_sample_ms = (now - feedback_started) * 1000
                self._emit(
                    TelemetryEvent.FEEDBACK_OBSERVED, command_id=command.id,
                    feedback_first_sample_ms=first_sample_ms,
                )
            movement_start_ms = observation.movement_start_ms
            if movement_start_ms is not None and not movement_reported:
                movement_reported = True
                self._emit(TelemetryEvent.MOVEMENT_OBSERVED, command_id=command.id, movement_start_ms=movement_start_ms)
            current = {rail: evidence.position for rail, evidence in observation.rails.items()}
            # Samples before the final ACK still show motion, but they cannot
            # spend the quiet interval while another effectful write is pending.
            quiet_started = max(feedback_started, observation.last_activity_s)
            if not missing and target.reached(current, now - quiet_started, movement_reported):
                if applied_endpoint_read and endpoint_read == target.endpoints:
                    self._emit(TelemetryEvent.ENDPOINT_VERIFIED_BY_READ, command_id=command.id,
                               bottom_raw=endpoint_read.get(Rail.BOTTOM), top_raw=endpoint_read.get(Rail.TOP))
                return FeedbackResult(True, movement_start_ms, first_sample_ms)

            # Fresh notifications can still miss the last endpoint. Reserve one
            # bounded verification of all rails even if progress looked continuous.
            endpoint_recheck_at = max(observation.last_activity_s, last_endpoint_recheck) + ENDPOINT_RECHECK_INTERVAL_S
            if last_endpoint_recheck < final_recheck_at:
                endpoint_recheck_at = min(endpoint_recheck_at, final_recheck_at)
            recheck_endpoint = bool(target.endpoints) and not missing and now >= endpoint_recheck_at
            if recheck_endpoint:
                reads = await self._read_positions(connection, observation, target.rails, deadline, _ReadMode.ENDPOINT)
                endpoint_read = reads.positions
                last_endpoint_recheck = time.monotonic()
                applied_endpoint_read = self._publish_reads(observation, reads, _ReadMode.ENDPOINT)
            elif missing:
                reads = await self._read_positions(connection, observation, missing, deadline, _ReadMode.MISSING)
                self._publish_reads(observation, reads, _ReadMode.MISSING)
            if observation.sample_event.is_set():
                # Re-evaluate without waiting if a read or notification arrived.
                continue
            wait_s = min(1.2, deadline - time.monotonic())
            quiet_interval = target.quiet_interval_s(movement_reported)
            if not missing and quiet_interval is not None:
                wait_s = min(wait_s, quiet_started + quiet_interval - time.monotonic())
            if target.endpoints and not missing and not recheck_endpoint:
                wait_s = min(wait_s, endpoint_recheck_at - time.monotonic())
            try:
                await asyncio.wait_for(observation.sample_event.wait(), max(0.001, wait_s))
            except TimeoutError:
                pass
        result = FeedbackResult(False, observation.movement_start_ms, first_sample_ms)
        self._emit(
            TelemetryEvent.FEEDBACK_TIMED_OUT, command_id=command.id,
            feedback_ms=(time.monotonic() - feedback_started) * 1000,
            feedback_first_sample_ms=first_sample_ms,
            movement_observed=result.movement_observed,
            bottom_raw=self.state.bottom, top_raw=self.state.top,
            endpoint_read_bottom_raw=endpoint_read.get(Rail.BOTTOM),
            endpoint_read_top_raw=endpoint_read.get(Rail.TOP),
        )
        return result

    async def _read_positions(
        self, connection: BleConnection, observation: CommandFeedback,
        rails: tuple[Rail, ...], deadline: float, mode: _ReadMode,
    ) -> _RailReads:
        samples: list[_RailSample] = []
        for index, rail in enumerate(rails):
            count = observation.rails[rail].sample_count
            if mode is _ReadMode.MISSING and count:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Keep the single command deadline while giving later rails a turn
            # even when the first GATT read hangs.
            budget = min(self._retry.gatt_timeout_s, remaining / (len(rails) - index))
            try:
                raw = await asyncio.wait_for(connection.read(POSITION_CHARACTERISTICS[rail]), budget)
                samples.append(_RailSample(rail, position_from_notification(raw), time.monotonic(), count))
            except Exception:
                # Preserve any readable rails for diagnostics and other evidence.
                continue
        return _RailReads(tuple(samples), complete=len(samples) == len(rails))

    def _publish_reads(self, observation: CommandFeedback, reads: _RailReads, mode: _ReadMode) -> bool:
        # A notification that arrived during a read is newer than the read's
        # starting snapshot. Never replace it with a potentially stale value.
        fresh = tuple(
            sample for sample in reads.samples
            if observation.rails[sample.rail].sample_count == sample.previous_count
        )
        if not fresh or (mode is _ReadMode.ENDPOINT and (not reads.complete or len(fresh) != len(reads.samples))):
            return False
        for sample in sorted(fresh, key=lambda item: item.observed_at_s):
            self._store_position(sample.rail, sample.position, sample.observed_at_s, verified=True)
        self.state.updated_at = time.time()
        self._state_listener(self.config.id, self.state)
        return True
