"""수집 (요청서 8절).

- TemperaturePoller: 느린 수온 센서를 별도 스레드에서 읽어 최신값을 유지한다
- Collector: 주기마다 모듈을 읽어 환산하고 Sample을 구독자에게 전달한다
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime

from flowrig.config import (
    CHANNEL_KEYS,
    FLOW_LOW_CUT_LPM,
    TEMPERATURE_KEYS,
    TEMPERATURE_SOURCE_FIELDS,
    ChannelConfig,
    Config,
    ExtraSensor,
    TemperatureConfig,
    calibration_changes,
)
from flowrig.convert import (
    NO_RESPONSE,
    ChannelReading,
    ChannelState,
    convert_channel,
    cut_low,
    differential,
    status_bits,
    to_bar,
)
from flowrig.drivers.base import AnalogInputDriver, TemperatureDriver

log = logging.getLogger(__name__)

READ_BUDGET_RATIO = 0.7  # 한 주기에서 모듈 읽기에 쓰는 시간의 상한
TEMP_FRESH_S = 5.0  # 이보다 오래된 수온은 빈 값으로 본다
# 적산은 주기 사이의 실제 시간으로 쌓는다. 수집이 이보다 오래 멈췄다 돌아오면 그 사이의
# 유량은 알 수 없으므로 이 시간만큼만 쌓는다(없던 양을 한꺼번에 더하지 않는다)
TOTAL_MAX_GAP_S = 5.0
DELIVERY_MAX = 600  # 저장이 밀릴 때 들고 있는 주기 수(펌프를 연결했을 때만 쓴다)


@dataclass(frozen=True)
class PumpReading:
    """그 주기의 펌프 상태. 펌프를 연결하지 않았으면 Sample.pump 자체가 None이다."""

    on: bool | None  # 켜짐·꺼짐이 확인된 때만 True/False
    power_w: float | None = None
    current_a: float | None = None
    voltage_v: float | None = None


@dataclass(frozen=True)
class Sample:
    """한 주기의 결과. 압력은 bar."""

    ts: datetime  # 현지 시각 + 오프셋
    channels: dict[str, ChannelReading]
    p_in_bar: float | None
    p_out_bar: float | None
    dp_bar: float | None
    flow_lpm: float | None
    cond_us: float | None
    temp_in_c: float | None
    temp_tank_c: float | None
    total_l: float  # 적산 유량. reset_total() 이후 누적
    total_epoch: int  # 적산 유량을 다시 맞출 때마다 1씩 늘어난다
    status: int  # convert.status_bits 참조
    # 주기를 시작한 때의 멈추지 않는 시계 값(초). 벽시계(ts)는 뛸 수 있으므로
    # 경과 시간·최근 몇 초 같은 계산에는 이 값을 쓴다
    mono: float | None = None
    pump: PumpReading | None = None
    # 직접 입력한 센서의 값: {"수위(cm)": 111.0}. 못 읽었으면 None, 그런 센서가 없으면 빈 묶음
    extras: dict[str, float | None] = field(default_factory=dict)


@dataclass
class ModuleStats:
    """통신 점검용 모듈별 통계."""

    last_response_ms: float | None = None
    error_count: int = 0
    failing_since: float | None = None  # 연속 실패가 시작된 시각(monotonic). 정상이면 None


@dataclass
class TimingStats:
    cycles: int = 0
    max_start_error_s: float = 0.0  # 예정 시각 대비 주기 시작 오차의 최대 절댓값
    max_cycle_s: float = 0.0
    overruns: int = 0  # 주기를 넘겨 건너뛴 횟수
    total_gaps: int = 0  # 주기 간격이 너무 벌어져 적산을 일부만 쌓은 횟수


@dataclass
class _TempState:
    value: float | None = None
    read_at: float | None = None  # 마지막으로 읽기에 성공한 시각(monotonic)
    failing: bool = False
    source: tuple | None = None  # 그 값을 읽은 곳(센서 고유번호, 보정, 모듈)


def _source(sensor: TemperatureConfig) -> tuple:
    return tuple(getattr(sensor, f) for f in TEMPERATURE_SOURCE_FIELDS)


class TemperaturePoller:
    """수온 센서를 계속 읽어 최신값을 들고 있는다."""

    def __init__(
        self,
        config: Config,
        driver: TemperatureDriver,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = config
        self._driver = driver
        self._clock = clock
        self._lock = threading.Lock()
        self._state = {key: _TempState() for key in config.temperature}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll_once(self) -> None:
        for key in self._cfg.temperature_keys:
            sensor = self._cfg.temperature[key]
            if sensor.module is not None:
                continue  # 변환 모듈로 읽는 수온은 수집부가 put()으로 넣는다
            state = self._state[key]
            try:
                value = self._driver.read_celsius(sensor.w1_id) + sensor.offset
            except Exception as exc:  # 어떤 오류든 기록하고 다음 센서로
                if not state.failing:
                    log.warning("수온 센서 %s 읽기 실패: %s", key, exc)
                state.failing = True
                continue
            if state.failing:
                log.info("수온 센서 %s 정상으로 돌아옴", key)
            self.put(key, value, sensor)

    def put(self, key: str, value: float, sensor: TemperatureConfig) -> None:
        """읽은 수온을 최신값으로 둔다. sensor는 읽을 때의 설정이다."""
        with self._lock:
            state = self._state[key]
            state.value, state.read_at, state.failing = value, self._clock(), False
            state.source = _source(sensor)

    def latest(self, key: str) -> float | None:
        """최신 수온. 읽은 적이 없거나 너무 오래되었거나, 읽은 뒤 센서를 바꿨으면 None."""
        with self._lock:
            state = self._state[key]
            if state.read_at is None or self._clock() - state.read_at > TEMP_FRESH_S:
                return None
            return state.value if state.source == _source(self._cfg.temperature[key]) else None

    def last_ok_age_s(self, key: str) -> float | None:
        """마지막 성공 이후 지난 시간. 한 번도 못 읽었으면 None."""
        with self._lock:
            read_at = self._state[key].read_at
        return None if read_at is None else self._clock() - read_at

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="flowrig-temp", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        interval = self._cfg.sample_interval_s
        while not self._stop.is_set():
            began = self._clock()
            try:
                self.poll_once()
            except Exception:
                log.exception("수온 읽기 작업 오류")
            self._stop.wait(max(0.1, interval - (self._clock() - began)))

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


@dataclass
class Collector:
    config: Config
    ai: AnalogInputDriver
    temps: TemperaturePoller
    clock: Callable[[], float] = time.monotonic
    stats: dict[str, ModuleStats] = field(init=False)
    timing: TimingStats = field(init=False, default_factory=TimingStats)
    # 펌프 감시. 저장·화면보다 먼저, 수집 스레드에서 바로 불린다(짧게 끝나야 한다)
    watcher: Callable[[Sample], None] | None = None
    pump_reading: Callable[[], PumpReading | None] | None = None
    # True를 돌려주면 저장·경보·화면 전달을 다른 스레드가 한다: 저장이 느려도 측정과 펌프 감시가
    # 멈추지 않는다. 펌프를 연결하지 않았으면 예전처럼 수집 스레드에서 차례로 한다
    detach: Callable[[], bool] = lambda: False

    def __post_init__(self) -> None:
        self._now = self.config  # 이번 주기에 쓰는 설정(주기 도중에 바뀌어도 그대로다)
        # 안 쓰는 채널은 0으로 남는다
        self.stats = {key: ModuleStats() for key in (*CHANNEL_KEYS, *TEMPERATURE_KEYS)}
        self.extra_readings: dict[int, ChannelReading] = {}  # 직접 적은 센서: 모듈 번호 → 마지막 값
        # 모듈 번호 → 마지막으로 읽은 시각과 그때의 설정
        self._extra_at: dict[int, tuple[float, ExtraSensor]] = {}
        self._extra_next = 0
        self.temp_readings: dict[str, ChannelReading] = {}  # 변환 모듈로 읽은 수온의 마지막 상태
        self._subscribers: list[Callable[[Sample], None]] = []
        self._total_l = 0.0
        self._total_lock = threading.Lock()
        self._total_epoch = 0
        self._pending_total: float | None = None
        self._last_mono: float | None = None  # 직전 주기의 시각과 유량 (적산용)
        self._last_flow: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._queue: deque[Sample] = deque(maxlen=DELIVERY_MAX)
        self._queue_cond = threading.Condition()
        self._delivering = False
        self._deliverer: threading.Thread | None = None

    # --- 구독 ---------------------------------------------------------------

    def subscribe(self, callback: Callable[[Sample], None]) -> None:
        """주기마다 Sample을 받을 함수를 등록한다. 수집 스레드에서 불린다."""
        self._subscribers.append(callback)

    def set_total(self, value: float = 0.0) -> int:
        """적산 유량을 value로 맞춘다(시험 시작 시 0, 이어서 기록할 때는 마지막 값).

        다음 주기부터 적용된다. 돌려주는 번호 이상의 total_epoch를 가진 Sample부터
        새 적산값이다. 그보다 작은 번호의 Sample은 맞추기 전에 읽은 것이다.
        """
        with self._total_lock:
            self._pending_total = value
            return self._total_epoch + 1

    # --- 한 주기 -------------------------------------------------------------

    def _read_channel(self, key: str, deadline: float) -> ChannelReading:
        """모듈 하나를 reads_per_sample회 읽어 평균한다.

        실패하면 이 주기 안에서 한 번만 다시 시도한다. 이미 연속 실패 중인 모듈은
        응답 대기로 주기를 잡아먹지 않도록 한 번만 시도한다.
        """
        cfg = self._now
        ch = cfg.channels[key]
        raw = self._read_unit(key, ch.unit_id, cfg.modbus_ai.reads_per_sample, deadline)
        if raw is None:
            return NO_RESPONSE
        return convert_channel(raw, ch, cfg.modbus_ai, cfg.alarms)

    def _read_temperature(self, key: str, deadline: float) -> None:
        """유량계가 전류로 내보내는 수온을 읽는다. 천천히 변하는 값이라 한 번만 읽는다."""
        cfg = self._now
        sensor, module = cfg.temperature[key], cfg.temperature_modules[key]
        raw = self._read_unit(key, module.unit_id, 1, deadline)
        if raw is None:
            self.temp_readings[key] = NO_RESPONSE
            return
        ch = ChannelConfig(
            name=key, unit_id=module.unit_id, min=module.min, max=module.max, unit="C"
        )
        reading = convert_channel(raw, ch, cfg.modbus_ai, cfg.alarms)
        self.temp_readings[key] = reading
        # 단선·범위 초과면 넣지 않는다: 잠시 뒤 수온이 빈 값이 되고 무응답 경보가 난다
        if reading.state is ChannelState.OK and reading.value is not None:
            self.temps.put(key, reading.value + sensor.offset, sensor)

    def _read_extras(self, deadline: float) -> None:
        """직접 적은 센서를 돌아가며 읽는다. 대답 없는 것이 있어도 한 주기에 하나만 기다린다."""
        cfg = self._now
        extras = cfg.extra_sensors
        units = {e.unit_id for e in extras}
        for gone in [u for u in self.extra_readings if u not in units]:
            self.extra_readings.pop(gone, None)
        for turn in range(len(extras)):
            if turn and self.clock() >= deadline:
                break
            extra = extras[self._extra_next % len(extras)]
            self._extra_next += 1
            key = f"X{extra.unit_id}"
            self.stats.setdefault(key, ModuleStats())
            raw = self._read_unit(key, extra.unit_id, 1, deadline)
            if raw is None:
                self.extra_readings[extra.unit_id] = NO_RESPONSE
                break
            ch = ChannelConfig(
                name=extra.name,
                unit_id=extra.unit_id,
                min=extra.min,
                max=extra.max,
                unit=extra.unit,
            )
            self.extra_readings[extra.unit_id] = convert_channel(raw, ch, cfg.modbus_ai, cfg.alarms)
            self._extra_at[extra.unit_id] = (self.clock(), extra)

    def _extra_values(self) -> dict[str, float | None]:
        """기록할 값. 대답 없는 센서가 있으면 돌아가며 읽으므로, 오래된 값은 빈 값으로 본다."""
        now, out = self.clock(), {}
        for extra in self._now.extra_sensors:
            reading = self.extra_readings.get(extra.unit_id)
            read_at, sensor = self._extra_at.get(extra.unit_id, (now, None))
            fresh = sensor == extra and now - read_at <= TEMP_FRESH_S
            value = reading.value if reading is not None and fresh else None
            # 이름과 단위가 같은 센서가 또 있으면 모듈 번호를 붙여 가른다
            label = extra.label if extra.label not in out else f"{extra.label} {extra.unit_id}번"
            out[label] = None if value is None else round(value, 4)
        return out

    def _read_unit(self, key: str, unit_id: int, times: int, deadline: float) -> float | None:
        st = self.stats[key]
        retries_left = 0 if st.failing_since is not None else 1
        raws: list[int] = []
        last_error: Exception | None = None
        while len(raws) < times:
            began = self.clock()
            if raws and began >= deadline:
                break  # 시간 예산 소진: 읽은 만큼만 평균
            try:
                raws.append(self.ai.read_raw(unit_id))
                st.last_response_ms = (self.clock() - began) * 1000.0
            except Exception as exc:  # 드라이버의 어떤 오류든 이 채널의 실패로 처리
                st.error_count += 1
                last_error = exc
                if retries_left == 0:
                    break
                retries_left -= 1
        if not raws:
            if st.failing_since is None:
                st.failing_since = self.clock()
                log.warning("모듈 %s(국번 %d) 무응답: %s", key, unit_id, last_error)
            return None
        if st.failing_since is not None:
            st.failing_since = None
            log.info("모듈 %s(국번 %d) 응답 회복", key, unit_id)
        return sum(raws) / len(raws)

    def run_cycle(self) -> Sample:
        """모듈을 차례로 읽고 Sample을 만든다. 하나가 실패해도 나머지는 계속 읽는다."""
        cfg = self._now = self.config.model_copy()
        began = self.clock()
        budget = cfg.sample_interval_s * READ_BUDGET_RATIO
        readings: dict[str, ChannelReading] = {}
        keys = cfg.channel_keys
        for i, key in enumerate(keys):
            deadline = began + budget * (i + 1) / len(keys)
            readings[key] = self._read_channel(key, deadline)
        for key in cfg.temperature_modules:
            self._read_temperature(key, began + budget)
        self._read_extras(began + budget)

        def pressure(key: str) -> float | None:
            value = readings[key].value if key in readings else None
            return None if value is None else to_bar(value, cfg.channels[key].unit)

        # 유량·전도도는 음수가 있을 수 없다. 0 근처는 0으로 본다(전류 값은 그대로 둔다)
        low_cut = cfg.channels["FT1"].low_cut
        for key, cut in (("FT1", FLOW_LOW_CUT_LPM if low_cut is None else low_cut), ("CT1", 0.0)):
            r = readings.get(key)
            if r is not None and r.value is not None:
                readings[key] = replace(r, value=cut_low(r.value, cut))

        # 쓰는 수온만 상태에 넣는다. 추가하지 않은 센서는 빈 값이고 이상도 아니다
        temps = {key: self.temps.latest(key) for key in cfg.temperature_keys}
        flow = readings["FT1"].value if "FT1" in readings else None
        with self._total_lock:
            dt = None if self._last_mono is None else began - self._last_mono
            if self._pending_total is not None:
                self._total_l, self._pending_total = self._pending_total, None
                self._total_epoch += 1
            elif flow is not None and dt is not None and dt > 0:
                max_gap = max(TOTAL_MAX_GAP_S, 3 * cfg.sample_interval_s)
                if dt > max_gap:
                    self.timing.total_gaps += 1
                    log.warning(
                        "수집이 %.1f초 동안 멈춰 있었습니다. 적산 유량은 %.0f초분만 쌓습니다.",
                        dt,
                        max_gap,
                    )
                    dt = max_gap
                # 사다리꼴 적분. 직전 값을 모르면(무응답 뒤) 지금 값으로 한다
                mean = flow if self._last_flow is None else (self._last_flow + flow) / 2
                self._total_l += mean / 60.0 * dt
            self._last_mono, self._last_flow = began, flow
            total_l, total_epoch = self._total_l, self._total_epoch
        p_in, p_out = pressure("PT1"), pressure("PT2")
        return Sample(
            ts=datetime.now().astimezone(),
            channels=readings,
            p_in_bar=p_in,
            p_out_bar=p_out,
            dp_bar=differential(p_in, p_out),
            flow_lpm=flow,
            cond_us=readings["CT1"].value if "CT1" in readings else None,
            temp_in_c=temps.get("TT1"),
            temp_tank_c=temps.get("TT2"),
            total_l=total_l,
            total_epoch=total_epoch,
            status=status_bits(readings, temps),
            mono=began,
            pump=None if self.pump_reading is None else self.pump_reading(),
            extras=self._extra_values(),
        )

    def _publish(self, sample: Sample) -> None:
        if calibration_changes(self._now, self.config):
            # 읽는 도중에 센서 설정이 바뀌었다. 방금 시작한 시험에 옛 센서의 값이 들지 않게 버린다
            self._last_flow = None
            return
        if self.watcher is not None:
            try:
                self.watcher(sample)
            except Exception:
                log.exception("펌프 감시에 값을 넘기는 중 오류")
        if not self.detach():
            self.flush()  # 방금까지 따로 전달하고 있었으면 순서를 지킨다
            self._deliver(sample)
            return
        with self._queue_cond:
            if len(self._queue) == DELIVERY_MAX:
                log.error("저장이 너무 밀려 가장 오래된 측정값을 버립니다")
            self._queue.append(sample)
            if self._deliverer is None or not self._deliverer.is_alive():
                self._deliverer = threading.Thread(
                    target=self._run_delivery, name="flowrig-delivery", daemon=True
                )
                self._deliverer.start()
            self._queue_cond.notify_all()

    def _run_delivery(self) -> None:
        while True:
            with self._queue_cond:
                while not self._queue:
                    if self._stop.is_set():
                        return
                    self._queue_cond.wait(0.5)
                sample = self._queue.popleft()
                self._delivering = True
            try:
                self._deliver(sample)
            finally:
                with self._queue_cond:
                    self._delivering = False
                    self._queue_cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        """이미 읽은 값의 저장·화면 전달이 끝나기를 기다린다."""
        if threading.current_thread() is self._deliverer:
            return True
        with self._queue_cond:
            return self._queue_cond.wait_for(
                lambda: not self._queue and not self._delivering, timeout
            )

    def _deliver(self, sample: Sample) -> None:
        for callback in self._subscribers:
            try:
                callback(sample)
            except Exception:
                log.exception("수집 결과 전달 중 오류")

    # --- 주기 반복 -----------------------------------------------------------

    def run(self, duration_s: float | None = None) -> None:
        """멈추라고 할 때까지(또는 duration_s 동안) 주기를 반복한다.

        시작 시각에서 주기의 정수배로 다음 시각을 계산하므로 지연이 쌓이지 않는다.
        """
        interval = self.config.sample_interval_s
        t0 = self.clock()
        tick = 0
        while not self._stop.is_set():
            scheduled = t0 + tick * interval
            if duration_s is not None and tick * interval >= duration_s - 1e-9:
                break
            if self._stop.wait(max(0.0, scheduled - self.clock())):
                break
            started = self.clock()
            try:
                self._publish(self.run_cycle())
            except Exception:  # 수집부는 예외로 멈추지 않는다
                log.exception("수집 주기 오류, 다음 주기로 넘어갑니다")
            finished = self.clock()
            t = self.timing
            t.cycles += 1
            t.max_start_error_s = max(t.max_start_error_s, abs(started - scheduled))
            t.max_cycle_s = max(t.max_cycle_s, finished - started)
            next_tick = tick + 1
            if finished > t0 + next_tick * interval:
                # 주기를 넘겼다: 밀린 주기를 몰아서 돌지 않고 다음 정시로 건너뛴다
                next_tick = math.ceil((finished - t0) / interval)
                t.overruns += 1
                if t.overruns == 1 or t.overruns % 60 == 0:
                    log.warning(
                        "수집이 주기(%.1f초)를 넘겼습니다: %.2f초 (누적 %d회)",
                        interval,
                        finished - started,
                        t.overruns,
                    )
            tick = next_tick

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="flowrig-collector", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        """run()이 이번 주기를 마치고 끝나게 한다. 신호 처리기에서 불러도 된다."""
        self._stop.set()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self.flush()

    def failing_for_s(self, key: str) -> float | None:
        """모듈이 연속으로 실패한 시간. 정상이면 None."""
        st = self.stats.get(key)
        since = st.failing_since if st else None
        return None if since is None else self.clock() - since
