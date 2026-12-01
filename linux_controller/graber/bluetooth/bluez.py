"""Names and object paths used by the Linux Bluetooth backend."""

BLUEZ_SERVICE = "org.bluez"
BLUEZ_ADAPTER_INTERFACE = "org.bluez.Adapter1"
BLUEZ_DEVICE_INTERFACE = "org.bluez.Device1"
DBUS_OBJECT_MANAGER_INTERFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"


def adapter_path(hci_name: str) -> str:
    return f"/org/bluez/{hci_name}"


def device_path(hci_name: str, address: str) -> str:
    address_part = address.upper().replace(":", "_")
    return f"{adapter_path(hci_name)}/dev_{address_part}"
