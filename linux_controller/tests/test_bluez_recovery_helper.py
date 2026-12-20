import fcntl
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess

import pytest


def load_helper():
    path = Path(__file__).resolve().parents[2] / "deploy" / "graber-bluez-recovery.py"
    spec = spec_from_file_location("graber_bluez_recovery_helper", path)
    assert spec is not None and spec.loader is not None
    helper = module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


@pytest.fixture
def helper():
    return load_helper()


def objects_with_peer(connected):
    return {
        "/org/bluez/hci0": {"org.bluez.Adapter1": {}},
        "/org/bluez/hci0/dev_00_00_00_00_00_00": {
            "org.bluez.Device1": {"Connected": connected},
        },
    }


def test_helper_honors_cooldown_even_after_module_reload(helper, tmp_path, monkeypatch):
    clock = 42
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert command == helper.RESTART_BLUEZ
        assert int((tmp_path / "last-attempt-ns").read_text()) == clock
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(helper.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(helper.subprocess, "run", run)
    monkeypatch.setattr(helper, "system_connected_peers", lambda: 0)
    helper.recover(tmp_path)

    fresh_process = load_helper()
    monkeypatch.setattr(fresh_process, "system_connected_peers", lambda: 0)
    fresh_process.recover(tmp_path)
    assert commands == [helper.RESTART_BLUEZ]

    clock += helper.COOLDOWN_NS
    fresh_process.recover(tmp_path)
    assert commands == [helper.RESTART_BLUEZ] * 2


def test_timed_out_restart_still_consumes_cooldown(helper, tmp_path, monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert command == helper.RESTART_BLUEZ
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(helper.subprocess, "run", run)
    monkeypatch.setattr(helper, "system_connected_peers", lambda: 0)
    with pytest.raises(subprocess.TimeoutExpired):
        helper.recover(tmp_path)
    helper.recover(tmp_path)
    assert commands == [helper.RESTART_BLUEZ]


def test_helper_leaves_connected_devices_alone(helper, tmp_path, monkeypatch):
    assert helper.connected_peers(objects_with_peer(True), bool) == 1
    assert helper.connected_peers(objects_with_peer(False), bool) == 0

    monkeypatch.setattr(helper, "system_connected_peers", lambda: 1)
    monkeypatch.setattr(helper.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected restart"))
    helper.recover(tmp_path)
    assert not (tmp_path / "last-attempt-ns").exists()


def test_helper_does_not_restart_when_peer_inventory_is_unusable(helper, tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        helper.connected_peers(objects_with_peer("false"), bool)

    monkeypatch.setattr(helper, "system_connected_peers", lambda: helper.connected_peers({}, bool))
    monkeypatch.setattr(helper.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected restart"))
    with pytest.raises(ValueError):
        helper.recover(tmp_path)
    assert not (tmp_path / "last-attempt-ns").exists()


def test_helper_excludes_concurrent_attempt(helper, tmp_path, monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("second helper must not query or restart BlueZ")

    monkeypatch.setattr(helper.subprocess, "run", unexpected_call)
    monkeypatch.setattr(helper, "system_connected_peers", unexpected_call)
    with (tmp_path / "restart.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        helper.recover(tmp_path)
    assert not (tmp_path / "last-attempt-ns").exists()


def test_helper_does_not_accept_arguments(helper, monkeypatch):
    monkeypatch.setattr(helper.sys, "argv", ["graber-bluez-recovery.py", "anything"])
    assert helper.main() == 2
