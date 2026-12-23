"""Commax IoT 통합 구성요소"""
import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import BusBackup, CommaxApiError, CommaxAuthManager
from .const import (
    COMMAND_SETTLE_SECONDS,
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
    SERVICE_CALL_ELEVATOR,
)
from .device import CLOUD_KINDS, overlay_values
from .local import LocalAnomalyError, LocalBusClient, LocalControlError, address_label
from .rs485 import (
    BusAddress,
    BusReading,
    Kind,
    ProtectedDeviceError,
    fan_power_command,
    fan_speed_command,
    heater_power_command,
    heater_setpoint_command,
    light_command,
)

_LOGGER = logging.getLogger(__name__)

# 버스 값의 신선함이 바뀌었는지 보는 간격
FRESHNESS_CHECK_SECONDS = 5


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """통합 구성요소 설정"""
    hass.data.setdefault(DOMAIN, {})

    async def call_elevator(call: ServiceCall) -> None:
        clients = [data["local_client"] for data in hass.data[DOMAIN].values() if data["local_client"]]
        if len(clients) != 1:
            raise HomeAssistantError("엘리베이터를 부르려면 로컬 연결(RS485)을 쓰는 COMMAX 통합이 하나 있어야 합니다")
        try:
            await clients[0].call_elevator()
        except LocalControlError as err:
            raise HomeAssistantError(f"엘리베이터를 부르지 못했습니다: {err}") from err

    hass.services.async_register(DOMAIN, SERVICE_CALL_ELEVATOR, call_elevator)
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
    coordinator.entry = entry
    coordinator.local_map = {
        root_uuid: int(number)
        for root_uuid, number in entry.options.get(CONF_LOCAL_MAP, {}).items()
        if int(number)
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
    entry.async_create_background_task(
        hass, coordinator.async_watch_local_freshness(), f"{DOMAIN}_local_freshness"
    )
    return client


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """옵션 변경 시 통합을 재로드해 새 설정을 반영한다.

    재로드가 끝나기 전에 예약된 버스 전송이 옛 설정으로 나가지 않게, 제어 허용과 켜기 금지는
    돌고 있는 연결에 먼저 반영한다.
    """
    client = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get("local_client")
    if client is not None:
        # 연결, 맵핑, 보호 목록 중 무엇이 바뀌었든 옛 연결로는 더 보내지 않는다. 새 연결이 새 설정으로 켠다.
        client.control_enabled = False
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """설정 항목 언로드"""
    client = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get("local_client")
    if client is not None:
        client.control_enabled = False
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
        self.entry: ConfigEntry | None = None
        # (기기, 하위 기기 종류)마다 마지막 명령 번호. 늦게 끝난 이전 명령이 클라우드로 넘어가지 않게 한다.
        self._local_sequence: dict[tuple[str, str], int] = {}
        # 하위 기기마다 HA 명령이 마지막으로 받아들여진 시각(time.monotonic)
        self._commanded_at: dict[tuple[str, str], tuple[float, str]] = {}
        # 마지막 점검 때 엔티티에 보이던 버스 값
        self._shown: dict[str, tuple] = {}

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
        """UUID로 디바이스 조회. 버스에서 최근에 받은 값이 있으면 그 값을 덮어쓴다.

        HA 에서 명령을 보낸 하위 기기는 그 뒤에 받은 버스 값만 덮어쓴다. 클라우드가 먼저
        바꿨으면 그 전 버스 값은 낡아서, 덮어쓰면 다음 명령(온도·풍량)을 잘못 건너뛴다.
        """
        device = (self.data or {}).get(root_uuid)
        values = self._bus_values(root_uuid) if device else {}
        return overlay_values(device, values) if values else device

    def _bus_values(self, root_uuid: str) -> dict[str, str]:
        """클라우드 값 위에 덮을 버스 값. 버스 값은 실제 기기 상태라 그대로 보여준다."""
        reading = self._local_reading(root_uuid)
        return dict(reading.values) if reading else {}

    def recent_command(self, root_uuid: str, sort: str | None) -> str | None:
        """이 하위 기기에 방금(COMMAND_SETTLE_SECONDS 안) 받아들여진 명령 값. 없으면 None.

        표시에는 쓰지 않는다. 엔티티가 "이미 그 값" 이라며 다음 명령을 건너뛸지 판단할 때만 쓴다.
        기기가 바뀌기 전의 버스 값이나 낡은 클라우드 값 때문에 사용자의 다음 명령을 버리지 않으려는 것이다.
        """
        commanded = self._commanded_at.get((root_uuid, sort)) if sort else None
        if commanded is None or time.monotonic() - commanded[0] > COMMAND_SETTLE_SECONDS:
            return None
        return commanded[1]

    def mark_commanded(self, root_uuid: str, sort: str | None, value: str) -> None:
        """클라우드나 버스가 이 하위 기기 명령을 받아들였다 (recent_command 참고)."""
        if sort:
            if value == "off":
                # 끄기는 그 기기의 이전 명령(풍량·온도) 재시도를 취소한다. 그 값을 계속 믿으면 다시 켤 때
                # 이미 그 값이라며 건너뛴다.
                for key in [k for k in self._commanded_at if k[0] == root_uuid]:
                    del self._commanded_at[key]
            self._commanded_at[(root_uuid, sort)] = (time.monotonic(), value)

    def device_available(self, root_uuid: str) -> bool:
        """클라우드 갱신이 성공했거나 버스 값이 신선하면 사용 가능하다."""
        if self.last_update_success:
            return True
        return self._local_reading(root_uuid) is not None

    def _local_reading(self, root_uuid: str) -> BusReading | None:
        address = self._local_address(root_uuid)
        if address is None or self.local_client is None:
            return None
        return self.local_client.fresh_reading(address)

    def _local_address(self, root_uuid: str) -> BusAddress | None:
        device = (self.data or {}).get(root_uuid)
        number = self.local_map.get(root_uuid)
        kind = CLOUD_KINDS.get(device.get("commaxDevice")) if device else None
        if not number or kind is None:
            return None
        return BusAddress(kind, number)

    @callback
    def handle_local_reading(self, reading: BusReading) -> None:
        """맵핑된 기기의 버스 값이 바뀌면 엔티티를 바로 갱신한다."""
        if any(self._local_address(root_uuid) == reading.address for root_uuid in self.local_map):
            self.async_update_listeners()

    async def async_watch_local_freshness(self) -> None:
        """엔티티에 보이는 버스 값이 바뀌면 엔티티를 갱신한다.

        버스 값이 같은 채로 신선함이 바뀌거나, 명령 뒤 처음으로 버스 값을 다시 덮게 되면
        handle_local_reading 이 불리지 않아서 따로 본다.
        """
        while True:
            await asyncio.sleep(FRESHNESS_CHECK_SECONDS)
            now = {root_uuid: tuple(sorted(self._bus_values(root_uuid).items())) for root_uuid in self.local_map}
            if now != self._shown:
                self._shown = now
                self.async_update_listeners()

    def bus_backup(self, root_uuid: str, sort: str, value: str) -> BusBackup | None:
        """명령 하나를 시작한다. 클라우드가 처리하지 못하면 쓸 버스 백업을 돌려준다.

        같은 기기의 이전 명령이 아직 버스로 갈 차례를 기다리고 있으면, 이 명령이 그 명령을
        낡게 만든다. 끄기는 그 기기의 모든 하위 기기 명령을 낡게 만든다.

        버스로 보낼 수 없으면(연결·제어·맵핑이 없거나 버스로 못 보내는 값) None. 그러면 클라우드
        경로만 예전처럼 동작한다. 주소와 프레임은 지금 정해 둔다. 확인하는 사이 기기가 클라우드
        목록에서 빠져도 버스로는 보낼 수 있어야 해서다.
        """
        turning_off = value == "off"
        for key in [k for k in self._local_sequence if k[0] == root_uuid and turning_off] + [(root_uuid, sort)]:
            self._local_sequence[key] = self._local_sequence.get(key, 0) + 1
        sequence = self._local_sequence[(root_uuid, sort)]

        client = self.local_client
        address = self._local_address(root_uuid)
        if client is None or not client.control_enabled or not client.connected or address is None:
            return None
        if client.fresh_reading(address) is None:
            # 최근 상태가 없으면 송신기가 보내지 않는다. 백업 없이 클라우드 동작을 그대로 따른다.
            return None
        is_light = address.kind is Kind.LIGHT and sort == "switchBinary"
        try:
            if is_light:
                # 켜기 금지 조명이면 여기서 ProtectedDeviceError(ValueError) 가 난다.
                light_command(address.number, value == "on", client.protected_on)
                command = None
            else:
                command = _local_command(address, sort, value)
                if command is None:
                    return None
        except ValueError as err:
            _LOGGER.info("버스로 보낼 수 없는 명령입니다: %s", err)
            return None

        def current() -> bool:
            return self._local_sequence.get((root_uuid, sort)) == sequence

        def read(since: float) -> str | None:
            reading = client.reading_since(address, since)
            return reading.values.get(sort) if reading else None

        async def send(since: float) -> bool:
            # 기다리는 사이 다시 불러온 설정에서 이 연결은 멈췄을 수 있다.
            if self.local_client is not client or not client.control_enabled or not current():
                return False
            if not client.connected:
                return False
            try:
                if is_light:
                    # 조명 프레임은 켜기 금지 목록을 아는 set_light 가 만든다.
                    applied = await client.set_light(address.number, value == "on", current, since)
                else:
                    applied = await client.control(address, *command, current, since)
            except (LocalControlError, ProtectedDeviceError, ValueError) as err:
                _LOGGER.info("버스로 보내지 못했습니다: %s", err)
                applied = False
            except LocalAnomalyError as err:
                self.handle_local_anomaly(address_label(address), err)
                applied = False
            if not current():
                # 더 새 명령이 대신한다. 반영 안 됨으로 끝내 HA 표시를 덮어쓰지 않는다.
                _LOGGER.info("같은 기기에 새 명령이 와서 이전 명령은 더 보내지 않습니다")
                return False
            if applied:
                self.async_update_listeners()
            return applied

        return BusBackup(send=send, read=read)

    @callback
    def handle_local_anomaly(self, label: str, err: LocalAnomalyError) -> None:
        """버스 명령 중 다른 기기가 바뀌었다. 로컬 제어는 이미 꺼졌다.

        옵션에도 꺼짐을 저장해서 재시작해도 사용자가 다시 켜기 전에는 켜지지 않게 하고, 알린다.
        """
        if self.entry is not None and self.entry.options.get(CONF_LOCAL_CONTROL):
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_LOCAL_CONTROL: False}
            )
        changed = ", ".join(f"{name} {old}→{new}" for name, (old, new) in sorted(err.changed.items()))
        persistent_notification.async_create(
            self.hass,
            f"{label}을(를) 버스로 제어하는 동안 다른 기기가 바뀌었습니다 ({changed}). "
            "오동작일 수 있어 로컬 제어를 껐습니다. 월패드나 벽 스위치를 직접 조작한 것이 아니라면 "
            "통합 옵션에서 로컬 제어를 다시 켜기 전에 원인을 확인하세요.",
            title="COMMAX 로컬 제어 중지",
            notification_id=f"{DOMAIN}_local_anomaly",
        )


def _local_command(address: BusAddress, sort: str, value: str) -> tuple[bytes, dict[str, str]] | None:
    """난방·환기 하위 기기 값 하나를 (버스 프레임, 반영됐을 때 보일 값) 으로 바꾼다. 못 하면 None."""
    number = address.number
    if address.kind is Kind.HEATER and sort == "thermostatMode" and value in ("heat", "off"):
        return heater_power_command(number, value == "heat"), {sort: value}
    if address.kind is Kind.HEATER and sort == "thermostatSetpoint":
        # 버스는 1도 단위다. 24.5도 같은 값은 클라우드로 보낸다.
        if not float(value).is_integer():
            return None
        celsius = int(float(value))
        return heater_setpoint_command(number, celsius), {sort: str(celsius)}
    if address.kind is Kind.FAN and sort == "switchBinary" and value in ("on", "off"):
        return fan_power_command(number, value == "on"), {sort: value}
    if address.kind is Kind.FAN and sort == "fanSpeed":
        return fan_speed_command(number, value), {sort: value}
    return None
