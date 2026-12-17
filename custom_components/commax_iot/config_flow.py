"""Commax IoT 설정 흐름"""
import logging
import uuid

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .auth import CommaxApiError, CommaxAuthManager, CommaxAuthenticationError
from .const import (
    CONF_LOCAL_HOST,
    CONF_LOCAL_PORT,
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
from .local import probe
from .rs485 import Kind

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
        return {CONF_LOCAL_TRANSPORT: LOCAL_TRANSPORT_NONE}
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
    return {CONF_LOCAL_TRANSPORT: LOCAL_TRANSPORT_TCP, CONF_LOCAL_HOST: host, CONF_LOCAL_PORT: port}


_KIND_LABELS = {
    Kind.LIGHT: "조명",
    Kind.HEATER: "난방",
    Kind.OUTLET: "콘센트",
    Kind.FAN: "환기",
    Kind.GAS: "가스",
}


def _describe_discovered(discovered: dict) -> str:
    """찾은 기기를 사람이 읽을 한 줄씩으로 만든다."""
    lines = [
        f"{_KIND_LABELS[kind]}: {', '.join(str(n) for n in numbers)}번"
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


class CommaxIoTOptionsFlow(config_entries.OptionsFlowWithConfigEntry):
    """Commax IoT 옵션 설정 흐름."""

    def __init__(self, config_entry) -> None:
        super().__init__(config_entry)
        self._pending_options: dict = {}
        self._discovered_text = ""

    async def async_step_init(self, user_input=None):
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
                    return self.async_create_entry(title="", data=options)
                result = await probe(local_options[CONF_LOCAL_HOST], local_options[CONF_LOCAL_PORT])
                if result.error:
                    errors["base"] = result.error
                else:
                    self._pending_options = options
                    self._discovered_text = _describe_discovered(result.discovered)
                    return await self.async_step_local_result()

        return self.async_show_form(
            step_id="init",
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
                }
            ),
            errors=errors,
        )

    async def async_step_local_result(self, user_input=None):
        """연결 확인에서 찾은 기기를 보여주고 저장한다."""
        if user_input is not None:
            return self.async_create_entry(title="", data=self._pending_options)
        return self.async_show_form(
            step_id="local_result",
            data_schema=vol.Schema({}),
            description_placeholders={"discovered": self._discovered_text},
        )
