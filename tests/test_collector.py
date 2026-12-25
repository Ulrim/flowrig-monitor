import threading
import time

import pytest

from flowrig.collector import TEMP_FRESH_S, TOTAL_MAX_GAP_S, Collector, TemperaturePoller
from flowrig.config import apply_sim_env
from flowrig.convert import ChannelState
from flowrig.drivers.base import AnalogInputDriver, DriverError, TemperatureDriver
from flowrig.drivers.simulator import create_sim_drivers


class ScriptedAI(AnalogInputDriver):
    """국번별로 정해 준 값을 돌려준다. 값이 예외면 던진다."""

    def __init__(self, clock=None, read_s: float = 0.0) -> None:
        self.values: dict[int, object] = {1: 32000, 2: 31900, 3: 32992, 4: 31992}
        self.calls: list[int] = []
        self.clock = clock
        self.read_s = read_s

    def read_raw(self, unit_id: int) -> int:
        self.calls.append(unit_id)
        if self.clock is not None:
            self.clock.now += self.read_s
        value = self.values[unit_id]
        if callable(value):
            value = value()
        if isinstance(value, Exception):
            raise value
        return value


class FixedTemp(TemperatureDriver):
    def __init__(self) -> None:
        self.values: dict[str, object] = {"28-000000000001": 21.0, "28-000000000002": 22.0}

    def read_celsius(self, w1_id: str) -> float:
        value = self.values[w1_id]
        if isinstance(value, Exception):
            raise value
        return value

    def list_sensors(self) -> list[str]:
        return sorted(self.values)


@pytest.fixture
def rig(cfg, clock):
    ai, temp = ScriptedAI(clock), FixedTemp()
    poller = TemperaturePoller(cfg, temp, clock=clock)
    poller.poll_once()
    return Collector(cfg, ai, poller, clock=clock), ai, temp, poller


def test_cycle_converts_all_channels(rig, cfg):
    collector, ai, _, _ = rig
    s = collector.run_cycle()
    assert ai.calls == [1] * 5 + [2] * 5 + [3] * 5 + [4] * 5
    assert s.p_in_bar == pytest.approx(((32000 - 30000) / 249 - 4) / 16 * 10 * 0.980665)
    assert s.dp_bar == pytest.approx(s.p_in_bar - s.p_out_bar)
    assert s.flow_lpm == pytest.approx(((32992 - 30000) / 249 - 4) / 16 * 25)
    assert s.cond_us == pytest.approx(250.0, abs=0.1)
    assert (s.temp_in_c, s.temp_tank_c) == (21.0, 22.0)
    assert s.status == 0
    assert s.ts.utcoffset() is not None


def test_reads_are_averaged(rig):
    collector, ai, _, _ = rig
    values = iter([33000, 33010, 33020, 33030, 33040])
    ai.values[3] = lambda: next(values)
    s = collector.run_cycle()
    assert s.channels["FT1"].raw == pytest.approx(33020)


def test_one_module_failing_does_not_stop_others(rig):
    collector, ai, _, _ = rig
    ai.values[2] = DriverError("무응답")
    s = collector.run_cycle()
    assert s.channels["PT2"].state is ChannelState.NO_RESPONSE
    assert s.p_out_bar is None and s.dp_bar is None
    assert s.p_in_bar is not None and s.flow_lpm is not None and s.cond_us is not None
    assert s.status == 1 << 9
    # 첫 실패 주기: 1회 재시도 후 다음 채널로
    assert ai.calls.count(2) == 2
    assert collector.stats["PT2"].error_count == 2
    # 연속 실패 중에는 한 번만 시도한다
    ai.calls.clear()
    collector.run_cycle()
    assert ai.calls.count(2) == 1
    assert collector.stats["PT2"].error_count == 3


def test_single_glitch_is_retried_within_cycle(rig):
    collector, ai, _, _ = rig
    answers = iter([DriverError("CRC"), 32000, 32000, 32000, 32000, 32000])
    ai.values[1] = lambda: next(answers)
    s = collector.run_cycle()
    assert s.channels["PT1"].state is ChannelState.OK
    assert collector.stats["PT1"].error_count == 1
    assert collector.stats["PT1"].failing_since is None


