"""코맥스 월패드 RS485 버스 해석 (CDP-1000Y 에서 측정한 8바이트 프로토콜).

Home Assistant 에 의존하지 않는 순수 코드다. 바이트를 받아 프레임으로 자르고,
월패드 조회와 기기 응답을 짝지어 기기 상태와 버스 구성을 만든다.
버스에 쓰는 프레임은 `*_command` 함수에서만 만든다. 실제로 쓰는 일은 local.py 가 한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterator, Mapping, Optional

FRAME_LENGTH = 8
LONG_HEADER = bytes((0x2A, 0x00, 0x00))
RESPONSE_BIT = 0x80
LIGHT_COMMAND = 0x31
HEATER_COMMAND = 0x04
FAN_COMMAND = 0x78
# 일괄소등 스위치. 조회 `20 01 01` 에 `A0 [일괄소등] 01 00 [버튼] ...` 로 답하고, 엘리베이터 호출도
# 이 응답으로 보낸다. 월패드는 호출을 받으면 `22 01 40 07` 을 보낸다 (2026-12-23 실기 확인).
BATCH_SWITCH_STATE = 0xA0
ELEVATOR_BUTTON = 0x08
ELEVATOR_ACCEPTED = bytes.fromhex("220140070000006A")
# 월패드가 100ms 마다 차례로 보내는 정기 조회 명령. 이것만으로 조회 순서와 빈 칸을 배운다.
# 그 밖의 프레임(20, 47, 48, 24, 25, 제어 31·04·78 등)은 순서와 상관없이 끼어든다.
POLL_COMMANDS = frozenset({0x30, 0x10, 0x0F, 0x02, 0x77, 0x76, 0x79, 0x7F, 0x7E, 0x60, 0x64})
# 빈 칸으로 믿기 전에 그 칸과 다음 칸을 이만큼 조회한 것을 봐야 한다.
MIN_QUERIES_FOR_SLOT = 2


class Kind(str, Enum):
    LIGHT = "light"
    HEATER = "heater"
    OUTLET = "outlet"
    FAN = "fan"
    GAS = "gas"


# 월패드 조회 명령 바이트 -> 기기 종류. 응답은 명령 바이트에 0x80 을 더한 값으로 시작한다.
QUERY_KINDS: Mapping[int, Kind] = {
    0x30: Kind.LIGHT,
    0x02: Kind.HEATER,
    0x79: Kind.OUTLET,
    0x77: Kind.FAN,
    0x76: Kind.FAN,
    0x10: Kind.GAS,
}


@dataclass(frozen=True)
class BusAddress:
    kind: Kind
    number: int


@dataclass(frozen=True)
class BusReading:
    address: BusAddress
    # 클라우드 하위 기기 sort 이름을 키로 쓴다 (예: switchBinary).
    values: Mapping[str, str]


def checksum(data: bytes) -> int:
    return sum(data) & 0xFF


class ProtectedDeviceError(ValueError):
    """보호 목록에 있는 기기를 켜는 프레임은 만들지 않는다."""


def light_command(number: int, on: bool, protected_on: frozenset[int]) -> bytes:
    """조명 제어 프레임 `31 [번호] [01|00] 00 00 00 00 [합]`."""
    if not 1 <= number <= 0x0F:
        raise ValueError(f"조명 번호 범위 밖: {number}")
    if on and number in protected_on:
        raise ProtectedDeviceError(f"{number}번 조명은 켜기 금지 목록에 있습니다")
    return _frame(LIGHT_COMMAND, number, 0x01 if on else 0x00)


# 난방과 환기 형식은 2026-12-17 사용자가 월패드로 조작하는 동안 녹화해서 찾았고,
# 같은 날 1번 방 보일러와 환기로 보내서 반영을 확인했다.
HEATER_MODES = {0x00: "off", 0x81: "heat"}
HEATER_MIN_SETPOINT = 5
HEATER_MAX_SETPOINT = 40
FAN_SPEEDS = {0x01: "low", 0x02: "medium", 0x03: "high"}
# 0x02 는 클라우드에서 켰을 때(자동), 0x03 은 월패드나 버스로 켰을 때(수동) 값이다.
FAN_MODES = {0x02: "auto", 0x03: "manual"}


def heater_power_command(room: int, on: bool) -> bytes:
    """난방 켜기/끄기 `04 [방] 04 [81|00]`."""
    _check_number(room)
    return _frame(HEATER_COMMAND, room, 0x04, 0x81 if on else 0x00)


def heater_setpoint_command(room: int, celsius: int) -> bytes:
    """난방 설정 온도 `04 [방] 03 [온도]`. 온도는 십진수 자리를 그대로 쓴다 (27도 = 0x27)."""
    _check_number(room)
    if not HEATER_MIN_SETPOINT <= celsius <= HEATER_MAX_SETPOINT:
        raise ValueError(f"설정 온도 범위 밖: {celsius}")
    return _frame(HEATER_COMMAND, room, 0x03, _to_bcd(celsius))


def fan_power_command(number: int, on: bool) -> bytes:
    """환기 켜기/끄기 `78 [번호] 01 [04|00]`. 켜면 월패드에는 수동으로 표시된다."""
    _check_number(number)
    return _frame(FAN_COMMAND, number, 0x01, 0x04 if on else 0x00)


def fan_speed_command(number: int, speed: str) -> bytes:
    """환기 풍량 `78 [번호] 02 [01 약|02 중|03 강]`."""
    _check_number(number)
    codes = {name: code for code, name in FAN_SPEEDS.items()}
    if speed not in codes:
        raise ValueError(f"모르는 풍량: {speed}")
    return _frame(FAN_COMMAND, number, 0x02, codes[speed])


def is_batch_switch(frame: bytes) -> bool:
    """일괄소등 스위치 1번의 상태 응답인지."""
    return len(frame) == FRAME_LENGTH and frame[0] == BATCH_SWITCH_STATE and frame[2:4] == b"\x01\x00"


def is_idle_batch_switch(frame: bytes) -> bool:
    """버튼을 누르지 않은 일괄소등 스위치의 상태 응답인지."""
    return is_batch_switch(frame) and not (frame[4] or frame[6])


def elevator_call_command(switch_state: bytes) -> bytes:
    """일괄소등 스위치의 지금 상태에 엘리베이터 버튼만 더한 프레임.

    일괄소등 값(둘째 바이트)을 지금과 다르게 보내면 켜진 조명이 모두 꺼진다. 그래서 고정값을
    쓰지 않고 방금 받은 상태를 그대로 쓴다.
    """
    if not is_idle_batch_switch(switch_state):
        raise ValueError("일괄소등 스위치의 평소 상태가 아닙니다")
    return _frame(*switch_state[:4], ELEVATOR_BUTTON, *switch_state[5:7])


def _check_number(number: int) -> None:
    if not 1 <= number <= 0x0F:
        raise ValueError(f"기기 번호 범위 밖: {number}")


def _frame(*head: int) -> bytes:
    body = bytes(head) + bytes(7 - len(head))
    return body + bytes((checksum(body),))


def _to_bcd(value: int) -> int:
    return (value // 10) << 4 | value % 10


def _from_bcd(value: int) -> Optional[int]:
    high, low = value >> 4, value & 0x0F
    if high > 9 or low > 9:
        return None
    return high * 10 + low


class FrameSplitter:
    """TCP 로 끊겨 들어오는 바이트를 프레임으로 자른다.

    8바이트 프레임은 마지막 바이트가 앞 7바이트 합의 하위 8비트다.
    `2A 00 00 [길이]` 로 시작하는 긴 메시지는 길이만큼 자르고 같은 규칙으로 검사한다.
    검사에 실패하면 한 바이트 밀어서 다시 맞춘다.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.frames = 0
        self.dropped_bytes = 0

    @property
    def buffered(self) -> int:
        """아직 프레임이 되지 못한 바이트 수."""
        return len(self._buffer)

    def reset(self) -> None:
        """연결이 끊겼다. 남은 조각을 다음 연결의 바이트와 잇지 않는다."""
        self._buffer.clear()

    def feed(self, data: bytes) -> Iterator[bytes]:
        self._buffer.extend(data)
        while True:
            frame = self._take()
            if frame is None:
                return
            self.frames += 1
            yield frame

    def _take(self) -> Optional[bytes]:
        buf = self._buffer
        while len(buf) >= FRAME_LENGTH:
            length = FRAME_LENGTH
            if buf[:3] == LONG_HEADER and buf[3] > FRAME_LENGTH:
                length = buf[3]
                if len(buf) < length:
                    return None
            candidate = bytes(buf[:length])
            if checksum(candidate[:-1]) == candidate[-1]:
                del buf[:length]
                return candidate
            del buf[0]
            self.dropped_bytes += 1
        return None


