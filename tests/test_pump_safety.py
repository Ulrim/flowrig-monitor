"""안전 검토에서 나온 것들: 시험 끝내기는 한 번에 하나만, 잠금과 통신이 서로를 기다리지 않는다,
확인을 그만두면 바로 끈다, 걸어 둔 타이머가 끝날 때까지 저절로 켜진 펌프를 끈다.

모두 모의다: 가짜 차단기를 프로그램 안에서, 또는 진짜 mosquitto를 사이에 두고 쓴다.
"""

import json
import signal
import socket
import sqlite3
import threading
import time
from dataclasses import replace

import paho.mqtt.client as mqtt
import pytest
from fastapi.testclient import TestClient

from flowrig.api import create_app
from flowrig.pump.controller import PumpController, PumpError
from flowrig.pump.transport import PahoTransport
from flowrig.storage import Storage
from tests.pump_helpers import FAST, Broker, FakeZ2M, details, finished, quick, running, until
from tests.test_pump_mqtt import MQTT, App, published, side_client
from tests.test_pump_setup import installed

needs_broker = pytest.mark.skipif(not Broker.available(), reason="mosquitto가 없습니다")
LOCKED = "database is locked"


@pytest.fixture
def pumped(cfg3):
    return quick(cfg3)


@pytest.fixture
def broker(tmp_path):
    b = Broker(tmp_path).start()
    yield b
    b.stop()


@pytest.fixture
def z2m(broker):
    z = FakeZ2M(broker.port).start()
    yield z
    z.stop()


@pytest.fixture
def linked(cfg3, broker):
    quick(cfg3).pump.mqtt.port = broker.port
    return cfg3


class Saving:
    """시험을 닫는 저장을 마음대로: 부르는 차례마다 할 일을 정해 둔다."""

    def __init__(self, monkeypatch, *steps):
        real, self.calls, self.steps = Storage.stop_test, 0, list(steps)

        def stop(store, *args, **kw):
            self.calls += 1
            step = self.steps.pop(0) if self.steps else None
            if step is not None:
                step(lambda: real(store, *args, **kw))
            return real(store, *args, **kw)

        monkeypatch.setattr(Storage, "stop_test", stop)


def fails(_save):
    raise sqlite3.OperationalError(LOCKED)


def saved_but_fails(save):
    save()
    raise sqlite3.OperationalError(LOCKED)


