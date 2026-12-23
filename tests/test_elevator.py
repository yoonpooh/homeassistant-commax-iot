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
ACCEPTED = bytes.fromhex("220140070000006A")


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

    def test_rejects_another_switch(self) -> None:
        with self.assertRaises(ValueError):
            elevator_call_command(frame(0xA0, 0x01, 0x02, 0x00, 0x00, 0x15))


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
        self.writer = writer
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
                writer.write(ACCEPTED)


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
        with mock.patch.object(local, "ELEVATOR_TIMEOUT", 0.3):
            async with Bus(switch=None) as bus:
                with self.assertRaises(LocalControlError):
                    await bus.client.call_elevator()
                self.assertEqual(bus.received, [])
        async with Bus() as bus:
            bus.client.control_enabled = False
            with self.assertRaises(LocalControlError):
                await bus.client.call_elevator()
            self.assertEqual(bus.received, [])


class WaitingTest(unittest.IsolatedAsyncioTestCase):
    """빈 칸을 기다리는 사이 상황이 바뀌는 경우. 프레임을 직접 넣어 순서를 정한다."""

    async def asyncSetUp(self) -> None:
        self.writes: list[bytes] = []
        self.client = LocalBusClient("127.0.0.1", 0)
        self.client.control_enabled = True
        self.client.send_delay = 0.001
        self.client._writer = types.SimpleNamespace(write=self.writes.append)
        for _ in range(3):
            for number in range(9, 16):
                self.feed(frame(0x30, number))
        self.feed(IDLE)
        self.task = asyncio.create_task(self.client.call_elevator())
        self.addAsyncCleanup(self._stop)
        await asyncio.sleep(0.01)

    async def _stop(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    def feed(self, *frames: bytes) -> None:
        for item in frames:
            self.client._handle_frame(item)

    async def open_slot(self) -> None:
        self.feed(frame(0x30, 0x09))
        await asyncio.sleep(0.08)

    async def test_pressed_switch_stops_the_old_state(self) -> None:
        self.feed(bytes.fromhex("A0010100081500BF"))
        await self.open_slot()
        self.assertEqual(self.writes, [])
        self.feed(bytes.fromhex("A0010100001500B7"))
        await asyncio.sleep(0.08)
        await self.open_slot()
        self.assertEqual(self.writes, [bytes.fromhex("A0010100081500BF")])

    async def test_other_switch_does_not_replace_the_state(self) -> None:
        self.feed(frame(0xA0, 0x01, 0x02, 0x00, 0x00, 0x15))
        await self.open_slot()
        self.assertEqual(self.writes, [CALL])

    async def test_stale_state_is_not_sent(self) -> None:
        with mock.patch.object(local, "FRESH_SECONDS", 0):
            await self.open_slot()
        self.assertEqual(self.writes, [])

    async def test_late_acceptance_stops_the_resend(self) -> None:
        with mock.patch.object(local, "ELEVATOR_ACCEPT_SECONDS", 0.05):
            await self.open_slot()
            await asyncio.sleep(0.1)
            self.feed(ACCEPTED)
            await self.open_slot()
            await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.writes, [CALL])

    async def test_late_acceptance_counts_while_the_switch_is_pressed(self) -> None:
        with mock.patch.object(local, "ELEVATOR_ACCEPT_SECONDS", 0.2):
            await self.open_slot()
            self.feed(bytes.fromhex("A0010100081500BF"))
            await asyncio.sleep(0.25)
            self.feed(ACCEPTED)
            await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.writes, [CALL])

    async def test_call_does_not_continue_on_a_new_connection(self) -> None:
        self.client._writer = types.SimpleNamespace(write=self.writes.append)
        self.feed(IDLE)
        await self.open_slot()
        with self.assertRaises(LocalControlError):
            await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.writes, [])

    async def test_nothing_is_sent_after_the_time_limit(self) -> None:
        await self._stop()
        with mock.patch.object(local, "ELEVATOR_TIMEOUT", 0.05):
            self.task = asyncio.create_task(self.client.call_elevator())
            await asyncio.sleep(0.1)
            await self.open_slot()
            with self.assertRaises(LocalControlError):
                await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.writes, [])

    async def _call_behind_another_command(self, while_waiting) -> None:
        await self._stop()
        await self.client._control_lock.acquire()
        self.task = asyncio.create_task(self.client.call_elevator())
        await asyncio.sleep(0.01)
        await while_waiting()
        self.client._control_lock.release()
        await asyncio.sleep(0.01)
        self.feed(IDLE)
        await self.open_slot()
        with self.assertRaises(LocalControlError):
            await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.writes, [])

    async def test_reconnect_behind_another_command_cancels_the_call(self) -> None:
        async def reconnect() -> None:
            self.client._writer = types.SimpleNamespace(write=self.writes.append)

        await self._call_behind_another_command(reconnect)

    async def test_time_behind_another_command_counts(self) -> None:
        with mock.patch.object(local, "ELEVATOR_TIMEOUT", 0.05):
            await self._call_behind_another_command(lambda: asyncio.sleep(0.1))

    async def test_other_reply_is_not_acceptance(self) -> None:
        await self.open_slot()
        self.feed(frame(0x22, 0x01, 0x40, 0x00))
        await asyncio.sleep(0.1)
        self.assertFalse(self.task.done())
        self.feed(ACCEPTED)
        await asyncio.wait_for(self.task, 1)


class ReconnectTest(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_forgets_the_switch_state(self) -> None:
        async with Bus() as bus:
            self.assertIsNotNone(bus.client._idle_switch())
            bus.switch = None
            bus.writer.close()
            with mock.patch.object(local, "ELEVATOR_TIMEOUT", 0.5):
                while bus.client.connected:
                    await asyncio.sleep(0.01)
                while not bus.client.connected:
                    await asyncio.sleep(0.01)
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