def test_unexpected_driver_exception_is_contained(rig):
    collector, ai, _, _ = rig
    ai.values[1] = RuntimeError("예상 못 한 오류")
    s = collector.run_cycle()
    assert s.channels["PT1"].state is ChannelState.NO_RESPONSE
    assert s.flow_lpm is not None


def test_failing_duration_and_recovery(rig, clock):
    collector, ai, _, _ = rig
    ai.values[4] = DriverError("무응답")
    collector.run_cycle()
    clock.now += 6
    collector.run_cycle()
    assert collector.failing_for_s("CT1") == pytest.approx(6, abs=0.1)
    ai.values[4] = 31992
    s = collector.run_cycle()
    assert collector.failing_for_s("CT1") is None
    assert s.cond_us is not None


def test_wire_break_gives_empty_value_but_keeps_current(rig):
    collector, ai, _, _ = rig
    ai.values[1] = 30000
    s = collector.run_cycle()
    assert s.channels["PT1"].state is ChannelState.WIRE_BREAK
    assert s.p_in_bar is None and s.dp_bar is None
    assert s.channels["PT1"].ma == pytest.approx(0.0)
    assert s.status == 1 << 0


def test_read_budget_limits_slow_modules(cfg, clock):
    # 한 번 읽는 데 60 ms 걸리면 채널당 예산(0.7초/4 = 175 ms) 안에서 3번만 읽는다
    ai = ScriptedAI(clock, read_s=0.06)
    collector = Collector(cfg, ai, TemperaturePoller(cfg, FixedTemp(), clock=clock), clock=clock)
    began = clock.now
    s = collector.run_cycle()
    assert clock.now - began <= 0.7 + 0.06
    assert all(r.state is ChannelState.OK for r in s.channels.values())
    assert len(ai.calls) < 20
    assert collector.stats["PT1"].last_response_ms == pytest.approx(60)


def test_total_flow_integrates_and_resets(rig, clock):
    collector, ai, _, _ = rig
    flow = ((32992 - 30000) / 249 - 4) / 16 * 25

    def cycle():
        clock.now += 1
        return collector.run_cycle()

    assert cycle().total_l == 0.0  # 첫 주기는 지난 시간을 모르므로 더하지 않는다
    for _ in range(60):
        s = cycle()
    assert s.total_l == pytest.approx(flow)  # 1분 → 유량(L/min)과 같은 양
    ai.values[3] = DriverError("무응답")  # 빈 값은 더하지 않는다
    assert cycle().total_l == pytest.approx(flow)
    assert cycle().total_epoch == 0
    assert collector.set_total() == 1
    s = cycle()
    assert (s.total_l, s.total_epoch) == (0.0, 1)
    assert collector.set_total(12.5) == 2
    s = cycle()
    assert (s.total_l, s.total_epoch) == (12.5, 2)
    ai.values[3] = 32992
    assert cycle().total_l == pytest.approx(12.5 + flow / 60)  # 무응답 뒤에는 지금 값으로


def raw_for(ma: float) -> float:
    return 30000 + 249 * ma


def test_total_uses_real_elapsed_time_between_cycles(rig, clock):
    """주기를 건너뛰어도(저장 지연 등) 그 시간만큼의 유량이 적산에 들어간다."""
    collector, ai, _, _ = rig
    flow = ((32992 - 30000) / 249 - 4) / 16 * 25
    collector.run_cycle()
    clock.now += 3  # 두 주기를 건너뛰었다
    assert collector.run_cycle().total_l == pytest.approx(flow / 60 * 3)
    clock.now += 0.25  # 주기보다 짧은 간격도 그대로
    assert collector.run_cycle().total_l == pytest.approx(flow / 60 * 3.25)
    assert collector.timing.total_gaps == 0


def test_total_is_capped_after_long_stall(rig, clock, caplog):
    """오래 멈췄다 돌아오면 그 사이 유량은 모른다. 없던 양을 한꺼번에 더하지 않는다."""
    collector, _, _, _ = rig
    flow = ((32992 - 30000) / 249 - 4) / 16 * 25
    collector.run_cycle()
    clock.now += 3600
    s = collector.run_cycle()
    assert s.total_l == pytest.approx(flow / 60 * TOTAL_MAX_GAP_S)
    assert collector.timing.total_gaps == 1
    assert "적산 유량" in caplog.text


