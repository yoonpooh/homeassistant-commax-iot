"""월패드 RS485 버스 수신 테스트.

fixtures/cdp1000y_bus.bin 은 CDP-1000Y 월패드 버스를 EW11 로 받은 실제 바이트다
(2026-12-17 01:39, 약 70초). 이 구간에 조명 5번이 켜졌다가 꺼졌다.
"""

from __future__ import annotations

import asyncio
import pathlib
import unittest

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot import local
from custom_components.commax_iot.config_flow import (
    LocalOptionError,
    _describe_discovered,
    _validate_local_options,
)
from custom_components.commax_iot.local import LocalBusClient, classify_probe, probe
from custom_components.commax_iot.rs485 import (
    BusAddress,
    BusMonitor,
    FrameSplitter,
    Kind,
)

CAPTURE = (pathlib.Path(__file__).parent / "fixtures" / "cdp1000y_bus.bin").read_bytes()


def replay(data: bytes, chunk: int | None = None) -> tuple[FrameSplitter, BusMonitor, list]:
    splitter = FrameSplitter()
    monitor = BusMonitor()
    changes = []
    step = chunk or len(data)
    for start in range(0, len(data), step):
        for frame in splitter.feed(data[start : start + step]):
            if (reading := monitor.handle(frame)) is not None:
                changes.append(reading)
    return splitter, monitor, changes


class FrameSplitterTest(unittest.TestCase):
    def test_capture_splits_without_dropping_bytes(self) -> None:
        splitter, _, _ = replay(CAPTURE)
        self.assertEqual(splitter.dropped_bytes, 0)
        self.assertEqual(splitter.frames, 1095)

    def test_long_message_is_kept_whole(self) -> None:
        frames = list(FrameSplitter().feed(CAPTURE))
        long_frames = [frame for frame in frames if len(frame) != 8]
        self.assertEqual([len(frame) for frame in long_frames], [189])
        self.assertEqual(long_frames[0][:4], bytes.fromhex("2a0000bd"))

    def test_tcp_chunking_does_not_change_frames(self) -> None:
        whole = list(FrameSplitter().feed(CAPTURE))
        for chunk in (1, 3, 7, 13, 64):
            with self.subTest(chunk=chunk):
                splitter = FrameSplitter()
                pieces = [
                    frame
                    for start in range(0, len(CAPTURE), chunk)
                    for frame in splitter.feed(CAPTURE[start : start + chunk])
                ]
                self.assertEqual(pieces, whole)

    def test_resyncs_after_garbage(self) -> None:
        splitter = FrameSplitter()
        frames = list(splitter.feed(b"\x01\x02\x03" + bytes.fromhex("3005000000000035")))
        self.assertEqual(frames, [bytes.fromhex("3005000000000035")])
        self.assertEqual(splitter.dropped_bytes, 3)


class BusMonitorTest(unittest.TestCase):
    def test_discovers_devices_that_answer(self) -> None:
        _, monitor, _ = replay(CAPTURE)
        self.assertEqual(
            monitor.discovered(),
            {
                Kind.LIGHT: [1, 2, 3, 4, 5, 6, 7, 8],
                Kind.HEATER: [1, 2, 3, 4],
                Kind.OUTLET: [1, 2, 3, 4, 5, 6, 7, 8],
                Kind.FAN: [1],
                Kind.GAS: [1, 2],
            },
        )

    def test_silent_slots_are_the_unanswered_light_and_outlet_queries(self) -> None:
        _, monitor, _ = replay(CAPTURE)
        silent = monitor.silent_slots()
        self.assertEqual([slot for slot in silent if slot.startswith("30")],
                         [f"30{n:02x}00" for n in range(9, 16)])
        self.assertEqual(len([slot for slot in silent if slot.startswith("79")]), 14)

    def test_light_states_and_changes(self) -> None:
        _, monitor, changes = replay(CAPTURE)
        states = {
            address.number: reading.values["switchBinary"]
            for address, reading in monitor.readings.items()
            if address.kind is Kind.LIGHT
        }
        self.assertEqual(
            states, {1: "on", 2: "on", 3: "off", 4: "off", 5: "off", 6: "off", 7: "off", 8: "off"}
        )
        # 처음 8개는 첫 상태, 그 뒤로 5번이 켜졌다가 꺼졌다.
        self.assertEqual(
            [(r.address.number, r.values["switchBinary"]) for r in changes if r.address.kind is Kind.LIGHT][8:],
            [(5, "on"), (5, "off")],
        )

    def test_heater_and_fan_states_from_capture(self) -> None:
        _, monitor, _ = replay(CAPTURE)
        heaters = {
            address.number: reading.values
            for address, reading in monitor.readings.items()
            if address.kind is Kind.HEATER
        }
        self.assertEqual(sorted(heaters), [1, 2, 3, 4])
        for values in heaters.values():
            self.assertIn(values["thermostatMode"], ("heat", "off"))
            self.assertTrue(values["thermostatSetpoint"].isdigit())
        self.assertIn("switchBinary", monitor.readings[BusAddress(Kind.FAN, 1)].values)

    def test_unknown_light_value_is_ignored(self) -> None:
        monitor = BusMonitor()
        self.assertIsNone(monitor.handle(bytes.fromhex("b0020500000000b7")))
        self.assertNotIn(BusAddress(Kind.LIGHT, 5), monitor.readings)


