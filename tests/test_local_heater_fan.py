"""난방과 환기 버스 형식 테스트.

프레임은 2026-12-17 사용자가 월패드로 1번 방 보일러와 환기를 조작하는 동안 녹화한 실제 값이다.
"""

from __future__ import annotations

import unittest

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot import _local_command
from custom_components.commax_iot.rs485 import (
    BusAddress,
    BusMonitor,
    Kind,
    fan_power_command,
    fan_speed_command,
    heater_power_command,
    heater_setpoint_command,
    parse_fan,
    parse_heater,
)


def h(text: str) -> bytes:
    return bytes.fromhex(text)


class CommandFrameTest(unittest.TestCase):
    def test_frames_match_what_the_wallpad_sent(self) -> None:
        self.assertEqual(heater_power_command(1, True), h("040104810000008a"))
        self.assertEqual(heater_power_command(1, False), h("0401040000000009"))
        self.assertEqual(heater_setpoint_command(1, 27), h("040103270000002f"))
        self.assertEqual(heater_setpoint_command(1, 26), h("040103260000002e"))
        self.assertEqual(fan_power_command(1, True), h("780101040000007e"))
        self.assertEqual(fan_power_command(1, False), h("780101000000007a"))
        self.assertEqual(fan_speed_command(1, "low"), h("780102010000007c"))
        self.assertEqual(fan_speed_command(1, "medium"), h("780102020000007d"))
        self.assertEqual(fan_speed_command(1, "high"), h("780102030000007e"))

    def test_rejects_values_outside_range(self) -> None:
        with self.assertRaises(ValueError):
            heater_setpoint_command(1, 41)
        with self.assertRaises(ValueError):
            heater_power_command(0, True)
        with self.assertRaises(ValueError):
            fan_speed_command(1, "turbo")


class ParseTest(unittest.TestCase):
    def test_heater(self) -> None:
        for frame in ("82810123270000" "4e", "84810123270000" "50"):
            reading = parse_heater(h(frame))
            self.assertEqual(reading.address, BusAddress(Kind.HEATER, 1))
            self.assertEqual(
                dict(reading.values),
                {"thermostatMode": "heat", "airTemperature": "23", "thermostatSetpoint": "27"},
            )
        self.assertEqual(parse_heater(h("820004222300" "00cb")).values["thermostatMode"], "off")

    def test_fan(self) -> None:
        self.assertEqual(
            dict(parse_fan(h("f6030102000000fc")).values),
            {"switchBinary": "on", "fanSpeed": "medium", "modeBinary": "manual"},
        )
        self.assertEqual(
            dict(parse_fan(h("f6020101000000fa")).values),
            {"switchBinary": "on", "fanSpeed": "low", "modeBinary": "auto"},
        )
        self.assertEqual(
            dict(parse_fan(h("f6000101000000f8")).values), {"switchBinary": "off", "fanSpeed": "low"}
        )

    def test_monitor_reads_acks(self) -> None:
        monitor = BusMonitor()
        reading = monitor.handle(h("f8030103000000ff"))
        self.assertEqual(reading.values["fanSpeed"], "high")


class LocalCommandTest(unittest.TestCase):
    def test_maps_cloud_values(self) -> None:
        heater, fan = BusAddress(Kind.HEATER, 2), BusAddress(Kind.FAN, 1)
        self.assertEqual(
            _local_command(heater, "thermostatMode", "heat"),
            (heater_power_command(2, True), {"thermostatMode": "heat"}),
        )
        self.assertEqual(
            _local_command(heater, "thermostatSetpoint", "24.0"),
            (heater_setpoint_command(2, 24), {"thermostatSetpoint": "24"}),
        )
        self.assertEqual(
            _local_command(fan, "fanSpeed", "high"), (fan_speed_command(1, "high"), {"fanSpeed": "high"})
        )
        self.assertIsNone(_local_command(fan, "modeBinary", "auto"))
        self.assertIsNone(_local_command(heater, "thermostatAwayMode", "awayOn"))


if __name__ == "__main__":
    unittest.main()
