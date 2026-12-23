"""엘리베이터 호출 테스트. 월패드 조회를 흉내 내는 가짜 버스에 붙어서 확인한다."""

from __future__ import annotations

import asyncio
import types
import unittest
from unittest import mock

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from homeassistant.exceptions import HomeAssistantError

from custom_components.commax_iot import async_setup, local
from custom_components.commax_iot.const import DOMAIN
from custom_components.commax_iot.local import LocalBusClient, LocalControlError
from custom_components.commax_iot.rs485 import elevator_call_command
from tests.test_local_control import frame

IDLE = bytes.fromhex("A000010000D50076")
CALL = bytes.fromhex("A000010008D5007E")


class FrameTest(unittest.TestCase):
    def test_adds_only_the_elevator_button(self) -> None:
        self.assertEqual(elevator_call_command(IDLE), CALL)

    def test_keeps_the_batch_off_state_of_the_home(self) -> None:
        # 일괄소등 값이 01 인 집은 01 그대로, 00 인 집은 00 그대로 보낸다.
        self.assertEqual(
            elevator_call_command(bytes.fromhex("A0010100001500B7")), bytes.fromhex("A0010100081500BF")
        )

    def test_rejects_a_pressed_switch(self) -> None:
        with self.assertRaises(ValueError):
            elevator_call_command(bytes.fromhex("A0000100A0D50117"))


class Bus:
    """조명 9~15 빈 칸과 일괄소등 스위치를 조회하는 월패드. `ignore` 번째까지의 호출은 접수하지 않는다."""

    def __init__(self, ignore: int = 0, switch: bytes | None = IDLE) -> None:
        self.ignore = ignore
        self.switch = switch
        self.received: list[bytes] = []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.client = LocalBusClient("127.0.0.1", self.server.sockets[0].getsockname()[1])
        self.client.control_enabled = True
        self.client.send_delay = 0.001
        self._run = asyncio.create_task(self.client.run())
        await asyncio.sleep(0.4)
        return self

    async def __aexit__(self, *exc):
        self._run.cancel()
        await asyncio.gather(self._run, return_exceptions=True)
        self.server.close()

    async def _serve(self, reader, writer) -> None:
        reading = asyncio.create_task(self._read(reader, writer))
        try:
            while True:
                for number in range(9, 16):
                    writer.write(frame(0x30, number))
                    await asyncio.sleep(0.01)
                writer.write(frame(0x20, 0x01, 0x01) + (self.switch or b""))
                await writer.drain()
                await asyncio.sleep(0.01)
        except ConnectionError:
            pass
        finally:
            reading.cancel()
            writer.close()

    async def _read(self, reader, writer) -> None:
        while data := await reader.read(64):
            self.received.append(data)
            if len(self.received) > self.ignore:
                writer.write(bytes.fromhex("220140070000006A"))


class CallTest(unittest.IsolatedAsyncioTestCase):
    async def test_sends_once_when_accepted(self) -> None:
        async with Bus() as bus:
            await bus.client.call_elevator()
            await asyncio.sleep(0.1)
            self.assertEqual(bus.received, [CALL])

    async def test_resends_until_accepted(self) -> None:
        with mock.patch.object(local, "ELEVATOR_ACCEPT_SECONDS", 0.2):
            async with Bus(ignore=1) as bus:
                await bus.client.call_elevator()
                self.assertEqual(bus.received, [CALL, CALL])

    async def test_fails_after_three_unanswered_calls(self) -> None:
        with mock.patch.object(local, "ELEVATOR_ACCEPT_SECONDS", 0.1):
            async with Bus(ignore=99) as bus:
                with self.assertRaises(LocalControlError):
                    await bus.client.call_elevator()
                self.assertEqual(bus.received, [CALL] * 3)

    async def test_sends_nothing_without_switch_state_or_control(self) -> None:
        async with Bus(switch=None) as bus:
            with self.assertRaises(LocalControlError):
                await bus.client.call_elevator()
            self.assertEqual(bus.received, [])
        async with Bus() as bus:
            bus.client.control_enabled = False
            with self.assertRaises(LocalControlError):
                await bus.client.call_elevator()
            self.assertEqual(bus.received, [])


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def _handler(self, *clients):
        registered = {}
        hass = types.SimpleNamespace(
            data={DOMAIN: {str(i): {"local_client": c} for i, c in enumerate(clients)}},
            services=types.SimpleNamespace(
                async_register=lambda domain, name, handler: registered.update({(domain, name): handler})
            ),
        )
        await async_setup(hass, {})
        return registered[(DOMAIN, "call_elevator")]

    async def test_calls_the_connected_bus(self) -> None:
        client = mock.AsyncMock()
        await (await self._handler(None, client))(None)
        client.call_elevator.assert_awaited_once()

    async def test_failure_is_shown_to_the_user(self) -> None:
        client = mock.AsyncMock()
        client.call_elevator.side_effect = LocalControlError("꺼짐")
        for handler in (await self._handler(client), await self._handler(None)):
            with self.assertRaises(HomeAssistantError):
                await handler(None)


if __name__ == "__main__":
    unittest.main()
