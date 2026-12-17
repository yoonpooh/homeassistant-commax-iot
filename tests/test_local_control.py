"""버스 조명 제어 테스트. 월패드 조회를 흉내 내는 가짜 버스에 붙어서 확인한다."""

from __future__ import annotations

import asyncio
import pathlib
import unittest

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot.local import (
    LocalAnomalyError,
    LocalBusClient,
    LocalControlError,
)
from custom_components.commax_iot.rs485 import (
    BusMonitor,
    FrameSplitter,
    ProtectedDeviceError,
    checksum,
    light_command,
)

CAPTURE = (pathlib.Path(__file__).parent / "fixtures" / "cdp1000y_bus.bin").read_bytes()


def frame(*head: int) -> bytes:
    body = bytes(head) + bytes(7 - len(head))
    return body + bytes((checksum(body),))


class SendSlotTest(unittest.TestCase):
    def test_capture_gives_the_slots_from_the_handoff(self) -> None:
        monitor = BusMonitor()
        for item in FrameSplitter().feed(CAPTURE):
            monitor.handle(item)
        slots = sorted(slot.hex() for slot in monitor.send_slots())
        # 조명 30 09~0E, 콘센트 79 09 01 ~ 79 0F 01. 30 0F 와 79 0F 02 는 다음 칸이 실제 기기라 뺀다.
        expected = [f"30{n:02x}00" for n in range(9, 15)] + [
            f"79{n:02x}{half:02x}" for n in range(9, 16) for half in (1, 2) if (n, half) != (15, 2)
        ]
        self.assertEqual(slots, sorted(expected))

    def test_light_command_frames(self) -> None:
        self.assertEqual(light_command(7, False, frozenset()), bytes.fromhex("3107000000000038"))
        self.assertEqual(light_command(5, True, frozenset({6, 8})), bytes.fromhex("3105010000000037"))
        with self.assertRaises(ProtectedDeviceError):
            light_command(6, True, frozenset({6, 8}))
        # 끄기는 막지 않는다.
        self.assertEqual(light_command(6, False, frozenset({6, 8}))[2], 0)


class FakeBus:
    """월패드처럼 조명 1~15, 콘센트 1~15 를 차례로 조회하고 조명 1~8 과 콘센트 1~8 만 답한다.

    31 제어 프레임을 받으면 그 조명 상태를 바꾸고 B1 로 답한다. `side_effect` 가 있으면
    오동작을 흉내 내서 다른 조명도 바꾼다.
    """

    SPACING = 0.003

    def __init__(self, states: dict[int, int], side_effect: dict[int, int] | None = None) -> None:
        self.states = dict(states)
        self.side_effect = side_effect or {}
        self.commands: list[tuple[bytes, bytes | None]] = []  # (받은 프레임, 직전 조회 칸)
        self._last_query: bytes | None = None
        self._writer = None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        if self._writer is not None:
            self._writer.close()
        await self.server.wait_closed()

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    async def _serve(self, reader, writer) -> None:
        self._writer = writer
        reading = asyncio.create_task(self._read(reader, writer))
        try:
            while True:
                for n in range(1, 16):
                    await self._query(writer, frame(0x30, n), frame(0xB0, self.states[n], n) if n <= 8 else None)
                for n in range(1, 16):
                    for half in (1, 2):
                        answer = frame(0xF9, half, n) if n <= 8 else None
                        await self._query(writer, frame(0x79, n, half), answer)
                await self._query(writer, frame(0x7F, 0x26, 0x12), None)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            reading.cancel()

    async def _query(self, writer, query: bytes, answer: bytes | None) -> None:
        self._last_query = query[:3]
        writer.write(query)
        await writer.drain()
        await asyncio.sleep(self.SPACING)
        if answer is not None:
            writer.write(answer)
            await writer.drain()
        await asyncio.sleep(self.SPACING)

    async def _read(self, reader, writer) -> None:
        splitter = FrameSplitter()
        while data := await reader.read(64):
            for item in splitter.feed(data):
                self.commands.append((item, self._last_query))
                if item[0] == 0x31:
                    number, value = item[1], item[2]
                    self.states[number] = value
                    for other, other_value in self.side_effect.items():
                        self.states[other] = other_value
                    writer.write(frame(0xB1, value, number))


ALL_OFF = {n: 0 for n in range(1, 16)}


class LocalControlTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, bus: FakeBus) -> LocalBusClient:
        client = LocalBusClient("127.0.0.1", bus.port)
        client.control_enabled = True
        client.protected_on = frozenset({6, 8})
        client.send_delay = 0.001
        self.task = asyncio.create_task(client.run())
        self.addAsyncCleanup(self.stop)
        # 두 바퀴 이상 들어야 빈 칸을 믿는다.
        for _ in range(200):
            await asyncio.sleep(0.02)
            if client.monitor.send_slots() and len(client.light_states()) == 8:
                break
        return client

    async def stop(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def test_turns_light_on_through_a_send_slot(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            self.assertTrue(await client.set_light(5, True))
            self.assertEqual(client.light_states()[5], "on")
            self.assertEqual(bus.states[5], 1)
            sent = [item for item, _ in bus.commands]
            self.assertEqual(sent, [bytes.fromhex("3105010000000037")])
            # 직전 조회는 응답 없는 칸이어야 한다.
            self.assertIn(bus.commands[0][1], client.monitor.send_slots())

    async def test_already_in_target_state_sends_nothing(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            self.assertTrue(await client.set_light(3, False))
            self.assertEqual(bus.commands, [])

    async def test_protected_light_is_never_turned_on(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            for number in (6, 8):
                with self.assertRaises(ProtectedDeviceError):
                    await client.set_light(number, True)
            await asyncio.sleep(0.2)
            self.assertEqual(bus.commands, [])

    async def test_other_light_changing_stops_local_control(self) -> None:
        # 02:15 사건처럼 5번만 켰는데 3번이 꺼진다. 3번은 다음 조회에서야 꺼진 것이 보인다.
        async with FakeBus({**ALL_OFF, 3: 1}, side_effect={3: 0}) as bus:
            client = await self.start(bus)
            anomalies = []
            client.on_anomaly = lambda number, err: anomalies.append((number, err.changed))
            self.assertTrue(await client.set_light(5, True))
            for _ in range(100):
                if anomalies:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(anomalies, [(5, {3: ("on", "off")})])
            self.assertFalse(client.control_enabled)
            with self.assertRaises(LocalControlError):
                await client.set_light(4, True)
            self.assertEqual(len(bus.commands), 1)

    async def test_next_command_waits_for_the_watch(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            self.assertTrue(await client.set_light(5, True))
            self.assertTrue(await client.set_light(4, True))
            self.assertTrue(client.control_enabled)
            # 두 번째 명령은 첫 명령 뒤 모든 조명이 다시 조회된 다음에 나갔다.
            self.assertEqual([item[1] for item, _ in bus.commands], [5, 4])

    async def test_disabled_control_writes_nothing(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            client.control_enabled = False
            with self.assertRaises(LocalControlError):
                await client.set_light(5, True)
            await asyncio.sleep(0.2)
            self.assertEqual(bus.commands, [])


if __name__ == "__main__":
    unittest.main()
