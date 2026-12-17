"""버스 조명 제어 테스트. 월패드 조회를 흉내 내는 가짜 버스에 붙어서 확인한다."""

from __future__ import annotations

import asyncio
import time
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
    BusAddress,
    BusMonitor,
    Kind,
    heater_power_command,
    heater_setpoint_command,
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

    def test_glitched_sequence_does_not_open_a_device_neighbour(self) -> None:
        # 30 0F 다음은 가스 10 01(응답함)이다. 연결이 끊겨 30 0F 뒤에 30 09 가 붙어도 보낼 칸이 되면 안 된다.
        monitor = BusMonitor()
        for item in FrameSplitter().feed(CAPTURE):
            monitor.handle(item)
        monitor.handle(frame(0x30, 0x0F))
        monitor.handle(frame(0x30, 0x09))
        self.assertNotIn(bytes.fromhex("300f00"), monitor.send_slots())

    def test_query_cut_by_reconnect_is_not_counted_as_silent(self) -> None:
        # 가스 10 01 조회 직후 두 번 끊겼다. 결과를 모르는 조회를 무응답으로 세면 30 0F 가 열린다.
        monitor = BusMonitor()
        for _ in range(3):
            monitor.handle(frame(0x30, 0x0E))
            monitor.handle(frame(0x30, 0x0F))
            monitor.handle(frame(0x10, 0x01))
            monitor.reset_sequence()
        self.assertEqual(monitor.slots[bytes.fromhex("100100")].queries, 0)
        self.assertNotIn(bytes.fromhex("300f00"), monitor.send_slots())

    def test_control_frame_between_query_and_answer_keeps_the_answer(self) -> None:
        # 월패드 제어 프레임이 가스 조회와 응답 사이에 끼어도 가스는 응답한 칸으로 남아야 한다.
        monitor = BusMonitor()
        for _ in range(3):
            monitor.handle(frame(0x30, 0x0F))
            monitor.handle(frame(0x10, 0x01))
            monitor.handle(frame(0x04, 0x01, 0x04, 0x81))
            monitor.handle(frame(0x90, 0x50, 0x50))
        self.assertGreater(monitor.slots[bytes.fromhex("100100")].responses, 0)
        self.assertNotIn(bytes.fromhex("300f00"), monitor.send_slots())

    def test_light_command_frames(self) -> None:
        self.assertEqual(light_command(7, False, frozenset()), bytes.fromhex("3107000000000038"))
        self.assertEqual(light_command(5, True, frozenset({6, 8})), bytes.fromhex("3105010000000037"))
        with self.assertRaises(ProtectedDeviceError):
            light_command(6, True, frozenset({6, 8}))
        # 끄기는 막지 않는다.
        self.assertEqual(light_command(6, False, frozenset({6, 8}))[2], 0)


class ScheduledSendTest(unittest.IsolatedAsyncioTestCase):
    async def test_frame_during_delay_cancels_the_send(self) -> None:
        client = LocalBusClient("127.0.0.1", 0)
        client.control_enabled = True
        client.send_delay = 0.01
        for item in FrameSplitter().feed(CAPTURE):
            client.monitor.handle(item)
        writes = []
        client._writer = type("W", (), {"write": lambda self, data: writes.append(data)})()
        sent = asyncio.get_running_loop().create_future()
        client._outbox = (light_command(5, True, frozenset()), sent, None)
        client._handle_frame(frame(0x30, 0x09))  # 빈 칸 조회
        client._handle_frame(frame(0xB0, 0, 0x09))  # 그 칸에 뭔가 답했다
        await asyncio.sleep(0.05)
        self.assertEqual(writes, [])
        client._handle_frame(frame(0x30, 0x0A))
        await asyncio.sleep(0.05)
        self.assertEqual(len(writes), 1)

    async def test_partial_response_cancels_the_send(self) -> None:
        client = LocalBusClient("127.0.0.1", 0)
        client.control_enabled = True
        client.send_delay = 0.02
        for item in FrameSplitter().feed(CAPTURE):
            client.monitor.handle(item)
        writes = []
        client._writer = type("W", (), {"write": lambda self, data: writes.append(data)})()
        client._outbox = (light_command(5, True, frozenset()), asyncio.get_running_loop().create_future(), None)
        reader = asyncio.StreamReader()
        listening = asyncio.create_task(client._listen(reader))
        reader.feed_data(frame(0x30, 0x09))
        await asyncio.sleep(0.005)
        reader.feed_data(frame(0xB0, 0, 0x09)[:7])  # 응답이 들어오는 중
        await asyncio.sleep(0.05)
        self.assertEqual(writes, [])
        reader.feed_eof()
        await listening

    async def test_cancelled_command_is_not_sent(self) -> None:
        client = LocalBusClient("127.0.0.1", 0)
        client.control_enabled = True
        client.send_delay = 0.01
        for item in FrameSplitter().feed(CAPTURE):
            client.monitor.handle(item)
        writes = []
        client._writer = type("W", (), {"write": lambda self, data: writes.append(data)})()
        sent = asyncio.get_running_loop().create_future()
        client._outbox = (light_command(5, True, frozenset()), sent, None)
        client._handle_frame(frame(0x30, 0x09))
        sent.cancel()
        await asyncio.sleep(0.05)
        self.assertEqual(writes, [])


