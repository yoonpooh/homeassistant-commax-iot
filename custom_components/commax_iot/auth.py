"""Commax IoT 인증 관리자"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional

import aiohttp

from .const import (
    API_SUCCESS_CODE,
    AUTH_URL,
    COMMAND_LATE_RETRY_DELAY,
    COMMAND_RETRY_COUNT,
    COMMAND_TIMEOUT,
    COMMAND_URL,
    COMMAND_VERIFY_DELAY,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_GRANT_TYPE,
    DEFAULT_OS_CODE,
    DEFAULT_TOKEN_EXPIRE,
    DEVICE_OFF,
    DEVICE_ON,
    DEVICE_LIST_URL,
    GROUP_URL,
    TOKEN_EXPIRE_BUFFER,
)

_LOGGER = logging.getLogger(__name__)


class CommaxApiError(Exception):
    """Raised when the Commax API returns an error."""


class CommaxAuthenticationError(CommaxApiError):
    """Raised when authentication against the Commax API fails."""


@dataclass(frozen=True)
class BusBackup:
    """클라우드 명령 하나(하위 기기 값 하나)의 버스 백업.

    send: 같은 값을 버스로 보낸다. 인자는 이 명령의 클라우드 전송을 시작한 시각(time.monotonic)이고,
        그 뒤에 받은 버스 값만 "이미 반영됨" 으로 본다. 반영되면 True, 더 새 명령에 밀렸거나
        실패하면 False.
    read: 주어진 시각 뒤에 버스에서 받은 그 하위 기기의 값. 없으면 None.
        실제 기기 상태라 클라우드 값보다 먼저 본다.
    """

    send: Callable[[float], Awaitable[bool]]
    read: Callable[[float], Optional[str]]

_VALUE_ALIASES = {"1": DEVICE_ON, "true": DEVICE_ON, "0": DEVICE_OFF, "false": DEVICE_OFF}


def _normalize(value):
    text = str(value).lower()
    if text in _VALUE_ALIASES:
        return _VALUE_ALIASES[text]
    try:
        return float(text)
    except ValueError:
        return text


def _command_applied(devices: List[Dict], device_data: Dict) -> Optional[bool]:
    """기기 목록의 값이 보낸 값과 같은지 확인한다. 비교할 값이 없으면 None."""
    current = {
        sub.get("subUuid"): sub.get("value")
        for device in devices
        if device.get("rootUuid") == device_data.get("rootUuid")
        for sub in device.get("subDevice", [])
    }
    applied = True
    for sub in device_data.get("subDevice", []):
        value = current.get(sub.get("subUuid"))
        if value is None:
            return None
        applied = applied and _normalize(value) == _normalize(sub.get("value"))
    return applied


class CommaxAuthManager:
    """Commax IoT API 인증 관리자"""

    def __init__(
        self,
        mobile_uuid: str,
        user_id: str,
        user_pass: str,
        session: aiohttp.ClientSession,
        resource_no: Optional[str] = None,
    ):
        self._mobile_uuid = mobile_uuid
        self._user_id = user_id
        self._user_pass = user_pass
        self._resource_no = resource_no
        self._session = session

        self._access_token: Optional[str] = None
        self._token_expires_at: Optional[int] = None
        self._authenticated = False
        self._verify_tasks: Dict[tuple, asyncio.Task] = {}
        self._latest_command: Dict[tuple, object] = {}
        # 마지막 명령 POST 를 실제로 보내기 시작한 시각. 인증을 기다린 시간은 넣지 않는다.
        self._post_started = 0.0
        self._command_lock = asyncio.Lock()
        self._closed = False

    def close(self) -> None:
        """대기 중인 반영 확인을 모두 중단한다."""
        self._closed = True
        for task in self._verify_tasks.values():
            task.cancel()
        self._verify_tasks.clear()

    def set_resource_no(self, resource_no: str) -> None:
        """리소스 번호 설정"""
        self._resource_no = resource_no

    async def authenticate(self) -> bool:
        """인증 수행"""
        try:
            import urllib.parse

            encoded_password = urllib.parse.quote(self._user_pass)
            auth_data = {
                "clientSecret": DEFAULT_CLIENT_SECRET,
                "user": {
                    "mobileUuid": self._mobile_uuid,
                    "osCode": DEFAULT_OS_CODE,
                    "grantType": DEFAULT_GRANT_TYPE,
                    "userPass": self._user_pass,
                    "userId": self._user_id,
                    "password": encoded_password,
                },
                "clientId": DEFAULT_CLIENT_ID,
            }

            async with self._session.post(AUTH_URL, json=auth_data) as response:
                if response.status != 200:
                    _LOGGER.error("인증 실패 - HTTP %s", response.status)
                    return False
                result = await response.json()

            if result.get("resultCode") != API_SUCCESS_CODE:
                _LOGGER.error(
                    "인증 실패 - 코드: %s, 메시지: %s",
                    result.get("resultCode"),
                    result.get("resultMessage"),
                )
                return False

            self._access_token = result.get("accessToken")
            expire_raw = result.get("expireIn") or result.get("expire_in")
            try:
                expire_in = int(expire_raw)
            except (TypeError, ValueError):
                expire_in = DEFAULT_TOKEN_EXPIRE

            if expire_in <= TOKEN_EXPIRE_BUFFER:
                # 토큰 만료 시간이 짧을 경우 즉시 만료되지 않도록 최소 여유시간 확보
                expire_in = TOKEN_EXPIRE_BUFFER + 5

            self._token_expires_at = int(time.time()) + expire_in
            self._authenticated = True

            _LOGGER.debug("Commax 토큰 만료 예정: %s초 후", expire_in)
            return True

        except Exception:
            _LOGGER.exception("인증 중 예외가 발생했습니다")
            return False

    async def get_access_token(self) -> Optional[str]:
        """액세스 토큰 반환"""
        if not self._authenticated:
            if not await self.authenticate():
                return None

        if await self.refresh_token_if_needed():
            return self._access_token

        return None

    async def refresh_token_if_needed(self) -> bool:
        """필요시 토큰 갱신"""
        if not self._token_expires_at:
            return False

        current_time = int(time.time())
        if current_time >= (self._token_expires_at - TOKEN_EXPIRE_BUFFER):
            return await self.authenticate()

        return True

    async def get_resource_no(self) -> Optional[str]:
        """그룹 정보에서 리소스 번호 조회"""
        token = await self.get_access_token()
        if not token:
            raise CommaxAuthenticationError("액세스 토큰을 가져오지 못했습니다")

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "x-device-id": self._mobile_uuid,
        }

        try:
            async with self._session.post(GROUP_URL, json={}, headers=headers) as response:
                if response.status != 200:
                    _LOGGER.error("그룹 정보 조회 실패 - HTTP %s", response.status)
                    raise CommaxApiError(f"그룹 정보 조회 실패 - HTTP {response.status}")

                result = await response.json()

            if result.get("resultCode") != API_SUCCESS_CODE:
                _LOGGER.error(
                    "그룹 정보 조회 실패 - 코드: %s, 메시지: %s",
                    result.get("resultCode"),
                    result.get("resultMessage"),
                )
                raise CommaxApiError(f"그룹 정보 조회 실패 - 코드: {result.get('resultCode')}")

            group_list = result.get("groupList", [])
            for group in group_list:
                members = group.get("member", [])
                for member in members:
                    if member.get("type") == "resource":
                        resource_no = member.get("resourceNo")
                        if resource_no:
                            _LOGGER.debug("리소스 번호 자동 획득: %s", resource_no)
                            return resource_no

            _LOGGER.warning("그룹에서 리소스를 찾을 수 없습니다")
            return None

        except aiohttp.ClientError as err:
            raise CommaxApiError("그룹 정보 조회 중 통신 오류가 발생했습니다") from err

    async def get_device_list(self) -> List[Dict]:
        """디바이스 목록 조회"""
        if not self._resource_no:
            raise CommaxApiError("리소스 번호가 설정되지 않았습니다")

        token = await self.get_access_token()
        if not token:
            raise CommaxAuthenticationError("액세스 토큰을 가져오지 못했습니다")

        headers = {"Authorization": f"Bearer {token}"}
        url = f"{DEVICE_LIST_URL}?resourceNo={self._resource_no}"

        try:
            result: Optional[Dict] = None
            for attempt in range(2):
                async with self._session.get(url, headers=headers) as response:
                    if response.status == 401 and attempt == 0:
                        self._authenticated = False
                        token = await self.get_access_token()
                        if not token:
                            raise CommaxAuthenticationError("토큰 재발급에 실패했습니다")
                        headers["Authorization"] = f"Bearer {token}"
                        continue

                    if response.status != 200:
                        _LOGGER.error(
                            "디바이스 목록 조회 실패 - HTTP %s", response.status
                        )
                        raise CommaxApiError(
                            f"디바이스 목록 조회 실패 - HTTP {response.status}"
                        )

                    result = await response.json()
                    break

            if result is None:
                raise CommaxApiError("디바이스 목록 응답을 받을 수 없습니다")

        except aiohttp.ClientError as err:
            raise CommaxApiError("디바이스 목록 조회 중 통신 오류가 발생했습니다") from err

        if result.get("resultCode") != API_SUCCESS_CODE:
            _LOGGER.error(
                "디바이스 목록 조회 실패 - 코드: %s, 메시지: %s",
                result.get("resultCode"),
                result.get("resultMessage"),
            )
            raise CommaxApiError(
                f"디바이스 목록 조회 실패 - 코드: {result.get('resultCode')}"
            )

        resource = result.get("resource", {})
        devices = resource.get("devices", {}).get("object", [])
        if not isinstance(devices, list):
            _LOGGER.debug("예상치 못한 디바이스 목록 응답 형식: %s", devices)
            return []

        return devices

    async def send_device_command(
        self,
        device_data: Dict,
        *,
        extra_light_off_retry: bool = False,
        backup: Optional[BusBackup] = None,
    ) -> bool:
        """디바이스 제어 명령을 클라우드로 보내고, 반영 여부는 백그라운드에서 확인한다.

        backup 이 있으면 클라우드가 명령을 받지 않거나 반영하지 못했을 때 한 번 버스로 보낸다.
        """
        root = device_data.get("rootUuid")
        subs = device_data.get("subDevice", [])
        key = (root, tuple(sub.get("subUuid") for sub in subs))
        turning_off = any(_normalize(sub.get("value")) == DEVICE_OFF for sub in subs)
        token = self._latest_command[key] = object()
        if turning_off:
            # 끄는 명령은 같은 기기의 모드·풍량 재전송도 무효화한다
            for other in self._latest_command:
                if other[0] == root and other != key:
                    self._latest_command[other] = None

        # 전송을 직렬화해 재전송 중인 이전 명령이 새 명령보다 늦게 나가지 않게 한다
        async with self._command_lock:
            if self._closed:
                return False
            for pending in list(self._verify_tasks):
                if pending == key or (turning_off and pending[0] == root):
                    self._verify_tasks.pop(pending).cancel()
            self._post_started = time.monotonic()
            # 백업이 있을 때만 응답을 오래 기다리지 않는다. 없으면 예전처럼 기다린다.
            success = await self._post_command(
                device_data, timeout=COMMAND_TIMEOUT if backup is not None else None
            )
            posted_at = self._post_started

        if not success:
            # 클라우드가 받지 않은 명령은 클라우드로 다시 보내지 않는다(예전과 같다). 버스로 한 번 보낸다.
            if backup is None or self._latest_command.get(key) is not token:
                return False
            return await self._fall_back(device_data, key, token, backup, posted_at)
        if self._latest_command.get(key) is not token or self._closed:
            return True
        task = asyncio.create_task(
            self._verify_command(
                device_data, key, token, extra_light_off_retry, backup, posted_at, time.monotonic()
            )
        )
        self._verify_tasks[key] = task
        task.add_done_callback(lambda done: self._forget_verify(key, done))
        return True

    def _forget_verify(self, key: tuple, task: asyncio.Task) -> None:
        if self._verify_tasks.get(key) is task:
            del self._verify_tasks[key]

    async def _verify_command(
        self,
        device_data: Dict,
        key: tuple,
        token: object,
        extra_light_off_retry: bool,
        backup: Optional[BusBackup] = None,
        posted_at: float = 0.0,
        sent_at: float = 0.0,
    ) -> None:
        """서버가 수락한 명령이 기기에 반영되지 않았으면 다시 보낸다.

        반영 여부는 클라우드가 받은 뒤의 버스 값이 있으면 그것으로, 없으면 클라우드 기기 목록으로 본다.
        버스 백업이 있으면 반영되지 않았거나 확인할 수 없을 때 버스로 한 번 보낸다. 반영되지 않았는데
        버스도 실패하면 클라우드로 다시 보낸다. 확인할 수 없으면 클라우드로는 다시 보내지 않는다.

        shortcut: 확인 전(대기 시간 안)에 벽 스위치로 되돌린 경우와 명령 누락을 구분하지 못해
        다시 보낸다. 기기 이벤트 순서를 알 수 있게 되면 그때 구분한다.
        """
        delays = [COMMAND_VERIFY_DELAY] * COMMAND_RETRY_COUNT
        if extra_light_off_retry:
            delays.append(COMMAND_LATE_RETRY_DELAY)
        bus_tried = backup is None
        for attempt, delay in enumerate(delays, 1):
            await asyncio.sleep(delay)
            unreadable = False
            try:
                applied = await self._applied(device_data, backup, sent_at)
            except Exception as err:  # 백그라운드 작업 경계
                _LOGGER.debug("명령 반영 확인 실패: %s", err)
                applied, unreadable = None, True
            if applied:
                return
            if not bus_tried:
                bus_tried = True
                if await self._fall_back(device_data, key, token, backup, posted_at):
                    return
                if applied is None:
                    # 확인할 수 없으면 클라우드로는 다시 보내지 않는다(예전과 같다).
                    return
            if unreadable:
                return
            if applied is None:
                continue
            async with self._command_lock:
                # 잠금을 기다리는 사이 더 새로운 명령이 들어왔으면 보내지 않는다
                if self._latest_command.get(key) is not token:
                    return
                _LOGGER.warning(
                    "명령이 기기에 반영되지 않아 재전송합니다 (%s/%s): %s",
                    attempt,
                    len(delays),
                    device_data.get("nickname"),
                )
                self._post_started = time.monotonic()
                accepted = await self._post_command(device_data)
                posted_at, sent_at = self._post_started, time.monotonic()
                if not accepted and (not extra_light_off_retry or attempt < len(delays)):
                    return

        if not extra_light_off_retry or applied is not False:
            return
        await asyncio.sleep(COMMAND_VERIFY_DELAY)
        try:
            applied = await self._applied(device_data, backup, sent_at)
        except Exception as err:
            _LOGGER.debug("마지막 재전송 반영 확인 실패: %s", err)
            applied = None
        if self._latest_command.get(key) is not token or self._closed:
            return
        if applied is False:
            _LOGGER.warning(
                "명령을 %s번 재전송했지만 기기에 반영되지 않았습니다: %s",
                len(delays),
                device_data.get("nickname"),
            )
        elif applied is None:
            _LOGGER.warning(
                "마지막 재전송이 기기에 반영됐는지 확인하지 못했습니다: %s",
                device_data.get("nickname"),
            )

    async def _applied(
        self, device_data: Dict, backup: Optional[BusBackup], sent_at: float
    ) -> Optional[bool]:
        """명령 값이 기기에 반영됐는지. 보낸 뒤 받은 버스 값이 있으면 그것을, 없으면 클라우드 목록을 본다."""

        def bus_applied() -> Optional[bool]:
            value = backup.read(sent_at) if backup is not None else None
            if value is None:
                return None
            return all(_normalize(value) == _normalize(sub.get("value")) for sub in device_data.get("subDevice", []))

        if (applied := bus_applied()) is not None:
            return applied
        try:
            cloud = _command_applied(await self.get_device_list(), device_data)
        except Exception:
            # 목록을 못 읽었어도 그사이 버스 값이 들어왔으면 그것이 실제 상태다.
            if (applied := bus_applied()) is None:
                raise
            return applied
        # 목록을 기다리는 사이 버스 값이 들어왔으면 그것이 실제 상태다.
        bus = bus_applied()
        return cloud if bus is None else bus

    async def _fall_back(
        self, device_data: Dict, key: tuple, token: object, backup: BusBackup, posted_at: float
    ) -> bool:
        """버스로 보낸다. 반영되면 True.

        더 새 명령이 왔으면 보내지 않고 True(더 할 일이 없다). 닫혔으면 보내지 않고 False.
        """
        if self._closed:
            return False
        if self._latest_command.get(key) is not token:
            return True
        _LOGGER.warning("클라우드가 명령을 처리하지 못해 버스로 보냅니다: %s", device_data.get("nickname"))
        return await backup.send(posted_at)

    async def _post_command(self, device_data: Dict, timeout: Optional[float] = None) -> bool:
        """디바이스 제어 명령 1회 전송. timeout 을 주면 그보다 늦은 응답은 실패로 본다."""
        if timeout is None:
            return await self._post_command_once(device_data)
        try:
            async with asyncio.timeout(timeout):
                return await self._post_command_once(device_data)
        except TimeoutError:
            _LOGGER.warning("API 명령 응답이 %s초 안에 오지 않았습니다", timeout)
            return False

    async def _post_command_once(self, device_data: Dict) -> bool:
        """디바이스 제어 명령 1회 전송"""
        _LOGGER.debug("API 명령 전송 시작 - device: %s", device_data.get('nickname', 'Unknown'))

        token = await self.get_access_token()
        if not token:
            _LOGGER.warning("API 명령 전송 실패 - 토큰 없음")
            return False

        try:
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            command_data = {
                "commands": {
                    "cgpCommand": [
                        {
                            "cgp": {
                                "command": "set",
                                "object": device_data,
                            },
                            "resourceNo": self._resource_no,
                        }
                    ]
                }
            }

            self._post_started = time.monotonic()
            async with self._session.post(
                COMMAND_URL, json=command_data, headers=headers
            ) as response:
                _LOGGER.debug(
                    "Commax IoT 디바이스 제어 HTTP 상태: %s",
                    response.status,
                )

                result: Optional[Dict] = None
                if response.status == 401:
                    self._authenticated = False
                    token = await self.get_access_token()
                    if not token:
                        return False
                    headers["Authorization"] = f"Bearer {token}"
                    async with self._session.post(
                        COMMAND_URL, json=command_data, headers=headers
                    ) as retry_response:
                        if retry_response.status != 200:
                            return False
                        result = await retry_response.json()
                elif response.status != 200:
                    return False
                else:
                    result = await response.json()

            success = result and result.get("resultCode") == API_SUCCESS_CODE
            _LOGGER.debug("API 응답 결과 - success: %s, resultCode: %s, resultMessage: %s",
                          success,
                          result.get("resultCode") if result else "No result",
                          result.get("resultMessage", "No message") if result else "No result")
            return success

        except Exception as e:
            _LOGGER.warning("API 명령 전송 예외 발생: %s", str(e))
            return False
