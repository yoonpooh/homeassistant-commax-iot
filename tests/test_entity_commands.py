
import unittest
from unittest.mock import AsyncMock, Mock

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot.climate import CommaxThermostat
from custom_components.commax_iot.fan import CommaxFan
from custom_components.commax_iot.switch import CommaxSwitch


def subdevice(sort, value, **options):
    return {
        "sort": sort,
        "type": "readWrite",
        "subUuid": f"{sort}-1",
        "value": value,
        **options,
    }


class EntityCommandTest(unittest.IsolatedAsyncioTestCase):
    def make_entity(self, entity_class, *subdevices, accepted=True):
        device = {
            "rootUuid": "room-1",
            "nickname": "Room",
            "rootDevice": "switch",
            "subDevice": list(subdevices),
        }
        recent = {}
        coordinator = Mock(
            get_device_by_uuid=Mock(return_value=device),
            async_request_refresh=AsyncMock(),
            bus_backup=Mock(return_value=None),
            data={"room-1": device},
            last_update_success=True,
            mark_commanded=lambda root, sort, value: recent.__setitem__(sort, value),
            recent_command=lambda root, sort: recent.get(sort),
        )
        auth = Mock(send_device_command=AsyncMock(return_value=accepted))
        entity = entity_class(coordinator, auth, device)
        entity.async_write_ha_state = Mock()
        return entity, auth.send_device_command

    def assert_commands(self, send, *updates):
        self.assertEqual(
            [call.args[0] for call in send.await_args_list],
            [
                {
                    "rootUuid": "room-1",
                    "nickname": "Room",
                    "rootDevice": "switch",
                    "subDevice": [{
                        "value": value,
                        "funcCommand": "set",
                        "type": "readWrite",
                        "subUuid": f"{sort}-1",
                        "sort": sort,
                    }],
                }
                for sort, value in updates
            ],
        )

    async def test_switch_updates_state_only_when_command_is_accepted(self):
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                entity, send = self.make_entity(
                    CommaxSwitch, subdevice("switchBinary", "off"), accepted=accepted
                )
                await entity.async_turn_on()
                self.assert_commands(send, ("switchBinary", "on"))
                self.assertEqual(entity.is_on, accepted)
                self.assertEqual(entity.async_write_ha_state.call_count, int(accepted))

    async def test_fan_sends_power_mode_and_speed_in_separate_requests(self):
        entity, send = self.make_entity(
            CommaxFan,
            subdevice("switchBinary", "off"),
            subdevice("modeBinary", "manual"),
            subdevice("fanSpeed", "low", subOption=["low", "high"]),
        )
        await entity.async_turn_on(percentage=100)
        self.assert_commands(
            send, ("switchBinary", "on"), ("modeBinary", "auto"), ("fanSpeed", "high")
        )
        self.assertTrue(entity.is_on)
        self.assertEqual(entity.preset_mode, "auto")
        self.assertEqual(entity.percentage, 100)

    async def test_thermostat_ignores_temperature_when_switching_off(self):
        entity, send = self.make_entity(
            CommaxThermostat,
            subdevice("thermostatMode", "off"),
            subdevice("thermostatSetpoint", "20"),
        )
        await entity.async_set_temperature(hvac_mode="heat", temperature=22.5)
        await entity.async_set_temperature(hvac_mode="off", temperature=18)
        self.assert_commands(
            send, ("thermostatMode", "heat"), ("thermostatSetpoint", "23"),
            ("thermostatMode", "off"),
        )
        self.assertEqual(entity.hvac_mode, "off")
        self.assertEqual(entity.target_temperature, 23)

    async def test_fan_speed_back_is_sent_while_the_device_still_shows_the_old_speed(self):
        # 강풍이 받아들여졌지만 기기(버스)는 아직 약풍이다. 약풍으로 되돌리는 명령을 건너뛰면 안 된다.
        entity, send = self.make_entity(
            CommaxFan,
            subdevice("switchBinary", "on"),
            subdevice("fanSpeed", "low", subOption=["low", "high"]),
        )
        await entity.async_set_percentage(100)
        entity.coordinator.data["room-1"]["subDevice"][1]["value"] = "low"
        self.assertEqual(entity.percentage, 50)  # 보이는 값은 실제 값 그대로
        await entity.async_set_percentage(50)
        self.assert_commands(send, ("fanSpeed", "high"), ("fanSpeed", "low"))

    async def test_thermostat_setpoint_after_an_accepted_heat_is_sent(self):
        entity, send = self.make_entity(
            CommaxThermostat,
            subdevice("thermostatMode", "off"),
            subdevice("thermostatSetpoint", "20"),
        )
        await entity.async_set_hvac_mode("heat")
        entity.coordinator.data["room-1"]["subDevice"][0]["value"] = "off"  # 버스는 아직 꺼짐
        await entity.async_set_temperature(temperature=24)
        self.assert_commands(send, ("thermostatMode", "heat"), ("thermostatSetpoint", "24"))

    async def test_fan_speed_is_sent_even_when_it_looks_the_same(self):
        # 기다리던 이전 명령(백업 포함)이 있거나 기기가 아직 안 바뀌었을 수 있다. 같아 보여도 보낸다.
        entity, send = self.make_entity(
            CommaxFan,
            subdevice("switchBinary", "on"),
            subdevice("fanSpeed", "low", subOption=["low", "high"]),
        )
        await entity.async_set_percentage(50)
        self.assert_commands(send, ("fanSpeed", "low"))

    async def test_thermostat_uses_whole_degrees(self):
        # 보일러는 1도 단위다. 16.5도처럼 보내면 반영 확인이 어긋나 재전송이 되풀이된다.
        entity, send = self.make_entity(
            CommaxThermostat,
            subdevice("thermostatMode", "heat"),
            subdevice("thermostatSetpoint", "20"),
        )
        self.assertEqual(entity._attr_target_temperature_step, 1.0)
        await entity.async_set_temperature(temperature=16.4)
        await entity.async_set_temperature(temperature=16.5)
        self.assert_commands(send, ("thermostatSetpoint", "16"), ("thermostatSetpoint", "17"))
