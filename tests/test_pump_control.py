"""펌프 명령·감시·시험 연동: 모의 차단기로 프로그램 전체를 돌려 본다(시간은 10분의 1)."""

import dataclasses
import sqlite3
import threading
import time

import pytest

from flowrig.convert import ChannelState
from flowrig.exporting import summary_rows
from flowrig.pump.controller import PumpError
from flowrig.recorder import Recorder
from flowrig.runtime import RequestError
from flowrig.storage import Storage, StorageError
from tests.pump_helpers import FAST, details, finished, quick, running, until

FAST_BUT_PATIENT = dataclasses.replace(FAST, on_confirm_s=5.0, get_timeout_s=0.3)


@pytest.fixture
def pumped(cfg3):
    return quick(cfg3)


def codes(rt):
    return {a["code"] for a in rt.status()["alarms"]}


def off_soon(rt, timeout=3.0):
    return until(lambda: not rt.sim_breaker.breaker.relay, timeout)


# --- 펌프를 연결하지 않았을 때 -----------------------------------------------------------


def test_without_a_pump_nothing_changes(cfg3):
    quick(cfg3, enabled=False)
    before = set(threading.enumerate())  # 앞 시험의 스레드가 막 끝나는 중일 수 있다
    with running(cfg3) as rt:
        assert not rt.pump.is_open
        assert until(lambda: rt.status()["values"])
        status = rt.status()
        assert status["pump"] is None
        assert status["values"]["flow_lpm"] > 5  # 물은 예전처럼 늘 돈다
        started = {t.name for t in set(threading.enumerate()) - before}
        assert started and not [n for n in started if "pump" in n or n == "flowrig-delivery"]
        with pytest.raises(Exception, match="연결되어 있지"):
            rt.start_test("가", None, None, pump=True)
        test = rt.start_test("가", None, None)
        assert until(lambda: rt.storage.summarize(test.id)["samples"] >= 3)
        done = rt.stop_test(test.id)
        assert "pump" not in done.summary and done.pump is None
        assert "펌프" not in rt.storage.csv_text(test.id)
        assert details(rt) == []


# --- 켜고 끄기 ----------------------------------------------------------------------


def test_on_off_and_what_is_recorded(pumped):
    with running(pumped) as rt:
        assert until(lambda: (rt.status()["values"] or {}).get("flow_lpm") == 0.0)
        rt.pump.turn_on()
        assert rt.status()["pump"]["state"] == "on"
        assert until(lambda: rt.status()["pump"]["label"] == "운전 중")
        assert until(lambda: rt.status()["values"]["flow_lpm"] > 5)
        rt.pump.request_off("user")
        assert rt.status()["pump"]["label"] != "꺼짐"  # 확인되기 전에는 꺼졌다고 하지 않는다
        assert rt.pump.wait_off(3)
        assert until(lambda: rt.status()["values"]["flow_lpm"] < 0.5)
        assert details(rt) == ["펌프 켜짐: 화면 조작", "펌프 꺼짐: 화면 조작"]
        assert until(lambda: {r["pump_on"] for r in rt.storage.iter_samples()} >= {0, 1})
        rows = list(rt.storage.iter_samples())
        assert max(r["pump_power_w"] or 0 for r in rows) == 380.0


def test_min_off_time_is_enforced(pumped):
    with running(pumped) as rt:
        rt.config.pump.min_off_s = 1.0
        assert until(lambda: rt.pump.core.min_off_s == 1.0 and not rt.pump.blockers())
        rt.pump.turn_on()
        rt.pump.request_off("user")
        assert rt.pump.wait_off(3)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_min_off"
        assert until(lambda: not rt.pump.blockers(), 3)
        rt.pump.turn_on()