def in_thread(work, *args):
    """따로 돌린다. 결과나 예외가 담길 목록과 스레드를 돌려준다."""
    out = []

    def run():
        try:
            out.append(work(*args))
        except Exception as exc:
            out.append(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return out, t


def refused(rt):
    """켜기가 '끝내는 중'이라는 까닭으로 거절되는가."""
    try:
        rt.pump.turn_on()
    except PumpError as exc:
        return "finishing" in [b["code"] for b in exc.extra.get("blockers", [])]
    return False


# --- 시험 끝내기는 한 번에 하나만 ----------------------------------------------------------


def test_on_is_refused_while_the_end_of_a_reached_target_waits_for_storage(pumped, monkeypatch):
    """목표 도달 뒤 저장이 막혀 있을 때 「시험 종료」를 눌러도 켜기는 계속 막혀 있다."""
    go = threading.Event()
    with running(pumped) as rt:
        # 자동 마침은 한 번 실패하고, 누른 끝내기는 저장을 오래 기다린다
        saving = Saving(monkeypatch, fails, lambda save: go.wait(30))
        test = rt.start_test("가", None, None, pump=True, target_duration_s=0.5)
        assert until(lambda: saving.calls == 1 and rt.pump.confirmed_off)
        out, t = in_thread(rt.stop_test, test.id)
        assert until(lambda: saving.calls == 2)
        end = time.monotonic() + 6.5  # 자동 마침이 다시 오는 때(5초)를 지나도록
        while time.monotonic() < end:
            assert refused(rt)
            time.sleep(0.1)
        go.set()
        t.join(10)
        assert out[0].status == "done"
        assert finished(rt) and saving.calls == 2
        assert rt.pump.confirmed_off and not rt.sim_breaker.breaker.relay


def test_on_is_refused_from_the_press_until_it_is_saved_or_has_failed(pumped, monkeypatch):
    go = threading.Event()

    def slow_failure(save):
        go.wait(30)
        fails(save)

    with running(pumped) as rt:
        Saving(monkeypatch, slow_failure)
        test = rt.start_test("가", None, None, pump=True)
        out, t = in_thread(rt.stop_test, test.id)
        assert until(lambda: rt.pump.confirmed_off, 3)
        assert until(lambda: rt.pump.core.min_off_left(rt.pump._clock()) == 0)
        time.sleep(1.2)  # 꺼짐 확인 직후의 보호 시간이 지나도록
        assert refused(rt)
        rt.sim_breaker.toggle(True)  # 손으로 켜도 끝내는 시험을 돌려 두지 않는다
        assert until(lambda: not rt.sim_breaker.breaker.relay, 3)
        assert until(lambda: rt.pump.confirmed_off, 3)
        go.set()
        t.join(10)
        assert isinstance(out[0], sqlite3.OperationalError)
        # 실패했다: 시험은 이어지고, 다시 켤 수 있다
        assert rt.recorder.current_test_id == test.id and rt.pump.test.test_id == test.id
        assert until(lambda: not rt.pump.blockers(), 5)
        assert rt.stop_test(test.id).status == "done"


def test_two_ends_at_once_save_once_and_both_succeed(pumped, monkeypatch):
    with running(pumped) as rt:
        saving = Saving(monkeypatch, lambda save: time.sleep(0.5))
        test = rt.start_test("가", None, None, pump=True)
        pressed = [in_thread(rt.stop_test, test.id) for _ in range(3)]
        for _, t in pressed:
            t.join(10)
        assert [getattr(out[0], "status", out[0]) for out, _ in pressed] == ["done"] * 3
        assert saving.calls == 1
        assert rt.recorder.current_test_id is None and rt.pump.test is None
        assert rt.status()["test"] is None


@pytest.mark.parametrize("target", [None, 0.5])
def test_a_test_saved_as_finished_is_never_still_in_progress(pumped, monkeypatch, target):
    """끝낸 것이 저장되었는데 오류가 났다. 진행 중으로 되돌리면 다시는 끝낼 수 없다."""
    with running(pumped) as rt:
        saving = Saving(monkeypatch, saved_but_fails)
        test = rt.start_test("가", None, None, pump=True, target_duration_s=target)
        if target is None:
            assert rt.stop_test(test.id).status == "done"
        assert finished(rt) and saving.calls == 1
        assert rt.storage.get_test(test.id).status == "done"
        assert rt.status()["test"] is None
        count = rt.storage.get_test(test.id).summary["samples"]
        time.sleep(0.3)
        rows = rt.storage._read_one("SELECT COUNT(*) FROM samples WHERE test_id = ?", (test.id,))
        assert rows[0] == count  # 끝난 뒤의 측정값이 시험에 섞이지 않는다
        assert rt.start_test("나", None, None).id == test.id + 1


def test_a_failed_end_without_a_pump_keeps_the_test_running(cfg3, monkeypatch):
    with running(quick(cfg3, enabled=False)) as rt:
        Saving(monkeypatch, fails)
        test = rt.start_test("가", None, None)
        with pytest.raises(sqlite3.OperationalError):
            rt.stop_test(test.id)
        assert rt.recorder.current_test_id == test.id
        assert rt.stop_test(test.id).status == "done"
        assert not [t for t in threading.enumerate() if t.name.startswith("flowrig-pump")]


def test_live_message_never_waits_for_the_database(pumped, monkeypatch):
    """끝내기가 실패한 뒤에도, 저장 파일이 막혀 있어도 현재값은 바로 나간다."""
    with running(pumped) as rt:
        test = rt.start_test("시편 가", None, None, pump=True)
        during = []
        Saving(monkeypatch, lambda save: (during.append(rt.status()["test"]), fails(save)))
        with pytest.raises(sqlite3.OperationalError):
            rt.stop_test(test.id)
        assert during[0]["id"] == test.id
        held, go = threading.Event(), threading.Event()

        def hold():
            with rt.storage._lock:
                held.set()
                go.wait(20)

        _, holder = in_thread(hold)
        assert held.wait(3)
        try:
            out, t = in_thread(rt.status)
            t.join(1.0)
            assert out and out[0]["test"]["name"] == "시편 가"
        finally:
            go.set()
        holder.join(5)
        rt.update_test(test.id, "시편 나", None)
        assert rt.status()["test"]["name"] == "시편 나"


def test_stop_failure_is_told_in_time_after_an_end_with_the_database_locked(pumped):
    """저장이 막힌 채 「시험 종료」를 눌렀고 차단기가 대답하지 않는다. 경보는 제때 나간다."""
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        seen = []
        rt.add_listener(lambda data: seen.append((time.monotonic(), data)))
        other = sqlite3.connect(rt.storage.path, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        try:
            time.sleep(0.3)
            rt.sim_breaker.set_fault(unreachable=True)
            began = time.monotonic()
            out, t = in_thread(rt.stop_test, test.id)

            def told():
                return [
                    at
                    for at, d in list(seen)
                    if "PUMP_STOP_FAIL" in {a["code"] for a in d["alarms"]} and d["test"]
                ]

            assert until(told, 4)
            assert told()[0] - began < 1.8  # 정해 둔 1초(10분의 1로 줄인 10초)에 바로 이어서
        finally:
            other.rollback()
            other.close()
        t.join(20)
        assert out[0].status == "done" and rt.recorder.current_test_id is None


@pytest.mark.parametrize("stuck", [False, True])
def test_end_that_cannot_be_saved_says_so_in_plain_words(pumped, monkeypatch, stuck):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None, pump=True)
        if stuck:
            rt.sim_breaker.set_fault(ignore_commands=True)
        else:
            rt.pump.request_off("user")
            assert rt.pump.wait_off(3)

        def wait_then_fail(save):
            assert until(lambda: rt.pump.stop_failed or not stuck, 3)
            fails(save)

        Saving(monkeypatch, wait_then_fail)
        client = TestClient(
            create_app(rt), client=("127.0.0.1", 50000), raise_server_exceptions=False
        )
        answer = client.post(f"/api/tests/{test.id}/stop")
        assert answer.status_code == 503
        body = answer.json()
        assert "저장하지 못해 시험이 아직 진행 중" in body["detail"] and body["code"] == "storage"
        assert ("손잡이를 직접 내리세요" if stuck else "펌프는 꺼졌습니다") in body["detail"]
        rt.sim_breaker.set_fault(ignore_commands=False)
        assert client.post(f"/api/tests/{test.id}/stop").json()["status"] == "done"


# --- 상태 잠금과 통신 ---------------------------------------------------------------------


@needs_broker
def test_broker_dying_while_a_message_waits_for_the_lock_does_not_deadlock(broker, monkeypatch):
    """메시지 처리가 잠금을 기다리는 바로 그때 중계가 죽고, 잠금을 쥔 쪽이 명령을 보낸다.

    실제로는 아주 짧은 틈이다. 잠금을 쥔 쪽이 소켓에 쓰려 하면 바로 그 앞에 틈을 끼워 넣는다.
    """
    lock, entered = threading.RLock(), threading.Event()
    got, struck, real = [], [], mqtt.Client.loop_write

    def strike():
        struck.append(True)
        side.publish("t/1", "x", 1)
        assert entered.wait(5)
        side.loop_stop()
        broker.proc.kill()
        broker.proc.wait(5)

    def loop_write(client, *args):
        if threading.current_thread().name == "commander" and not struck:
            strike()
            client.socket().send(b"\xc0\x00")  # 죽은 줄을 커널이 알게 한다: 다음 쓰기는 실패한다
            time.sleep(0.1)
        return real(client, *args)

    monkeypatch.setattr(mqtt.Client, "loop_write", loop_write)

    def on_message(topic, payload, retained):
        entered.set()
        with lock:
            got.append(payload)

    link = PahoTransport("127.0.0.1", broker.port, "a", ("t/#",))
    link.start(lambda: None, lambda: None, on_message)
    assert until(link.alive)
    side = side_client(broker)

    def command():
        with lock:
            link.publish("t/2", "OFF", 1)
            if not struck:
                strike()
            for _ in range(20):
                link.publish("t/2", "OFF", 1)
                time.sleep(0.02)
        return True

    out = []
    t = threading.Thread(target=lambda: out.append(command()), name="commander", daemon=True)
    t.start()
    t.join(8)
    assert out == [True], "잠금을 쥔 쪽이 통신에 붙잡혔습니다"
    assert until(lambda: got)
    broker.start()
    entered.clear()
    assert until(link.alive, 8)  # 새 중계에 다시 이어지고 메시지도 받는다
    again = side_client(broker)
    again.publish("t/1", "y", 1)
    assert until(lambda: b"y" in got)
    again.loop_stop()
    link.close()


@needs_broker
def test_commands_keep_their_order_and_a_late_on_is_dropped(broker):
    seen, block = [], threading.Event()
    side = side_client(broker)
    side.on_message = lambda c, u, m: seen.append(m.payload.decode())
    side.subscribe("t/set", 0)  # 1이면 중계가 받는 쪽에 보낼 때 차례를 바꿀 수 있다
    busy = threading.Event()

    def on_message(topic, payload, retained):
        busy.set()
        block.wait(10)

    link = PahoTransport("127.0.0.1", broker.port, "a", ("t/in",))
    link.start(lambda: None, lambda: None, on_message)
    assert until(link.alive)
    for i in range(300):
        assert link.publish("t/set", str(i), i % 2)
    assert until(lambda: len(seen) == 300)
    assert seen == [str(i) for i in range(300)]
    seen.clear()
    # 통신 스레드가 붙잡힌 동안 넣은 켜기는 늦었으므로 버리고, 끄기는 늦어도 보낸다
    side.publish("t/in", "x")
    assert busy.wait(3)
    link.publish("t/set", "ON", 0, lambda: True)
    link.publish("t/set", "OFF", 1)
    time.sleep(1.3)
    block.set()
    assert until(lambda: "OFF" in seen)
    # 보내기 직전에 무효가 된 켜기도 버린다
    link.publish("t/set", "ON", 0, lambda: False)
    link.publish("t/set", "end", 1)
    assert until(lambda: "end" in seen)
    assert seen == ["OFF", "end"]
    # 끊긴 동안에는 쌓아 두지 않는다
    broker.stop()
    assert until(lambda: not link.alive())
    assert link.publish("t/set", "ON", 0, lambda: True) is False
    side.loop_stop()
    link.close()


class Holder:
    """다른 스레드가 상태 잠금을 쥔 채 멈춘 것을 흉내 낸다."""

    def __init__(self, rt):
        self.go, held = threading.Event(), threading.Event()

        def hold():
            with rt.pump._lock:
                held.set()
                self.go.wait(60)

        self.thread = threading.Thread(target=hold, daemon=True)
        self.thread.start()
        assert held.wait(3)

    def release(self):
        self.go.set()
        self.thread.join(5)


@needs_broker
def test_stop_works_over_a_fresh_connection_when_the_lock_and_the_link_are_stuck(
    linked, broker, z2m
):
    with running(linked, env=MQTT) as rt:
        rt.pump.turn_on()
        assert z2m.relay
        jam = Holder(rt)
        try:
            time.sleep(0.5)  # 통신 스레드도 메시지를 처리하다 잠금 앞에 선다
            broker.stop()
            broker.start()  # 쓰던 연결은 이제 죽었다
            assert until(lambda: z2m.client.is_connected(), 8)
            time.sleep(0.3)
            z2m.fake.set_relay(True)
            began = time.monotonic()
            assert rt.pump.request_off("user") is True
            assert until(lambda: not z2m.relay, 2)
            assert time.monotonic() - began < 2.5
        finally:
            jam.release()
        # 잠금이 풀리면 그 끄기가 상태에도 남고, 꺼짐이 확인된다
        assert until(lambda: rt.pump.confirmed_off, 8) and not z2m.relay
        assert published(z2m).count("ON") == 1


@needs_broker
def test_program_gives_up_when_the_lock_never_comes_back(linked, z2m):
    died = []
    with running(linked, timing=replace(FAST, lock_dead_s=1.0), env=MQTT) as rt:
        rt.pump._die = lambda code: died.append((code, published(z2m)[-1]))
        rt.pump.turn_on()
        short = Holder(rt)
        time.sleep(0.5)
        short.release()
        rt.pump.request_off("user")
        # 0.5초면 '감시 기능 멈춤'으로 볼 때도 있다(줄인 시간의 기준과 같다). 그때는 확인을 누른다
        assert until(lambda: (rt.pump.ack(), not rt.pump.blockers())[1], 5)
        rt.pump.turn_on()
        assert not died
        jam = Holder(rt)
        try:
            assert until(lambda: died, 8)
            assert died[0] == (70, "OFF")  # 끝내기 전에 끄기가 전해졌다
            assert until(lambda: not z2m.relay, 1)
        finally:
            jam.release()


def test_program_never_gives_up_without_a_pump(cfg3):
    died = []
    quick(cfg3, enabled=False)
    with running(cfg3, timing=replace(FAST, lock_dead_s=0.3)) as rt:
        rt.pump._die = died.append
        rt.pump_setup.info()  # 연결하기 화면만 열어 두었다: 통신은 돌지만 펌프는 없다
        assert rt.pump.is_open and not rt.pump.enabled
        jam = Holder(rt)
        time.sleep(2.0)
        jam.release()
        assert not died


@needs_broker
def test_jammed_program_switches_off_and_ends_itself(tmp_path, broker, z2m):
    app = App(tmp_path, broker)
    jam = tmp_path / "jam"
    app.env["FLOWRIG_TEST_JAM"] = str(jam)
    try:
        app.start().ready().on()
        assert z2m.relay
        jam.touch()
        assert app.proc.wait(20) == 70
        assert until(lambda: not z2m.relay, 2)
        assert published(z2m)[-1] == "OFF"
        jam.unlink()
        app.start().ready()  # systemd가 다시 띄운 것처럼: 꺼진 채로 돌아온다
        assert not z2m.relay and published(z2m).count("ON") == 1
    finally:
        app.kill()


# --- 확인을 그만두면 바로 끈다 ----------------------------------------------------------------


def states(rt):
    return [d["state"] for _, d in rt.sim_breaker.set_log if "state" in d]


@pytest.mark.parametrize("delay", [0.05, 0.4])
def test_cancel_while_the_check_switches_on_ends_with_the_pump_off(pumped, delay):
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(delay_s=0.4)
        rt.pump_setup.start_check()
        assert until(lambda: "ON" in states(rt))
        time.sleep(delay)
        rt.pump_setup.cancel()
        assert until(lambda: "OFF" in states(rt)[states(rt).index("ON") :], 0.5)
        rt.pump_setup.join(5)
        info = rt.pump_setup.info()["check"]
        assert info["state"] == "cancelled" and info["result"] == "passed"  # 전의 결과 그대로
        assert rt.pump.wait_off(5) and not rt.sim_breaker.breaker.relay


def test_cancel_before_the_on_is_sent_sends_no_on(pumped, monkeypatch):
    with installed(pumped) as rt:
        real = rt.pump.turn_on

        def cancelled_just_before(*args, **kw):
            rt.pump_setup.cancel()
            return real(*args, **kw)

        monkeypatch.setattr(rt.pump, "turn_on", cancelled_just_before)
        rt.pump_setup.start_check()
        rt.pump_setup.join(5)
        assert rt.pump_setup.info()["check"]["state"] == "cancelled"
        assert "ON" not in states(rt)


def test_cancel_of_the_timer_check_switches_off_at_once(pumped):
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="standard")
        rt.pump_setup.start_timer_check()
        assert until(lambda: rt.sim_breaker.breaker.relay, 10)
        rt.pump_setup.cancel()
        assert until(lambda: not rt.sim_breaker.breaker.relay, 0.5)
        rt.pump_setup.join(5)
        assert rt.pump_setup.info()["timer_check"]["state"] == "cancelled"


