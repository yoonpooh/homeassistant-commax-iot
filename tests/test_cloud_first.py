"""명령은 클라우드로 먼저 보내고, 클라우드가 처리하지 못하면 버스로 보낸다."""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot import auth, fan, switch  # noqa: E402
from custom_components.commax_iot.auth import BusBackup  # noqa: E402
from custom_components.commax_iot.const import COMMAND_URL  # noqa: E402
from custom_components.commax_iot.rs485 import BusReading  # noqa: E402
from tests.test_command_retry import (  # noqa: E402
    ROOT,
    SUB,
    FakeCommax,
    _Response,
    _command,
    _settle,
    _switch,
)
from tests.test_local_overlay import light, make_coordinator  # noqa: E402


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


class FlakyCommax(FakeCommax):
    """처음 reject 번은 명령을 거절하고, 그 뒤로는 받아서 반영하는 서버."""

    def __init__(self, reject: int) -> None:
        super().__init__(ignore=0)
        self.reject = reject

    def post(self, url, json, headers=None):
        if url == COMMAND_URL and self.reject > 0:
            self.reject -= 1
            self.commands.append(json["commands"]["cgpCommand"][0]["cgp"]["object"]["subDevice"][0]["value"])
            return _Response({"resultCode": "E9999"})
        return super().post(url, json, headers)


class UnreadableCommax(FakeCommax):
    """명령은 받지만 기기 목록을 읽을 수 없는 서버."""

    def get(self, url, headers=None):
        raise auth.aiohttp.ClientError("down")


def backup(sent: bool = True, bus_value: str | None = None) -> BusBackup:
    return BusBackup(send=mock.AsyncMock(return_value=sent), read=lambda since: bus_value)