def parse_light(frame: bytes) -> Optional[BusReading]:
    """조명 상태 응답 `B0 [01|00] [번호] ...` 과 제어 응답 `B1 [01|00] [번호] ...` 을 해석한다."""
    value = {0x01: "on", 0x00: "off"}.get(frame[1])
    if value is None:
        return None
    return BusReading(BusAddress(Kind.LIGHT, frame[2]), {"switchBinary": value})


def parse_heater(frame: bytes) -> Optional[BusReading]:
    """난방 상태 응답 `82 [00|81] [방] [현재] [설정] ...` 과 제어 응답 `84` (같은 형식)."""
    mode = HEATER_MODES.get(frame[1])
    current, setpoint = _from_bcd(frame[3]), _from_bcd(frame[4])
    if mode is None or current is None or setpoint is None:
        return None
    return BusReading(
        BusAddress(Kind.HEATER, frame[2]),
        {"thermostatMode": mode, "airTemperature": str(current), "thermostatSetpoint": str(setpoint)},
    )


def parse_fan(frame: bytes) -> Optional[BusReading]:
    """환기 상태 응답 `F6 [모드] [번호] [풍량] ...` 과 제어 응답 `F8` (같은 형식). 모드 00 은 꺼짐."""
    speed = FAN_SPEEDS.get(frame[3])
    if speed is None:
        return None
    values = {"switchBinary": "off" if frame[1] == 0x00 else "on", "fanSpeed": speed}
    if frame[1] in FAN_MODES:
        values["modeBinary"] = FAN_MODES[frame[1]]
    return BusReading(BusAddress(Kind.FAN, frame[2]), values)


