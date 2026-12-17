"""Commax IoT 설정 흐름"""
import logging
import re
import time
import uuid

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .auth import CommaxApiError, CommaxAuthManager, CommaxAuthenticationError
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
    LOCAL_TRANSPORT_NONE,
    LOCAL_TRANSPORT_TCP,
    NAME,
)
from .device import CLOUD_KINDS
from .local import KIND_LABELS, address_label, probe
from .rs485 import READABLE_KINDS, BusAddress, Kind

_LOGGER = logging.getLogger(__name__)

MIN_UPDATE_INTERVAL = 1
MAX_UPDATE_INTERVAL = 3600


def _validate_update_interval(value) -> int:
    """업데이트 간격을 검증하고 정수로 반환."""
    interval = int(value)
    if interval < MIN_UPDATE_INTERVAL or interval > MAX_UPDATE_INTERVAL:
        raise ValueError
    return interval


class LocalOptionError(ValueError):
    """로컬 연결 입력 오류. 인자는 설정 화면 오류 키다."""


def _validate_local_options(user_input: dict) -> dict:
    """로컬 연결 입력을 검증해 저장할 옵션으로 바꾼다."""
    transport = user_input.get(CONF_LOCAL_TRANSPORT, LOCAL_TRANSPORT_NONE)
    if transport == LOCAL_TRANSPORT_NONE:
        return {CONF_LOCAL_TRANSPORT: LOCAL_TRANSPORT_NONE, CONF_LOCAL_CONTROL: False}
    if transport != LOCAL_TRANSPORT_TCP:
        raise LocalOptionError("local_invalid_transport")
    host = str(user_input.get(CONF_LOCAL_HOST) or "").strip()
    if not host:
        raise LocalOptionError("local_host_required")
    try:
        port = int(user_input.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT))
    except (TypeError, ValueError) as err:
        raise LocalOptionError("local_invalid_port") from err
    if not 1 <= port <= 65535:
        raise LocalOptionError("local_invalid_port")
    return {
        CONF_LOCAL_TRANSPORT: LOCAL_TRANSPORT_TCP,
        CONF_LOCAL_HOST: host,
        CONF_LOCAL_PORT: port,
        CONF_LOCAL_CONTROL: bool(user_input.get(CONF_LOCAL_CONTROL, False)),
        CONF_LOCAL_PROTECTED_ON: _parse_protected(user_input.get(CONF_LOCAL_PROTECTED_ON, "")),
    }


def _parse_protected(text) -> list[int]:
    """'6, 8' 같은 입력을 조명 번호 목록으로 바꾼다."""
    numbers = set()
    for part in re.split(r"[\s,]+", str(text or "").strip()):
        if not part:
            continue
        if not part.isdigit() or not 1 <= int(part) <= 15:
            raise LocalOptionError("local_invalid_protected")
        numbers.add(int(part))
    return sorted(numbers)


def _describe_discovered(discovered: dict) -> str:
    """찾은 기기를 사람이 읽을 한 줄씩으로 만든다."""
    lines = [
        f"{KIND_LABELS[kind]}: {', '.join(str(n) for n in numbers)}번"
        for kind, numbers in sorted(discovered.items(), key=lambda item: list(Kind).index(item[0]))
    ]
    return "\n".join(lines) or "응답한 기기가 없습니다."


class CommaxIoTConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Commax IoT 설정 흐름 핸들러"""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        """옵션 플로우 핸들러 반환."""
        return CommaxIoTOptionsFlow(config_entry)

    async def async_step_user(self, user_input=None):
        """사용자 입력 단계 처리"""
        errors = {}

        if user_input is not None:
            try:
                try:
                    update_interval = _validate_update_interval(
                        user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
                    )
                except (TypeError, ValueError):
                    errors["base"] = "invalid_interval"
                else:
                    # 중복 확인
                    await self.async_set_unique_id(user_input[CONF_USER_ID])
                    self._abort_if_unique_id_configured()

                    # mobileUuid 자동 생성
                    mobile_uuid = str(uuid.uuid4()).upper()

                    # 인증 테스트
                    session = async_get_clientsession(self.hass)
                    auth_manager = CommaxAuthManager(
                        mobile_uuid=mobile_uuid,
                        user_id=user_input[CONF_USER_ID],
                        user_pass=user_input[CONF_USER_PASS],
                        session=session,
                    )

                    try:
                        # 리소스 번호 자동 획득
                        resource_no = await auth_manager.get_resource_no()
                        if not resource_no:
                            _LOGGER.warning("리소스 번호를 찾을 수 없습니다")
                            errors["base"] = "no_resource"
                        else:
                            # 리소스 번호 설정 후 디바이스 목록 조회
                            auth_manager.set_resource_no(resource_no)
                            devices = await auth_manager.get_device_list()
                            if not devices:
                                _LOGGER.warning(
                                    "리소스에 등록된 디바이스가 없습니다 - resource_no: %s",
                                    resource_no,
                                )
                                errors["base"] = "no_devices"
                            else:
                                # 자동 생성/획득된 값들을 data에 추가
                                entry_data = {
                                    **user_input,
                                    CONF_UPDATE_INTERVAL: update_interval,
                                    CONF_MOBILE_UUID: mobile_uuid,
                                    CONF_RESOURCE_NO: resource_no,
                                }
                                return self.async_create_entry(
                                    title=user_input.get(CONF_NAME, NAME),
                                    data=entry_data,
                                )
                    except CommaxAuthenticationError:
                        _LOGGER.warning(
                            "Commax 인증에 실패했습니다 - 사용자 ID: %s",
                            user_input[CONF_USER_ID],
                        )
                        errors["base"] = "auth"
                    except CommaxApiError as err:
                        _LOGGER.warning("Commax API 통신 중 오류가 발생했습니다: %s", err)
                        errors["base"] = "cannot_connect"

            except Exception:
                _LOGGER.exception("설정 중 예상치 못한 오류 발생")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_NAME, default=NAME): str,
                    vol.Required(CONF_USER_ID): str,
                    vol.Required(CONF_USER_PASS): str,
                    vol.Optional(CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL): int,
                }
            ),
            errors=errors,
        )


NOT_MAPPED = "0"
# 클라우드 기본 이름(예: 전등05, 보일러02, 환기01)
_DEFAULT_NICKNAMES = {
    Kind.LIGHT: re.compile(r"^전등\s*0*(\d+)$"),
    Kind.HEATER: re.compile(r"^보일러\s*0*(\d+)$"),
    Kind.FAN: re.compile(r"^환기\s*0*(\d+)$"),
}
# 종류별 엔티티 도메인과 unique_id 꼬리
_ENTITY_IDS = {
    Kind.LIGHT: ("switch", "switch"),
    Kind.HEATER: ("climate", "climate"),
    Kind.FAN: ("fan", "fan"),
}


def _suggest_number(device: dict) -> int | None:
    """클라우드 기본 이름에 번호가 있으면 그 번호를 제안한다."""
    pattern = _DEFAULT_NICKNAMES.get(CLOUD_KINDS.get(device.get("commaxDevice")))
    match = pattern.match(str(device.get("nickname") or "").strip()) if pattern else None
    return int(match.group(1)) if match else None


def _state_label(values) -> str:
    """버스 값을 맵핑 화면에 보일 짧은 말로 바꾼다. 예: 켜짐, 난방 26도."""
    if "thermostatMode" in values:
        mode = "난방" if values["thermostatMode"] == "heat" else "꺼짐"
        return f"{mode} {values.get('thermostatSetpoint', '?')}도"
    if values.get("switchBinary") == "on":
        speed = {"low": " 약", "medium": " 중", "high": " 강"}.get(values.get("fanSpeed"), "")
        return f"켜짐{speed}"
    return "꺼짐"


def _build_local_map(fields: dict, user_input: dict) -> dict:
    """맵핑 화면 입력을 {rootUuid: 번호} 로 바꾼다. 같은 번호를 두 기기에 줄 수 없다."""
    local_map: dict[str, int] = {}
    used: dict[tuple, str] = {}
    for key, (root_uuid, kind) in fields.items():
        number = int(user_input.get(key, NOT_MAPPED))
        # 연결 안 함도 0으로 저장한다. 그래야 다음에 기본 이름으로 다시 추정하지 않는다.
        local_map[root_uuid] = number
        if not number:
            continue
        if (kind, number) in used:
            raise LocalOptionError("local_duplicate_number")
        used[(kind, number)] = root_uuid
    return local_map


def _seconds_ago(now: float, then: float) -> str:
    return f"{int(now - then)}초 전"


class CommaxIoTOptionsFlow(config_entries.OptionsFlowWithConfigEntry):
    """Commax IoT 옵션 설정 흐름."""

    def __init__(self, config_entry) -> None:
        super().__init__(config_entry)
        self._pending_options: dict = {}
        self._discovered_text = ""
        # 설정 화면을 보여줄 때 로컬 제어가 켜져 있었는지
        self._control_shown = False

    async def async_step_init(self, user_input=None):
        """옵션 메뉴."""
        return self.async_show_menu(step_id="init", menu_options=["settings", "local_map"])

    async def async_step_settings(self, user_input=None):
        """업데이트 간격과 월패드 RS485 로컬 연결을 설정한다."""
        errors = {}
        current = {**self.config_entry.data, **self.config_entry.options, **(user_input or {})}

        if user_input is not None:
            try:
                update_interval = _validate_update_interval(
                    user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
                )
                local_options = _validate_local_options(user_input)
            except LocalOptionError as err:
                errors["base"] = str(err)
            except (TypeError, ValueError):
                errors["base"] = "invalid_interval"
            else:
                options = {CONF_UPDATE_INTERVAL: update_interval, **local_options}
                if local_options[CONF_LOCAL_TRANSPORT] == LOCAL_TRANSPORT_NONE:
                    return self._save_settings(options)
                result = await probe(local_options[CONF_LOCAL_HOST], local_options[CONF_LOCAL_PORT])
                if result.error:
                    errors["base"] = result.error
                else:
                    self._pending_options = options
                    self._discovered_text = _describe_discovered(result.discovered)
                    return await self.async_step_local_result()

        if user_input is None:
            # 처음 보여줄 때만 기록한다. 오류로 다시 보여줄 때 바꾸면 그사이 꺼진 것을 놓친다.
            self._control_shown = bool(self.config_entry.options.get(CONF_LOCAL_CONTROL))
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_UPDATE_INTERVAL,
                        default=current.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                    ): int,
                    vol.Required(
                        CONF_LOCAL_TRANSPORT,
                        default=current.get(CONF_LOCAL_TRANSPORT, LOCAL_TRANSPORT_NONE),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[LOCAL_TRANSPORT_NONE, LOCAL_TRANSPORT_TCP],
                            translation_key=CONF_LOCAL_TRANSPORT,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_LOCAL_HOST, default=current.get(CONF_LOCAL_HOST, "")): str,
                    vol.Optional(
                        CONF_LOCAL_PORT, default=current.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)
                    ): int,
                    vol.Optional(
                        CONF_LOCAL_CONTROL, default=bool(current.get(CONF_LOCAL_CONTROL, False))
                    ): bool,
                    vol.Optional(
                        CONF_LOCAL_PROTECTED_ON,
                        default=", ".join(str(n) for n in current.get(CONF_LOCAL_PROTECTED_ON, []))
                        if isinstance(current.get(CONF_LOCAL_PROTECTED_ON, []), list)
                        else str(current.get(CONF_LOCAL_PROTECTED_ON)),
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_local_result(self, user_input=None):
        """연결 확인에서 찾은 기기를 보여주고 저장한다."""
        if user_input is not None:
            return self._save_settings(self._pending_options)
        return self.async_show_form(
            step_id="local_result",
            data_schema=vol.Schema({}),
            description_placeholders={"discovered": self._discovered_text},
        )

    def _save_settings(self, edited: dict):
        """설정 화면 값만 지금 옵션 위에 덮어 저장한다.

        화면을 연 동안 오동작 감지가 로컬 제어를 껐으면, 화면에 남은 켜짐으로 되살리지 않는다.
        """
        options = {**self.config_entry.options, **edited}
        if self._control_shown and not self.config_entry.options.get(CONF_LOCAL_CONTROL):
            options[CONF_LOCAL_CONTROL] = False
        return self.async_create_entry(title="", data=options)

    async def async_step_local_map(self, user_input=None):
        """클라우드 기기와 버스 번호를 잇는다."""
        data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id) or {}
        client = data.get("local_client")
        coordinator = data.get("coordinator")
        if client is None or coordinator is None:
            return self.async_abort(reason="local_not_running")

        fields = self._map_fields(coordinator.data or {})
        if not fields:
            return self.async_abort(reason="local_nothing_to_map")

        errors = {}
        current_map = self.config_entry.options.get(CONF_LOCAL_MAP, {})
        defaults = {
            key: str(
                current_map[root_uuid]
                if root_uuid in current_map
                else _suggest_number(coordinator.data[root_uuid]) or 0
            )
            for key, (root_uuid, _) in fields.items()
        }
        if user_input is not None:
            refresh = user_input.pop("refresh", False)
            defaults.update({key: str(value) for key, value in user_input.items() if key in fields})
            if not refresh:
                try:
                    local_map = _build_local_map(fields, user_input)
                except LocalOptionError as err:
                    errors["base"] = str(err)
                else:
                    return self.async_create_entry(
                        title="", data={**self.config_entry.options, CONF_LOCAL_MAP: local_map}
                    )

        discovered = client.monitor.discovered()
        schema = {}
        for key, (_, kind) in fields.items():
            choices = [selector.SelectOptionDict(value=NOT_MAPPED, label="연결 안 함")]
            for number in discovered.get(kind, []):
                reading = client.fresh_reading(BusAddress(kind, number))
                state = f" · 지금 {_state_label(reading.values)}" if reading else ""
                choices.append(selector.SelectOptionDict(value=str(number), label=f"{number}번{state}"))
            schema[vol.Optional(key, default=defaults[key])] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=choices, mode=selector.SelectSelectorMode.DROPDOWN)
            )
        schema[vol.Optional("refresh", default=False)] = bool

        now = time.monotonic()
        recent = [
            f"{address_label(reading.address)} {_state_label(reading.values)} ({_seconds_ago(now, at)})"
            for at, reading in reversed(client.recent_changes)
            if reading.address.kind in READABLE_KINDS
        ]
        return self.async_show_form(
            step_id="local_map",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"recent": ", ".join(recent[:5]) or "없음"},
        )

    def _map_fields(self, devices: dict) -> dict:
        """맵핑할 수 있는 기기마다 화면 필드 이름 -> (rootUuid, 버스 종류)."""
        registry = er.async_get(self.hass)
        fields = {}
        for root_uuid, device in sorted(devices.items(), key=lambda item: str(item[1].get("nickname"))):
            kind = CLOUD_KINDS.get(device.get("commaxDevice"))
            if kind not in READABLE_KINDS:
                continue
            domain, suffix = _ENTITY_IDS[kind]
            entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{DOMAIN}_{root_uuid}_{suffix}")
            state = self.hass.states.get(entity_id) if entity_id else None
            name = state.name if state else device.get("nickname") or root_uuid
            fields[f"{name} ({entity_id or device.get('nickname')})"] = (root_uuid, kind)
        return fields