# --- 걸어 둔 타이머 ------------------------------------------------------------------------


def armed(rt):
    return until(lambda: any("command" in d for _, d in rt.sim_breaker.set_log), 5)


@pytest.mark.parametrize("silent", [False, True])
def test_a_leftover_timer_cannot_start_the_pump_after_a_cancel(pumped, silent):
    """끄기로 지워지지 않는 타이머가 끝나며 펌프를 켠다. 사람이 켠 것으로 받아들이지 않는다."""
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="tuya", off_keeps_timer=True)
        rt.pump_setup.start_timer_check()
        assert armed(rt)
        time.sleep(0.2)
        rt.pump_setup.cancel()
        rt.pump_setup.join(5)
        assert "timer_wait" in [b["code"] for b in rt.pump.blockers()]
        with pytest.raises(PumpError):
            rt.pump.turn_on()
        if silent:  # 켜졌다고 스스로 알리지 않는 차단기도 물어서 알아낸다
            rt.sim_breaker._report_state, real = lambda: None, rt.sim_breaker._report_state
            rt.sim_breaker._get = lambda data: real() if "state" in data else None
        assert until(lambda: rt.sim_breaker.breaker.relay, 4)  # 타이머가 끝나며 켜졌다
        assert until(lambda: not rt.sim_breaker.breaker.relay, 1)
        assert rt.pump.wait_off(4)
        assert not [d for d in details(rt) if "직접 켬" in d]
        assert until(lambda: not rt.pump.blockers(), 6)  # 확실히 끝난 뒤에는 다시 쓸 수 있다
        assert until(lambda: not rt.storage.kv_get("pump_timer_armed"), 2)
        rt.pump.turn_on()


