"""RS485-TCP 브리지(EW11 등)에서 월패드 버스를 듣는 연결.

기본은 듣기만 한다. 로컬 제어를 켠 경우에만 `control` 이 제어 프레임을 쓴다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from .rs485 import (
    CONTROLLED_SORTS,
    ELEVATOR_ACCEPTED,
    LIGHT_COMMAND,
    READABLE_KINDS,
    RESPONSE_BIT,
    BusAddress,
    BusMonitor,
    BusReading,
    FrameSplitter,
    Kind,
    ProtectedDeviceError,
    elevator_call_command,
    is_batch_switch,
    is_idle_batch_switch,
    light_command,
)

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 5
READ_SIZE = 1024
RECONNECT_MIN = 1
RECONNECT_MAX = 60
# 월패드가 모든 번호를 한 바퀴 조회하는 데 약 7.5초 걸린다. 한 바퀴보다 길게 듣는다.
PROBE_SECONDS = 10
# 버스 값이 이 시간 안에 들어왔으면 클라우드 값보다 믿는다. 조회 두 바퀴.
FRESH_SECONDS = 15

# 로컬 제어. 값은 EW11 실험(2026-12-17)에서 오동작 없이 249프레임을 보낸 조건을 따른다.
SEND_DELAY = 0.020  # 빈 칸 조회 프레임을 받은 뒤 보내기까지
SEND_TIMEOUT = 10  # 보낼 빈 칸을 기다리는 최대 시간
CONFIRM_SECONDS = 9  # 반영 확인. 월패드가 한 바퀴(약 7.5초) 조회하는 동안 기다린다
MAX_SENDS = 4  # 첫 전송과 재전송 3번
ELEVATOR_ACCEPT_SECONDS = 3  # 호출 접수 응답을 기다리는 시간. 실측 0.3~0.8초
ELEVATOR_MAX_SENDS = 3
ELEVATOR_TIMEOUT = 30  # 스위치 상태와 빈 칸을 기다리는 시간까지 합친 최대 시간


class LocalControlError(Exception):
    """로컬 제어를 할 수 없다. 클라우드로 보내면 된다."""


KIND_LABELS = {
    Kind.LIGHT: "조명",
    Kind.HEATER: "난방",
    Kind.OUTLET: "콘센트",
    Kind.FAN: "환기",
    Kind.GAS: "가스",
}


def address_label(address: BusAddress) -> str:
    return f"{KIND_LABELS[address.kind]} {address.number}번"


class LocalAnomalyError(Exception):
    """명령을 보내는 동안 다른 기기가 바뀌었다. 로컬 제어를 끈다.

    changed 는 {"조명 3번": ("on", "off")} 처럼 기기 이름과 바뀌기 전후 값이다.
    """

    def __init__(self, changed: dict[str, tuple[str, str]]) -> None:
        super().__init__(changed)
        self.changed = changed


def classify_probe(received: int, frames: int, dropped_bytes: int) -> Optional[str]:
    """연결 확인 결과를 설정 화면 오류 키로 바꾼다. 정상이면 None."""
    if received == 0:
        return "local_no_data"
    if frames == 0 or dropped_bytes * 2 > received:
        return "local_bad_frames"
    return None


@dataclass(frozen=True)
class ProbeResult:
    error: Optional[str]
    received: int = 0
    frames: int = 0
    dropped_bytes: int = 0
    discovered: dict[Kind, list[int]] = field(default_factory=dict)


async def _open(host: str, port: int):
    return await asyncio.wait_for(asyncio.open_connection(host, port), CONNECT_TIMEOUT)


async def _close(writer) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


async def probe(host: str, port: int, seconds: float = PROBE_SECONDS) -> ProbeResult:
    """브리지에 붙어 정해진 시간 동안 듣고 결과를 돌려준다."""
    try:
        reader, writer = await _open(host, port)
    except (OSError, asyncio.TimeoutError):
        return ProbeResult(error="local_cannot_connect")

    splitter = FrameSplitter()
    monitor = BusMonitor()
    received = 0
    deadline = time.monotonic() + seconds
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                data = await asyncio.wait_for(reader.read(READ_SIZE), remaining)
            except asyncio.TimeoutError:
                break
            if not data:
                break
            received += len(data)
            for frame in splitter.feed(data):
                monitor.handle(frame)
    except OSError:
        pass
    finally:
        await _close(writer)

    return ProbeResult(
        error=classify_probe(received, splitter.frames, splitter.dropped_bytes),
        received=received,
        frames=splitter.frames,
        dropped_bytes=splitter.dropped_bytes,
        discovered=monitor.discovered(),
    )


class LocalBusClient:
    """브리지에 계속 붙어 있으면서 버스 상태를 모은다. 끊기면 다시 붙는다."""

    def __init__(
        self,
        host: str,
        port: int,
        on_reading: Optional[Callable[[BusReading], None]] = None,
    ) -> None:
        self.host = host
        self.port = port
        self.monitor = BusMonitor()
        self.splitter = FrameSplitter()
        self.connected = False
        self.last_frame_at: Optional[float] = None
        # 최근 상태 변화. 맵핑 화면에서 어느 번호가 방금 바뀌었는지 보여줄 때 쓴다.
        self.recent_changes: deque[tuple[float, BusReading]] = deque(maxlen=10)
        self._known: set[BusAddress] = set()
        self._on_reading = on_reading
        # 로컬 제어
        self.control_enabled = False
        self.protected_on: frozenset[int] = frozenset()
        self.send_delay = SEND_DELAY
        self._writer = None
        # (프레임, 보냄 알림, 아직 최신 명령인지)
        self._outbox: Optional[tuple[bytes, asyncio.Future, Optional[Callable[[], bool]]]] = None
        # 빈 칸 조회 뒤 보내기로 예약한 전송. 그사이 다른 프레임이 오면 취소한다.
        self._send_handle: Optional[asyncio.TimerHandle] = None
        self._control_lock = asyncio.Lock()
        # 일괄소등 스위치의 마지막 평소 상태와 받은 시각. 엘리베이터 호출 프레임을 만들 때 쓴다.
        self._batch_switch: Optional[tuple[bytes, float]] = None
        self._elevator_accepted_at = 0.0
        self._watch_task: Optional[asyncio.Task] = None
        # 명령을 돌려준 뒤에 찾은 오동작을 알린다. (명령한 기기 이름, 오류)
        self.on_anomaly: Optional[Callable[[str, "LocalAnomalyError"], None]] = None

    def fresh_reading(self, address: BusAddress) -> Optional[BusReading]:
        """최근 FRESH_SECONDS 안에 받은 값만 돌려준다."""
        seen = self.monitor.seen_at.get(address)
        if seen is None or time.monotonic() - seen > FRESH_SECONDS:
            return None
        return self.monitor.readings.get(address)

    def reading_since(self, address: BusAddress, since: float) -> Optional[BusReading]:
        """since(time.monotonic) 뒤에 월패드가 다시 조회해 받은 값만 돌려준다."""
        seen = self.monitor.seen_at.get(address)
        if seen is None or seen <= since:
            return None
        return self.monitor.readings.get(address)

    async def run(self) -> None:
        delay = RECONNECT_MIN
        while True:
            try:
                reader, writer = await _open(self.host, self.port)
            except (OSError, asyncio.TimeoutError) as err:
                _LOGGER.warning("RS485 브리지 %s:%s 연결 실패: %s", self.host, self.port, err)
            else:
                self.connected = True
                self.splitter.reset()
                self.monitor.reset_sequence()
                _LOGGER.info("RS485 브리지 %s:%s 연결됨", self.host, self.port)
                self._writer = writer
                try:
                    if await self._listen(reader):
                        delay = RECONNECT_MIN
                except OSError as err:
                    _LOGGER.warning("RS485 브리지 수신 오류: %s", err)
                finally:
                    self.connected = False
                    self._writer = None
                    self._batch_switch = None
                    self._cancel_scheduled_send()
                    await _close(writer)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    async def _listen(self, reader) -> bool:
        """연결이 끊길 때까지 읽는다. 프레임을 하나라도 받았으면 True."""
        got_frame = False
        while data := await reader.read(READ_SIZE):
            # 바이트가 하나라도 오면 그 칸은 비지 않았다. 프레임이 다 오기 전에도 예약을 취소한다.
            self._cancel_scheduled_send()
            for frame in self.splitter.feed(data):
                got_frame = True
                self._handle_frame(frame)
            if self.splitter.buffered:
                self._cancel_scheduled_send()
        return got_frame

    def _handle_frame(self, frame: bytes) -> None:
        now = self.last_frame_at = time.monotonic()
        # 빈 칸 조회 뒤 보낼 때까지 아무 프레임도 오지 않아야 한다. 오면 그 칸은 더 이상 비지 않았다.
        self._cancel_scheduled_send()
        if is_batch_switch(frame):
            # 버튼을 누르는 중이면 일괄소등 값이 바뀌고 있을 수 있다. 평소 상태가 다시 올 때까지 모른다고 본다.
            self._batch_switch = (frame, now) if is_idle_batch_switch(frame) else None
        elif frame == ELEVATOR_ACCEPTED:
            self._elevator_accepted_at = now
        reading = self.monitor.handle(frame, now)
        if (
            self._outbox is not None
            and not frame[0] & RESPONSE_BIT
            and frame[:3] in self.monitor.send_slots()
        ):
            self._send_handle = asyncio.get_running_loop().call_later(
                self.send_delay, self._flush_outbox
            )
        if reading is None:
            # 값은 그대로라 바뀐 기록에는 넣지 않고, 엔티티만 다시 버스 값을 쓰게 알린다.
            revived = self._revived(now)
            if revived is not None and self._on_reading is not None:
                self._on_reading(revived)
            return
        if reading.address in self._known:
            self.recent_changes.append((now, reading))
        self._known.add(reading.address)
        if self._on_reading is not None:
            self._on_reading(reading)

    def _revived(self, now: float) -> Optional[BusReading]:
        """값은 그대로지만 FRESH_SECONDS 넘게 끊겼다 돌아온 응답. 엔티티가 다시 버스 값을 쓰게 알린다."""
        address, previous = self.monitor.last_address, self.monitor.previous_seen_at
        if address is None or previous is None or now - previous <= FRESH_SECONDS:
            return None
        return self.monitor.readings.get(address)

    def _cancel_scheduled_send(self) -> None:
        if self._send_handle is not None:
            self._send_handle.cancel()
            self._send_handle = None

    def _flush_outbox(self) -> None:
        """버스에 쓰는 유일한 곳. 보내기 직전에 제어 허용과 켜기 금지를 다시 본다."""
        self._send_handle = None
        if self._outbox is None or self._writer is None:
            return
        frame, sent, is_current = self._outbox
        if sent.done() or not self.control_enabled or self._is_protected(frame):
            self._outbox = None
            return
        if is_current is not None and not is_current():
            # 빈 칸을 기다리는 사이 같은 기기에 더 새 명령이 왔다. 보내지 않는다.
            self._outbox = None
            sent.set_result(None)
            return
        self._outbox = None
        self._writer.write(frame)
        sent.set_result(time.monotonic())

    def _is_protected(self, frame: bytes) -> bool:
        return frame[0] == LIGHT_COMMAND and frame[2] != 0 and frame[1] in self.protected_on

    def light_states(self) -> dict[int, str]:
        """신선한 조명 상태 {번호: on|off}."""
        return {
            address.number: values["switchBinary"]
            for address, values in self.control_states().items()
            if address.kind is Kind.LIGHT
        }

    def control_states(self) -> dict[BusAddress, dict[str, str]]:
        """신선한 상태 중 제어로 바뀌는 값만 {주소: {sort: 값}}."""
        states = {}
        for address in list(self.monitor.readings):
            if address.kind not in READABLE_KINDS:
                continue
            reading = self.fresh_reading(address)
            if reading is not None:
                states[address] = {k: v for k, v in reading.values.items() if k in CONTROLLED_SORTS}
        return states

    async def set_light(
        self,
        number: int,
        on: bool,
        is_current: Optional[Callable[[], bool]] = None,
        since: Optional[float] = None,
    ) -> bool:
        return await self.control(
            BusAddress(Kind.LIGHT, number),
            light_command(number, on, self.protected_on),
            {"switchBinary": "on" if on else "off"},
            is_current,
            since,
        )

    async def control(
        self,
        address: BusAddress,
        frame: bytes,
        target: Mapping[str, str],
        is_current: Optional[Callable[[], bool]] = None,
        since: Optional[float] = None,
    ) -> bool:
        """제어 프레임을 버스로 보낸다. `target` 값이 반영되면 True, 끝내 반영되지 않으면 False.

        한 번에 명령 하나만 보낸다. 반영은 우리가 조회해서 확인하지 않고 월패드의
        정기 조회 응답으로 확인한다. 그사이 다른 기기가 바뀌면 로컬 제어를 끄고
        LocalAnomalyError 를 낸다.

        다른 기기의 오동작은 월패드가 그 기기를 다시 조회해야(최대 약 7.5초) 보인다.
        그래서 결과를 돌려준 뒤에도 모든 기기가 한 번씩 다시 조회될 때까지 뒤에서
        지켜보고, 그동안 다음 명령은 기다린다. 이때 찾은 오동작은 `on_anomaly` 로 알린다.

        `is_current` 가 False 를 돌려주면(같은 기기에 더 새 명령이 왔으면) 더 보내지 않고 False.

        `since`(time.monotonic) 를 주면 그 뒤에 받은 값만 "이미 반영됨" 으로 본다. 클라우드가
        먼저 처리한 명령의 백업이면 그 전 값은 낡았을 수 있어서다. 빈 칸을 기다리는 사이 반영된
        값이 들어와도 보내지 않고 True.
        """

        def reached() -> bool:
            return (
                since is not None
                and self.monitor.seen_at.get(address, 0) > since
                and self._matches(address, target)
            )

        def needed() -> bool:
            return (is_current is None or is_current()) and not reached()

        frame = bytes(frame)
        if len(frame) != 8:
            raise ValueError("제어 프레임은 8바이트 하나여야 합니다")
        if self._is_protected(frame):
            raise ProtectedDeviceError(f"{address_label(address)}은 켜기 금지 목록에 있습니다")
        if not self.control_enabled or self._writer is None:
            raise LocalControlError("로컬 제어가 꺼져 있거나 브리지에 연결되지 않았습니다")
        label = address_label(address)
        await self._control_lock.acquire()
        watching = False
        try:
            # 앞 명령의 감시가 오동작을 찾아 제어를 껐을 수 있다.
            if not self.control_enabled or self._writer is None:
                raise LocalControlError("로컬 제어가 꺼져 있거나 브리지에 연결되지 않았습니다")
            before = self.control_states()
            if address not in before:
                raise LocalControlError(f"{label}의 최근 상태를 버스에서 받지 못했습니다")
            if (since is None and self._matches(address, target)) or reached():
                return True
            last_sent_at = None
            try:
                for attempt in range(MAX_SENDS):
                    if reached():
                        return True
                    if is_current is not None and not is_current():
                        return False
                    sent_at = await self._send(frame, needed)
                    if sent_at is None:
                        if reached():
                            return True
                        if is_current is not None and not is_current():
                            return False
                        raise LocalControlError("명령을 보낼 빈 칸을 찾지 못했습니다")
                    last_sent_at = sent_at
                    applied = await self._wait_for(address, target, sent_at)
                    self._check_others(before, address)
                    if applied:
                        _LOGGER.info("버스로 %s %s (전송 %d회)", label, dict(target), attempt + 1)
                        return True
                    _LOGGER.warning(
                        "버스 명령이 반영되지 않아 다시 보냅니다 (%d/%d): %s", attempt + 1, MAX_SENDS, label
                    )
                return False
            finally:
                self._outbox = None
                self._cancel_scheduled_send()
                if last_sent_at is not None and self.control_enabled:
                    # 감시는 마지막 전송 뒤 모든 기기가 다시 조회될 때까지다.
                    self._watch_task = asyncio.create_task(
                        self._watch_after(before, address, last_sent_at)
                    )
                    watching = True
        finally:
            if not watching:
                self._control_lock.release()

    def _idle_switch(self) -> Optional[bytes]:
        """일괄소등 스위치의 최근 평소 상태. 버튼을 누르는 중이거나 오래됐으면 None."""
        if self._batch_switch is None or time.monotonic() - self._batch_switch[1] > FRESH_SECONDS:
            return None
        return self._batch_switch[0]

    async def call_elevator(self) -> None:
        """엘리베이터를 부른다. 월패드가 접수하면 돌아오고, 못 부르면 LocalControlError.

        접수 응답이 없을 때만 다시 보낸다. 나가면서 벽 스위치를 끄는 일이 흔해서, 다른 기기가
        바뀌어도 `control` 처럼 오동작으로 보지 않는다.
        """
        # 앞 명령을 기다리는 시간도 제한 시간에 넣고, 그사이 연결이 바뀌면 보내지 않는다.
        deadline = time.monotonic() + ELEVATOR_TIMEOUT
        writer = self._writer
        async with self._control_lock:
            first_sent_at: Optional[float] = None
            sends = 0

            def accepted() -> bool:
                return first_sent_at is not None and self._elevator_accepted_at > first_sent_at

            def ready() -> bool:
                return self._writer is writer and time.monotonic() < deadline and not accepted()

            while sends < ELEVATOR_MAX_SENDS and ready():
                if not self.control_enabled or writer is None:
                    raise LocalControlError("로컬 제어가 꺼져 있거나 브리지에 연결되지 않았습니다")
                state = self._idle_switch()
                if state is None:
                    await asyncio.sleep(0.05)
                    continue
                try:
                    # 쓰기 직전에 다시 본다. 그사이 일괄소등 상태가 바뀌었거나, 늦은 접수가 왔거나, 연결이
                    # 끊겼거나, 시간이 다 됐으면 보내지 않는다.
                    sent_at = await self._send(
                        elevator_call_command(state),
                        lambda: self._idle_switch() == state and ready(),
                    )
                finally:
                    self._cancel_scheduled_send()
                if sent_at is not None:
                    sends += 1
                    first_sent_at = first_sent_at or sent_at
                    wait_until = sent_at + ELEVATOR_ACCEPT_SECONDS
                    while not accepted() and time.monotonic() < wait_until:
                        await asyncio.sleep(0.05)
            if accepted():
                _LOGGER.info("엘리베이터 호출이 접수됐습니다 (전송 %d회)", sends)
                return
            if self._writer is not writer:
                raise LocalControlError("호출하는 사이 브리지 연결이 끊겼습니다")
        if not sends:
            raise LocalControlError("일괄소등 스위치의 최근 상태나 보낼 빈 칸을 찾지 못했습니다")
        raise LocalControlError("월패드가 엘리베이터 호출을 접수하지 않았습니다")

    async def _watch_after(
        self, before: dict[BusAddress, dict[str, str]], address: BusAddress, since: float
    ) -> None:
        """명령 뒤 모든 기기가 다시 조회될 때까지 기다렸다가 다른 기기가 바뀌었는지 본다."""
        try:
            deadline = time.monotonic() + CONFIRM_SECONDS
            while time.monotonic() < deadline and any(
                self.monitor.seen_at.get(other, 0) <= since for other in before if other != address
            ):
                await asyncio.sleep(0.05)
            try:
                self._check_others(before, address)
            except LocalAnomalyError as err:
                if self.on_anomaly is not None:
                    self.on_anomaly(address_label(address), err)
        finally:
            self._control_lock.release()

    async def _send(
        self, frame: bytes, is_current: Optional[Callable[[], bool]] = None
    ) -> Optional[float]:
        """다음 빈 칸에 보낸다. 보낸 시각, 못 보냈으면 None."""
        sent = asyncio.get_running_loop().create_future()
        self._outbox = (frame, sent, is_current)
        try:
            return await asyncio.wait_for(sent, SEND_TIMEOUT)
        except asyncio.TimeoutError:
            return None
        finally:
            self._outbox = None

    def _matches(self, address: BusAddress, target: Mapping[str, str]) -> bool:
        reading = self.monitor.readings.get(address)
        return reading is not None and all(reading.values.get(k) == v for k, v in target.items())

    async def _wait_for(self, address: BusAddress, target: Mapping[str, str], sent_at: float) -> bool:
        """보낸 뒤에 기기가 답한 값(제어 응답이나 정기 조회 응답)이 target 과 같으면 True."""
        deadline = time.monotonic() + CONFIRM_SECONDS
        while time.monotonic() < deadline:
            if self.monitor.seen_at.get(address, 0) > sent_at and self._matches(address, target):
                return True
            await asyncio.sleep(0.05)
        return False

    def _check_others(self, before: dict[BusAddress, dict[str, str]], address: BusAddress) -> None:
        now = self.control_states()
        changed = {
            address_label(other): (_describe(values), _describe(now[other]))
            for other, values in before.items()
            if other != address and other in now and now[other] != values
        }
        if changed:
            self.control_enabled = False
            _LOGGER.error("버스 명령 중 다른 기기가 바뀌어 로컬 제어를 끕니다: %s", changed)
            raise LocalAnomalyError(changed)

    def diagnostics(self) -> dict:
        age = None if self.last_frame_at is None else round(time.monotonic() - self.last_frame_at, 1)
        return {
            "host": self.host,
            "port": self.port,
            "connected": self.connected,
            "seconds_since_last_frame": age,
            "frames": self.splitter.frames,
            "dropped_bytes": self.splitter.dropped_bytes,
            "discovered": {kind.value: numbers for kind, numbers in self.monitor.discovered().items()},
            "silent_slots": self.monitor.silent_slots(),
            "send_slots": sorted(slot.hex() for slot in self.monitor.send_slots()),
            "control_enabled": self.control_enabled,
            "protected_on": sorted(self.protected_on),
            "readings": {
                f"{address.kind.value}:{address.number}": dict(reading.values)
                for address, reading in sorted(
                    self.monitor.readings.items(),
                    key=lambda item: (item[0].kind.value, item[0].number),
                )
            },
        }


def _describe(values: Mapping[str, str]) -> str:
    return " ".join(values[k] for k in CONTROLLED_SORTS if k in values)
