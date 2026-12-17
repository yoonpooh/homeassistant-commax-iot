"""버스 값이 클라우드 값을 덮어쓰는지와 맵핑 입력 검증."""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot import CommaxDataUpdateCoordinator, _local_command
from custom_components.commax_iot import _async_update_listener
from custom_components.commax_iot.config_flow import CommaxIoTOptionsFlow
from custom_components.commax_iot.local import LocalAnomalyError
from custom_components.commax_iot.config_flow import (
    LocalOptionError,
    _build_local_map,
    _suggest_number,
)
from custom_components.commax_iot.device import overlay_values, update_subdevice_value
from custom_components.commax_iot.rs485 import BusAddress, BusReading, Kind
from custom_components.commax_iot.switch import CommaxSwitch
from custom_components.commax_iot.climate import CommaxThermostat


def light(root_uuid: str, nickname: str, value: str) -> dict:
    return {
        "rootUuid": root_uuid,
        "nickname": nickname,
        "commaxDevice": "light",
        "rootDevice": "switch",
        "subDevice": [
            {"subUuid": f"{root_uuid}-sw", "sort": "switchBinary", "type": "readWrite", "value": value}
        ],
    }


class FakeClient:
    """신선한 버스 값만 돌려주는 LocalBusClient 대역."""

    def __init__(self, readings: dict[BusAddress, str]) -> None:
        self.readings = readings

    def fresh_reading(self, address: BusAddress):
        value = self.readings.get(address)
        return None if value is None else BusReading(address, {"switchBinary": value})


def make_coordinator(devices: dict, *, cloud_ok: bool, client=None, local_map=None):
    coordinator = CommaxDataUpdateCoordinator(None, Mock(), update_interval=30)
    coordinator.data = devices
    coordinator.last_update_success = cloud_ok
    coordinator.local_client = client
    coordinator.local_map = local_map or {}
    coordinator.async_update_listeners = Mock()
    return coordinator


class OverlayTest(unittest.TestCase):
    def setUp(self) -> None:
        # 클라우드는 12-16 16시 값에 멈춰 1번을 꺼짐으로 알고 있다.
        self.devices = {"a": light("a", "전등01", "off"), "b": light("b", "전등02", "off")}

    def test_overlay_does_not_touch_the_cloud_copy(self) -> None:
        original = self.devices["a"]
        changed = overlay_values(original, {"switchBinary": "on"})
        self.assertEqual(changed["subDevice"][0]["value"], "on")
        self.assertEqual(original["subDevice"][0]["value"], "off")

    def test_fresh_bus_value_wins_for_mapped_device(self) -> None:
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "on", BusAddress(Kind.LIGHT, 2): "on"})
        coordinator = make_coordinator(self.devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "on")
        # 맵핑하지 않은 기기는 버스에 값이 있어도 클라우드 값을 쓴다.
        self.assertEqual(coordinator.get_device_by_uuid("b")["subDevice"][0]["value"], "off")

    def test_stale_bus_value_falls_back_to_cloud(self) -> None:
        coordinator = make_coordinator(
            self.devices, cloud_ok=True, client=FakeClient({}), local_map={"a": 1}
        )
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "off")

    def test_switch_stays_available_on_bus_when_cloud_is_down(self) -> None:
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "on"})
        coordinator = make_coordinator(self.devices, cloud_ok=False, client=client, local_map={"a": 1})
        mapped = CommaxSwitch(coordinator, Mock(), self.devices["a"])
        unmapped = CommaxSwitch(coordinator, Mock(), self.devices["b"])
        self.assertTrue(mapped.available)
        self.assertTrue(mapped.is_on)
        self.assertFalse(unmapped.available)

    def test_bus_change_refreshes_entities_only_when_mapped(self) -> None:
        coordinator = make_coordinator(self.devices, cloud_ok=True, local_map={"a": 1})
        coordinator.handle_local_reading(BusReading(BusAddress(Kind.LIGHT, 6), {"switchBinary": "on"}))
        coordinator.async_update_listeners.assert_not_called()
        coordinator.handle_local_reading(BusReading(BusAddress(Kind.LIGHT, 1), {"switchBinary": "on"}))
        coordinator.async_update_listeners.assert_called_once()