def test_a_leftover_timer_is_remembered_over_a_restart(pumped):
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="tuya", off_keeps_timer=True)
        rt.pump_setup.start_timer_check()
        assert armed(rt)
    with running(pumped, ready=False) as rt:
        assert until(lambda: rt.pump.confirmed_off, 5)
        assert "timer_wait" in [b["code"] for b in rt.pump.blockers()]
        time.sleep(1.2)  # 꺼짐 확인 직후의 보호 시간(1초)은 지났다
        rt.sim_breaker.toggle(True)
        assert until(lambda: not rt.sim_breaker.breaker.relay, 1)
        assert until(lambda: not rt.pump.blockers(), 8)
        rt.sim_breaker.toggle(True)  # 끝난 뒤에는 사람이 켠 것을 받아들인다
        time.sleep(1.2)
        assert rt.sim_breaker.breaker.relay or details(rt)
    with running(pumped, ready=False) as rt:  # 지운 것도 이어진다
        assert until(lambda: rt.pump.confirmed_off, 5)
        assert "timer_wait" not in [b["code"] for b in rt.pump.blockers()]


def test_a_timer_that_cannot_be_noted_is_not_armed(pumped, monkeypatch):
    with installed(pumped) as rt:
        real = rt.storage.kv_set

        def broken(key, value):
            if key == "pump_timer_armed":
                raise sqlite3.OperationalError(LOCKED)
            real(key, value)

        rt.pump.hooks.kv_set = broken
        rt.pump_setup.start_timer_check()
        rt.pump_setup.join(10)
        assert rt.pump_setup.info()["timer_check"]["state"] == "failed"
        assert not [d for _, d in rt.sim_breaker.set_log if "command" in d]


