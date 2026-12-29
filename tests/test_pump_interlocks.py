"""자동 정지 조건: 측정값의 차례만 넣어 언제 멈추는지 본다."""

from datetime import datetime

import pytest

from flowrig.collector import Sample
from flowrig.convert import ChannelReading, ChannelState
from flowrig.pump.interlocks import Interlocks, PumpView, flow_present

NORMAL, WIRE, OVER, NONE = (
    ChannelState.OK,
    ChannelState.WIRE_BREAK,
    ChannelState.OVER_RANGE,
    ChannelState.NO_RESPONSE,
)


def reading(state):
    return ChannelReading(state)


def make(t, p_in=2.5, flow=8.0, temp=25.0, dp=0.2, pt=NORMAL, ft=NORMAL):
    return Sample(
        ts=datetime.now().astimezone(),
        channels={"PT1": reading(pt), "PT2": reading(NORMAL), "FT1": reading(ft)},
        p_in_bar=p_in if pt is NORMAL else None,
        p_out_bar=2.3,
        dp_bar=dp,
        flow_lpm=flow if ft is NORMAL else None,
        cond_us=None,
        temp_in_c=temp,
        temp_tank_c=temp,
        total_l=0.0,
        total_epoch=0,
        status=0,
        mono=float(t),
    )


def trip_at(cfg, sample_at, until, standby=lambda t: False, volume=False, on_at=0.0, every=1.0):
    """1초마다 측정, 0.5초마다 판정. 멈춘 (시각, 까닭)을 돌려준다."""
    locks, t, sample = Interlocks(), 0.0, None
    while t <= until:
        if t % every == 0:
            sample = sample_at(t)
        trip = locks.check(t, sample, cfg, PumpView(on_at, standby(t)), volume)
        if trip is not None:
            return t, trip.cause
        t += 0.5
    return None


def test_pressure_trips_after_the_short_delay(cfg):
    assert trip_at(cfg, lambda t: make(t, p_in=3.6 if t >= 10 else 2.5), 60) == (12.0, "pressure")


def test_short_pressure_spike_does_not_trip(cfg):
    assert trip_at(cfg, lambda t: make(t, p_in=3.9 if t == 10 else 2.5), 60) is None


def test_missing_readings_hold_the_pressure_timer(cfg):
    """높음 → 빈 값 → 높음: 빈 값이 시간을 처음으로 되돌리지 않는다."""

    def at(t):
        return make(t, p_in=3.6, pt=NONE if t == 11 else NORMAL) if t >= 10 else make(t)

    assert trip_at(cfg, at, 60) == (12.0, "pressure")


def test_valid_low_reading_resets_the_pressure_timer(cfg):
    assert trip_at(cfg, lambda t: make(t, p_in=3.6 if t % 2 == 0 else 2.5), 60) is None


def test_temperature_follows_the_alarm_limit_unless_set(cfg):
    assert trip_at(cfg, lambda t: make(t, temp=41), 60) == (10.0, "temperature")
    cfg.pump.stop_temp_c = 45
    assert trip_at(cfg, lambda t: make(t, temp=41), 60) is None
    cfg.pump.stop_on_temp = False
    assert trip_at(cfg, lambda t: make(t, temp=60), 60) is None


@pytest.mark.parametrize("state", [WIRE, NONE, OVER])
def test_any_pressure_sensor_fault_trips(cfg, state):
    assert trip_at(cfg, lambda t: make(t, pt=state), 60) == (5.0, "pressure_sensor")


def test_flapping_pressure_sensor_trips(cfg):
    """2초 고장·1초 정상을 되풀이: 5초를 이어서 고장인 적은 없지만 멈춘다."""
    at, cause = trip_at(cfg, lambda t: make(t, pt=NORMAL if t % 3 == 2 else NONE), 60)
    assert cause == "pressure_sensor" and at <= 20


def test_flow_sensor_faults(cfg):
    for state in (WIRE, NONE):
        assert trip_at(cfg, lambda t, s=state: make(t, ft=s), 60) == (10.0, "flow_sensor")


def test_flow_over_range_is_flow_not_a_fault(cfg):
    """펌프는 유량계 범위(25 L/min)보다 많이 보낼 수 있다."""
    assert trip_at(cfg, lambda t: make(t, ft=OVER), 600) is None
    assert flow_present(make(0, ft=OVER), cfg) is True


@pytest.mark.parametrize("state", [OVER, NONE])
def test_uncountable_flow_stops_only_with_a_volume_target(cfg, state):
    cfg.pump.stop_on_flow_sensor = False
    assert trip_at(cfg, lambda t: make(t, ft=state), 60) is None
    assert trip_at(cfg, lambda t: make(t, ft=state), 60, volume=True) == (10.0, "flow_uncountable")