class ProbeClassificationTest(unittest.TestCase):
    def test_classification(self) -> None:
        self.assertEqual(classify_probe(0, 0, 0), "local_no_data")
        self.assertEqual(classify_probe(500, 0, 500), "local_bad_frames")
        self.assertEqual(classify_probe(1000, 40, 680), "local_bad_frames")
        self.assertIsNone(classify_probe(8941, 1096, 0))


class LocalOptionsTest(unittest.TestCase):
    def test_disabled(self) -> None:
        # 연결을 끄면 버스 제어도 끈다. 남겨 두면 옛 연결이 재로드 전에 보낼 수 있다.
        self.assertEqual(
            _validate_local_options({"local_transport": "none"}),
            {"local_transport": "none", "local_control": False},
        )

    def test_tcp(self) -> None:
        self.assertEqual(
            _validate_local_options(
                {"local_transport": "tcp", "local_host": " 192.168.1.150 ", "local_port": "8899"}
            ),
            {
                "local_transport": "tcp",
                "local_host": "192.168.1.150",
                "local_port": 8899,
                "local_control": False,
                "local_protected_on": [],
            },
        )

    def test_control_and_protected_lights(self) -> None:
        options = _validate_local_options(
            {
                "local_transport": "tcp",
                "local_host": "h",
                "local_control": True,
                "local_protected_on": "8, 6 6",
            }
        )
        self.assertTrue(options["local_control"])
        self.assertEqual(options["local_protected_on"], [6, 8])

    def test_errors(self) -> None:
        cases = {
            "local_host_required": {"local_transport": "tcp", "local_host": ""},
            "local_invalid_port": {"local_transport": "tcp", "local_host": "h", "local_port": 70000},
            "local_invalid_transport": {"local_transport": "serial"},
            "local_invalid_protected": {"local_transport": "tcp", "local_host": "h", "local_protected_on": "6, 거실"},
        }
        for key, user_input in cases.items():
            with self.subTest(key=key):
                with self.assertRaises(LocalOptionError) as ctx:
                    _validate_local_options(user_input)
                self.assertEqual(str(ctx.exception), key)

    def test_describe_discovered(self) -> None:
        self.assertEqual(
            _describe_discovered({Kind.HEATER: [1, 2], Kind.LIGHT: [1, 8]}),
            "조명: 1, 8번\n난방: 1, 2번",
        )
        self.assertEqual(_describe_discovered({}), "응답한 기기가 없습니다.")


class FakeBridge:
    """EW11 처럼 접속한 클라이언트에게 바이트를 흘려보내고, 받은 바이트를 기록한다."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.received = bytearray()
        self.server = None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    async def _serve(self, reader, writer) -> None:
        for start in range(0, len(self.payload), 100):
            writer.write(self.payload[start : start + 100])
            await writer.drain()
        try:
            while data := await asyncio.wait_for(reader.read(100), 0.3):
                self.received.extend(data)
        except (asyncio.TimeoutError, ConnectionError):
            pass
        writer.close()


class ConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_probe_reports_devices(self) -> None:
        async with FakeBridge(CAPTURE) as bridge:
            result = await probe("127.0.0.1", bridge.port, seconds=1)
        self.assertIsNone(result.error)
        self.assertEqual(result.received, len(CAPTURE))
        self.assertEqual(result.discovered[Kind.LIGHT], [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(bridge.received, b"")

    async def test_probe_without_data(self) -> None:
        async with FakeBridge(b"") as bridge:
            result = await probe("127.0.0.1", bridge.port, seconds=0.2)
        self.assertEqual(result.error, "local_no_data")

    async def test_probe_cannot_connect(self) -> None:
        async with FakeBridge(b"") as bridge:
            port = bridge.port
        result = await probe("127.0.0.1", port, seconds=0.2)
        self.assertEqual(result.error, "local_cannot_connect")

    async def test_client_only_listens_and_reconnects(self) -> None:
        changes = []
        async with FakeBridge(CAPTURE) as bridge:
            client = LocalBusClient("127.0.0.1", bridge.port, on_reading=changes.append)
            original_min = local.RECONNECT_MIN
            local.RECONNECT_MIN = 0.05
            task = asyncio.create_task(client.run())
            try:
                for _ in range(100):
                    await asyncio.sleep(0.05)
                    if client.splitter.frames >= 2 * 1095:
                        break
            finally:
                task.cancel()
                local.RECONNECT_MIN = original_min
                await asyncio.gather(task, return_exceptions=True)
        # 브리지가 연결을 끊은 뒤 다시 붙어서 같은 녹화를 한 번 더 받았다.
        self.assertGreaterEqual(client.splitter.frames, 2 * 1095)
        self.assertEqual(bridge.received, b"")
        self.assertEqual(client.diagnostics()["discovered"]["light"], [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(changes[0].address, BusAddress(Kind.LIGHT, 1))


if __name__ == "__main__":
    unittest.main()
