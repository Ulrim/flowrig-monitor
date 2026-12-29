"""경보 판정 (요청서 12절).

주기마다 조건을 평가해 발생·해제를 alarms 표에 기록한다.
해제는 조건이 CLEAR_AFTER_S 이상 계속 정상일 때 한다.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from flowrig.collector import Sample
from flowrig.config import TEMPERATURE_KEYS, Config
from flowrig.convert import ChannelState
from flowrig.storage import Storage, now_iso

log = logging.getLogger(__name__)

CLEAR_AFTER_S = 5.0
FLOW_LOW_HOLD_S = 10.0


@dataclass(frozen=True)
class Condition:
    code: str
    active: bool
    message: str
    value: float | None = None
    threshold: float | None = None
    hold_s: float = 0.0  # 이 시간 동안 계속되어야 경보로 본다
    live: str | None = None  # 떠 있는 동안 화면에 보일 글(기록에는 message가 남는다)


@dataclass
class ActiveAlarm:
    id: int | None  # alarms 표의 id. 기록에 실패했으면 None
    code: str
    message: str
    value: float | None
    threshold: float | None
    raised_at: str

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "value": self.value,
            "threshold": self.threshold,
            "raised_at": self.raised_at,
        }


@dataclass
class _State:
    pending_since: float | None = None
    normal_since: float | None = None
    alarm: ActiveAlarm | None = None


def build_conditions(
    config: Config,
    sample: Sample,
    test_running: bool,
    comm_failing_s: dict[str, float | None],
    temp_silent_s: dict[str, float],
    storage: dict[str, Any] | None = None,
    flow_low_muted: bool = False,
) -> list[Condition]:
    """이번 주기의 모든 경보 조건.

    storage는 저장 상태(Recorder.status() 또는 Storage.health()). 주면 저장 실패·저장 파일
    손상·저장 공간 부족 경보를 함께 판정한다. 이 경보들은 센서 채널과 무관하다.
    flow_low_muted는 펌프를 막 켰거나 펌프가 자동으로 멈춰 있어 물이 없는 것이 당연한 때다.
    """
    a = config.alarms
    name = {k: config.channels[k].name for k in config.channel_keys}
    tname = {k: config.temperature[k].name for k in TEMPERATURE_KEYS}
    out: list[Condition] = []

    temps = [t for t in (sample.temp_in_c, sample.temp_tank_c) if t is not None]
    hottest = max(temps) if temps else None
    out.append(
        Condition(
            "TEMP_HIGH",
            hottest is not None and hottest >= a.temp_high_c,
            "수온이 높습니다",
            hottest,
            a.temp_high_c,
        )
    )
    flow = sample.flow_lpm
    out.append(
        Condition(
            "FLOW_LOW",
            test_running and not flow_low_muted and flow is not None and flow < a.flow_low_lpm,
            "시험 중 유량이 낮습니다",
            flow,
            a.flow_low_lpm,
            hold_s=FLOW_LOW_HOLD_S,
        )
    )
    dp = sample.dp_bar
    out.append(
        Condition(
            "DP_HIGH", dp is not None and dp > a.dp_high_bar, "차압이 높습니다", dp, a.dp_high_bar
        )
    )
    p_in = sample.p_in_bar
    out.append(
        Condition(
            "PIN_HIGH",
            p_in is not None and p_in > a.p_in_high_bar,
            "전단 압력이 높습니다",
            p_in,
            a.p_in_high_bar,
        )
    )
    for key in config.channel_keys:
        if key not in sample.channels:
            continue
        r = sample.channels[key]
        out.append(
            Condition(
                f"WIRE_BREAK_{key}",
                r.state is ChannelState.WIRE_BREAK,
                f"{name[key]} 센서 단선",
                r.ma,
                a.wire_break_mA,
            )
        )
        out.append(
            Condition(
                f"OVER_RANGE_{key}",
                r.state is ChannelState.OVER_RANGE,
                f"{name[key]} 센서 범위 초과",
                r.ma,
                a.over_range_mA,
            )
        )
        failing = comm_failing_s.get(key)
        out.append(
            Condition(
                f"COMM_{key}",
                failing is not None and failing >= a.module_timeout_s,
                f"{name[key]} 모듈 무응답",
                failing,
                a.module_timeout_s,
            )
        )
    for key in TEMPERATURE_KEYS:
        silent = temp_silent_s[key]
        out.append(
            Condition(
                f"TEMP_COMM_{key}",
                silent >= a.temp_timeout_s,
                f"{tname[key]} 센서 무응답",
                silent,
                a.temp_timeout_s,
            )
        )
    if storage is not None:
        out.append(
            Condition(
                "STORAGE_FAIL",
                bool(storage.get("failing")),
                "측정값을 저장하지 못하고 있습니다",
                storage.get("write_failures"),
            )
        )
        out.append(
            Condition(
                "STORAGE_DAMAGED",
                storage.get("integrity") == "bad",
                "저장 파일이 손상되었습니다. 프로그램을 다시 시작하세요",
            )
        )
        free = storage.get("free_bytes")
        mb = 1024 * 1024
        out.append(
            Condition(
                "DISK_LOW",
                bool(storage.get("low_space")),
                "저장 공간이 부족합니다",
                None if free is None else round(free / mb),  # 남은 공간(MB)
                round(storage.get("low_space_limit_bytes", 0) / mb),
            )
        )
    return out


class AlarmEngine:
    def __init__(
        self,
        storage: Storage,
        clock: Callable[[], float] = time.monotonic,
        close_open: bool = True,
    ) -> None:
        """close_open: 지난 실행에서 남은 경보를 닫는다(프로그램에서 한 번만 하면 된다)."""
        self._storage = storage
        self._clock = clock
        self._states: dict[str, _State] = {}
        # 아직 저장하지 않은 발생·해제. 화면에는 저장보다 먼저 보인다
        self._writes: deque[tuple[str | None, ActiveAlarm, int | None]] = deque()
        closed = storage.close_open_alarms() if close_open else 0
        if closed:
            log.info("지난 실행에서 남은 경보 %d건을 닫았습니다", closed)

    def active(self) -> list[ActiveAlarm]:
        # 수집 스레드가 고치는 동안 다른 스레드가 읽어도 되게 복사해서 돈다
        return [s.alarm for s in list(self._states.values()) if s.alarm is not None]

    def update(self, conditions: list[Condition], test_id: int | None) -> list[ActiveAlarm]:
        """조건을 반영해 저장까지 하고, 현재 활성 경보 목록을 돌려준다."""
        active = self.apply(conditions, test_id)
        self.flush()
        return active

    def apply(self, conditions: list[Condition], test_id: int | None) -> list[ActiveAlarm]:
        """조건을 메모리에만 반영한다(저장 파일이 막혀 있어도 기다리지 않는다).

        저장은 flush()가 한다. 둘을 다른 스레드에서 불러도 된다(각각 한 스레드에서만).
        """
        now = self._clock()
        for c in conditions:
            st = self._states.setdefault(c.code, _State())
            if c.active:
                st.normal_since = None
                if st.alarm is not None:
                    st.alarm.value = c.value  # 화면에는 최신 값을 보여 준다
                    if c.live is not None:
                        st.alarm.message = c.live
                    continue
                if st.pending_since is None:
                    st.pending_since = now
                if now - st.pending_since >= c.hold_s:
                    st.alarm = self._raise(c, test_id)
            else:
                st.pending_since = None
                if st.alarm is None:
                    continue
                if st.normal_since is None:
                    st.normal_since = now
                if now - st.normal_since >= CLEAR_AFTER_S:
                    self._clear(st.alarm)
                    st.alarm, st.normal_since = None, None
        # 조건 목록에서 사라진 것(설정에서 뺀 채널 등)은 더 판정할 수 없으므로 바로 해제한다
        seen = {c.code for c in conditions}
        for code in [code for code in self._states if code not in seen]:
            st = self._states.pop(code)
            if st.alarm is not None:
                self._clear(st.alarm)
        return self.active()

    def _raise(self, c: Condition, test_id: int | None) -> ActiveAlarm:
        log.warning("경보 발생 %s: %s (값 %s, 기준 %s)", c.code, c.message, c.value, c.threshold)
        alarm = ActiveAlarm(None, c.code, c.live or c.message, c.value, c.threshold, now_iso())
        self._writes.append((c.message, alarm, test_id))
        return alarm

    def _clear(self, alarm: ActiveAlarm) -> None:
        self._writes.append((None, alarm, None))
        log.info("경보 해제 %s", alarm.code)

    def flush(self) -> None:
        """미뤄 둔 발생·해제를 차례대로 저장한다."""
        while self._writes:
            message, alarm, test_id = self._writes.popleft()
            try:
                if message is not None:
                    alarm.id = self._storage.raise_alarm(
                        alarm.code, message, alarm.value, alarm.threshold, test_id
                    )
                elif alarm.id is not None:
                    self._storage.clear_alarm(alarm.id)
            except Exception:
                log.exception("경보 기록 실패: %s", alarm.code)
