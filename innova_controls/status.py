"""One validated reading, independent of optimistic command state."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .airleaf import AirLeaf
from .constants import ROTATION_OFF, ROTATION_ON
from .fan_speed import FanSpeed
from .innova_device import InnovaDevice
from .innova_factory import InnovaFactory
from .network_functions import NetWorkFunctions
from .twopointzero import TwoPointZero


@dataclass(frozen=True)
class Status:
    """Optional properties stay unknown when omitted by the controller."""

    device: InnovaDevice
    water_temperature: float | None
    rotation: bool | None
    fan_speed: FanSpeed | None
    night_mode: bool | None
    scheduling_mode: bool | None
    keyboard_locked: bool | None

    @classmethod
    def from_response(
        cls, data: dict, api: NetWorkFunctions, previous: Status | None = None
    ) -> Status | None:
        """Validate before replacing a good reading or using it to retry a write."""
        if data.get("success") is not True:
            return None
        if any(
            key in data and not isinstance(data[key], dict) for key in ("setup", "sw")
        ):
            return None
        fields = data.get("RESULT")
        if not isinstance(fields, dict) or fields.get("ps") not in (0, 1):
            return None
        model = data.get("deviceType")
        if model is not None and not isinstance(model, str):
            return None
        # Older 2.0 units omit deviceType. Retain the model once identified.
        if previous and not model:
            device = type(previous.device)(api)
        else:
            try:
                device = InnovaFactory.get_device(model, api)
            except ValueError:
                return None
            if previous and type(device) is not type(previous.device):
                return None

        airleaf = isinstance(device, AirLeaf)
        for key in ("sp", "ta" if airleaf else "t"):
            if not _number(fields.get(key)):
                return None
        if airleaf and "tw" in fields and not _number(fields["tw"]):
            return None
        if "wm" in fields and type(fields["wm"]) is not int:
            return None
        for key in ("cm", "kl", "nm"):
            if key in fields and fields[key] not in (0, 1):
                return None
        fan = "fn" if airleaf else "fs"
        speeds = AirLeaf.Function.codes.value if airleaf else TwoPointZero.fan_speeds
        if fan in fields and (
            type(fields[fan]) is not int or fields[fan] not in speeds
        ):
            return None
        if (
            not airleaf
            and "fr" in fields
            and fields["fr"] not in (ROTATION_ON, ROTATION_OFF)
        ):
            return None

        device.set_data(data)
        night = "fn" if airleaf else "nm"
        return cls(
            device=device,
            water_temperature=(
                device.water_temperature if airleaf and "tw" in fields else None
            ),
            rotation=device.rotation if not airleaf and "fr" in fields else None,
            fan_speed=device.fan_speed if fan in fields else None,
            night_mode=device.night_mode if night in fields else None,
            scheduling_mode=device.scheduling_mode if "cm" in fields else None,
            keyboard_locked=(
                device.keyboard_locked if airleaf and "kl" in fields else None
            ),
        )


def _number(value: object) -> bool:
    try:
        return type(value) in (float, int) and isfinite(value)
    except OverflowError:
        return False