def test_total_is_trapezoidal(rig, clock):
    collector, ai, _, _ = rig
    ai.values[3] = raw_for(4 + 16 * 6 / 25)  # 6 L/min
    collector.run_cycle()
    ai.values[3] = raw_for(4 + 16 * 12 / 25)  # 12 L/min
    clock.now += 1
    s = collector.run_cycle()
    assert s.flow_lpm == pytest.approx(12.0)
    assert s.total_l == pytest.approx((6 + 12) / 2 / 60)


def test_slightly_below_4ma_is_zero_flow_not_negative(rig, clock):
    """4 mA보다 조금 낮은 전류(단선 기준보다는 높음): 유량 0, 적산은 줄지 않는다."""
    collector, ai, _, _ = rig
    ai.values[3] = raw_for(3.9)
    ai.values[4] = raw_for(3.9)
    ai.values[1] = raw_for(3.9)
    totals = []
    for _ in range(120):
        clock.now += 1
        s = collector.run_cycle()
        totals.append(s.total_l)
    assert s.flow_lpm == 0.0 and s.cond_us == 0.0
    assert totals == [0.0] * 120
    assert s.channels["FT1"].state is ChannelState.OK
    assert s.channels["FT1"].value == 0.0
    assert s.channels["FT1"].ma == pytest.approx(3.9)  # 전류는 원래 값을 보여 준다
    assert s.status & 0xFFF == 0  # 채널 상태는 모두 정상
    # 압력은 영점 맞춤에 음수 값이 필요하므로 자르지 않는다
    assert s.p_in_bar == pytest.approx(-0.1 / 16 * 10 * 0.980665)


def test_low_flow_cutoff(rig, clock, cfg):
    """0 근처의 작은 양수도 0으로 본다(음수만 자르면 잡음의 양수 쪽만 쌓인다)."""
    collector, ai, _, _ = rig
    ai.values[3] = raw_for(4 + 16 * 0.04 / 25)  # 0.04 L/min < 기본 기준 0.05
    collector.run_cycle()
    clock.now += 60
    s = collector.run_cycle()
    assert (s.flow_lpm, s.total_l) == (0.0, 0.0)
    ai.values[3] = raw_for(4 + 16 * 0.06 / 25)
    assert collector.run_cycle().flow_lpm == pytest.approx(0.06)

    cfg.channels["FT1"].low_cut = 0.5  # 설정으로 기준을 바꿀 수 있다
    ai.values[3] = raw_for(4 + 16 * 0.4 / 25)
    assert collector.run_cycle().flow_lpm == 0.0
    cfg.channels["FT1"].low_cut = 0.0  # 0이면 음수만 자른다
    assert collector.run_cycle().flow_lpm == pytest.approx(0.4)
    ai.values[3] = raw_for(3.95)
    assert collector.run_cycle().flow_lpm == 0.0


def test_sample_carries_monotonic_stamp(rig, clock):
    collector, _, _, _ = rig
    clock.now = 4321.5
    assert collector.run_cycle().mono == 4321.5


def test_temperature_offset_stale_and_failure(cfg, clock):
    cfg.temperature["TT1"].offset = 0.5
    temp = FixedTemp()
    poller = TemperaturePoller(cfg, temp, clock=clock)
    assert poller.latest("TT1") is None and poller.last_ok_age_s("TT1") is None
    poller.poll_once()
    assert poller.latest("TT1") == 21.5
    temp.values["28-000000000001"] = DriverError("CRC")
    clock.now += TEMP_FRESH_S - 1
    poller.poll_once()
    assert poller.latest("TT1") == 21.5  # 잠깐의 실패는 최근 값으로 버틴다
    assert poller.latest("TT2") == 22.0
    clock.now += 2
    poller.poll_once()
    assert poller.latest("TT1") is None
    assert poller.last_ok_age_s("TT1") == pytest.approx(TEMP_FRESH_S + 1)
    collector = Collector(cfg, ScriptedAI(clock), poller, clock=clock)
    s = collector.run_cycle()
    assert s.temp_in_c is None and s.temp_tank_c == 22.0
    assert s.status == 1 << 12