# 상태 응답 해석기. 형식을 확인한 종류만 둔다.
RESPONSE_PARSERS = {
    0xB0: parse_light,
    0xB1: parse_light,
    0x82: parse_heater,
    0x84: parse_heater,
    0xF6: parse_fan,
    0xF8: parse_fan,
}
# 상태를 읽을 수 있는 종류. 맵핑 화면에는 이 종류만 나온다.
READABLE_KINDS = frozenset({Kind.LIGHT, Kind.HEATER, Kind.FAN})
# 제어로 바뀌는 값. 다른 기기의 오동작을 볼 때 이 값만 비교한다 (현재 온도는 저절로 바뀐다).
CONTROLLED_SORTS = ("switchBinary", "thermostatMode", "thermostatSetpoint", "fanSpeed")


@dataclass
class SlotStats:
    queries: int = 0
    responses: int = 0


@dataclass
class BusMonitor:
    """버스를 듣고 상태와 구성을 모은다.

    조회 프레임을 기억해 두었다가 같은 명령의 응답(명령 | 0x80)이 오면 짝짓는다.
    응답이 오기 전에 다음 조회가 오면 그 조회는 응답 없음으로 남는다.
    """

    slots: dict[bytes, SlotStats] = field(default_factory=dict)
    readings: dict[BusAddress, BusReading] = field(default_factory=dict)
    # 기기 응답을 마지막으로 받은 시각. 값이 그대로여도 갱신한다.
    seen_at: dict[BusAddress, float] = field(default_factory=dict)
    # 조회 칸 -> 바로 다음에 온 적이 있는 조회 칸들. 프레임이 빠지거나 다시 연결하면
    # 틀린 짝이 섞일 수 있어서, 하나라도 응답하는 칸이면 보내지 않는 쪽으로 쓴다.
    successors: dict[bytes, set[bytes]] = field(default_factory=dict)
    # 방금 처리한 프레임이 해석된 응답이면 그 기기와, 그 기기 응답을 그 전에 받은 시각.
    # 오래 끊겼다 같은 값으로 돌아온 기기를 알릴 때 쓴다.
    last_address: Optional[BusAddress] = None
    previous_seen_at: Optional[float] = None
    _pending: dict[int, bytes] = field(default_factory=dict)
    _last_slot: Optional[bytes] = None

    def handle(self, frame: bytes, now: float = 0.0) -> Optional[BusReading]:
        """프레임 하나를 처리한다. 상태가 바뀐 기기가 있으면 그 값을 돌려준다."""
        self.last_address = self.previous_seen_at = None
        if len(frame) != FRAME_LENGTH:
            return None
        command = frame[0]
        if command & RESPONSE_BIT:
            query = self._pending.pop(command & ~RESPONSE_BIT, None)
            if query is not None:
                stats = self.slots[query]
                stats.queries += 1
                stats.responses += 1
            return self._update(frame, now)
        slot = frame[:3]
        # 조회는 결과를 안 뒤에 센다. 응답이 왔거나, 응답 없이 다음 조회가 왔을 때다.
        # 연결이 끊겨 결과를 모르는 조회를 응답 없음으로 세면 기기 칸을 빈 칸으로 믿게 된다.
        self._close_unanswered(command)
        self.slots.setdefault(slot, SlotStats())
        self._pending[command] = slot
        if command in POLL_COMMANDS:
            if self._last_slot is not None:
                self.successors.setdefault(self._last_slot, set()).add(slot)
            self._last_slot = slot
        return None

    def _close_unanswered(self, command: int) -> None:
        if command not in POLL_COMMANDS:
            closing = [command] if command in self._pending else []
        else:
            closing = [c for c in self._pending if c in POLL_COMMANDS]
        for pending in closing:
            self.slots[self._pending.pop(pending)].queries += 1

    def reset_sequence(self) -> None:
        """연결이 끊겼다. 끊기기 전 조회와 다음 연결의 조회를 짝짓지 않는다."""
        self._pending.clear()
        self._last_slot = None

    def _update(self, frame: bytes, now: float) -> Optional[BusReading]:
        parser = RESPONSE_PARSERS.get(frame[0])
        reading = parser(frame) if parser else None
        if reading is None:
            return None
        self.last_address = reading.address
        self.previous_seen_at = self.seen_at.get(reading.address)
        self.seen_at[reading.address] = now
        if self.readings.get(reading.address) == reading:
            return None
        self.readings[reading.address] = reading
        return reading

    def discovered(self) -> dict[Kind, list[int]]:
        """종류별로 응답한 기기 번호."""
        found: dict[Kind, set[int]] = {}
        for slot, stats in self.slots.items():
            kind = QUERY_KINDS.get(slot[0])
            if kind is not None and stats.responses:
                found.setdefault(kind, set()).add(slot[1])
        return {kind: sorted(numbers) for kind, numbers in found.items()}

    def silent_slots(self) -> list[str]:
        """기기 종류를 아는 조회 중 한 번도 응답이 없던 칸 (16진수 3바이트)."""
        return sorted(
            slot.hex()
            for slot, stats in self.slots.items()
            if slot[0] in QUERY_KINDS and not stats.responses
        )

    def _is_silent(self, slot: Optional[bytes]) -> bool:
        stats = self.slots.get(slot) if slot else None
        return (
            stats is not None
            and slot[0] in QUERY_KINDS
            and stats.queries >= MIN_QUERIES_FOR_SLOT
            and not stats.responses
        )

    def send_slots(self) -> set[bytes]:
        """명령을 보내도 되는 칸. 응답 없는 칸이면서 바로 다음 칸도 응답 없는 칸이다.

        제어 응답이 다음 조회와 겹칠 수 있어서, 다음 칸이 실제 기기 칸이면 쓰지 않는다.
        """
        return {
            slot
            for slot in self.slots
            if self._is_silent(slot)
            and self.successors.get(slot)
            and all(self._is_silent(after) for after in self.successors[slot])
        }