class LocalSafetyTest(unittest.IsolatedAsyncioTestCase):
    async def test_bus_send_applies_a_mapped_light(self) -> None:
        devices = {"a": light("a", "전등01", "on")}
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        client.set_light = AsyncMock(return_value=True)
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertTrue(await coordinator.bus_backup("a", "switchBinary", "off").send(0.0))
        self.assertEqual(client.set_light.await_args.args[:2], (1, False))

    async def test_superseded_bus_send_reports_not_applied(self) -> None:
        # 켜기가 버스에서 기다리는 사이 끄기가 왔다. 켜기는 반영되지 않았고 HA 에 켜짐으로 쓰면 안 된다.
        devices = {"a": light("a", "전등01", "off")}
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        on = coordinator.bus_backup("a", "switchBinary", "on")

        async def newer_command_arrives(number, value, is_current, since):
            coordinator.bus_backup("a", "switchBinary", "off")
            self.assertFalse(is_current())
            return False

        client.set_light = AsyncMock(side_effect=newer_command_arrives)
        self.assertFalse(await on.send(0.0))

    def heater_coordinator(self):
        heater = {
            "rootUuid": "h",
            "commaxDevice": "boiler",
            "subDevice": [
                {"subUuid": "h-mode", "sort": "thermostatMode", "type": "readWrite", "value": "heat"},
                {"subUuid": "h-set", "sort": "thermostatSetpoint", "type": "readWrite", "value": "22"},
            ],
        }
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        return make_coordinator({"h": heater}, cloud_ok=True, client=client, local_map={"h": 1}), client

    async def test_setpoint_does_not_supersede_an_off(self) -> None:
        # 끄기를 버스로 기다리는 사이 온도 명령이 왔다. 다른 하위 기기라 끄기는 그대로 유효하다.
        coordinator, client = self.heater_coordinator()
        off = coordinator.bus_backup("h", "thermostatMode", "off")

        async def setpoint_arrives(address, frame, target, is_current, since):
            coordinator.bus_backup("h", "thermostatSetpoint", "24")
            self.assertTrue(is_current())
            return False

        client.control = AsyncMock(side_effect=setpoint_arrives)
        self.assertFalse(await off.send(0.0))

    async def test_off_supersedes_a_pending_setpoint(self) -> None:
        coordinator, client = self.heater_coordinator()
        setpoint = coordinator.bus_backup("h", "thermostatSetpoint", "24")
        coordinator.bus_backup("h", "thermostatMode", "off")
        client.control = AsyncMock(side_effect=lambda address, frame, target, is_current, since: is_current())
        self.assertFalse(await setpoint.send(0.0))
        client.control.assert_not_awaited()

    def test_half_degree_setpoint_has_no_bus_backup(self) -> None:
        coordinator, _ = self.heater_coordinator()
        self.assertIsNone(coordinator.bus_backup("h", "thermostatSetpoint", "24.5"))

    async def test_no_bus_backup_without_control_or_mapping_but_still_supersedes(self) -> None:
        devices = {"a": light("a", "전등01", "off"), "b": light("b", "전등02", "off")}
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        client.set_light = AsyncMock(return_value=True)
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertIsNone(coordinator.bus_backup("b", "switchBinary", "on"))  # 맵핑 없음
        pending = coordinator.bus_backup("a", "switchBinary", "on")
        client.control_enabled = False
        self.assertIsNone(coordinator.bus_backup("a", "switchBinary", "off"))
        client.control_enabled = True
        # 버스로 못 보낸 끄기도 새 명령이라 기다리던 켜기를 낡게 만든다.
        self.assertFalse(await pending.send(0.0))
        client.set_light.assert_not_awaited()

    def test_no_bus_backup_when_disconnected_or_protected(self) -> None:
        devices = {"a": light("a", "전등01", "off")}
        client = Mock(control_enabled=True, connected=False, protected_on=frozenset({1}), fresh_reading=Mock(return_value=object()))
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertIsNone(coordinator.bus_backup("a", "switchBinary", "off"))  # 연결 끊김
        client.connected = True
        self.assertIsNone(coordinator.bus_backup("a", "switchBinary", "on"))  # 켜기 금지
        self.assertIsNotNone(coordinator.bus_backup("a", "switchBinary", "off"))

    def test_bus_value_from_before_a_command_does_not_hide_it(self) -> None:
        # 클라우드가 켰는데 월패드가 아직 다시 조회하지 않았다. 낡은 꺼짐이 켜짐을 가리면 안 된다.
        # 클라우드 사본은 예전 켜짐에 멈춰 있고 실제(버스)는 꺼짐이다.
        devices = {"a": light("a", "전등01", "on")}
        polled_again = [False]
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "off"})
        client.control_enabled = False
        client.reading_since = lambda address, since: polled_again[0] or None
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "off")

        self.assertIsNone(coordinator.bus_backup("a", "switchBinary", "on"))
        # 요청만으로는 버스 값을 가리지 않는다(거절될 수 있다).
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "off")
        update_subdevice_value(coordinator, "a", "a-sw", "on")  # 클라우드가 받아들였다
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "on")

        polled_again[0] = True  # 명령 뒤 월패드가 다시 조회했다
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "off")

    def test_old_value_polled_right_after_an_accepted_command_is_held_back(self) -> None:
        # 클라우드가 강풍을 받아들였지만 기기는 아직 약풍이다. 곧바로 받은 약풍이 보이면
        # 엔티티가 사용자의 "약풍으로 되돌리기" 를 이미 약풍이라며 건너뛴다.
        devices = {"a": light("a", "전등01", "off")}
        seen = [0.0]
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "off"})
        client.reading_since = lambda address, since: seen[0] > since or None
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        update_subdevice_value(coordinator, "a", "a-sw", "on")
        seen[0] = time.monotonic() + 1  # 명령 1초 뒤 월패드가 아직 꺼짐을 보고했다
        devices["a"]["subDevice"][0]["value"] = "off"  # 새로고침한 클라우드도 아직 예전 값이다
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "on")
        seen[0] = time.monotonic() + 16  # 기기가 바뀔 시간이 지나도 꺼짐이면 그게 실제 상태다
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "off")

    def test_accepted_off_drops_the_shown_values_of_earlier_commands(self) -> None:
        heater = {
            "rootUuid": "h",
            "nickname": "보일러01",
            "commaxDevice": "boiler",
            "rootDevice": "thermostat",
            "subDevice": [
                {"subUuid": "h-mode", "sort": "thermostatMode", "type": "readWrite", "value": "heat"},
                {"subUuid": "h-set", "sort": "thermostatSetpoint", "type": "readWrite", "value": "22"},
            ],
        }
        client = FakeClient({})
        client.fresh_reading = lambda address: BusReading(address, {"thermostatMode": "heat", "thermostatSetpoint": "22"})
        client.reading_since = lambda address, since: None
        coordinator = make_coordinator({"h": heater}, cloud_ok=True, client=client, local_map={"h": 1})
        update_subdevice_value(coordinator, "h", "h-set", "26")  # 수락됐지만 반영 안 됨
        heater["subDevice"][1]["value"] = "22"  # 새로고침한 클라우드는 아직 22
        self.assertEqual(coordinator.get_device_by_uuid("h")["subDevice"][1]["value"], "26")
        update_subdevice_value(coordinator, "h", "h-mode", "off")
        heater["subDevice"][1]["value"] = "22"
        self.assertEqual(coordinator.get_device_by_uuid("h")["subDevice"][1]["value"], "22")

    def test_no_bus_backup_without_a_recent_bus_value(self) -> None:
        devices = {"a": light("a", "전등01", "off")}
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=None))
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertIsNone(coordinator.bus_backup("a", "switchBinary", "off"))

    async def test_heat_then_setpoint_sends_both_after_a_cloud_accepted_heat(self) -> None:
        heater = {
            "rootUuid": "h",
            "nickname": "보일러01",
            "commaxDevice": "boiler",
            "rootDevice": "thermostat",
            "subDevice": [
                {"subUuid": "h-mode", "sort": "thermostatMode", "type": "readWrite", "value": "off"},
                {"subUuid": "h-set", "sort": "thermostatSetpoint", "type": "readWrite", "value": "22"},
                {"subUuid": "h-air", "sort": "airTemperature", "type": "read", "value": "20"},
            ],
        }
        # 켜기를 클라우드로 보내는 사이 월패드가 보일러를 다시 조회해 아직 꺼짐을 받았다.
        client = Mock(control_enabled=False)
        reading = BusReading(BusAddress(Kind.HEATER, 1), {"thermostatMode": "off", "thermostatSetpoint": "22"})
        polled = [0.0]
        client.fresh_reading = lambda address: reading
        client.reading_since = lambda address, since: reading if polled[0] > since else None
        coordinator = make_coordinator({"h": heater}, cloud_ok=True, client=client, local_map={"h": 1})
        coordinator.async_request_refresh = AsyncMock()

        async def cloud_accepts(device_data, **kwargs):
            polled[0] = time.monotonic()
            return True

        auth = Mock(send_device_command=AsyncMock(side_effect=cloud_accepts))
        entity = CommaxThermostat(coordinator, auth, heater)
        entity.async_write_ha_state = Mock()

        await entity.async_set_hvac_mode("heat")
        await entity.async_set_temperature(temperature=24)

        sent = [call.args[0]["subDevice"][0]["value"] for call in auth.send_device_command.await_args_list]
        self.assertEqual(sent, ["heat", "24"])

    async def test_entities_refresh_when_the_bus_value_shows_again_after_a_command(self) -> None:
        devices = {"a": light("a", "전등01", "off")}
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "off"})
        polled_again = [False]
        client.reading_since = lambda address, since: polled_again[0] or None
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        update_subdevice_value(coordinator, "a", "a-sw", "on")
        with patch("custom_components.commax_iot.FRESHNESS_CHECK_SECONDS", 0):
            watcher = asyncio.create_task(coordinator.async_watch_local_freshness())
            for _ in range(3):
                await asyncio.sleep(0)
            before = coordinator.async_update_listeners.call_count
            polled_again[0] = True  # 명령 뒤 월패드가 다시 조회했는데 값은 그대로 꺼짐이다
            for _ in range(3):
                await asyncio.sleep(0)
            watcher.cancel()
        self.assertGreater(coordinator.async_update_listeners.call_count, before)
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "off")

    def test_bus_confirmed_value_still_shows_over_a_stale_cloud_list(self) -> None:
        # 클라우드가 거절해 버스로 켰다. 확인한 버스 켜짐은 명령보다 먼저 받았어도 보여야 한다.
        devices = {"a": light("a", "전등01", "off")}
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "on"})
        client.reading_since = lambda address, since: None
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        update_subdevice_value(coordinator, "a", "a-sw", "on")
        devices["a"]["subDevice"][0]["value"] = "off"  # 다음 클라우드 목록이 예전 꺼짐을 돌려줬다
        self.assertEqual(coordinator.get_device_by_uuid("a")["subDevice"][0]["value"], "on")

    async def test_entities_refresh_when_a_command_lands_between_checks(self) -> None:
        # 점검 때 버스 꺼짐 → 켜기 수락(가려짐) → 다음 점검 때 다시 꺼짐. 값이 같아도 갱신해야 한다.
        devices = {"a": light("a", "전등01", "on")}
        client = FakeClient({BusAddress(Kind.LIGHT, 1): "off"})
        polled_again = [False]
        client.reading_since = lambda address, since: polled_again[0] or None
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        with patch("custom_components.commax_iot.FRESHNESS_CHECK_SECONDS", 0):
            watcher = asyncio.create_task(coordinator.async_watch_local_freshness())
            for _ in range(3):
                await asyncio.sleep(0)
            update_subdevice_value(coordinator, "a", "a-sw", "on")
            polled_again[0] = True
            before = coordinator.async_update_listeners.call_count
            for _ in range(3):
                await asyncio.sleep(0)
            watcher.cancel()
        self.assertGreater(coordinator.async_update_listeners.call_count, before)

    async def test_bus_backup_keeps_its_address_when_the_cloud_list_drops_the_device(self) -> None:
        devices = {"a": light("a", "전등01", "on")}
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        client.set_light = AsyncMock(return_value=True)
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        backup = coordinator.bus_backup("a", "switchBinary", "off")
        coordinator.data = {}
        self.assertTrue(await backup.send(0.0))
        self.assertEqual(client.set_light.await_args.args[:2], (1, False))

    async def test_command_after_control_off_still_supersedes(self) -> None:
        # 켜기가 버스에서 기다리는 사이 제어가 꺼지고 끄기 명령이 시작됐다. 켜기는 반영되지 않았다.
        devices = {"a": light("a", "전등01", "off")}
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        on = coordinator.bus_backup("a", "switchBinary", "on")

        async def control_turned_off_then_off_requested(number, value, is_current, since):
            client.control_enabled = False
            self.assertIsNone(coordinator.bus_backup("a", "switchBinary", "off"))
            return not is_current()

        client.set_light = AsyncMock(side_effect=control_turned_off_then_off_requested)
        self.assertFalse(await on.send(0.0))

    def test_bus_value_is_read_only_after_the_given_time(self) -> None:
        devices = {"a": light("a", "전등01", "off")}
        client = Mock()
        client.reading_since = lambda address, since: (
            BusReading(address, {"switchBinary": "on"}) if since < 10 else None
        )
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        backup = coordinator.bus_backup("a", "switchBinary", "off")
        self.assertEqual(backup.read(5), "on")
        self.assertIsNone(backup.read(10))

    async def test_options_change_stops_the_running_client_first(self) -> None:
        client = Mock(control_enabled=True, connected=True, protected_on=frozenset(), fresh_reading=Mock(return_value=object()))
        hass = Mock()
        hass.data = {"commax_iot": {"e": {"local_client": client}}}
        hass.config_entries.async_reload = AsyncMock()
        await _async_update_listener(hass, Mock(entry_id="e", options={"local_control": True}))
        self.assertFalse(client.control_enabled)
        hass.config_entries.async_reload.assert_awaited_once_with("e")

    def test_stale_settings_form_does_not_re_enable_control(self) -> None:
        flow = CommaxIoTOptionsFlow.__new__(CommaxIoTOptionsFlow)
        flow.config_entry = Mock(options={"local_control": False, "local_map": {"a": 1}})
        flow._control_shown = True  # 화면을 열 때는 켜져 있었고, 그사이 오동작 감지가 껐다
        flow.async_create_entry = Mock()
        flow._save_settings({"local_control": True, "update_interval": 5})
        flow.async_create_entry.assert_called_once_with(
            title="", data={"local_control": False, "local_map": {"a": 1}, "update_interval": 5}
        )

    async def test_anomaly_turns_control_off_in_options(self) -> None:
        coordinator = make_coordinator({}, cloud_ok=True)
        coordinator.hass = Mock()
        coordinator.entry = Mock(options={"local_control": True, "local_host": "h"})
        with patch("custom_components.commax_iot.persistent_notification") as notification:
            coordinator.handle_local_anomaly("조명 5번", LocalAnomalyError({"조명 3번": ("on", "off")}))
        coordinator.hass.config_entries.async_update_entry.assert_called_once_with(
            coordinator.entry, options={"local_control": False, "local_host": "h"}
        )
        notification.async_create.assert_called_once()

    def test_half_degree_setpoint_goes_to_cloud(self) -> None:
        heater = BusAddress(Kind.HEATER, 1)
        self.assertIsNone(_local_command(heater, "thermostatSetpoint", "24.5"))
        self.assertIsNotNone(_local_command(heater, "thermostatSetpoint", "24.0"))


