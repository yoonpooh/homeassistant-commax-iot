"""버스 값이 클라우드 값을 덮어쓰는지와 맵핑 입력 검증."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tests.ha_stubs import install_homeassistant_stubs

install_homeassistant_stubs()

from custom_components.commax_iot import CommaxDataUpdateCoordinator, _local_command
from custom_components.commax_iot import _async_update_listener
from custom_components.commax_iot.auth import CommaxAuthManager
from custom_components.commax_iot.config_flow import CommaxIoTOptionsFlow
from custom_components.commax_iot.local import LocalAnomalyError
from custom_components.commax_iot.config_flow import (
    LocalOptionError,
    _build_local_map,
    _suggest_number,
)
from custom_components.commax_iot.device import overlay_values
from custom_components.commax_iot.rs485 import BusAddress, BusReading, Kind
from custom_components.commax_iot.switch import CommaxSwitch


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
    async def test_bus_command_cancels_pending_cloud_retries(self) -> None:
        devices = {"a": light("a", "전등01", "on")}
        client = Mock(control_enabled=True)
        client.set_light = AsyncMock(return_value=True)
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})
        self.assertTrue(await coordinator.async_set_local("a", "switchBinary", "off"))
        coordinator.auth_manager.cancel_pending.assert_called_once_with("a", "a-sw", turning_off=True)

    async def test_superseded_command_does_not_fall_back_to_cloud(self) -> None:
        # 켜기가 버스에서 실패하는 사이 끄기가 왔다. 켜기를 클라우드로 보내면 끄기를 되돌린다.
        devices = {"a": light("a", "전등01", "off")}
        client = Mock(control_enabled=True)
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})

        async def newer_command_arrives(number, on, is_current):
            coordinator._local_sequence[("a", "switchBinary")] += 1
            return False

        client.set_light = AsyncMock(side_effect=newer_command_arrives)
        self.assertTrue(await coordinator.async_set_local("a", "switchBinary", "on"))

    def heater_coordinator(self):
        heater = {
            "rootUuid": "h",
            "commaxDevice": "boiler",
            "subDevice": [
                {"subUuid": "h-mode", "sort": "thermostatMode", "type": "readWrite", "value": "heat"},
                {"subUuid": "h-set", "sort": "thermostatSetpoint", "type": "readWrite", "value": "22"},
            ],
        }
        client = Mock(control_enabled=True)
        return make_coordinator({"h": heater}, cloud_ok=True, client=client, local_map={"h": 1}), client

    async def test_setpoint_does_not_swallow_a_failing_off(self) -> None:
        # 끄기를 버스로 기다리는 사이 온도 명령이 왔다. 다른 하위 기기라 끄기는 클라우드로 가야 한다.
        coordinator, client = self.heater_coordinator()

        async def setpoint_arrives(address, frame, target, is_current):
            coordinator._local_sequence[("h", "thermostatSetpoint")] = 1
            return False

        client.control = AsyncMock(side_effect=setpoint_arrives)
        self.assertFalse(await coordinator.async_set_local("h", "thermostatMode", "off"))

    async def test_cloud_bound_half_degree_supersedes_pending_bus_setpoint(self) -> None:
        # 24도를 버스로 기다리는 사이 24.5도가 클라우드로 갔다. 24도가 실패해도 클라우드로 보내면 안 된다.
        coordinator, client = self.heater_coordinator()

        async def half_degree_arrives(address, frame, target, is_current):
            self.assertFalse(await coordinator.async_set_local("h", "thermostatSetpoint", "24.5"))
            return False

        client.control = AsyncMock(side_effect=half_degree_arrives)
        self.assertTrue(await coordinator.async_set_local("h", "thermostatSetpoint", "24"))

    async def test_cloud_bound_setpoint_keeps_other_cloud_retries(self) -> None:
        heater = {
            "rootUuid": "h",
            "commaxDevice": "boiler",
            "subDevice": [{"subUuid": "h-set", "sort": "thermostatSetpoint", "type": "readWrite", "value": "24"}],
        }
        client = Mock(control_enabled=True)
        coordinator = make_coordinator({"h": heater}, cloud_ok=True, client=client, local_map={"h": 1})
        self.assertFalse(await coordinator.async_set_local("h", "thermostatSetpoint", "24.5"))
        coordinator.auth_manager.cancel_pending.assert_not_called()

    def test_cancel_pending_only_replaces_the_same_subdevice(self) -> None:
        manager = CommaxAuthManager.__new__(CommaxAuthManager)
        mode, setpoint = ("h", ("h-mode",)), ("h", ("h-set",))
        mode_token, setpoint_token = object(), object()
        manager._latest_command = {mode: mode_token, setpoint: setpoint_token}
        manager._verify_tasks = {}
        manager._replaced_by_bus = set()
        manager._waiting = {mode_token: mode, setpoint_token: setpoint}
        manager.cancel_pending("h", "h-set", turning_off=False)
        self.assertIs(manager._latest_command[mode], mode_token)
        self.assertEqual(manager._replaced_by_bus, {setpoint_token})
        manager.cancel_pending("h", "h-set", turning_off=True)
        self.assertEqual(manager._replaced_by_bus, {setpoint_token, mode_token})

    async def test_cloud_request_replaced_by_bus_stays_dropped(self) -> None:
        # 23.5도 클라우드 요청이 잠금을 기다리는 사이 버스로 24도를 보냈고, 이어서 클라우드 끄기가 왔다.
        # 끄기가 표시를 덮어써도 23.5도는 나가면 안 된다.
        manager = CommaxAuthManager.__new__(CommaxAuthManager)
        manager._latest_command, manager._verify_tasks, manager._replaced_by_bus = {}, {}, set()
        manager._waiting = {}
        manager._command_lock = asyncio.Lock()
        manager._closed = False
        posted = []

        async def post(data):
            posted.append(data["subDevice"][0]["value"])
            return False

        manager._post_command = post

        def command(sub_uuid, value):
            return {"rootUuid": "h", "subDevice": [{"subUuid": sub_uuid, "value": value}]}

        await manager._command_lock.acquire()
        setpoint = asyncio.create_task(manager.send_device_command(command("h-set", "23.5")))
        await asyncio.sleep(0)
        manager.cancel_pending("h", "h-set", turning_off=False)
        off = asyncio.create_task(manager.send_device_command(command("h-mode", "off")))
        await asyncio.sleep(0)
        manager._command_lock.release()
        await asyncio.gather(setpoint, off)
        self.assertEqual(posted, ["off"])
        self.assertEqual((manager._replaced_by_bus, manager._waiting), (set(), {}))

    async def test_every_waiting_request_is_replaced_and_cleaned_up(self) -> None:
        # 같은 하위 기기 요청 둘(23.5, 24.5)이 기다리는 중 버스가 25도를 보냈다. 둘 다 나가면 안 된다.
        manager = CommaxAuthManager.__new__(CommaxAuthManager)
        manager._latest_command, manager._verify_tasks, manager._replaced_by_bus = {}, {}, set()
        manager._waiting = {}
        manager._command_lock = asyncio.Lock()
        manager._closed = False
        posted = []

        async def post(data):
            posted.append(data["subDevice"][0]["value"])
            return False

        manager._post_command = post
        command = lambda value: {"rootUuid": "h", "subDevice": [{"subUuid": "h-set", "value": value}]}
        await manager._command_lock.acquire()
        first = asyncio.create_task(manager.send_device_command(command("23.5")))
        second = asyncio.create_task(manager.send_device_command(command("24.5")))
        cancelled = asyncio.create_task(manager.send_device_command(command("22.5")))
        await asyncio.sleep(0)
        manager.cancel_pending("h", "h-set", turning_off=False)
        cancelled.cancel()
        manager._command_lock.release()
        await asyncio.gather(first, second, cancelled, return_exceptions=True)
        self.assertEqual(posted, [])
        self.assertEqual((manager._replaced_by_bus, manager._waiting), (set(), {}))

    async def test_command_after_control_off_still_supersedes(self) -> None:
        # 켜기가 버스에서 기다리는 사이 제어가 꺼지고 끄기가 클라우드로 갔다. 켜기는 클라우드로 가면 안 된다.
        devices = {"a": light("a", "전등01", "off")}
        client = Mock(control_enabled=True)
        coordinator = make_coordinator(devices, cloud_ok=True, client=client, local_map={"a": 1})

        async def control_turned_off_then_off_requested(number, on, is_current):
            client.control_enabled = False
            self.assertFalse(await coordinator.async_set_local("a", "switchBinary", "off"))
            return False

        client.set_light = AsyncMock(side_effect=control_turned_off_then_off_requested)
        self.assertTrue(await coordinator.async_set_local("a", "switchBinary", "on"))

    async def test_options_change_stops_the_running_client_first(self) -> None:
        client = Mock(control_enabled=True)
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