def test_a_new_timer_check_waits_for_the_old_timer(pumped):
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="seconds", off_keeps_timer=False)
        rt.pump_setup.start_timer_check()
        assert armed(rt)
        rt.pump_setup.cancel()
        rt.pump_setup.join(5)
        first = [t for t, d in rt.sim_breaker.set_log if "command" in d][-1]
        rt.pump_setup.start_timer_check()
        rt.pump_setup.join(40)
        info = rt.pump_setup.info()["timer_check"]
        assert info["result"] == "supported" and info["unit_s"] == 1.0, json.dumps(info)
        second = next(t for t, d in rt.sim_breaker.set_log if "command" in d and t > first)
        assert second - first >= rt.pump.timing.timer_hold_s - 0.1


def test_the_breaker_is_not_let_go_while_its_timer_may_still_run(pumped):
    """연결을 끊거나 장치를 끄면 지켜볼 것이 없다. 걸어 둔 타이머가 끝난 뒤에만 한다."""
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="tuya", off_keeps_timer=True)
        rt.pump_setup.start_timer_check()
        assert armed(rt)
        rt.pump_setup.cancel()
        rt.pump_setup.join(5)
        for let_go in (
            rt.pump_setup.unpair,
            lambda: rt.pump_setup.unpair(by_hand=True),
            lambda: rt.pump.make_safe("장치 끄기", confirm=True),
        ):
            with pytest.raises(PumpError) as err:
                let_go()
            assert err.value.code == "pump_timer_wait" and "초 뒤에 다시" in str(err.value)
        assert rt.config.pump.enabled
        assert until(lambda: rt.sim_breaker.breaker.relay, 4)  # 타이머가 끝나며 켜졌다
        assert until(lambda: not rt.sim_breaker.breaker.relay, 1)
        assert until(lambda: not rt.pump.blockers(), 8)
        rt.pump.make_safe("장치 끄기", confirm=False)
        rt.pump.release_hold()
        rt.pump_setup.unpair()
        assert not rt.config.pump.enabled