class SlowBus:
    """set_light 가 빈 칸을 기다리는 동안 붙잡혀 있는 버스. 보내기 직전에 is_current 를 다시 본다."""

    def __init__(self, applied: bool = True) -> None:
        self.control_enabled = True
        self.connected = True
        self.protected_on = frozenset()
        self.applied = applied
        self.slot = asyncio.Event()
        self.waiting = asyncio.Event()
        self.written: list[bool] = []

    def reading_since(self, address, since):
        return None

    def fresh_reading(self, address):
        return BusReading(address, {"switchBinary": "off"})

    async def set_light(self, number, on, is_current, since=None):
        self.waiting.set()
        await self.slot.wait()
        if not is_current():
            return False
        self.written.append(on)
        return self.applied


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

    def _wired(self, server, bus):
        """실제 코디네이터 버스 백업을 쓰는 조명 스위치."""
        manager = self._manager(server)
        coordinator = make_coordinator(
            {ROOT: light(ROOT, "전등07", "off")}, cloud_ok=True, client=bus, local_map={ROOT: 7}
        )
        coordinator.auth_manager = manager
        entity = _switch(manager)
        entity.coordinator = coordinator
        return entity, manager

    async def test_applied_cloud_command_never_touches_the_bus(self) -> None:
        server = FakeCommax(ignore=0)
        bus = backup()

        await self._manager(server).send_device_command(_command("on"), backup=bus)
        await _settle()

        self.assertEqual(server.commands, ["on"])
        bus.send.assert_not_awaited()

    async def test_rejected_command_goes_to_the_bus_once(self) -> None:
        server = RejectingCommax()
        bus = backup(sent=False)

        self.assertFalse(await self._manager(server).send_device_command(_command("on"), backup=bus))
        await _settle()

        self.assertEqual(server.commands, ["on"])
        bus.send.assert_awaited_once()

    async def test_cloud_that_does_not_answer_goes_to_the_bus(self) -> None:
        bus = backup()

        with mock.patch.object(auth, "COMMAND_TIMEOUT", 0.01):
            sent = await self._manager(RejectingCommax(hang=True)).send_device_command(
                _command("on"), backup=bus
            )

        self.assertTrue(sent)
        bus.send.assert_awaited_once()

    async def test_unapplied_command_goes_to_the_bus_instead_of_a_cloud_resend(self) -> None:
        server = FakeCommax(ignore=5)
        bus = backup()

        await self._manager(server).send_device_command(_command("on"), backup=bus)
        await _settle()

        self.assertEqual(server.commands, ["on"])
        bus.send.assert_awaited_once()

    async def test_unverifiable_command_goes_to_the_bus(self) -> None:
        bus = backup()

        await self._manager(UnreadableCommax(ignore=0)).send_device_command(_command("on"), backup=bus)
        await _settle()

        bus.send.assert_awaited_once()

    async def test_bus_value_beats_a_stale_cloud_value(self) -> None:
        # 클라우드는 꺼짐에 멈춰 있지만 버스는 명령 뒤에도 켜짐을 본다. 반영되지 않은 것이다.
        server = FakeCommax(ignore=0)
        bus = backup(bus_value="on")

        await self._manager(server).send_device_command(_command("off"), backup=bus)
        await _settle()

        bus.send.assert_awaited_once()

    async def test_bus_value_confirms_what_the_cloud_has_not_caught_up_with(self) -> None:
        server = FakeCommax(ignore=5)
        bus = backup(bus_value="on")

        await self._manager(server).send_device_command(_command("on"), backup=bus)
        await _settle()

        self.assertEqual(server.commands, ["on"])
        bus.send.assert_not_awaited()

    async def test_real_bus_failure_keeps_the_cloud_resends(self) -> None:
        # 실제 코디네이터 백업이 버스에서 실패해도 그 명령의 클라우드 재전송은 살아 있어야 한다.
        server = FakeCommax(ignore=5, values={SUB: "on"})
        bus = SlowBus(applied=False)
        bus.slot.set()
        entity, _ = self._wired(server, bus)

        await entity.async_turn_off()
        await _settle()

        self.assertEqual(bus.written, [False])
        # 첫 전송, 재전송 2번, 늦은 재전송 1번
        self.assertEqual(server.commands, ["off", "off", "off", "off"])

    async def test_newer_cloud_command_stops_an_older_bus_send(self) -> None:
        # 켜기를 클라우드가 거절해 버스 빈 칸을 기다리는 사이 끄기가 클라우드로 성공했다.
        # 켜기를 버스로 쓰면 끄기를 되돌린다.
        server = FlakyCommax(reject=1)
        bus = SlowBus()
        entity, _ = self._wired(server, bus)

        turn_on = asyncio.create_task(entity.async_turn_on())
        await asyncio.wait_for(bus.waiting.wait(), 1)
        await entity.async_turn_off()
        bus.slot.set()
        await turn_on
        await _settle()

        self.assertEqual(bus.written, [])
        self.assertEqual(server.commands, ["on", "off"])

    async def test_close_stops_a_pending_bus_send(self) -> None:
        server = FakeCommax(ignore=5)
        sends = []

        async def bus_send(since: float) -> bool:
            sends.append(True)
            return False

        manager = self._manager(server)
        await manager.send_device_command(
            _command("on"), backup=BusBackup(send=bus_send, read=lambda since: None)
        )
        manager.close()
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}), return_exceptions=True)

        self.assertEqual(sends, [])
        self.assertEqual(server.commands, ["on"])

    async def test_rejected_off_does_not_drop_a_queued_setpoint(self) -> None:
        # 끄기 응답을 기다리는 사이 온도 설정이 줄을 섰다. 끄기가 버스로 넘어가도 온도는 나가야 한다.
        server = RejectingCommax()
        manager = self._manager(server)
        gate = asyncio.Event()
        original = server.post

        def post(url, json, headers=None):
            response = original(url, json, headers)
            if url == COMMAND_URL and len(server.commands) == 1:
                response._gate = gate
            return response

        server.post = post
        off = {"rootUuid": ROOT, "nickname": "보일러", "subDevice": [{"subUuid": "mode", "value": "off"}]}
        setpoint = {"rootUuid": ROOT, "nickname": "보일러", "subDevice": [{"subUuid": "set", "value": "24.5"}]}

        first = asyncio.create_task(manager.send_device_command(off, backup=backup()))
        await asyncio.sleep(0)
        second = asyncio.create_task(manager.send_device_command(setpoint))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)

        self.assertEqual(server.commands, ["off", "24.5"])

    async def test_device_missing_from_cloud_list_goes_to_the_bus_once(self) -> None:
        server = FakeCommax(ignore=0)
        server.listed = False
        bus = backup(sent=False)

        await self._manager(server).send_device_command(_command("on"), backup=bus)
        await _settle()

        bus.send.assert_awaited_once()
        self.assertEqual(server.commands, ["on"])

    async def test_bus_value_still_counts_after_the_bus_fails(self) -> None:
        # 클라우드는 꺼짐에 멈춰 있고 버스는 계속 켜짐이다. 버스가 실패해도 클라우드 값을 믿으면 안 된다.
        server = FakeCommax(ignore=0)
        bus = backup(sent=False, bus_value="on")

        await self._manager(server).send_device_command(_command("off"), backup=bus)
        await _settle()

        bus.send.assert_awaited_once()
        self.assertEqual(server.commands, ["off", "off", "off"])

    async def test_bus_value_that_arrives_during_the_cloud_check_wins(self) -> None:
        server = FakeCommax(ignore=0)
        values = iter([None, "on"])
        bus = BusBackup(send=mock.AsyncMock(return_value=True), read=lambda since: next(values, "on"))

        await self._manager(server).send_device_command(_command("off"), backup=bus)
        await _settle()

        bus.send.assert_awaited_once()

    async def test_cloud_only_light_keeps_the_old_resends(self) -> None:
        # 버스 제어가 꺼져 있으면 예전처럼: 목록에서 빠진 확인은 넘기고, 반영 안 되면 재전송한다.
        server = FakeCommax(ignore=5, values={SUB: "on"})
        lookups = []
        original = server.get

        def get(url, headers=None):
            lookups.append(url)
            server.listed = len(lookups) > 1
            return original(url, headers)

        server.get = get
        bus = SlowBus()
        bus.control_enabled = False
        entity, _ = self._wired(server, bus)

        await entity.async_turn_off()
        await _settle()

        self.assertEqual(server.commands, ["off", "off", "off"])

    async def test_bus_value_counts_when_the_cloud_list_fails(self) -> None:
        # 확인할 때마다 처음 읽을 때는 버스 값이 없고, 목록 요청이 실패하는 사이 켜짐이 들어온다.
        server = UnreadableCommax(ignore=0)
        reads = []

        def read(since):
            reads.append(since)
            return "on" if len(reads) % 2 == 0 else None

        bus = BusBackup(send=mock.AsyncMock(return_value=False), read=read)

        await self._manager(server).send_device_command(_command("off"), backup=bus)
        await _settle()

        bus.send.assert_awaited_once()
        self.assertEqual(server.commands, ["off", "off", "off"])

    async def test_closed_manager_does_not_fall_back(self) -> None:
        manager = self._manager(RejectingCommax())
        bus = backup()
        manager.close()

        self.assertFalse(await manager._fall_back(_command("on"), (ROOT, (SUB,)), object(), bus, 0.0))
        bus.send.assert_not_awaited()

    async def test_cloud_only_command_waits_for_a_slow_cloud(self) -> None:
        # 백업이 없으면 10초 제한도 없다(예전과 같다).
        server = FakeCommax(ignore=0)
        server.gate = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, server.gate.set)

        with mock.patch.object(auth, "COMMAND_TIMEOUT", 0.01):
            self.assertTrue(await self._manager(server).send_device_command(_command("on")))

    async def test_bus_backup_judges_from_when_its_own_post_started(self) -> None:
        # 앞 명령의 응답을 기다리는 사이 받은 버스 값은 이 명령의 "이미 반영됨" 근거가 아니다.
        server = RejectingCommax()
        gate = asyncio.Event()
        original = server.post

        def post(url, json, headers=None):
            response = original(url, json, headers)
            if url == COMMAND_URL and len(server.commands) == 1:
                response._gate = gate
            return response

        server.post = post
        manager = self._manager(server)
        bus = backup()
        first = asyncio.create_task(manager.send_device_command(_command("on")))
        await asyncio.sleep(0)
        second = asyncio.create_task(manager.send_device_command(_command("off"), backup=bus))
        await asyncio.sleep(0.02)
        released = asyncio.get_running_loop().time()
        gate.set()
        await asyncio.gather(first, second)

        self.assertGreaterEqual(bus.send.await_args.args[0], released)

    async def test_bus_backup_does_not_count_time_spent_signing_in(self) -> None:
        server = RejectingCommax()
        manager = self._manager(server)
        signed_in = []

        async def slow_sign_in():
            await asyncio.sleep(0.02)
            signed_in.append(time.monotonic())
            return "t"

        manager.get_access_token = slow_sign_in
        bus = backup()

        await manager.send_device_command(_command("off"), backup=bus)

        self.assertGreaterEqual(bus.send.await_args.args[0], signed_in[0])

    async def test_fan_mode_has_no_bus_backup(self) -> None:
        entity = fan.CommaxFan.__new__(fan.CommaxFan)
        entity.coordinator = mock.Mock()
        entity._root_uuid = ROOT

        self.assertIsNone(entity._bus_backup({"sort": fan.SUBDEVICE_FAN_MODE, "value": "auto"}))
        entity._bus_backup({"sort": "fanSpeed", "value": "low"})
        entity.coordinator.bus_backup.assert_called_once_with(ROOT, "fanSpeed", "low")


if __name__ == "__main__":
    unittest.main()
