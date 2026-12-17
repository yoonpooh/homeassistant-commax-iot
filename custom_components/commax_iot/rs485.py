"""코맥스 월패드 RS485 버스 해석 (CDP-1000Y 에서 측정한 8바이트 프로토콜).

Home Assistant 에 의존하지 않는 순수 코드다. 바이트를 받아 프레임으로 자르고,
월패드 조회와 기기 응답을 짝지어 기기 상태와 버스 구성을 만든다.
이 모듈에는 버스에 쓰는 코드가 없다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterator, Mapping, Optional

FRAME_LENGTH = 8
LONG_HEADER = bytes((0x2A, 0x00, 0x00))
RESPONSE_BIT = 0x80
LIGHT_COMMAND = 0x31
# 100ms 조회 순서와 상관없이 끼어드는 프레임. 조회 순서를 배울 때 건너뛴다.
UNSCHEDULED_COMMANDS = frozenset({0x20, 0x47, 0x48})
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
    """조명 제어 프레임 `31 [번호] [01|00] 00 00 00 00 [합]`. 버스에 쓰는 프레임은 여기서만 만든다."""
    if not 1 <= number <= 0x0F:
        raise ValueError(f"조명 번호 범위 밖: {number}")
    if on and number in protected_on:
        raise ProtectedDeviceError(f"{number}번 조명은 켜기 금지 목록에 있습니다")
    body = bytes((LIGHT_COMMAND, number, 0x01 if on else 0x00, 0, 0, 0, 0))
    return body + bytes((checksum(body),))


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


# 상태 응답 해석기. 형식을 확인한 종류만 둔다.
RESPONSE_PARSERS = {
    0xB0: parse_light,
    0xB1: parse_light,
}
# 상태를 읽을 수 있는 종류. 맵핑 화면에는 이 종류만 나온다.
READABLE_KINDS = frozenset({Kind.LIGHT})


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
    # 조회 칸 -> 바로 다음 조회 칸
    successors: dict[bytes, bytes] = field(default_factory=dict)
    _pending: dict[int, bytes] = field(default_factory=dict)
    _last_slot: Optional[bytes] = None

    def handle(self, frame: bytes, now: float = 0.0) -> Optional[BusReading]:
        """프레임 하나를 처리한다. 상태가 바뀐 기기가 있으면 그 값을 돌려준다."""
        if len(frame) != FRAME_LENGTH:
            return None
        command = frame[0]
        if command & RESPONSE_BIT:
            query = self._pending.pop(command & ~RESPONSE_BIT, None)
            if query is not None:
                self.slots[query].responses += 1
            return self._update(frame, now)
        slot = frame[:3]
        self.slots.setdefault(slot, SlotStats()).queries += 1
        self._pending[command] = slot
        if command not in UNSCHEDULED_COMMANDS:
            if self._last_slot is not None:
                self.successors[self._last_slot] = slot
            self._last_slot = slot
        return None

    def _update(self, frame: bytes, now: float) -> Optional[BusReading]:
        parser = RESPONSE_PARSERS.get(frame[0])
        reading = parser(frame) if parser else None
        if reading is None:
            return None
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
            if self._is_silent(slot) and self._is_silent(self.successors.get(slot))
        }