# --- 정지는 먼저 누른 켜기를 이긴다 -------------------------------------------------------------


def test_a_stop_wins_over_a_start_that_was_waiting_for_storage(pumped, monkeypatch):
    """「시험 시작」이 저장 파일을 기다리는 동안 「펌프 정지」를 눌렀다. 풀린 뒤에 켜면 안 된다."""
    timing = replace(FAST, on_request_max_age_s=30.0)
    with running(pumped, timing=timing) as rt:
        client = TestClient(create_app(rt), client=("127.0.0.1", 50000))
        waiting, go, real = threading.Event(), threading.Event(), rt.recorder.check_start

        def slow(name):
            waiting.set()
            assert go.wait(10)
            real(name)

        monkeypatch.setattr(rt.recorder, "check_start", slow)
        out, t = in_thread(lambda: client.post("/api/tests", json={"name": "가", "pump": True}))
        assert waiting.wait(5)
        assert client.post("/api/pump/off").json()["sent"] is True
        go.set()
        t.join(10)
        assert out[0].status_code == 409 and out[0].json()["code"] == "pump_on_cancelled"
        assert "ON" not in states(rt) and rt.recorder.current_test_id is None
        # 그 뒤에 새로 누른 것은 켜진다
        assert client.post("/api/tests", json={"name": "나", "pump": True}).status_code == 201
        assert rt.sim_breaker.breaker.relay


