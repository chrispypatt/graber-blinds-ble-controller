"""Private, restart-safe battery observations keyed by physical motor address."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from graber.util.logging import LOG
from graber.util.private_files import read_private_text, write_private_text

from .commands import BatteryObservation, PositionState


def _percentage(value: object) -> bool:
    return type(value) is int and 0 <= value <= 100


def _timestamp(value: object) -> bool:
    # Bound timestamps to the range representable by datetime and browser UIs.
    return type(value) in (int, float) and 0 < value < 253402300800


def _decode_record(record: dict[str, object]) -> BatteryObservation:
    level, raw = record["battery"], record["battery_raw"]
    accepted_at, read_at = record["battery_accepted_at"], record["battery_read_at"]
    zeros = record["battery_zero_reads"]
    if not (_percentage(raw) and _timestamp(read_at)):
        raise ValueError("invalid raw battery measurement")
    if type(zeros) is not int or zeros < 0 or (raw == 0) != (zeros > 0):
        raise ValueError("invalid zero streak")
    if level is None:
        if raw != 0 or accepted_at is not None:
            raise ValueError("unaccepted measurement must be a zero")
    elif not _percentage(level) or not _timestamp(accepted_at):
        raise ValueError("invalid accepted battery measurement")
    elif raw != level and (raw != 0 or level <= 10):
        raise ValueError("raw and accepted levels disagree")
    return BatteryObservation(
        accepted_percentage=level, raw_percentage=raw, accepted_at=accepted_at,
        read_at=read_at, zero_reads=zeros,
    )


class BatteryHistory:
    """Load only battery measurements. Restoring one never marks a blind online."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._records: dict[str, BatteryObservation] = {}
        self._writer: asyncio.Task[None] | None = None
        self._write_failed = False
        self._enabled = True
        try:
            saved = json.loads(read_private_text(path, require_owner=True))
            if (not isinstance(saved, dict) or saved.get("version") != 1
                    or not isinstance(saved.get("blinds"), dict)):
                raise ValueError("unsupported battery history format")
            for address, row in saved["blinds"].items():
                try:
                    self._records[address] = _decode_record(row)
                except (KeyError, TypeError, ValueError):
                    LOG.warning("Ignoring invalid stored battery observation")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            # Leave an inaccessible or unknown-format file intact.
            self._enabled = False
            LOG.warning("Battery history unavailable (%s); using live readings", type(exc).__name__)

    def restore(self, address: str, state: PositionState) -> None:
        record = self._records.get(address.upper())
        if record is not None:
            state.battery = record

    def record(self, address: str, state: PositionState) -> None:
        """Queue the latest snapshot without holding a Bluetooth connection for disk I/O."""
        if not self._enabled:
            return
        self._records = {**self._records, address.upper(): state.battery}
        if self._writer is None:
            self._writer = asyncio.create_task(self._flush_updates(), name="battery-history")

    async def flush(self) -> None:
        if self._writer is not None:
            await asyncio.shield(self._writer)

    async def _flush_updates(self) -> None:
        try:
            while True:
                snapshot = self._records
                try:
                    content = json.dumps({
                        "version": 1,
                        "blinds": {address: record.fields() for address, record in snapshot.items()},
                    })
                    await asyncio.to_thread(write_private_text, self.path, content)
                    self._write_failed = False
                except (OSError, ValueError) as exc:
                    if not self._write_failed:
                        LOG.warning("Could not save battery history (%s); keeping readings in memory",
                                    type(exc).__name__)
                    self._write_failed = True
                if snapshot is self._records:
                    break
        finally:
            self._writer = None
