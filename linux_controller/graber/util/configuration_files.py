"""Read and publish the setup wizard's two-file configuration as a pair."""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


_FILE_NAMES = ("config.toml", "secrets.toml")
_ROLLBACK = ".graber-config-rollback"


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _discard_rollback(directory: Path, staging: Path) -> None:
    # Moving the whole journal out of the directory commits the pair. Never
    # remove the backups one at a time while the rollback marker is visible.
    (directory / _ROLLBACK).rename(staging / "finished")
    _sync_directory(directory)


def _restore_configuration(directory: Path) -> None:
    rollback = directory / _ROLLBACK
    try:
        info = rollback.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("invalid private configuration rollback directory")
    with TemporaryDirectory(prefix=".graber-config-restore-", dir=directory) as temporary:
        staging = Path(temporary)
        for name in _FILE_NAMES:
            backup = rollback / name
            target = directory / name
            try:
                backup_info = backup.lstat()
            except FileNotFoundError:
                target.unlink(missing_ok=True)
            else:
                if not stat.S_ISREG(backup_info.st_mode):
                    raise ValueError("invalid configuration rollback file")
                previous = staging / name
                # Keep the backup intact in case recovery itself is interrupted.
                os.link(backup, previous, follow_symlinks=False)
                os.replace(previous, target)
        _sync_directory(directory)
        _discard_rollback(directory, staging)


@contextmanager
def configuration_pair(config_path: Path, secrets_path: Path) -> Iterator[None]:
    """Lock a wizard-managed pair and restore it if a publication was interrupted."""
    directory = config_path.parent.resolve()
    if (config_path.name, secrets_path.name) != _FILE_NAMES or directory != secrets_path.parent.resolve():
        yield
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Lock the directory inode so readers and writers agree without creating
        # a lock file in a configuration directory that may be read-only.
        fcntl.flock(fd, fcntl.LOCK_EX)
        _restore_configuration(directory)
        yield
    finally:
        os.close(fd)


def publish_configuration(directory: Path, staging: Path) -> None:
    """Publish a validated, fsynced pair already staged beneath the destination."""
    with configuration_pair(*(directory / name for name in _FILE_NAMES)):
        previous = staging / "previous"
        previous.mkdir(mode=0o700)
        for name in _FILE_NAMES:
            target = directory / name
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("configuration destinations must be regular files")
            os.link(target, previous / name, follow_symlinks=False)
        _sync_directory(previous)
        previous.rename(directory / _ROLLBACK)
        try:
            _sync_directory(directory)
            for name in _FILE_NAMES:
                os.replace(staging / name, directory / name)
            _sync_directory(directory)
            _discard_rollback(directory, staging)
        except OSError:
            _restore_configuration(directory)
            raise