def test_slow_temperature_does_not_block_cycle(cfg):
    class SlowTemp(FixedTemp):
        def read_celsius(self, w1_id: str) -> float:
            time.sleep(0.75)
            return 20.0

    cfg.sample_interval_s = 0.2
    poller = TemperaturePoller(cfg, SlowTemp())
    collector = Collector(cfg, ScriptedAI(), poller)
    poller.start()
    try:
        collector.run(duration_s=1.0)
    finally:
        poller.stop()
    assert collector.timing.cycles == 5
    assert collector.timing.max_cycle_s < 0.05


def test_subscriber_error_does_not_stop_loop(cfg):
    cfg.sample_interval_s = 0.05
    collector = Collector(cfg, ScriptedAI(), TemperaturePoller(cfg, FixedTemp()))
    got = []

    def bad(sample):
        raise RuntimeError("구독자 오류")

    collector.subscribe(bad)
    collector.subscribe(got.append)
    collector.run(duration_s=0.2)
    assert len(got) == 4


def test_cycle_exception_does_not_stop_loop(cfg, monkeypatch):
    cfg.sample_interval_s = 0.05
    collector = Collector(cfg, ScriptedAI(), TemperaturePoller(cfg, FixedTemp()))
    original, n = collector.run_cycle, 0

    def flaky():
        nonlocal n
        n += 1
        if n == 2:
            raise RuntimeError("주기 오류")
        return original()

    monkeypatch.setattr(collector, "run_cycle", flaky)
    got = []
    collector.subscribe(got.append)
    collector.run(duration_s=0.2)
    assert n == 4 and len(got) == 3


def test_overrun_skips_to_next_tick_without_backlog(cfg):
    cfg.sample_interval_s = 0.1
    ai = ScriptedAI()
    slow_once = iter([0.25])

    def slow_read():
        time.sleep(next(slow_once, 0))
        return 32000

    ai.values[1] = slow_read
    collector = Collector(cfg, ai, TemperaturePoller(cfg, FixedTemp()))
    stamps = []
    collector.subscribe(lambda s: stamps.append(time.monotonic()))
    collector.run(duration_s=0.8)
    assert collector.timing.overruns == 1
    assert collector.timing.cycles == len(stamps) == 6  # 0, (0.1·0.2 건너뜀) 0.3 … 0.7
    gaps = [b - a for a, b in zip(stamps[1:], stamps[2:], strict=False)]
    assert all(g == pytest.approx(0.1, abs=0.03) for g in gaps)  # 몰아서 돌지 않는다


def test_start_stop_thread(cfg):
    cfg.sample_interval_s = 0.05
    collector = Collector(cfg, ScriptedAI(), TemperaturePoller(cfg, FixedTemp()))
    seen = threading.Event()
    collector.subscribe(lambda s: seen.set())
    collector.start()
    assert seen.wait(1)
    collector.stop()
    cycles = collector.timing.cycles
    time.sleep(0.15)
    assert collector.timing.cycles == cycles


def _timing_run(cfg, seconds: float):
    """모듈 읽기 한 번에 20 ms(9600 bps 실측 수준)가 걸리는 조건으로 수집을 돌린다."""
    cfg.sim.read_delay_ms = 20
    ai, temp = create_sim_drivers(apply_sim_env(cfg, {}))
    poller = TemperaturePoller(cfg, temp)
    collector = Collector(cfg, ai, poller)
    stamps = []
    collector.subscribe(lambda s: stamps.append(time.monotonic()))
    poller.start()
    try:
        collector.run(duration_s=seconds)
    finally:
        poller.stop()
    return collector, stamps


def _assert_period(collector, stamps, seconds):
    assert collector.timing.cycles == seconds
    assert collector.timing.overruns == 0
    assert collector.timing.max_start_error_s < 0.05
    periods = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
    assert all(abs(p - 1.0) < 0.05 for p in periods)
    assert abs((stamps[-1] - stamps[0]) - (seconds - 1)) < 0.05  # 지연이 쌓이지 않는다


def test_period_short(cfg):
    _assert_period(*_timing_run(cfg, 3), 3)


@pytest.mark.slow
def test_period_60s(cfg):
    """1단계 완료 기준: 60초 실행 시 주기 오차 ±50 ms 이내."""
    _assert_period(*_timing_run(cfg, 60), 60)