def test_on_that_is_not_confirmed_is_switched_off(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(ignore_commands=True)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_on_failed"
        assert rt.sim_breaker.set_log[-1][1] == {"state": "OFF"}


def test_off_goes_out_at_once_while_an_on_is_waiting(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(delay_s=0.4)
        errors = []

        def press_on():
            try:
                rt.pump.turn_on()
            except PumpError as exc:
                errors.append(exc.code)

        t = threading.Thread(target=press_on)
        t.start()
        assert until(lambda: rt.sim_breaker.set_log[-1][1] == {"state": "ON"})
        began = time.monotonic()
        rt.pump.request_off("user")
        assert time.monotonic() - began < 0.1
        assert rt.sim_breaker.set_log[-1][1] == {"state": "OFF"}
        t.join(5)
        assert errors == ["pump_on_cancelled"]
        assert rt.pump.wait_off(5) and not rt.sim_breaker.breaker.relay


def test_second_on_is_refused_while_the_first_is_running(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(delay_s=0.3)
        t = threading.Thread(target=rt.pump.turn_on)
        t.start()
        assert until(lambda: rt.pump.busy)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_busy"
        t.join(5)
        rt.pump.turn_on()  # 이미 켜져 있으면 아무 일도 없다
        assert [d for _, d in rt.sim_breaker.set_log].count({"state": "ON"}) == 1


def test_old_on_request_is_dropped(pumped):
    with running(pumped) as rt:
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on("user", requested_at=time.monotonic() - 3)
        assert err.value.code == "pump_expired"
        assert not rt.pump.confirmed_on


# --- 자동 정지 -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault,cause",
    [
        (lambda rt: setattr(rt.config.sim, "p_in_high", True), "pressure"),
        (lambda rt: setattr(rt.config.sim, "wire_break", ["PT1"]), "pressure_sensor"),
        (lambda rt: setattr(rt.config.sim, "over_range", ["PT1"]), "pressure_sensor"),
        (lambda rt: setattr(rt.config.sim, "no_response", ["FT1"]), "flow_sensor"),
        (lambda rt: setattr(rt.config.alarms, "temp_high_c", 20.0), "temperature"),
        (lambda rt: rt.sim_breaker.set_fault(dry_run=True), "no_flow"),
        (lambda rt: rt.sim_breaker.set_fault(unreachable=True), "unreachable"),
        (lambda rt: rt.sim_breaker.power_cut(0.1), "breaker_power"),
    ],
)
def test_each_interlock_stops_latches_and_never_restarts(pumped, fault, cause):
    with running(pumped) as rt:
        rt.pump.turn_on()
        assert until(lambda: rt.status()["values"]["flow_lpm"] > 5)
        if cause == "breaker_power":
            rt.sim_breaker.faults.silent_toggle = True
        fault(rt)
        assert until(lambda: rt.pump.core.latched is not None, 8)
        assert rt.pump.core.latched.cause == cause
        if cause != "unreachable":
            assert off_soon(rt)
        assert until(lambda: f"PUMP_AUTO_{cause.upper()}" in codes(rt))
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert "need_ack" in {b["code"] for b in err.value.extra["blockers"]}
        ons = [d for _, d in rt.sim_breaker.set_log].count({"state": "ON"})
        assert ons == 1
        assert rt.pump.ack() is True
        time.sleep(0.3)
        assert [d for _, d in rt.sim_breaker.set_log].count({"state": "ON"}) == ons
        assert any("자동 정지:" in d for d in details(rt))


def test_flow_over_range_does_not_stop_a_healthy_pump(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        rt.config.sim.over_range = ["FT1"]
        assert until(lambda: rt.status()["channels"]["FT1"]["state"] == "over_range")
        time.sleep(2)
        assert rt.pump.confirmed_on


def test_standby_pump_is_shown_as_standby_and_not_stopped(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(standby=True)
        rt.pump.turn_on()
        assert until(lambda: rt.status()["pump"]["label"] == "대기")
        time.sleep(2)
        assert rt.pump.confirmed_on


def test_no_power_reports_means_assume_running(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(no_power=True, dry_run=True)
        until(lambda: not rt.pump.core.power_fresh(rt.pump._clock()), 5)
        rt.pump.turn_on()
        assert rt.status()["pump"]["label"] == "전원 켜짐"
        assert until(lambda: rt.pump.core.latched is not None)
        assert rt.pump.core.latched.cause == "no_flow"


def test_on_is_refused_while_a_stop_condition_is_true(pumped):
    with running(pumped) as rt:
        rt.config.sim.wire_break = ["PT1"]
        assert until(lambda: rt.pump.blockers())
        with pytest.raises(PumpError, match="전단 압력 센서") as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_pressure_sensor"


# --- 서로 감시 -----------------------------------------------------------------------


def test_hung_collector_stops_the_pump(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        gate = threading.Event()
        rt.ai.read_raw = lambda unit: gate.wait(10) or 0
        try:
            assert off_soon(rt)
            assert rt.pump.core.latched.cause == "samples_stale"
        finally:
            gate.set()


def test_hung_supervision_stops_the_pump(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        gate = threading.Event()
        rt.pump.round = lambda: gate.wait(10)
        try:
            assert off_soon(rt)
            assert until(lambda: "PUMP_SUPERVISOR" in codes(rt))
            assert rt.pump.core.latched.cause == "supervisor"
        finally:
            del rt.pump.round
            gate.set()


def test_error_in_one_evaluation_means_off(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()

        def broken(*args):
            raise ZeroDivisionError

        rt.pump._evaluate = broken
        assert off_soon(rt)
        assert rt.pump.core.latched.cause == "evaluate_error"


def test_locked_database_does_not_delay_the_stop(pumped):
    """SD 카드·저장 파일이 막혀 있어도 압력이 넘으면 바로 끈다."""
    with running(pumped) as rt:
        rt.pump.turn_on()
        assert until(lambda: rt.status()["values"]["flow_lpm"] > 5)
        other = sqlite3.connect(rt.storage.path, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        try:
            time.sleep(0.3)
            rt.config.sim.p_in_high = True
            assert off_soon(rt, 1.0)
            assert rt.pump.core.latched.cause == "pressure"
        finally:
            other.rollback()
            other.close()
        assert until(lambda: any("전단 압력 높음" in d for d in details(rt)), 10)


# --- 끄기가 듣지 않을 때 -----------------------------------------------------------------


def test_stop_that_is_ignored_raises_the_alarm_until_it_works(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        rt.sim_breaker.set_fault(ignore_commands=True)
        rt.pump.request_off("user")
        assert until(lambda: "PUMP_STOP_FAIL" in codes(rt), 3)
        pump = rt.status()["pump"]
        assert "꺼지지 않습니다. 차단기 손잡이를 직접 내리세요" in pump["stop_fail"]
        assert pump["label"] == "확인 안 됨" and pump["blocks_update"]
        sent = len(rt.sim_breaker.set_log)
        assert until(lambda: len(rt.sim_breaker.set_log) > sent + 1)
        rt.sim_breaker.toggle(False)  # 사람이 손잡이를 내렸다
        assert until(lambda: "PUMP_STOP_FAIL" not in codes(rt), 5)
        assert rt.status()["pump"]["label"] == "꺼짐"


def test_unreachable_breaker_says_so_with_flow_and_pressure(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        assert until(lambda: rt.status()["values"]["flow_lpm"] > 5)
        rt.sim_breaker.set_fault(unreachable=True)
        rt.pump.request_off("user")
        assert until(lambda: rt.status()["pump"]["stop_fail"], 3)
        text = rt.status()["pump"]["stop_fail"]
        assert "연락이 되지 않습니다" in text and "유량 8" in text.replace("7.9", "8")
        rt.sim_breaker.set_fault(unreachable=False)
        assert until(lambda: rt.pump.confirmed_off, 8) and not rt.sim_breaker.breaker.relay


def test_welded_contact_is_noticed_by_power(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        rt.sim_breaker.set_fault(keeps_running=True)
        rt.pump.request_off("user")
        assert until(lambda: rt.status()["pump"]["stop_fail"], 5)
        assert "꺼지지 않습니다" in rt.status()["pump"]["stop_fail"]
        rt.sim_breaker.set_fault(keeps_running=False)
        assert until(lambda: rt.pump.confirmed_off, 5)


# --- 차단기 손잡이 --------------------------------------------------------------------


def test_local_lever_off_and_on(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        rt.sim_breaker.toggle(False)
        assert until(lambda: rt.pump.confirmed_off)
        assert rt.status()["pump"]["last_stop"]["cause"] == "local"
        time.sleep(1.2)
        rt.sim_breaker.toggle(True)
        assert until(lambda: rt.pump.confirmed_on)
        assert details(rt)[-2:] == ["펌프 꺼짐: 차단기에서 직접", "펌프 켜짐: 차단기에서 직접 켬"]


# --- 시험과 함께 -----------------------------------------------------------------------


def test_volume_target_ends_the_test(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True, target_volume_l=0.1)
        assert test.pump["target_volume_l"] == 0.1
        assert finished(rt, 8)
        done = rt.storage.get_test(test.id)
        assert done.status == "done" and not rt.sim_breaker.breaker.relay
        assert done.summary["pump"]["end_reason"] == "target_volume"
        assert done.summary["total_l"] >= 0.1
        assert done.summary["pump"]["energy_wh"] > 0
        rows = dict(r for r in summary_rows(rt, test.id) if len(r) == 2)
        assert rows["마친 까닭"] == "목표 유량 도달" and rows["목표 유량(L)"] == "0.1"
        head, *lines = rt.storage.csv_text(test.id).splitlines()
        assert head.endswith("펌프 전원,펌프 전력(W),펌프 전류(A),펌프 전압(V)")
        assert sum(",켜짐," in line for line in lines) > len(lines) / 2


def test_uncountable_flow_stops_a_volume_test(pumped):
    with running(pumped) as rt:
        rt.start_test("가", None, None, pump=True, target_volume_l=1000)
        rt.config.sim.over_range = ["FT1"]
        assert until(lambda: rt.pump.core.latched is not None)
        assert rt.pump.core.latched.cause == "flow_uncountable"


def test_interlock_keeps_the_test_open_and_target_counts_only_on_time(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True, target_duration_s=1.5)
        assert until(lambda: rt.pump.test.run_s > 0.7)
        rt.config.sim.p_in_high = True
        assert until(lambda: rt.pump.confirmed_off)
        pump = rt.status()["pump"]
        assert pump["stopped_in_test"] and pump["auto_stop"]["cause"] == "pressure"
        assert rt.recorder.current_test_id == test.id
        ran = rt.pump.test.run_s
        time.sleep(1.0)
        assert rt.pump.test.run_s == ran  # 멈춰 있는 동안은 세지 않는다
        rt.config.sim.p_in_high = False
        rt.pump.ack()
        assert until(lambda: not rt.pump.blockers(), 5)
        rt.pump.turn_on()
        assert finished(rt, 5)
        done = rt.storage.get_test(test.id)
        assert done.summary["pump"]["stops"] == 1
        assert done.summary["pump"]["run_s"] == pytest.approx(1.5, abs=0.3)
        alarms = {a["code"] for a in rt.storage.list_test_alarms(test.id)}
        assert "PUMP_AUTO_PRESSURE" in alarms


def test_ending_a_test_turns_the_pump_off(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        rt.stop_test(test.id)
        assert rt.pump.wait_off(3)
        assert details(rt)[-1] == "펌프 꺼짐: 시험 종료"


def test_pump_failure_means_no_test(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(ignore_commands=True)
        with pytest.raises(PumpError):
            rt.start_test("가", None, None, pump=True)
        assert rt.storage.count_tests() == 0


def test_refused_test_never_switches_the_pump_on(pumped, monkeypatch):
    with running(pumped) as rt:
        with pytest.raises(StorageError):
            rt.start_test("  ", None, None, pump=True)
        monkeypatch.setattr(
            Recorder, "_check_can_record", lambda self: (_ for _ in ()).throw(StorageError("공간"))
        )
        with pytest.raises(StorageError):
            rt.start_test("가", None, None, pump=True)
        assert {"state": "ON"} not in [d for _, d in rt.sim_breaker.set_log]


def test_storage_error_at_start_and_stop_still_switches_off(pumped, monkeypatch):
    with running(pumped) as rt:
        real = Storage.start_test
        monkeypatch.setattr(
            Storage, "start_test", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("x"))
        )
        with pytest.raises(sqlite3.OperationalError):
            rt.start_test("가", None, None, pump=True)
        assert rt.pump.wait_off(3) and rt.recorder.current_test_id is None
        monkeypatch.setattr(Storage, "start_test", real)
        assert until(lambda: not rt.pump.blockers(), 5)
        test = rt.start_test("가", None, None, pump=True)
        stop = Storage.stop_test
        monkeypatch.setattr(
            Storage,
            "stop_test",
            lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("y")),
        )
        with pytest.raises(sqlite3.OperationalError):
            rt.stop_test(test.id)
        assert rt.pump.wait_off(3)
        assert rt.recorder.current_test_id == test.id  # 시험은 열려 있어 다시 끝낼 수 있다
        monkeypatch.setattr(Storage, "stop_test", stop)
        assert rt.stop_test(test.id).status == "done"


def test_target_reached_while_the_breaker_does_not_answer(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True, target_duration_s=0.5)
        rt.sim_breaker.set_fault(ignore_commands=True)
        assert finished(rt, 8)
        assert rt.storage.get_test(test.id).summary["pump"]["stop_unconfirmed"] is True
        assert "PUMP_STOP_FAIL" in codes(rt)
        assert until(lambda: "정지 확인 안 됨" in details(rt)[-1])
        rt.sim_breaker.toggle(False)


def test_resume_after_restart_keeps_the_target_and_leaves_the_pump_off(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True, target_duration_s=2.0)
        assert until(lambda: rt.pump.test.run_s > 0.8)
    with running(pumped) as rt:
        assert rt.recorder.interrupted.id == test.id
        rt.resume_test(test.id)
        assert rt.pump.confirmed_off and rt.status()["pump"]["stopped_in_test"]
        assert rt.pump.test.run_s == pytest.approx(0.9, abs=0.3)
        assert rt.pump.test.target_duration_s == 2.0
        rt.pump.turn_on()
        began = time.monotonic()
        assert finished(rt, 5)
        assert time.monotonic() - began < 1.8


def test_target_without_the_pump_is_refused(pumped):
    with running(pumped) as rt:
        with pytest.raises(Exception, match="함께 켜기") as err:
            rt.start_test("가", None, None, target_duration_s=60)
        assert err.value.code == "target_needs_pump"
        test = rt.start_test("가", None, None)  # 펌프 없이도 시험할 수 있다
        assert not rt.pump.confirmed_on
        rt.stop_test(test.id)


def test_flow_low_alarm_waits_for_the_pump_to_prime(pumped, monkeypatch):
    monkeypatch.setattr("flowrig.alarm.FLOW_LOW_HOLD_S", 0.1)
    with running(pumped) as rt:
        rt.config.pump.stop_on_no_flow = False
        rt.sim_breaker.set_fault(dry_run=True)
        rt.start_test("가", None, None, pump=True)
        time.sleep(0.8)
        assert "FLOW_LOW" not in codes(rt)
        assert until(lambda: "FLOW_LOW" in codes(rt), 3)


# --- 다시 시작·끝내기 -------------------------------------------------------------------


def test_stop_and_start_paths_end_with_the_pump_off(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        fake = rt.sim_breaker
        rt.pump.close()
        assert not fake.breaker.relay and rt.status()["pump"] is None


def test_running_pump_at_start_is_switched_off(pumped, monkeypatch):
    from flowrig.runtime import Runtime

    make = Runtime._make_sim_breaker

    def already_on(self):
        fake = make(self)
        fake.set_relay(True)
        return fake

    monkeypatch.setattr(Runtime, "_make_sim_breaker", already_on)
    with running(pumped) as rt:
        assert not rt.sim_breaker.breaker.relay
        assert {"state": "ON"} not in [d for _, d in rt.sim_breaker.set_log]


def test_make_safe_needs_a_second_confirm_when_off_is_not_confirmed(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        rt.sim_breaker.set_fault(unreachable=True)
        for confirm in (True, False):  # 안내를 보기 전의 confirm은 받지 않는다
            if confirm:
                with pytest.raises(PumpError) as err:
                    rt.pump.make_safe("장치 끄기", confirm=True)
                assert err.value.code == "pump_not_confirmed"
        with pytest.raises(PumpError):
            rt.pump.make_safe("장치 끄기", confirm=False)
        rt.pump.make_safe("장치 끄기", confirm=True)
        assert rt.pump.core.hold  # 이제부터는 켤 수 없다


def test_limit_changes_apply_at_once_and_are_logged(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        assert until(lambda: rt.status()["values"]["p_in_bar"] > 2.3)
        new = rt.file_config.model_copy(deep=True)
        new.pump.stop_pressure_bar = 1.0
        rt.apply_config(new)
        assert until(lambda: rt.pump.core.latched is not None, 3)
        assert "펌프 기준 변경: 정지 압력(bar) 3.43233 → 1" in details(rt)


def test_sensor_channel_states_are_what_the_tests_assume():
    assert {s.value for s in ChannelState} >= {"ok", "over_range", "wire_break", "no_response"}


# --- 검토에서 나온 것들 -------------------------------------------------------------------


def broken_save(monkeypatch):
    """시험을 닫는 저장이 되지 않게 한다. 돌려주는 함수를 부르면 다시 된다."""
    real = Storage.stop_test
    bad = {"on": True}

    def stop(self, *args, **kw):
        if bad["on"]:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *args, **kw)

    monkeypatch.setattr(Storage, "stop_test", stop)
    return lambda: bad.update(on=False)


def test_pump_cannot_be_used_while_a_finished_test_waits_to_be_saved(pumped, monkeypatch):
    repair = broken_save(monkeypatch)
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True, target_duration_s=0.5)
        assert until(lambda: rt.pump.test.end and rt.pump.confirmed_off)
        assert until(lambda: rt.pump.core.min_off_left(rt.pump._clock()) == 0)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_finishing"
        time.sleep(1.1)  # 손잡이로 켠 것으로 받아들여질 만큼
        rt.sim_breaker.toggle(True)  # 이때 손으로 켜도 지켜보는 목표가 없으므로 다시 끈다
        assert until(
            lambda: rt.pump.core.last_stop and rt.pump.core.last_stop.cause == "target_duration"
        )
        assert off_soon(rt) and rt.pump.wait_off(3)
        repair()
        assert finished(rt, 10)
        assert rt.storage.get_test(test.id).status == "done"
        assert not rt.sim_breaker.breaker.relay


def test_ending_a_test_always_switches_off_even_after_a_target(pumped, monkeypatch):
    repair = broken_save(monkeypatch)
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True, target_duration_s=0.5)
        assert until(lambda: rt.pump.test.end and rt.pump.confirmed_off)
        rt.pump._check_targets = lambda *a: None  # 감시가 다시 끄기 전에 사람이 종료를 눌렀다
        time.sleep(1.1)
        rt.sim_breaker.toggle(True)
        assert until(lambda: rt.pump.confirmed_on)
        repair()
        rt.stop_test(test.id)
        assert off_soon(rt) and rt.pump.wait_off(3)


def test_pressure_is_watched_while_on_waits_for_its_answer(pumped):
    """켜졌는데 대답이 사라졌다. 켜짐을 기다리는 시간이 끝나기 전에 압력으로 멈춘다."""
    with running(pumped, timing=FAST_BUT_PATIENT) as rt:
        real, lost = rt.pump._on_device, {"on": True}
        rt.pump._on_device = lambda now, data: None if lost["on"] else real(now, data)
        errors = []

        def press():
            try:
                rt.pump.turn_on()
            except PumpError as exc:
                errors.append(exc)

        t = threading.Thread(target=press)
        t.start()
        assert until(lambda: rt.sim_breaker.breaker.relay)
        rt.config.sim.p_in_high = True
        assert off_soon(rt, 2)  # 켜짐 확인 제한은 5초
        lost["on"] = False
        t.join(5)
        assert errors[0].code == "pump_on_cancelled" and "압력" in str(errors[0])
        assert rt.pump.core.latched.cause == "pressure" and rt.pump.core.latched.value > 4


def test_stop_failure_reaches_the_screen_while_the_database_is_locked(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        assert until(lambda: rt.status()["values"]["flow_lpm"] > 5)
        seen = []
        rt.add_listener(lambda data: seen.append((time.monotonic(), data)))
        other = sqlite3.connect(rt.storage.path, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        try:
            time.sleep(0.3)  # 저장하는 쪽이 모두 막히게
            rt.sim_breaker.set_fault(unreachable=True)
            began = time.monotonic()
            rt.pump.request_off("user")

            def told():
                return [
                    at
                    for at, d in list(seen)
                    if d["pump"]["stop_fail"]
                    and "PUMP_STOP_FAIL" in {a["code"] for a in d["alarms"]}
                ]

            assert until(told, 3)
            assert told()[0] - began < 1.6  # 정해 둔 1초(10분의 1로 줄인 10초)에 바로 이어서
            assert "PUMP_STOP_FAIL" in codes(rt)
            assert rt.status()["last_sample_age_s"] < 1  # 현재값도 멈추지 않는다
        finally:
            other.rollback()
            other.close()
        assert until(
            lambda: {a["code"] for a in rt.storage.list_alarms()} >= {"PUMP_STOP_FAIL"}, 10
        )


def test_auto_stop_never_claims_a_stop_that_is_not_confirmed(pumped):
    def text(rt):
        found = [a for a in rt.status()["alarms"] if a["code"].startswith("PUMP_AUTO_")]
        return found[0]["message"] if found else ""

    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        rt.sim_breaker.set_fault(ignore_commands=True)
        rt.pump.request_off("pressure", 3.6, 3.43)
        assert until(lambda: text(rt))
        assert text(rt) == "펌프를 자동으로 끄는 중입니다: 전단 압력 높음"
        need = [b["message"] for b in rt.pump.blockers() if b["code"] == "need_ack"]
        assert "끄는 중" in need[0] and "멈췄" not in need[0]
        assert until(lambda: rt.status()["pump"]["stop_fail"], 3)
        assert until(lambda: "확인하지 못했습니다" in text(rt))
        assert "멈췄습니다" not in text(rt)
        rt.sim_breaker.toggle(False)
        assert until(lambda: rt.pump.confirmed_off, 5)
        assert until(lambda: text(rt) == "펌프가 자동으로 멈췄습니다: 전단 압력 높음")
        assert until(lambda: rt.storage.list_test_alarms(test.id))
        kept = {a["code"]: a["message"] for a in rt.storage.list_test_alarms(test.id)}
        assert kept["PUMP_AUTO_PRESSURE"] == "펌프 자동 정지: 전단 압력 높음"


def test_power_from_before_the_on_is_not_shown_as_the_current_power(pumped):
    with running(pumped) as rt:
        assert until(lambda: rt.status()["pump"]["power_w"] == 0.0)
        rt.sim_breaker.set_fault(no_power=True)
        rt.pump.turn_on()
        pump = rt.status()["pump"]
        assert (pump["power_w"], pump["current_a"], pump["voltage_v"]) == (None, None, None)
        rt.sim_breaker.set_fault(no_power=False)
        assert until(lambda: rt.status()["pump"]["power_w"] == 380.0)


def test_short_runs_count_the_energy_from_the_moment_of_switching_on(pumped):
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(no_power=True)
        test = rt.start_test("가", None, None, pump=True)
        time.sleep(1.0)
        assert rt.pump.test.energy_wh == 0
        rt.sim_breaker.set_fault(no_power=False)
        assert until(lambda: rt.pump.test.energy_wh > 0)
        time.sleep(0.5)
        run = rt.stop_test(test.id).summary["pump"]
        assert run["energy_wh"] == pytest.approx(380 * run["run_s"] / 3600, rel=0.15)


def test_test_ended_by_hand_notes_a_pump_that_did_not_stop(pumped):
    """꺼지지 않는 것은 시험을 닫은 뒤에야 드러난다. 그래도 그 시험의 기록에 남아야 한다."""
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        rt.sim_breaker.set_fault(ignore_commands=True)
        assert rt.stop_test(test.id).summary["pump"]["stop_unconfirmed"] is False  # 아직 모른다
        assert until(lambda: rt.storage.get_test(test.id).summary["pump"]["stop_unconfirmed"], 4)
        assert rt.storage.get_test(test.id).pump["stop_unconfirmed"] is True
        assert ["주의", "펌프 정지 확인 안 됨"] in summary_rows(rt, test.id)
        rt.sim_breaker.set_fault(ignore_commands=False)
        assert until(lambda: not rt.pump.blockers(), 8)
        second = rt.start_test("나", None, None, pump=True)  # 이미 드러난 뒤에 끝낸 경우
        rt.sim_breaker.set_fault(ignore_commands=True)
        rt.pump.request_off("user")
        assert until(lambda: rt.pump.stop_failed, 3)
        assert rt.stop_test(second.id).summary["pump"]["stop_unconfirmed"] is True
        rt.sim_breaker.set_fault(ignore_commands=False)


def test_normal_end_is_not_marked_as_unconfirmed(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        rt.stop_test(test.id)
        assert rt.pump.wait_off(3)
        time.sleep(1.5)
        assert rt.storage.get_test(test.id).summary["pump"]["stop_unconfirmed"] is False


def test_time_with_the_pump_off_is_counted_and_explained(pumped, monkeypatch):
    monkeypatch.setattr("flowrig.exporting.OFF_NOTE_S", 0.5)
    note = "평균에는 펌프가 멈춰 있던 시간도 들어 있습니다"
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        time.sleep(0.5)
        rt.pump.request_off("user")
        assert until(lambda: rt.pump.test.off_s > 0.8)
        done = rt.stop_test(test.id)
        assert done.summary["pump"]["off_s"] >= 0.8
        assert any(note in str(r[-1]) for r in summary_rows(rt, test.id) if r)
        assert until(lambda: not rt.pump.blockers(), 5)
        whole = rt.start_test("나", None, None, pump=True)
        time.sleep(0.5)
        rt.stop_test(whole.id)
        assert not any(note in str(r[-1]) for r in summary_rows(rt, whole.id) if r)


def test_sensor_meaning_cannot_change_while_the_pump_runs(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        for force in (False, True):
            with pytest.raises(RequestError) as err:
                rt.zero(force=force)
            assert err.value.code == "pump_running"
        with pytest.raises(RequestError) as err:
            rt.calibrate_current("PT1", 4.1, 20.1)
        assert err.value.code == "pump_running"
        for change in (
            lambda c: setattr(c.modbus_ai, "raw_per_mA", 498),
            lambda c: setattr(c.channels["PT1"], "unit_id", 77),
            lambda c: setattr(c.channels["PT1"], "zero", -2.0),
            lambda c: setattr(c.temperature["TT1"], "offset", -30.0),
        ):
            new = rt.file_config.model_copy(deep=True)
            change(new)
            with pytest.raises(RequestError) as err:
                rt.check_config_change(new)
            assert err.value.code == "pump_running"
        new = rt.file_config.model_copy(deep=True)
        new.alarms.temp_high_c = 41  # 기준은 도는 중에도 바꿀 수 있다
        rt.check_config_change(new)
        assert rt.pump.confirmed_on


def test_zero_with_an_unknown_breaker_needs_the_operators_word(pumped, monkeypatch):
    monkeypatch.setattr("flowrig.runtime.ZERO_MIN_SAMPLES", 2)
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(unreachable=True)
        assert until(lambda: rt.status()["pump"]["state"] == "unknown", 8)
        with pytest.raises(RequestError) as err:
            rt.zero()
        assert err.value.code == "pump_unknown"
        assert "zero_after" in rt.zero(force=True)


def test_zero_cannot_move_a_pressure_far_when_a_pump_relies_on_it(pumped):
    """막힌 배관에 남은 압력을 영점으로 지우면 압력 정지가 듣지 않게 된다."""
    with running(pumped) as rt:
        rt.ai.follow_pump(lambda: 1.0)
        rt.config.sim.dp_high = True  # 밸브가 닫혀 전단에만 압력이 남았다
        assert until(lambda: rt.status()["values"]["dp_bar"] > 1)
        with rt._lock:
            rt._recent.clear()
        assert until(lambda: len(rt._recent) >= 6)
        before = rt.file_config.channels["PT1"].zero
        with pytest.raises(RequestError) as err:
            rt.zero(force=True)
        assert err.value.code == "zero_too_large"
        assert rt.file_config.channels["PT1"].zero == before


def test_slow_sampling_never_drives_a_pump(pumped):
    with running(pumped) as rt:
        assert rt.pump._stale_limit() == pytest.approx(0.5)
        rt.config.sample_interval_s = 30.0
        assert rt.pump._stale_limit() == 6.0
        assert "interval" in {b["code"] for b in rt.pump.blockers()}


def test_zero_is_refused_while_a_failed_stop_still_reads_on(pumped):
    with running(pumped) as rt:
        rt.pump.turn_on()
        rt.sim_breaker.set_fault(ignore_commands=True)
        rt.pump.request_off("user")
        assert until(lambda: rt.pump.stop_failed, 3)
        with pytest.raises(RequestError) as err:
            rt.zero(force=True)
        assert err.value.code == "pump_running"
        rt.sim_breaker.set_fault(ignore_commands=False)
