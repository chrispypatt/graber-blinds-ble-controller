"""Restart the system Bluetooth service once after checking for active peers."""

import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


RUNTIME_DIR = Path("/run/graber-bluez-recovery")
COOLDOWN_NS = 15 * 60 * 1_000_000_000
RESTART_BLUEZ = (
    "/usr/bin/systemctl", "--system", "--no-ask-password", "--job-mode=fail",
    "restart", "bluetooth.service",
)


def connected_peers(objects, boolean_type: type) -> int:
    if not any("org.bluez.Adapter1" in interfaces for interfaces in objects.values()):
        raise ValueError("BlueZ did not enumerate any adapters")
    peers = 0
    for interfaces in objects.values():
        device = interfaces.get("org.bluez.Device1")
        if device is None:
            continue
        connected = device["Connected"]
        if not isinstance(connected, boolean_type):
            raise ValueError("unexpected BlueZ Connected property")
        peers += int(connected)
    return peers


def system_connected_peers() -> int:
    import dbus

    try:
        bus = dbus.SystemBus()
        owner = bus.get_name_owner("org.bluez")
        manager = dbus.Interface(bus.get_object(owner, "/", introspect=False),
                                 "org.freedesktop.DBus.ObjectManager")
        return connected_peers(manager.GetManagedObjects(timeout=5), dbus.Boolean)
    except dbus.DBusException as error:
        raise ValueError("could not query BlueZ peers") from error


def record_attempt(path: Path, attempt_ns: int) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".attempt-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as file:
            file.write(f"{attempt_ns}\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def recover(path: Path) -> None:
    with (path / "restart.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Bluetooth recovery already running", flush=True)
            return

        marker = path / "last-attempt-ns"
        try:
            previous = int(marker.read_text())
        except FileNotFoundError:
            previous = None
        now = time.monotonic_ns()
        if previous is not None:
            if not 0 <= previous <= now:
                raise ValueError("invalid Bluetooth recovery timestamp")
            if now - previous < COOLDOWN_NS:
                print("Bluetooth recovery cooldown still active", flush=True)
                return

        if system_connected_peers():
            print("Bluetooth recovery skipped while devices are connected", flush=True)
            return

        # A caller timeout cannot guarantee its systemd job will be cancelled.
        record_attempt(marker, time.monotonic_ns())
        print("Restarting bluetooth.service", flush=True)
        subprocess.run(RESTART_BLUEZ, check=True, stdin=subprocess.DEVNULL, timeout=35)
        print("Bluetooth service restart completed", flush=True)


def main() -> int:
    if len(sys.argv) != 1 or os.geteuid() != 0:
        print("Use the system Graber Bluetooth recovery unit", file=sys.stderr)
        return 2
    try:
        recover(RUNTIME_DIR)
    except (OSError, ValueError, KeyError, TypeError, ImportError, subprocess.SubprocessError) as error:
        print(f"Bluetooth recovery failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
