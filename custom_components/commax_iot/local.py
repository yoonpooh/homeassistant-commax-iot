"""RS485-TCP 브리지(EW11 등)에서 월패드 버스를 듣는 연결.

읽기만 한다. 연결의 쓰기 쪽은 닫을 때만 쓴다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from .rs485 import BusAddress, BusMonitor, BusReading, FrameSplitter, Kind

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 5
READ_SIZE = 1024
RECONNECT_MIN = 1
RECONNECT_MAX = 60
# 월패드가 모든 번호를 한 바퀴 조회하는 데 약 7.5초 걸린다. 한 바퀴보다 길게 듣는다.
PROBE_SECONDS = 10
# 버스 값이 이 시간 안에 들어왔으면 클라우드 값보다 믿는다. 조회 두 바퀴.
FRESH_SECONDS = 15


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
    except (OSError, asyncio.CancelledError):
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

    def fresh_reading(self, address: BusAddress) -> Optional[BusReading]:
        """최근 FRESH_SECONDS 안에 받은 값만 돌려준다."""
        seen = self.monitor.seen_at.get(address)
        if seen is None or time.monotonic() - seen > FRESH_SECONDS:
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
                _LOGGER.info("RS485 브리지 %s:%s 연결됨", self.host, self.port)
                try:
                    if await self._listen(reader):
                        delay = RECONNECT_MIN
                except OSError as err:
                    _LOGGER.warning("RS485 브리지 수신 오류: %s", err)
                finally:
                    self.connected = False
                    await _close(writer)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    async def _listen(self, reader) -> bool:
        """연결이 끊길 때까지 읽는다. 프레임을 하나라도 받았으면 True."""
        got_frame = False
        while data := await reader.read(READ_SIZE):
            for frame in self.splitter.feed(data):
                got_frame = True
                now = self.last_frame_at = time.monotonic()
                reading = self.monitor.handle(frame, now)
                if reading is None:
                    continue
                if reading.address in self._known:
                    self.recent_changes.append((now, reading))
                self._known.add(reading.address)
                if self._on_reading is not None:
                    self._on_reading(reading)
        return got_frame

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
            "readings": {
                f"{address.kind.value}:{address.number}": dict(reading.values)
                for address, reading in sorted(
                    self.monitor.readings.items(),
                    key=lambda item: (item[0].kind.value, item[0].number),
                )
            },
        }