@pytest.mark.parametrize("cause", ["user", "test_end"])
def test_a_stop_wins_over_an_on_pressed_before_it(pumped, cause):
    with running(pumped) as rt:
        pressed = time.monotonic()
        rt.pump.request_off(cause)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on("user", requested_at=pressed)
        assert err.value.code == "pump_on_cancelled" and "ON" not in states(rt)
        rt.pump.turn_on("user", requested_at=time.monotonic())


def test_a_stop_ends_a_check_that_is_waiting_to_switch_on(pumped):
    """확인이 켤 수 있을 때를 기다리는 동안 「펌프 정지」를 눌렀다. 기다렸다가 켜지 않는다."""
    with installed(pumped) as rt:
        rt.config.pump.min_off_s = 2.0
        rt.pump.turn_on()
        rt.pump.request_off("user")
        assert rt.pump.wait_off(3)
        ons = states(rt).count("ON")
        rt.pump_setup.start_check()
        assert until(lambda: rt.pump_setup.check_state["state"] == "waiting", 3)
        rt.pump.request_off("user")
        rt.pump_setup.join(5)
        info = rt.pump_setup.info()["check"]
        assert info["state"] == "failed" and "끄기 요청" in info["message"]
        assert info["result"] == "passed"  # 전에 확인한 것은 그대로다
        assert until(lambda: not rt.pump.blockers(), 5)
        time.sleep(0.3)
        assert states(rt).count("ON") == ons


def test_a_stop_during_the_timer_check_is_not_taken_for_a_bad_timer(pumped):
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="standard")
        rt.pump_setup.start_timer_check()
        assert armed(rt)
        rt.pump.request_off("user")
        rt.pump_setup.join(5)
        info = rt.pump_setup.info()["timer_check"]
        assert info["state"] == "failed" and "끄기 요청" in info["message"]
        assert info["result"] == "unknown" and "ON" not in states(rt)


# --- 끝내는 중에는 켜지 않는다 ----------------------------------------------------------------


def test_nothing_switches_on_once_the_program_is_ending(pumped):
    with installed(pumped) as rt:
        rt.pump.turn_on()
        rt.prepare_stop()
        assert rt.pump.wait_off(3)
        rt.pump.release_hold()  # 다른 일이 풀어도 끝내는 중인 것은 풀리지 않는다
        rt.pump.set_hold("설정 되살리기 중입니다.", 0.0)
        assert until(lambda: [b["code"] for b in rt.pump.blockers()] == ["hold"], 5)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_hold" and "끝내는 중" in str(err.value)
        with pytest.raises(PumpError) as err:
            rt.pump_setup.start_check()
        assert err.value.code == "pump_hold" and not rt.pump_setup.running
        rt.sim_breaker.toggle(True)  # 손으로 켜도 끈다: 곧 지켜볼 것이 없다
        assert until(lambda: not rt.sim_breaker.breaker.relay, 1)
        assert states(rt).count("ON") == 1


