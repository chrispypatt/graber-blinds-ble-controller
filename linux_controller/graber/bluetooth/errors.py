"""Classify backend failures while the original exception is still available."""

from asyncio import CancelledError
from enum import StrEnum

class AdapterUnavailable(RuntimeError):
    pass


class BleErrorCategory(StrEnum):
    ADAPTER_UNAVAILABLE = "adapter_unavailable"
    BLUEZ = "bluez"
    CANCELLED = "cancelled"
    COMPLETION_UNCONFIRMED = "completion_unconfirmed"
    DISCONNECTED = "disconnected"
    GATT = "gatt"
    OTHER = "other"
    TIMEOUT = "timeout"


class ConnectionPhase(StrEnum):
    ACTIVE_SLOT = "active_slot"
    COLD_SLOT = "cold_slot"
    DISCOVERY = "discovery"
    CONNECT = "connect"
    NOTIFY_BOTTOM = "notify_bottom"
    NOTIFY_TOP = "notify_top"
    AUTH = "auth"


ADAPTER_UNAVAILABLE_DBUS_ERRORS = frozenset({
    "org.bluez.Error.NotReady",
    "org.freedesktop.DBus.Error.NameHasNoOwner",
    "org.freedesktop.DBus.Error.ServiceUnknown",
})

_DBUS_ERROR_CATEGORIES = {
    **dict.fromkeys(ADAPTER_UNAVAILABLE_DBUS_ERRORS, BleErrorCategory.ADAPTER_UNAVAILABLE),
    "org.bluez.Error.NotConnected": BleErrorCategory.DISCONNECTED,
    "org.freedesktop.DBus.Error.NoReply": BleErrorCategory.TIMEOUT,
    "org.freedesktop.DBus.Error.Timeout": BleErrorCategory.TIMEOUT,
}


def categorize_ble_error(error: BaseException) -> BleErrorCategory:
    if isinstance(error, CancelledError):
        return BleErrorCategory.CANCELLED
    if isinstance(error, TimeoutError):
        return BleErrorCategory.TIMEOUT
    if isinstance(error, AdapterUnavailable):
        return BleErrorCategory.ADAPTER_UNAVAILABLE
    dbus_error = getattr(error, "dbus_error", None)
    if isinstance(dbus_error, str) and dbus_error in _DBUS_ERROR_CATEGORIES:
        return _DBUS_ERROR_CATEGORIES[dbus_error]

    # Bleak and generic BlueZ Failure replies sometimes expose the cause only in text.
    detail = f"{type(error).__name__}: {error}".casefold()
    if "timed out" in detail:
        return BleErrorCategory.TIMEOUT
    if any(marker in detail for marker in (
        "adapter not", "adapter is not", "adapter vanished", "no such adapter",
        "controller unavailable", "controller is not available", "controller powered off",
        "no default controller", "org.bluez.error.notready",
    )):
        return BleErrorCategory.ADAPTER_UNAVAILABLE
    # A nonexistent Device1 object can be just one blind and does not imply the radio disappeared.
    if dbus_error == "org.freedesktop.DBus.Error.UnknownObject":
        return BleErrorCategory.DISCONNECTED
    if any(marker in detail for marker in (
        "disconnected", "not connected", "connection abort", "unknownobject",
    )):
        return BleErrorCategory.DISCONNECTED
    if (isinstance(dbus_error, str) and dbus_error.startswith("org.bluez.")) or "bluez" in detail:
        return BleErrorCategory.BLUEZ
    if any(marker in detail for marker in ("gatt", "characteristic", "services")):
        return BleErrorCategory.GATT
    return BleErrorCategory.OTHER
