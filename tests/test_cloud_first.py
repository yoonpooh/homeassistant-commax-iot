"""명령은 클라우드로 먼저 보내고, 클라우드가 처리하지 못하면 버스로 보낸다."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot import auth, fan, switch  # noqa: E402
from custom_components.commax_iot.const import COMMAND_URL  # noqa: E402
from tests.test_command_retry import SUB, FakeCommax, _Response, _command, _settle, _switch  # noqa: E402


class RejectingCommax(FakeCommax):
    """명령을 받지 않고 기기 값도 바꾸지 않는 서버. hang 이면 응답하지 않는다."""

    def __init__(self, hang: bool = False) -> None:
        super().__init__(ignore=0)
        self.hang = hang

    def post(self, url, json, headers=None):
        if url != COMMAND_URL:
            return super().post(url, json, headers)
        self.commands.append(json["commands"]["cgpCommand"][0]["cgp"]["object"]["subDevice"][0]["value"])
        return _Response({"resultCode": "E9999"}, asyncio.Event() if self.hang else None)


class UnreadableCommax(FakeCommax):
    """명령은 받지만 기기 목록을 읽을 수 없는 서버."""

    def get(self, url, headers=None):
        raise auth.aiohttp.ClientError("down")


class CloudFirstTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for module in (switch, fan):
            patcher = mock.patch.object(module, "schedule_refresh")
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("COMMAND_VERIFY_DELAY", "COMMAND_LATE_RETRY_DELAY"):
            patcher = mock.patch.object(auth, name, 0)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _manager(self, server) -> auth.CommaxAuthManager:
        return auth.CommaxAuthManager("uuid", "id", "pw", server, resource_no="r")

    async def test_applied_cloud_command_never_touches_the_bus(self) -> None:
        server = FakeCommax(ignore=0)
        entity = _switch(self._manager(server))

        await entity.async_turn_on()
        await _settle()

        self.assertEqual(server.commands, ["on"])
        entity.coordinator.async_set_local.assert_not_awaited()

    async def test_rejected_command_goes_to_the_bus(self) -> None:
        server = RejectingCommax()
        entity = _switch(self._manager(server))
        entity.coordinator.async_set_local.return_value = True

        await entity.async_turn_on()

        entity.coordinator.async_set_local.assert_awaited_once_with("root-1", "switchBinary", "on")

    async def test_cloud_that_does_not_answer_goes_to_the_bus(self) -> None:
        server = RejectingCommax(hang=True)
        fallback = mock.AsyncMock(return_value=True)

        with mock.patch.object(auth, "COMMAND_TIMEOUT", 0.01):
            sent = await self._manager(server).send_device_command(_command("on"), fallback=fallback)

        self.assertTrue(sent)
        fallback.assert_awaited_once()

    async def test_unapplied_command_goes_to_the_bus_instead_of_a_cloud_resend(self) -> None:
        server = FakeCommax(ignore=5)
        fallback = mock.AsyncMock(return_value=True)

        await self._manager(server).send_device_command(_command("on"), fallback=fallback)
        await _settle()

        self.assertEqual(server.commands, ["on"])
        fallback.assert_awaited_once()

    async def test_cloud_resends_when_the_bus_also_fails(self) -> None:
        server = FakeCommax(ignore=1)
        fallback = mock.AsyncMock(return_value=False)

        await self._manager(server).send_device_command(_command("on"), fallback=fallback)
        await _settle()

        self.assertEqual(server.commands, ["on", "on"])
        self.assertEqual(server.values[SUB], "on")
        fallback.assert_awaited_once()

    async def test_unverifiable_command_goes_to_the_bus(self) -> None:
        server = UnreadableCommax(ignore=0)
        fallback = mock.AsyncMock(return_value=True)

        await self._manager(server).send_device_command(_command("on"), fallback=fallback)
        await _settle()

        fallback.assert_awaited_once()

    async def test_bus_fallback_does_not_cancel_its_own_verify_task(self) -> None:
        # 실제 버스 명령은 cancel_pending 으로 이 기기의 확인 작업을 모두 멈춘다.
        server = FakeCommax(ignore=5)
        manager = self._manager(server)
        finished = []

        async def bus() -> bool:
            manager.cancel_pending("root-1", SUB, turning_off=False)
            await asyncio.sleep(0)
            finished.append(True)
            return True

        await manager.send_device_command(_command("on"), fallback=bus)
        await _settle()

        self.assertEqual(finished, [True])

    async def test_newer_command_skips_the_bus_fallback(self) -> None:
        server = FakeCommax(ignore=5)
        manager = self._manager(server)
        old = mock.AsyncMock(return_value=True)
        new = mock.AsyncMock(return_value=True)

        await manager.send_device_command(_command("on"), fallback=old)
        server.ignore = 0
        await manager.send_device_command(_command("off"), fallback=new)
        await _settle()

        old.assert_not_awaited()
        new.assert_not_awaited()

    async def test_fan_mode_has_no_bus_fallback(self) -> None:
        entity = fan.CommaxFan.__new__(fan.CommaxFan)
        entity.coordinator = mock.Mock(async_set_local=mock.AsyncMock(return_value=True))
        entity._root_uuid = "root-1"

        self.assertIsNone(entity._bus_fallback({"sort": fan.SUBDEVICE_FAN_MODE, "value": "auto"}))
        await entity._bus_fallback({"sort": "fanSpeed", "value": "low"})()
        entity.coordinator.async_set_local.assert_awaited_once_with("root-1", "fanSpeed", "low")


if __name__ == "__main__":
    unittest.main()
