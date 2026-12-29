"""자동 정지 조건 판정(순수 계산).

새 측정값(Sample)과 지금 시각을 받아 멈출 까닭이 있으면 Trip을 돌려준다.

- 압력·수온의 시간 재기는 '기준 아래의 정상 값'이 와야만 처음으로 돌아간다. 값이 비는 것은
  시간을 멈추거나 되돌리지 않는다(튀는 센서 때문에 영영 멈추지 않는 일을 막는다).
- 센서 이상은 이어서 고장이거나, 최근 20초의 절반 넘게 고장이면 멈춘다.
- 유량이 유량계 범위를 넘은 것(OVER_RANGE)은 '물이 흐름'이다. 고장이나 물 끊김으로 보지 않는다.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from flowrig.convert import ChannelState

if TYPE_CHECKING:
    from flowrig.collector import Sample
    from flowrig.config import Config

FLAP_WINDOW_S = 20.0
FLAP_SHARE = 0.5


@dataclass(frozen=True)
class Trip:
    cause: str  # core.CAUSE_TEXT의 코드
    value: float | None = None
    threshold: float | None = None


@dataclass(frozen=True)
class PumpView:
    """감시에 필요한 펌프 상태."""

    on_at: float | None  # 이번에 켜짐이 확인된 때. None이면 켜라고 보내고 확인을 기다리는 중
    standby: bool  # 전력을 새로 쟀고 대기 수준이다
    sent_at: float | None = None  # 켜라고 보낸 때. 비우면 on_at과 같다고 본다

    @property
    def since(self) -> float:
        """물이 돌기 시작했을 수 있는 가장 이른 때. 이 값이 바뀌면 새로 켠 것이다."""
        return self.sent_at if self.sent_at is not None else (self.on_at or 0.0)


class _Hold:
    """나쁜 상태가 이어진 시간. 정상 값이 와야만 처음으로 돌아간다."""

    def __init__(self) -> None:
        self.since: float | None = None

    def feed(self, now: float, bad: bool | None) -> None:
        if bad is None:
            return
        if not bad:
            self.since = None
        elif self.since is None:
            self.since = now

    def over(self, now: float, delay: float) -> bool:
        return self.since is not None and now - self.since >= delay


class _Flap:
    """이어진 고장과, 붙었다 떨어졌다 하는 고장을 함께 본다."""

    def __init__(self) -> None:
        self.since: float | None = None
        self._marks: deque[tuple[float, bool]] = deque()

    def feed(self, now: float, bad: bool) -> None:
        self._marks.append((now, bad))
        while len(self._marks) > 1 and self._marks[1][0] <= now - FLAP_WINDOW_S:
            self._marks.popleft()
        if not bad:
            self.since = None
        elif self.since is None:
            self.since = now

    def bad_seconds(self, now: float) -> float:
        total, begin = 0.0, now - FLAP_WINDOW_S
        marks = list(self._marks)
        for i, (at, bad) in enumerate(marks):
            end = marks[i + 1][0] if i + 1 < len(marks) else now
            if bad:
                total += max(0.0, end - max(at, begin))
        return total

    def over(self, now: float, delay: float) -> bool:
        if self.since is not None and now - self.since >= delay:
            return True
        return self.bad_seconds(now) > FLAP_WINDOW_S * FLAP_SHARE


_BAD_PRESSURE = (ChannelState.WIRE_BREAK, ChannelState.NO_RESPONSE, ChannelState.OVER_RANGE)
_BAD_FLOW = (ChannelState.WIRE_BREAK, ChannelState.NO_RESPONSE)


def hottest(sample: Sample) -> float | None:
    temps = [t for t in (sample.temp_in_c, sample.temp_tank_c) if t is not None]
    return max(temps) if temps else None


def _state(sample: Sample, key: str) -> ChannelState:
    """채널의 상태. 값이 아예 없으면 응답 없음으로 본다(모르면 멈추는 쪽)."""
    reading = sample.channels.get(key)
    return ChannelState.NO_RESPONSE if reading is None else reading.state


def temp_missing(sample: Sample, cfg: Config) -> bool:
    """추가한 수온 센서 가운데 읽지 못한 것이 있는가."""
    values = {"TT1": sample.temp_in_c, "TT2": sample.temp_tank_c}
    return any(values[key] is None for key in cfg.temperature_keys)


def temp_limit(cfg: Config) -> float:
    return cfg.alarms.temp_high_c if cfg.pump.stop_temp_c is None else cfg.pump.stop_temp_c


def flow_present(sample: Sample, cfg: Config) -> bool | None:
    """물이 흐르는가. 알 수 없으면 None. 범위를 넘은 것은 '흐름'이다."""
    reading = sample.channels.get("FT1")
    if reading is not None and reading.state is ChannelState.OVER_RANGE:
        return True
    if sample.flow_lpm is None:
        return None
    return sample.flow_lpm >= cfg.pump.no_flow_lpm


class Interlocks:
    def __init__(self) -> None:
        self._pressure = _Hold()
        self._temp = _Hold()
        self._dp = _Hold()
        self._pt = _Flap()
        self._ft = _Flap()
        self._tt = _Hold()
        self._uncount = _Hold()
        self._sample_mono: float | None = None
        self._since: float | None = None
        self._confirmed = False  # 이번에 켠 것이 확인됐다(물 끊김은 그때부터 센다)
        self._grace_from = 0.0
        self._flow_seen = False
        self._no_flow_since: float | None = None
        self._last_flow: bool | None = None

    # --- 켜기 전에 보는 것 ----------------------------------------------------------

    @staticmethod
    def blockers(sample: Sample | None, cfg: Config, volume_target: bool) -> list[Trip]:
        """지금 이 순간 참인 정지 조건(물 끊김 제외). 하나라도 있으면 켤 수 없다."""
        if sample is None:
            return [Trip("samples_stale")]
        p, out = cfg.pump, []
        pt, ft = _state(sample, "PT1"), _state(sample, "FT1")
        if p.stop_on_pressure_sensor and pt in _BAD_PRESSURE:
            out.append(Trip("pressure_sensor"))
        if sample.p_in_bar is not None and sample.p_in_bar > p.stop_pressure_bar:
            out.append(Trip("pressure", sample.p_in_bar, p.stop_pressure_bar))
        hot = hottest(sample)
        if p.stop_on_temp and hot is not None and hot >= temp_limit(cfg):
            out.append(Trip("temperature", hot, temp_limit(cfg)))
        if p.stop_on_flow_sensor and ft in _BAD_FLOW:
            out.append(Trip("flow_sensor"))
        elif volume_target and sample.flow_lpm is None:
            out.append(Trip("flow_uncountable"))
        if p.stop_on_temp_sensor and temp_missing(sample, cfg):
            out.append(Trip("temp_sensor"))
        if p.stop_on_dp and sample.dp_bar is not None and sample.dp_bar > cfg.alarms.dp_high_bar:
            out.append(Trip("dp", sample.dp_bar, cfg.alarms.dp_high_bar))
        return out

    # --- 켜져 있는 동안 ------------------------------------------------------------

    def feed(self, sample: Sample, cfg: Config, volume_target: bool) -> None:
        """새 측정값을 반영한다. 펌프가 꺼져 있어도 부른다(고장 이력을 이어 간다)."""
        at = sample.mono if sample.mono is not None else 0.0
        if at == self._sample_mono:
            return
        self._sample_mono = at
        p = cfg.pump
        p_in, hot, dp = sample.p_in_bar, hottest(sample), sample.dp_bar
        self._pressure.feed(at, None if p_in is None else p_in > p.stop_pressure_bar)
        self._temp.feed(at, None if hot is None else hot >= temp_limit(cfg))
        self._dp.feed(at, None if dp is None else dp > cfg.alarms.dp_high_bar)
        self._pt.feed(at, _state(sample, "PT1") in _BAD_PRESSURE)
        self._ft.feed(at, _state(sample, "FT1") in _BAD_FLOW)
        self._tt.feed(at, temp_missing(sample, cfg))
        self._uncount.feed(at, volume_target and sample.flow_lpm is None)
        self._last_flow = flow_present(sample, cfg)

    def _start_period(self, view: PumpView) -> None:
        """새로 켰다. 압력·수온·센서 이상의 시간은 켜라고 보낸 때부터 다시 센다."""
        self._since = view.since
        self._confirmed = False
        self._flow_seen = False
        self._no_flow_since = None
        for hold in (self._pressure, self._temp, self._dp, self._tt, self._uncount):
            if hold.since is not None:
                hold.since = max(hold.since, view.since)
        self._pt, self._ft = _Flap(), _Flap()

    def check(
        self, now: float, sample: Sample, cfg: Config, view: PumpView, volume_target: bool
    ) -> Trip | None:
        """켜라고 보낸 때부터 감시 주기마다 부른다.

        차단기의 대답이 늦거나 사라져도 접점은 이미 붙었을 수 있다. 그래서 물 끊김을 뺀
        모든 조건을 확인 전부터 보고, 확인됐다고 시간을 다시 세지 않는다.
        """
        if view.since != self._since:
            self._start_period(view)
            self._sample_mono = None  # 지금 값부터 새 기간에 다시 반영한다
        if view.on_at is not None and not self._confirmed:
            self._confirmed = True
            self._grace_from = view.on_at
        self.feed(sample, cfg, volume_target)
        p = cfg.pump
        if self._pressure.over(now, p.stop_pressure_delay_s):
            return Trip("pressure", sample.p_in_bar, p.stop_pressure_bar)
        if p.stop_on_pressure_sensor and self._pt.over(now, p.pressure_sensor_delay_s):
            return Trip("pressure_sensor")
        if p.stop_on_temp and self._temp.over(now, p.stop_temp_delay_s):
            return Trip("temperature", hottest(sample), temp_limit(cfg))
        if p.stop_on_flow_sensor and self._ft.over(now, p.flow_sensor_delay_s):
            return Trip("flow_sensor")
        if volume_target and self._uncount.over(now, p.volume_unknown_delay_s):
            return Trip("flow_uncountable")
        if p.stop_on_temp_sensor and self._tt.over(now, p.temp_sensor_delay_s):
            return Trip("temp_sensor")
        if p.stop_on_dp and self._dp.over(now, p.stop_dp_delay_s):
            return Trip("dp", sample.dp_bar, cfg.alarms.dp_high_bar)
        if p.stop_on_no_flow and self._confirmed:
            return self._no_flow(now, sample, cfg, view)
        return None

    def _no_flow(self, now: float, sample: Sample, cfg: Config, view: PumpView) -> Trip | None:
        p = cfg.pump
        if self._last_flow is True:
            self._flow_seen = True
            self._no_flow_since = None
            return None
        if view.standby:
            # 펌프가 스스로 멈춰 있다(전원만 들어옴). 다시 돌기 시작하면 그때부터 센다
            self._grace_from = now
            self._no_flow_since = None
            return None
        if self._last_flow is None:
            return None  # 유량을 모른다: 센서 이상 쪽에서 판정한다
        if self._no_flow_since is None:
            self._no_flow_since = max(self._grace_from, sample.mono or now)
        if not self._flow_seen:
            tripped = now - self._grace_from >= p.start_grace_s
        else:
            tripped = now - self._no_flow_since >= p.no_flow_delay_s
        return Trip("no_flow", sample.flow_lpm, p.no_flow_lpm) if tripped else None

    @property
    def flow_seen(self) -> bool:
        """이번에 켠 뒤 물이 한 번이라도 흘렀는가."""
        return self._flow_seen
