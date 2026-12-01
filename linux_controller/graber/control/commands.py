"""Command requests, outcomes and position snapshots shared by the controller interfaces."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field, replace
from enum import Enum, StrEnum

from graber.bluetooth.protocol import CommandKind, Rail


class Outcome(str, Enum):
    RECEIVED = "received"
    CONNECTED = "connected"
    WRITE_ACKNOWLEDGED = "write_acknowledged"
    MOVEMENT_OBSERVED = "movement_observed"
    COMPLETED = "completed"
    COMPLETION_UNCONFIRMED = "completion_unconfirmed"
    FAILED = "failed"
    DUPLICATE = "duplicate"


class CommandProgress(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WRITE_ACKNOWLEDGED = "write_acknowledged"
    AWAITING_FEEDBACK = "awaiting_feedback"


class TargetKind(StrEnum):
    BLIND = "blind"
    GROUP = "group"


@dataclass(frozen=True, slots=True)
class CommandIntent:
    kind: CommandKind
    rail: Rail | None = None
    raw_position: int | None = None
    preset_index: int | None = None

    def bind(self, command_id: str) -> BlindCommand:
        return BlindCommand(
            command_id, self.kind, self.rail, self.raw_position, preset_index=self.preset_index,
        )


@dataclass(frozen=True)
class BlindCommand:
    id: str
    kind: CommandKind
    rail: Rail | None = None
    position: int | None = None  # raw motor coordinate; boundaries convert HA values
    received_at: float = field(default_factory=time.time)
    internal: bool = False
    preset_index: int | None = None


@dataclass(frozen=True, slots=True)
class WriteAcknowledgement:
    blind_id: str
    command_id: str
    step: int
    steps: int
    internal: bool


class BatteryStatus(StrEnum):
    UNREAD = "unread"
    REPORTED = "reported"
    ZERO_UNCONFIRMED = "zero_unconfirmed"
    ZERO_REPEATED = "zero_repeated"


@dataclass(frozen=True, slots=True)
class BatteryObservation:
    accepted_percentage: int | None = None
    raw_percentage: int | None = None
    accepted_at: float | None = None
    read_at: float | None = None
    zero_reads: int = 0

    def with_reading(self, level: int, read_at: float) -> BatteryObservation:
        # Genuine low-to-empty readings remain actionable. Repeated high-to-zero
        # readings can persist for days, so their count alone cannot confirm empty.
        accepted = level > 0 or (self.accepted_percentage is not None and self.accepted_percentage <= 10)
        return BatteryObservation(
            accepted_percentage=level if accepted else self.accepted_percentage,
            raw_percentage=level,
            accepted_at=read_at if accepted else self.accepted_at,
            read_at=read_at,
            zero_reads=min(self.zero_reads + 1, 2**31 - 1) if level == 0 else 0,
        )

    @property
    def status(self) -> BatteryStatus:
        if self.raw_percentage is None:
            return BatteryStatus.UNREAD
        if self.raw_percentage == 0 and self.accepted_percentage != 0:
            return BatteryStatus.ZERO_REPEATED if self.zero_reads > 1 else BatteryStatus.ZERO_UNCONFIRMED
        return BatteryStatus.REPORTED

    def fields(self) -> dict[str, object]:
        return {
            "battery": self.accepted_percentage,
            "battery_raw": self.raw_percentage,
            "battery_read_at": self.read_at,
            "battery_accepted_at": self.accepted_at,
            "battery_zero_reads": self.zero_reads,
            "battery_status": self.status.value,
        }


@dataclass
class PositionState:
    bottom: int | None = None
    top: int | None = None
    battery: BatteryObservation = field(default_factory=BatteryObservation)
    rssi: int | None = None
    updated_at: float | None = None

    def observe_battery(self, level: int, read_at: float) -> None:
        self.battery = self.battery.with_reading(level, read_at)

    def battery_fields(self) -> dict[str, object]:
        return self.battery.fields()


@dataclass(slots=True)
class ConnectionTimings:
    """Latencies observed while acquiring or reusing one session."""

    active_queue_ms: float | None = None
    cold_queue_ms: float | None = None
    discovery_ms: float | None = None
    connect_ms: float | None = None
    notify_setup_ms: float | None = None
    gatt_setup_ms: float | None = None
    auth_ms: float | None = None
    connection_age_ms: float | None = None
    warm_connection: bool | None = None

    def observed_fields(self) -> dict[str, object]:
        return {name: value for name, value in asdict(self).items() if value is not None}


@dataclass(slots=True)
class CommandMetrics:
    controller_queue_ms: float | None = None
    connection: ConnectionTimings = field(default_factory=ConnectionTimings)
    command_ack_ms: float | None = None
    feedback_ms: float | None = None
    feedback_first_sample_ms: float | None = None
    movement_start_ms: float | None = None
    movement_observed: bool = False


@dataclass
class CommandResult:
    command_id: str
    blind_id: str
    outcome: Outcome
    adapter_id: str | None = None
    attempts: int = 0
    received_at: float = 0.0
    finished_at: float = field(default_factory=time.time)
    error_category: str | None = None
    error: str | None = None
    metrics: CommandMetrics = field(default_factory=CommandMetrics)

    def record_connection_timings(self, timings: ConnectionTimings) -> None:
        self.metrics.connection = replace(self.metrics.connection, **timings.observed_fields())

    def api_fields(self) -> dict[str, object]:
        """Preserve the public flat result even though timings are grouped internally."""
        fields = asdict(self)
        metrics = fields.pop("metrics")
        connection = metrics.pop("connection")
        # Active-slot queue timing belongs to connection phase events.
        del connection["active_queue_ms"]
        connection["warm_connection"] = bool(connection["warm_connection"])
        fields.update(metrics)
        fields.update(connection)
        fields["outcome"] = self.outcome.value
        return fields

    def telemetry_fields(self) -> dict[str, object]:
        fields = self.api_fields()
        fields["total_latency_ms"] = max(0.0, (self.finished_at - self.received_at) * 1000)
        return fields


class CommandFailure(RuntimeError):
    pass


class CompletionUnconfirmed(CommandFailure):
    """Final write was acknowledged, so automatic replay is unsafe."""
