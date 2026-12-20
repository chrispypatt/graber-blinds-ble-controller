# Optional Bluetooth service recovery

The Graber process runs under its existing service account. It can request a
system Bluetooth restart through the separately installed
`graber-bluez-recovery.service` unit. The regular installer leaves this
permission unconfigured.

The privileged helper uses the distribution's `python3-dbus` package and
system Python in isolated mode for its typed, read-only BlueZ peer check.

Review these files and install them as root from the verified release:

| Source | Installed path | Mode |
| --- | --- | --- |
| `graber-bluez-recovery.py` | `/usr/local/libexec/graber-bluez-recovery.py` | `0644` |
| `graber-bluez-recovery.service` | `/etc/systemd/system/graber-bluez-recovery.service` | `0644` |
| `graber-bluez-recovery.sudoers.example` | `/etc/sudoers.d/graber-bluez-recovery` | `0440` |

The installed files and their parent directories must be root-owned. In the
sudoers file, replace the example user with the account under which the Graber
controller runs. Validate the complete policy with `visudo`, then run
`sudo systemctl daemon-reload`. The unit is started on demand.

Run this permission check as the controller account. It lists the authorization
without running the unit.

```sh
sudo -n -l /usr/bin/systemctl --system start graber-bluez-recovery.service
```

The permitted operation starts only the Graber recovery unit. The helper checks
for connected Bluetooth devices and records the 15-minute cooldown before
sending the restart request. Its lock and last-attempt marker are kept in the
root-owned runtime directory for the current boot. This preserves the cooldown
when either service restarts and when a restart result is uncertain.

Use `journalctl -u graber-bluez-recovery.service` to verify which action the
helper took. A successful unit invocation can report that recovery was
skipped because a device was connected or the cooldown was active. The
controller verifies that BlueZ has a new D-Bus owner and that fresh
authenticated position reads succeed before reporting recovery.

The root-owned unit is the opt-in for the controller. To disable new recovery
requests, remove the sudoers entry and unit, then reload systemd. Remove the
helper after any in-progress recovery has finished.