def test_ending_cancels_a_check(pumped):
    with installed(pumped) as rt:
        rt.pump_setup.start_check()
        assert until(lambda: rt.pump_setup.check_state["state"] == "ask_on", 5)
        rt.prepare_stop()
        assert until(lambda: not rt.sim_breaker.breaker.relay, 0.5)
        rt.pump_setup.join(5)
        assert rt.pump_setup.check_state["state"] == "cancelled"


def test_ending_without_a_pump_does_nothing(cfg3):
    with running(quick(cfg3, enabled=False)) as rt:
        rt.prepare_stop()
        assert not rt.pump.is_open and rt.status()["pump"] is None
        assert rt.stop_test(rt.start_test("가", None, None).id).status == "done"


@needs_broker
def test_on_is_refused_after_sigterm_while_a_request_is_still_open(tmp_path, broker, z2m):
    """저장을 기다리는 요청이 남아 있으면 프로그램은 몇 초 더 산다. 그동안 켤 수 없다."""
    app = App(tmp_path, broker)
    try:
        app.start().ready()
        status, test = app.call("/api/tests", {"name": "가"}, "POST")
        assert status == 201
        db = sqlite3.connect(app.data_dir / "flowrig.db", isolation_level=None, timeout=10)
        db.execute("BEGIN IMMEDIATE")
        _, renaming = in_thread(app.call, f"/api/tests/{test['id']}", {"name": "나"}, "PATCH")
        time.sleep(0.5)
        # 신호보다 먼저 이어 둔 연결로 켜기를 보낸다: 머리말만 먼저 보내 열린 채로 둔다
        body = b"{}"
        press = socket.create_connection(("127.0.0.1", app.port), 5)
        press.sendall(
            f"POST /api/pump/on HTTP/1.1\r\nHost: 127.0.0.1:{app.port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        )
        app.proc.send_signal(signal.SIGTERM)
        time.sleep(0.3)
        press.sendall(body)
        press.settimeout(10)
        answer = press.recv(4096).decode()
        press.close()
        assert app.proc.poll() is None  # 아직 열린 요청을 기다리고 있었다
        db.execute("ROLLBACK")
        db.close()
        renaming.join(10)
        assert app.proc.wait(30) is not None
        assert "409" in answer.splitlines()[0] and "ON" not in published(z2m), answer
    finally:
        app.kill()


# --- 잠금이 정말 풀리지 않을 때만 끝낸다 --------------------------------------------------------


class FakeLock:
    """기다리는 시간을 가짜 시계로 흉내 내는 잠금. 차례마다 (걸린 시간, 얻었는가)."""

    def __init__(self, clock, steps, stop):
        self.clock, self.steps, self.stop, self.asked = clock, steps, stop, []

    def acquire(self, timeout):
        self.asked.append(timeout)
        if not self.steps:
            self.stop.set()
            return True
        took, ok = self.steps.pop(0)
        self.clock[0] += timeout if took is None else took
        return ok

    def release(self):
        pass


@pytest.mark.parametrize(
    ("steps", "dies"),
    [
        ([(12.0, False)], False),  # 12초 멈춰 있다가 깨어났다. 잠금은 곧 얻는다
        ([(12.0, False)] * 3 + [(0.0, True)] + [(12.0, False)] * 3, False),
        ([(None, False)] * 5 + [(0.0, True)] + [(None, False)] * 5, False),
        ([(None, False)] * 10, True),  # 정말 10초 동안 얻지 못했다
        ([(60.0, False)] + [(None, False)] * 9, True),
    ],
)
def test_time_spent_frozen_does_not_count_as_a_stuck_lock(cfg3, steps, dies):
    clock, died = [100.0], []
    pump = PumpController(quick(cfg3), lambda c: None, clock=lambda: clock[0])
    pump.timing = replace(pump.timing, loop_s=0.0)
    pump._heartbeat = 0.0  # 감시 스레드도 함께 멈춰 있었다
    pump._last_words = lambda: None
    pump._die = died.append
    pump._lock = lock = FakeLock(clock, list(steps), pump._stop)
    pump._guard_lock()
    assert died == ([70] if dies else [])
    assert sum(lock.asked[:10]) <= pump.timing.lock_dead_s + 0.01
