"""Verified local control. The caller serializes operations and owns backoff."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiohttp import ClientSession

from .airleaf import AirLeaf
from .constants import UNKNOWN_MODE
from .fan_speed import FanSpeed
from .innova_device import InnovaDevice
from .mode import Mode
from .network_functions import Acknowledgement, VerifiedTransport
from .status import Status
from .twopointzero import TwoPointZero


def _matches(value, target) -> bool | None:
    return None if value is None else value == target


@dataclass(frozen=True)
class Command:
    """A device operation paired with the evidence needed to verify it."""

    send: Callable[[InnovaDevice], Awaitable[bool]]
    matches: Callable[[Status], bool | None]

    @classmethod
    def power(cls, on: bool) -> Command:
        return cls(
            lambda unit: unit.power_on() if on else unit.power_off(),
            lambda status: status.device.power == on,
        )

    @classmethod
    def mode(cls, mode: Mode) -> Command:
        def matches(status: Status) -> bool | None:
            if not status.device.power:
                return False
            if status.device.mode is UNKNOWN_MODE:
                return None
            return status.device.mode is mode

        async def send(unit: InnovaDevice) -> bool:
            if mode not in unit.supported_modes:
                raise ValueError("Unsupported mode")
            if mode.is_heating:
                return await unit.set_heating()
            if mode.is_cooling:
                return await unit.set_cooling()
            if mode.is_dehumidifying:
                return await unit.set_dehumidifying()
            if mode.is_fan_only:
                return await unit.set_fan_only()
            return await unit.set_auto()

        return cls(send, matches)

    @classmethod
    def temperature(cls, temperature: float) -> Command:
        def matches(status: Status) -> bool | None:
            current = status.device.target_temperature
            if (
                not status.device.min_temperature
                <= current
                <= status.device.max_temperature
            ):
                return None
            return current == status.device.normalize_temperature(temperature)

        return cls(
            lambda unit: unit.set_temperature(unit.normalize_temperature(temperature)),
            matches,
        )

    @classmethod
    def night(cls, on: bool) -> Command:
        def matches(status: Status) -> bool | None:
            if status.night_mode is not on:
                return _matches(status.night_mode, on)
            if on and isinstance(status.device, TwoPointZero):
                return _matches(status.fan_speed, FanSpeed.LOW)
            return True

        async def send(unit: InnovaDevice) -> bool:
            if not on:
                return await unit.night_mode_off()
            if isinstance(unit, TwoPointZero) and unit.night_mode:
                return await unit.set_fan_speed(FanSpeed.LOW)
            return await unit.night_mode_on()

        return cls(send, matches)

    @classmethod
    def fan(cls, speed: FanSpeed) -> Command:
        def matches(status: Status) -> bool | None:
            if isinstance(status.device, AirLeaf) and status.night_mode:
                return False
            return _matches(status.fan_speed, speed)

        return cls(lambda unit: unit.set_fan_speed(speed), matches)

    @classmethod
    def rotation(cls, on: bool) -> Command:
        return cls(
            lambda unit: unit.rotation_on() if on else unit.rotation_off(),
            lambda status: _matches(status.rotation, on),
        )

    @classmethod
    def schedule(cls, on: bool) -> Command:
        return cls(
            lambda unit: unit.set_scheduling_on() if on else unit.set_scheduling_off(),
            lambda status: _matches(status.scheduling_mode, on),
        )

    @classmethod
    def keyboard(cls, locked: bool) -> Command:
        return cls(
            lambda unit: unit.lock_keyboard() if locked else unit.unlock_keyboard(),
            lambda status: _matches(status.keyboard_locked, locked),
        )


@dataclass(frozen=True)
class Verification:
    """Only an explicit False represents a confirmed mismatch."""

    status: Status | None
    matches: bool | None
    replies: tuple[Acknowledgement, ...] = ()


class _CommandTransport(VerifiedTransport):
    """Check cancellation before each POST, including compound commands."""

    def __init__(self, session, host, cancelled):
        super().__init__(session, host)
        self.cancelled = cancelled
        self.replies = []

    async def send_command(self, command, data=None, json=None) -> bool:
        if self.cancelled():
            return False
        reply = await self.post_command(command, data=data, json=json)
        self.replies.append(reply)
        return reply is Acknowledgement.ACKNOWLEDGED


class VerifiedClient:
    """One local controller. Each attempt has exactly one retry decision."""

    def __init__(self, http_session: ClientSession, host: str):
        if not host:
            raise ValueError("Local host required")
        self._session = http_session
        self._host = host
        self._api = VerifiedTransport(http_session, host)
        self._latest: Status | None = None

    async def read(self) -> Status | None:
        data = await self._api.get_status()
        if data is None:
            return None
        status = Status.from_response(data, self._api, self._latest)
        if status is not None:
            self._latest = status
        return status

    async def attempt(
        self,
        command: Command,
        *,
        retry: bool = False,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> Verification:
        """Read again before a retry. Never resend on missing evidence."""
        if cancelled():
            return Verification(None, None)
        if retry or self._latest is None:
            status = await self.read()
            if status is None or cancelled():
                return Verification(None, None)
            if retry:
                matches = command.matches(status)
                if matches is not False:
                    return Verification(status, matches)

        # The existing device methods optimistically update their own fields.
        # Give each attempt a disposable writer, leaving readings untouched.
        transport = _CommandTransport(self._session, self._host, cancelled)
        writer = self._latest.device.copy_for_command(transport)
        await command.send(writer)
        replies = tuple(transport.replies)
        if cancelled():
            return Verification(None, None, replies)
        status = await self.read()
        if cancelled() or status is None:
            return Verification(None, None, replies)
        return Verification(status, command.matches(status), replies)