class MappingInputTest(unittest.TestCase):
    FIELDS = {
        "거실 천장등 1": ("a", Kind.LIGHT),
        "거실 천장등 2": ("b", Kind.LIGHT),
        "주방 식탁등": ("c", Kind.LIGHT),
    }

    def test_builds_map_and_keeps_unmapped_as_zero(self) -> None:
        # 연결 안 함을 0으로 남겨야 다음에 기본 이름으로 다시 추정해 켜지 않는다.
        self.assertEqual(
            _build_local_map(self.FIELDS, {"거실 천장등 1": "1", "거실 천장등 2": "2", "주방 식탁등": "0"}),
            {"a": 1, "b": 2, "c": 0},
        )

    def test_rejects_duplicate_numbers(self) -> None:
        with self.assertRaises(LocalOptionError) as ctx:
            _build_local_map(self.FIELDS, {"거실 천장등 1": "5", "주방 식탁등": "5"})
        self.assertEqual(str(ctx.exception), "local_duplicate_number")

    def test_suggests_number_from_default_light_name(self) -> None:
        self.assertEqual(_suggest_number(light("a", "전등05", "off")), 5)
        self.assertEqual(_suggest_number(light("a", "전등 12", "off")), 12)
        self.assertIsNone(_suggest_number(light("a", "거실등", "off")))
        self.assertIsNone(_suggest_number({"commaxDevice": "boiler", "nickname": "전등01"}))


if __name__ == "__main__":
    unittest.main()