class FakeBus:
    """월패드처럼 조명 1~15, 콘센트 1~15 를 차례로 조회하고 조명 1~8 과 콘센트 1~8 만 답한다.

    31 제어 프레임을 받으면 그 조명 상태를 바꾸고 B1 로 답한다. `side_effect` 가 있으면
    오동작을 흉내 내서 다른 조명도 바꾼다.
    """

    SPACING = 0.003

    def __init__(self, states: dict[int, int], side_effect: dict[int, int] | None = None) -> None:
        self.states = dict(states)
        # 난방 1~4: [모드, 현재, 설정]
        self.heaters = {n: [0x00, 0x23, 0x26] for n in range(1, 5)}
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
                for n in range(1, 5):
                    await self._query(writer, frame(0x02, n), frame(0x82, *self._heater(n)))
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
                elif item[0] == 0x04:
                    room, what, value = item[1], item[2], item[3]
                    self.heaters[room][0 if what == 0x04 else 2] = value
                    writer.write(frame(0x84, *self._heater(room)))

    def _heater(self, room: int) -> tuple[int, ...]:
        mode, current, setpoint = self.heaters[room]
        return (mode, room, current, setpoint)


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

    async def test_backup_send_ignores_a_reading_from_before_the_command(self) -> None:
        # 버스는 꺼짐을 기억하지만 그 뒤 클라우드가 켰다. 끄기 백업은 낡은 꺼짐을 보고 건너뛰면 안 된다.
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            since = time.monotonic()
            bus.states[3] = 1
            self.assertTrue(await client.set_light(3, False, since=since))
            self.assertEqual([item for item, _ in bus.commands], [light_command(3, False, frozenset())])

    async def test_backup_send_skips_when_target_is_seen_after_the_command(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            since = time.monotonic()
            await asyncio.sleep(0.3)  # 월패드가 3번을 다시 조회했다
            self.assertTrue(await client.set_light(3, False, since=since))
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
            self.assertEqual(anomalies, [("조명 5번", {"조명 3번": ("on", "off")})])
            self.assertFalse(client.control_enabled)
            with self.assertRaises(LocalControlError):
                await client.set_light(4, True)
            self.assertEqual(len(bus.commands), 1)

    async def test_queued_command_is_dropped_after_anomaly(self) -> None:
        # 5번 명령의 감시 중에 4번 명령이 줄 서 있다. 감시가 오동작을 찾으면 4번은 나가면 안 된다.
        async with FakeBus({**ALL_OFF, 3: 1}, side_effect={3: 0}) as bus:
            client = await self.start(bus)
            self.assertTrue(await client.set_light(5, True))
            with self.assertRaises(LocalControlError):
                await client.set_light(4, True)
            self.assertEqual([item[1] for item, _ in bus.commands], [5])

    async def test_control_refuses_protected_light_frame(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            with self.assertRaises(ProtectedDeviceError):
                await client.control(
                    BusAddress(Kind.LIGHT, 6), light_command(6, True, frozenset()), {"switchBinary": "on"}
                )
            self.assertEqual(bus.commands, [])

    async def test_next_command_waits_for_the_watch(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            self.assertTrue(await client.set_light(5, True))
            self.assertTrue(await client.set_light(4, True))
            self.assertTrue(client.control_enabled)
            # 두 번째 명령은 첫 명령 뒤 모든 조명이 다시 조회된 다음에 나갔다.
            self.assertEqual([item[1] for item, _ in bus.commands], [5, 4])

    async def test_heater_setpoint_and_power(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            room = BusAddress(Kind.HEATER, 2)
            self.assertTrue(
                await client.control(room, heater_power_command(2, True), {"thermostatMode": "heat"})
            )
            self.assertTrue(
                await client.control(room, heater_setpoint_command(2, 24), {"thermostatSetpoint": "24"})
            )
            self.assertEqual(bus.heaters[2], [0x81, 0x23, 0x24])
            self.assertEqual(bus.heaters[1], [0x00, 0x23, 0x26])
            self.assertEqual([item[:4].hex() for item, _ in bus.commands], ["04020481", "04020324"])
            self.assertTrue(client.control_enabled)

    async def test_superseded_command_is_not_sent(self) -> None:
        async with FakeBus(ALL_OFF) as bus:
            client = await self.start(bus)
            self.assertFalse(await client.set_light(5, True, lambda: False))
            await asyncio.sleep(0.1)
            self.assertEqual(bus.commands, [])

    async def test_command_superseded_while_waiting_for_a_slot_is_not_written(self) -> None:
        client = LocalBusClient("127.0.0.1", 0)
        client.control_enabled = True
        client.send_delay = 0.01
        for item in FrameSplitter().feed(CAPTURE):
            client.monitor.handle(item)
        writes = []
        client._writer = type("W", (), {"write": lambda self, data: writes.append(data)})()
        current = [True]
        sending = asyncio.create_task(client._send(light_command(5, True, frozenset()), lambda: current[0]))
        await asyncio.sleep(0)
        current[0] = False  # 빈 칸을 기다리는 사이 새 명령이 왔다
        client._handle_frame(frame(0x30, 0x09))
        self.assertIsNone(await sending)
        self.assertEqual(writes, [])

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
