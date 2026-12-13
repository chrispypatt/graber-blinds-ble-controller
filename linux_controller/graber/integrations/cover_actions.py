"""Translate public cover action names and open percentages to motor commands."""

from graber.bluetooth.protocol import CommandKind, Rail, open_percentage_to_raw
from graber.control.commands import CommandIntent


_SIMPLE = {
    "open": CommandKind.FULL_OPEN,
    "close": CommandKind.FULL_CLOSE,
    "stop": CommandKind.STOP,
    "favorite": CommandKind.FAVORITE,
    "stack_up": CommandKind.STACK_UP,
    "stack_down": CommandKind.STACK_DOWN,
}
_RAIL_ENDPOINTS = {
    "open_bottom": (Rail.BOTTOM, 100),
    "close_bottom": (Rail.BOTTOM, 0),
    "open_top": (Rail.TOP, 100),
    "close_top": (Rail.TOP, 0),
}
_RAIL_ACTIONS = {
    "set_position": Rail.BOTTOM,
    "set_bottom": Rail.BOTTOM,
    "set_top": Rail.TOP,
    "set_bottom_position": Rail.BOTTOM,
    "set_top_position": Rail.TOP,
}


def rail_target(rail: Rail, percentage: int) -> CommandIntent:
    return CommandIntent(CommandKind.SET_POSITION, rail, open_percentage_to_raw(rail, percentage))


def parse_cover_action(action: str, position: int | None = None) -> CommandIntent:
    if action in _SIMPLE:
        return CommandIntent(_SIMPLE[action])
    if action in _RAIL_ENDPOINTS:
        rail, endpoint = _RAIL_ENDPOINTS[action]
        return rail_target(rail, endpoint)
    if action in _RAIL_ACTIONS:
        if position is None:
            raise ValueError("position must be from 0 through 100")
        return rail_target(_RAIL_ACTIONS[action], position)
    if action.startswith("preset_"):
        index = int(action.removeprefix("preset_"))
        if not 0 <= index <= 255:
            raise ValueError("preset index must fit in one byte")
        return CommandIntent(CommandKind.PRESET, preset_index=index)
    raise ValueError(f"unsupported action {action!r}")
