"""Commax IoT 통합 구성요소"""
import logging
from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import CommaxApiError, CommaxAuthManager
from .const import (
    CONF_LOCAL_CONTROL,
    CONF_LOCAL_HOST,
    CONF_LOCAL_MAP,
    CONF_LOCAL_PORT,
    CONF_LOCAL_PROTECTED_ON,
    CONF_LOCAL_TRANSPORT,
    CONF_MOBILE_UUID,
    CONF_RESOURCE_NO,
    CONF_UPDATE_INTERVAL,
    CONF_USER_ID,
    CONF_USER_PASS,
    DEFAULT_LOCAL_PORT,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    LOCAL_TRANSPORT_TCP,
    PLATFORMS,
)
from .device import CLOUD_KINDS, overlay_values
from .local import LocalAnomalyError, LocalBusClient, LocalControlError
from .rs485 import BusAddress, BusReading, Kind, ProtectedDeviceError

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """통합 구성요소 설정"""
    hass.data.setdefault(DOMAIN, {})
    return True


def _get_update_interval(entry: ConfigEntry) -> int:
    """설정/옵션에서 업데이트 주기를 가져온다."""
    return int(
        entry.options.get(
            CONF_UPDATE_INTERVAL,
            entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
        )
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """설정 항목에서 통합 구성요소 설정"""
    session = async_get_clientsession(hass)

    auth_manager = CommaxAuthManager(
        mobile_uuid=entry.data[CONF_MOBILE_UUID],
        user_id=entry.data[CONF_USER_ID],
        user_pass=entry.data[CONF_USER_PASS],
        session=session,
        resource_no=entry.data[CONF_RESOURCE_NO],
    )

    coordinator = CommaxDataUpdateCoordinator(
        hass,
        auth_manager,
        update_interval=_get_update_interval(entry),
    )
    coordinator.local_map = {
        root_uuid: int(number) for root_uuid, number in entry.options.get(CONF_LOCAL_MAP, {}).items()
    }
    coordinator.local_client = _start_local_client(hass, entry, coordinator)

    # 마지막으로 받은 클라우드 기기 목록. 클라우드가 죽은 채로 재시작해도 엔티티를 만들 수 있게 한다.
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.devices")
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        cached = await store.async_load()
        if not cached:
            raise
        _LOGGER.warning("Commax 클라우드에 연결할 수 없어 마지막으로 받은 기기 목록으로 시작합니다")
        coordinator.async_set_updated_data(cached)
        coordinator.last_update_success = False
    else:
        await store.async_save(coordinator.data)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "auth_manager": auth_manager,
        "local_client": coordinator.local_client,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


def _start_local_client(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: "CommaxDataUpdateCoordinator"
) -> LocalBusClient | None:
    """옵션에 RS485 로컬 연결이 있으면 버스 수신을 시작한다. 언로드 때 함께 멈춘다."""
    if entry.options.get(CONF_LOCAL_TRANSPORT) != LOCAL_TRANSPORT_TCP:
        return None
    client = LocalBusClient(
        entry.options[CONF_LOCAL_HOST],
        entry.options.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT),
        on_reading=coordinator.handle_local_reading,
    )
    client.control_enabled = bool(entry.options.get(CONF_LOCAL_CONTROL, False))
    client.on_anomaly = coordinator.handle_local_anomaly
    client.protected_on = frozenset(int(n) for n in entry.options.get(CONF_LOCAL_PROTECTED_ON, []))
    entry.async_create_background_task(hass, client.run(), f"{DOMAIN}_local_bus")
    return client


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """옵션 변경 시 통합을 재로드해 새 설정을 반영한다."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """설정 항목 언로드"""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)["auth_manager"].close()

    return unload_ok


class CommaxDataUpdateCoordinator(DataUpdateCoordinator):
    """Commax IoT 데이터 업데이트 코디네이터"""

    def __init__(self, hass: HomeAssistant, auth_manager: CommaxAuthManager, update_interval: int):
        """코디네이터 초기화"""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_interval),
        )
        self.auth_manager = auth_manager
        self.local_client: LocalBusClient | None = None
        self.local_map: dict[str, int] = {}

    async def _async_update_data(self):
        """데이터 업데이트"""
        try:
            devices = await self.auth_manager.get_device_list()
        except CommaxApiError as err:
            raise UpdateFailed(f"Commax API 오류: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"데이터 업데이트 실패: {err}") from err
        return {device["rootUuid"]: device for device in devices if device.get("rootUuid")}

    def get_device_by_uuid(self, root_uuid: str):
        """UUID로 디바이스 조회. 버스에서 최근에 받은 값이 있으면 그 값을 덮어쓴다."""
        device = (self.data or {}).get(root_uuid)
        reading = self._local_reading(root_uuid, device)
        return overlay_values(device, reading.values) if reading else device

    def device_available(self, root_uuid: str) -> bool:
        """클라우드 갱신이 성공했거나 버스 값이 신선하면 사용 가능하다."""
        if self.last_update_success:
            return True
        return self._local_reading(root_uuid, (self.data or {}).get(root_uuid)) is not None

    def _local_reading(self, root_uuid: str, device: dict | None) -> BusReading | None:
        if device is None or self.local_client is None:
            return None
        number = self.local_map.get(root_uuid)
        kind = CLOUD_KINDS.get(device.get("commaxDevice"))
        if not number or kind is None:
            return None
        return self.local_client.fresh_reading(BusAddress(kind, number))

    @callback
    def handle_local_reading(self, reading: BusReading) -> None:
        """맵핑된 기기의 버스 값이 바뀌면 엔티티를 바로 갱신한다."""
        if reading.address.number in self.local_map.values():
            self.async_update_listeners()

    async def async_set_local(self, root_uuid: str, value: str) -> bool:
        """맵핑된 조명을 버스로 제어한다. 버스로 처리하지 못하면 False 를 돌려 클라우드로 보내게 한다."""
        client = self.local_client
        device = (self.data or {}).get(root_uuid)
        number = self.local_map.get(root_uuid)
        if (
            client is None
            or not client.control_enabled
            or not number
            or device is None
            or CLOUD_KINDS.get(device.get("commaxDevice")) is not Kind.LIGHT
        ):
            return False
        try:
            applied = await client.set_light(number, value == "on")
        except (LocalControlError, ProtectedDeviceError) as err:
            _LOGGER.info("버스로 처리하지 않고 클라우드로 보냅니다: %s", err)
            return False
        except LocalAnomalyError as err:
            self.handle_local_anomaly(number, err)
            return False
        if applied:
            self.async_update_listeners()
        return applied

    @callback
    def handle_local_anomaly(self, number: int, err: LocalAnomalyError) -> None:
        """버스 명령 중 다른 조명이 바뀌었다. 로컬 제어는 이미 꺼졌고 사용자에게 알린다."""
        changed = ", ".join(f"{n}번 {old}→{new}" for n, (old, new) in sorted(err.changed.items()))
        persistent_notification.async_create(
            self.hass,
            f"{number}번 조명을 버스로 제어하는 동안 다른 조명이 바뀌었습니다 ({changed}). "
            "오동작일 수 있어 로컬 제어를 껐습니다. 벽 스위치를 누른 것이 아니라면 "
            "통합 옵션에서 로컬 제어를 다시 켜기 전에 원인을 확인하세요.",
            title="COMMAX 로컬 제어 중지",
            notification_id=f"{DOMAIN}_local_anomaly",
        )
