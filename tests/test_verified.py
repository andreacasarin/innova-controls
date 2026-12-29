"""Simulate local controllers with no network or Home Assistant dependency."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientConnectionError

from innova_controls.airleaf import AirLeaf
from innova_controls.fan_speed import FanSpeed
from innova_controls.innova import Innova
from innova_controls.network_functions import Acknowledgement
from innova_controls.twopointzero import TwoPointZero
from innova_controls.verified import Command, VerifiedClient


def response(payload, status=200):
    return Mock(status=status, read=AsyncMock(), json=AsyncMock(return_value=payload))


def air(**fields):
    return response(
        {
            "deviceType": "002",
            "success": True,
            "RESULT": {"ps": 1, "sp": 210, "ta": 200, "wm": 3, **fields},
        }
    )


def ac(**fields):
    return response(
        {"success": True, "RESULT": {"ps": 1, "sp": 21, "t": 20, "wm": 0, **fields}}
    )


class TestVerified(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ok = response({"success": True})
        self.http = Mock(get=AsyncMock(), post=AsyncMock(return_value=self.ok))
        self.http.request.side_effect = lambda method, *args, **kwargs: getattr(
            self.http, method.lower()
        )(*args, **kwargs)
        self.client = VerifiedClient(self.http, "example.invalid")

    @property
    def posts(self):
        return [
            call.args[0].split("/v/1/")[-1] for call in self.http.post.await_args_list
        ]

    async def test_missing_optional_values_remain_unknown(self):
        self.http.get.return_value = air()
        status = await self.client.read()
        self.assertEqual(status.device.ambient_temp, 20)
        self.assertIsNone(status.fan_speed)
        self.assertIsNone(status.water_temperature)
        self.assertIsNone(status.keyboard_locked)
        self.assertIsNone(status.scheduling_mode)

    async def test_invalid_payloads_and_model_changes(self):
        self.http.get.side_effect = [
            air(),
            response({"success": True, "RESULT": None}),
            response({"success": True, "RESULT": {}}),
            air(ta=float("nan")),
            air(fn=500),
            ac(),
            air(ps="0"),
            response(None, 503),
        ]
        self.assertIsNotNone(await self.client.read())
        for _ in range(7):
            self.assertIsNone(await self.client.read())

    async def test_optimistic_state_is_isolated(self):
        self.http.get.side_effect = [air(ps=0), air(ps=1)]
        original = await self.client.read()
        result = await self.client.attempt(Command.power(True))
        self.assertIs(result.matches, True)
        self.assertEqual(result.replies, (Acknowledgement.ACKNOWLEDGED,))
        self.assertFalse(original.device.power)
        self.assertTrue(result.status.device.power)

    async def test_lost_reply_after_application(self):
        self.http.get.side_effect = [air(), air(sp=225)]
        self.http.post.side_effect = asyncio.TimeoutError()
        result = await self.client.attempt(Command.temperature(22.5))
        self.assertEqual(result.replies, (Acknowledgement.UNKNOWN,))
        self.assertTrue(result.matches)
        self.assertEqual(self.posts, ["set/setpoint"])
        self.assertEqual(self.http.post.await_args.kwargs["json"], {"temp": 225})

    async def test_rejection_then_delayed_application(self):
        self.http.get.side_effect = [air(), air(), air(ps=0)]
        self.http.post.return_value = response({"success": False})
        command = Command.power(False)
        result = await self.client.attempt(command)
        self.assertEqual(result.replies, (Acknowledgement.REJECTED,))
        self.assertIs(result.matches, False)
        result = await self.client.attempt(command, retry=True)
        self.assertTrue(result.matches)
        self.http.post.assert_awaited_once()

    async def test_no_blind_retry_with_unknown_state(self):
        self.http.get.side_effect = [air(), air(), asyncio.TimeoutError(), air()]
        command = Command.schedule(False)
        for retry in (False, True, True):
            result = await self.client.attempt(command, retry=retry)
            self.assertIsNone(result.matches)
        self.http.post.assert_awaited_once()

    async def test_unsupported_mode_cannot_power_on_airleaf(self):
        self.http.get.return_value = air(ps=0)
        with self.assertRaises(ValueError):
            await self.client.attempt(Command.mode(TwoPointZero.Modes.FAN_ONLY))
        self.http.post.assert_not_awaited()

    async def test_two_point_zero_mode_needs_no_power_command(self):
        self.http.get.side_effect = [ac(ps=0), ac(wm=4)]
        result = await self.client.attempt(Command.mode(TwoPointZero.Modes.FAN_ONLY))
        self.assertTrue(result.matches)
        self.assertEqual(self.posts, ["set/mode/fanonly"])

    async def test_failed_status_reply_cannot_authorize_a_resend(self):
        failed = response({"success": False, "RESULT": {"ps": 1, "sp": 21, "t": 20}})
        self.http.get.side_effect = [ac(), failed, failed]
        command = Command.power(False)
        for retry in (False, True):
            result = await self.client.attempt(command, retry=retry)
            self.assertIsNone(result.status)
            self.assertIsNone(result.matches)
        self.http.post.assert_awaited_once()

    async def test_airleaf_cancellation_between_posts(self):
        self.http.get.return_value = air(ps=0, wm=5)
        stopped = asyncio.Event()

        async def first(*args, **kwargs):
            stopped.set()
            return self.ok

        self.http.post.side_effect = first
        await self.client.attempt(
            Command.mode(AirLeaf.Modes.HEATING), cancelled=stopped.is_set
        )
        self.assertEqual(self.posts, ["power/on"])
        self.http.get.assert_awaited_once()

    async def test_two_point_zero_partial_night_mode(self):
        self.http.get.side_effect = [
            ac(nm=0, fs=3),
            ac(nm=1, fs=3),
            ac(nm=1, fs=3),
            ac(nm=1, fs=1),
        ]
        self.http.post.side_effect = [self.ok, response({"success": False}), self.ok]
        command = Command.night(True)
        first = await self.client.attempt(command)
        self.assertFalse(first.matches)
        self.assertEqual(
            first.replies, (Acknowledgement.ACKNOWLEDGED, Acknowledgement.REJECTED)
        )
        self.assertTrue((await self.client.attempt(command, retry=True)).matches)
        self.assertEqual(self.posts, ["set/feature/night", "set/fan", "set/fan"])

    async def test_two_point_zero_units_and_swing(self):
        self.http.get.side_effect = [ac(), ac(sp=22), ac(fr=0)]
        result = await self.client.attempt(Command.temperature(22.22))
        self.assertTrue(result.matches)
        self.assertEqual(self.http.post.await_args.kwargs["data"], {"p_temp": 22})
        self.assertTrue((await self.client.attempt(Command.rotation(True))).matches)

    async def test_airleaf_night_is_not_auto(self):
        self.http.get.side_effect = [air(fn=3), air(fn=2)]
        result = await self.client.attempt(Command.fan(FanSpeed.AUTO))
        self.assertIs(result.matches, False)

    @patch("innova_controls.network_functions.asyncio.sleep")
    async def test_legacy_client_boolean_api(self, sleep):
        unit = Innova(self.http, "example.invalid")
        self.http.get.side_effect = [asyncio.TimeoutError(), air()]
        self.assertIs(await unit.async_update(), True)
        self.assertEqual(self.http.get.await_count, 2)
        sleep.assert_awaited_once_with(2)
        sleep.reset_mock()
        self.assertIs(await unit.power_off(), True)
        self.http.post.side_effect = ClientConnectionError()
        self.assertIs(await unit.power_on(), False)
        self.assertFalse(unit.power)
        self.assertEqual(self.posts, ["power/off", "power/on", "power/on"])
        sleep.assert_awaited_once_with(2)

    async def test_legacy_airleaf_powers_on_once_before_changing_mode(self):
        unit = Innova(self.http, "example.invalid")
        self.http.get.return_value = air(ps=0)
        await unit.async_update()
        self.assertTrue(await unit.set_cooling())
        self.assertTrue(await unit.set_heating())
        self.assertEqual(
            self.posts, ["power/on", "set/mode/cooling", "set/mode/heating"]
        )

    async def test_cancel_during_retry_read_prevents_write(self):
        stop = asyncio.Event()

        async def read(*args, **kwargs):
            stop.set()
            return air(ps=1)

        self.http.get.side_effect = read
        result = await self.client.attempt(
            Command.power(False), retry=True, cancelled=stop.is_set
        )
        self.assertIsNone(result.matches)
        self.http.post.assert_not_awaited()

    async def test_no_retry_inside_transport(self):
        self.http.get.side_effect = asyncio.TimeoutError()
        self.assertIsNone(await self.client.read())
        self.http.get.assert_awaited_once()
        self.http.post.assert_not_awaited()

    async def test_timeout_reading_post_body_never_replays_write(self):
        self.ok.read.side_effect = asyncio.TimeoutError()
        self.http.get.side_effect = [air(ps=1), air(ps=0)]
        result = await self.client.attempt(Command.power(False))
        self.assertEqual(result.replies, (Acknowledgement.UNKNOWN,))
        self.assertTrue(result.matches)
        self.assertEqual(self.posts, ["power/off"])
        self.assertEqual(self.http.get.await_count, 2)

    async def test_redirect_cannot_replay_a_verified_post(self):
        self.http.post.return_value = response(None, 307)
        self.http.get.side_effect = [air(ps=1), air(ps=0)]
        result = await self.client.attempt(Command.power(False))
        self.assertIs(self.http.post.await_args.kwargs.get("allow_redirects"), False)
        self.assertEqual(result.replies, (Acknowledgement.UNKNOWN,))
        self.assertTrue(result.matches)
        self.assertEqual(self.posts, ["power/off"])

    async def test_invalid_reply_does_not_override_observed_state(self):
        self.http.post.return_value = response({"success": "false"})
        self.http.get.side_effect = [air(ps=1), air(ps=0)]
        result = await self.client.attempt(Command.power(False))
        self.assertEqual(result.replies, (Acknowledgement.UNKNOWN,))
        self.assertTrue(result.matches)
        self.http.post.assert_awaited_once()