def test_dp_is_an_alarm_only_by_default(cfg):
    assert trip_at(cfg, lambda t: make(t, dp=2.0), 120) is None
    cfg.pump.stop_on_dp = True
    assert trip_at(cfg, lambda t: make(t, dp=2.0), 120) == (10.0, "dp")


# --- 물 없이 돌기 -------------------------------------------------------------------


def test_dry_run_from_the_start_waits_for_priming(cfg):
    assert trip_at(cfg, lambda t: make(t, flow=0.0), 120) == (60.0, "no_flow")


def test_flow_lost_later_trips_quickly(cfg):
    assert trip_at(cfg, lambda t: make(t, flow=8.0 if t < 300 else 0.0), 400) == (315.0, "no_flow")


def test_air_bubble_does_not_trip(cfg):
    assert trip_at(cfg, lambda t: make(t, flow=0.0 if 100 <= t < 110 else 8.0), 200) is None


def test_standby_pump_is_not_a_dry_run(cfg):
    assert trip_at(cfg, lambda t: make(t, flow=0.0), 600, standby=lambda t: True) is None


def test_standby_then_running_starts_a_new_grace_period(cfg):
    at, cause = trip_at(cfg, lambda t: make(t, flow=0.0), 600, standby=lambda t: t < 200)
    assert cause == "no_flow" and 259 <= at <= 261


def test_no_flow_can_be_switched_off(cfg):
    cfg.pump.stop_on_no_flow = False
    assert trip_at(cfg, lambda t: make(t, flow=0.0), 600) is None


def test_new_on_period_starts_all_timers_again(cfg):
    locks = Interlocks()
    for t in range(100):  # 꺼져 있는 동안 압력이 계속 높았다
        locks.feed(make(t, p_in=3.9), cfg, False)
    assert locks.check(100.0, make(100, p_in=3.9), cfg, PumpView(100.0, False), False) is None
    trip = locks.check(102.0, make(102, p_in=3.9), cfg, PumpView(100.0, False), False)
    assert trip.cause == "pressure" and trip.value == 3.9


# --- 켜기 전 -----------------------------------------------------------------------


def test_blockers_name_every_current_condition(cfg):
    def causes(sample, volume=False):
        return [t.cause for t in Interlocks.blockers(sample, cfg, volume)]

    assert causes(None) == ["samples_stale"]
    assert causes(make(0, flow=0.0)) == []  # 켜기 전에는 물이 흐르지 않는 것이 당연하다
    assert causes(make(0, p_in=3.6)) == ["pressure"]
    assert causes(make(0, temp=50, ft=WIRE)) == ["temperature", "flow_sensor"]
    assert causes(make(0, pt=NONE)) == ["pressure_sensor"]
    assert causes(make(0, ft=OVER)) == []
    assert causes(make(0, ft=OVER), volume=True) == ["flow_uncountable"]


# --- 켜짐을 확인하기 전 ------------------------------------------------------------------


def test_everything_but_no_flow_is_watched_before_on_is_confirmed(cfg):
    """대답이 사라져도 접점은 붙었을 수 있다. 압력은 켜라고 보낸 때부터 본다."""
    locks = Interlocks()
    waiting = PumpView(None, False, 100.0)
    assert locks.check(100.0, make(100, p_in=3.9, flow=0.0), cfg, waiting, False) is None
    trip = locks.check(102.0, make(102, p_in=3.9, flow=0.0), cfg, waiting, False)
    assert trip.cause == "pressure" and trip.value == 3.9
    cfg.pump.start_grace_s = 10
    locks = Interlocks()
    for t in range(100, 130):
        assert locks.check(t, make(t, flow=0.0), cfg, waiting, False) is None


def test_confirmation_does_not_restart_the_pressure_timer(cfg):
    locks = Interlocks()
    assert locks.check(100.0, make(100, p_in=3.9), cfg, PumpView(None, False, 100.0), False) is None
    trip = locks.check(102.0, make(102, p_in=3.9), cfg, PumpView(101.5, False, 100.0), False)
    assert trip.cause == "pressure"


def test_priming_time_counts_from_the_confirmation(cfg):
    locks = Interlocks()
    grace = cfg.pump.start_grace_s
    locks.check(100.0, make(100, flow=0.0), cfg, PumpView(None, False, 100.0), False)
    view = PumpView(108.0, False, 100.0)
    at = 108.0 + grace
    assert locks.check(at - 1, make(at - 1, flow=0.0), cfg, view, False) is None
    assert locks.check(at, make(at, flow=0.0), cfg, view, False).cause == "no_flow"
