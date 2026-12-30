"""겹치는 일과 멈춤: 끄기로 한 뒤의 확인, 통째로 멈췄다 풀린 프로그램, 막힌 로그와 연결, 겹친 저장.

모두 모의다. 뒤쪽은 프로그램을 따로 띄워 진짜 mosquitto를 사이에 두고 한다.
"""

import asyncio
import base64
import contextlib
import fcntl
import http.client
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from flowrig import logs
from flowrig import runtime as runtime_module
from flowrig.api import AFTER_STALL_S, SAVES_MAX, LoopWatch
from flowrig.config import load_config
from flowrig.pump import setup as pump_setup
from flowrig.pump.controller import PumpError
from flowrig.storage import Storage
from tests.pump_helpers import quick, running, until
from tests.test_main import write_config
from tests.test_pump_api import make
from tests.test_pump_mqtt import App, published
from tests.test_pump_safety import (  # noqa: F401
    broker,
    in_thread,
    needs_broker,
    pumped,
    states,
    z2m,
)
from tests.test_pump_setup import installed, timers

# ruff: noqa: F811


def raw_post(port, path):
    return (
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
    ).encode()


def read_answer(sock):
    """응답 하나를 끝까지 읽는다(머리말과 내용이 따로 올 수 있다)."""
    response = http.client.HTTPResponse(sock)
    response.begin()
    return response.status, response.read().decode()


# --- 켜기를 받지 않는 동안의 확인 ---------------------------------------------------------------


@pytest.mark.parametrize("ending", [False, True])
def test_no_check_starts_while_switching_on_is_held(pumped, ending):
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="tuya", off_keeps_timer=True)
        if ending:
            rt.pump.end_soon()
        else:
            rt.pump.make_safe("장치 끄기", confirm=False)
        for start in (rt.pump_setup.start_timer_check, rt.pump_setup.start_check):
            with pytest.raises(PumpError) as err:
                start()
            assert err.value.code == "pump_hold" and "중입니다" in str(err.value)
        assert not rt.pump.busy and not timers(rt) and "ON" not in states(rt)
        if not ending:
            rt.pump.release_hold()
            rt.pump_setup.start_timer_check()
            assert until(lambda: timers(rt), 5)
            rt.pump_setup.cancel()
            rt.pump_setup.join(5)


@pytest.mark.parametrize("when", ["before", "while_noting"])
def test_a_timer_is_never_armed_after_the_hold(pumped, when):
    with installed(pumped) as rt:
        real = rt.pump.hooks.kv_set

        def noting(key, value):
            real(key, value)
            if key == "pump_timer_armed" and value:
                rt.pump.set_hold("장치 끄기 중입니다.", 60)

        if when == "before":
            rt.pump.set_hold("장치 끄기 중입니다.", 60)
        else:
            rt.pump.hooks.kv_set = noting
        assert rt.pump.arm_timer(20, lambda: True) is False
        time.sleep(0.2)
        assert not timers(rt)


def test_no_timer_slips_in_between_the_look_and_the_hold(pumped, monkeypatch):
    """남은 타이머가 없는 것을 보고 나서 켜기를 막기까지 사이에 타이머를 걸려고 했다."""
    with installed(pumped) as rt:
        real, armed = rt.pump.set_hold, []

        def late(reason, seconds):
            _, t = in_thread(lambda: armed.append(rt.pump.arm_timer(20, lambda: True)))
            t.join(0.3)  # 잠금 안이면 끼어들지 못하고 기다린다
            real(reason, seconds)

        monkeypatch.setattr(rt.pump, "set_hold", late)
        rt.pump.make_safe("장치 끄기", confirm=False)
        assert until(lambda: armed, 3) and armed == [False]
        assert not timers(rt)


def test_making_safe_ends_a_check_that_waits_to_switch_on(pumped):
    with installed(pumped) as rt:
        rt.config.pump.min_off_s = 2.0
        rt.pump.turn_on()
        rt.pump.request_off("user")
        assert rt.pump.wait_off(3)
        rt.pump_setup.start_check()
        assert until(lambda: rt.pump_setup.check_state["state"] == "waiting", 3)
        pressed = time.monotonic()
        rt.pump.make_safe("업데이트", confirm=False)
        rt.pump_setup.join(2)
        assert rt.pump_setup.check_state["state"] == "cancelled"
        rt.pump.release_hold()  # 갱신을 시작하지 못했다
        assert until(lambda: not rt.pump.blockers(), 5)
        time.sleep(0.3)
        assert states(rt).count("ON") == 1
        with pytest.raises(PumpError) as err:  # 그 전에 누른 켜기도 이제 켜지 않는다
            rt.pump.turn_on("user", requested_at=pressed)
        assert err.value.code == "pump_on_cancelled"
        rt.pump.turn_on("user", requested_at=time.monotonic())


def test_a_check_waits_out_a_long_rest_time(pumped, monkeypatch):
    monkeypatch.setattr(pump_setup, "READY_WAIT_S", 0.2)
    with installed(pumped) as rt:
        rt.pump.turn_on()
        rt.pump.request_off("user")
        assert rt.pump.wait_off(3)
        rt.config.pump.min_off_s = 1.5
        rt.pump_setup.start_check()
        assert until(lambda: rt.pump_setup.check_state["state"] == "ask_on", 5), (
            rt.pump_setup.check_state
        )
        rt.pump_setup.cancel()
        rt.pump_setup.join(5)


def test_an_interrupted_test_is_not_resumed_during_a_check(pumped):
    with running(pumped) as rt:
        test = rt.start_test("가", None, None)
    with installed(pumped) as rt:
        rt.pump_setup.start_check()
        assert until(lambda: rt.pump_setup.check_state["state"] == "ask_on", 5)
        with pytest.raises(PumpError) as err:
            rt.resume_test(test.id)
        assert err.value.code == "pump_busy" and rt.recorder.current_test_id is None
        rt.pump_setup.cancel()
        rt.pump_setup.join(5)
        assert rt.resume_test(test.id).status == "running" and not rt.pump.busy
        with pytest.raises(PumpError) as err:
            rt.pump_setup.start_check()
        assert err.value.code == "test_running" and not rt.pump.busy


# --- 막힌 로그 -----------------------------------------------------------------------------


@pytest.fixture
def blocked_log():
    """펌프 쪽의 오류 로그를 쓰려는 스레드가 그대로 멈춘다."""
    gate, hit = threading.Event(), threading.Event()

    class Stuck(logging.Handler):
        def emit(self, record):
            hit.set()
            gate.wait(20)

    logger, handler = logging.getLogger("flowrig.pump.controller"), Stuck(logging.ERROR)
    logger.addHandler(handler)
    yield hit, gate
    gate.set()
    logger.removeHandler(handler)


@pytest.mark.parametrize("broken", ["round", "supervisor", "request_off"])
def test_off_goes_out_before_the_error_is_logged(pumped, blocked_log, broken, monkeypatch):
    hit, gate = blocked_log
    with running(pumped) as rt:
        rt.pump.turn_on()

        def fail(*args, **kw):
            raise RuntimeError("시험")

        if broken == "round":
            monkeypatch.setattr(rt.pump, "round", fail)
        elif broken == "supervisor":
            monkeypatch.setattr(rt.pump, "_supervise", lambda: None)
            rt.pump.round = lambda: time.sleep(20)  # 감시가 멈춘 채다
        else:
            monkeypatch.setattr(rt.pump.core, "request_off", fail)
            in_thread(rt.pump.request_off, "user")
        try:
            assert hit.wait(5)
            assert until(lambda: not rt.sim_breaker.breaker.relay, 1)
        finally:
            gate.set()
        if broken == "supervisor":
            del rt.pump.round


def test_log_lines_keep_their_order_and_a_full_queue_drops():
    gate, out = threading.Event(), []

    def write(data):
        gate.wait(10)
        out.append(data.decode())

    queue = logs.LogQueue(write, size=5)
    logger = logging.Logger("시험")
    logger.addHandler(queue)
    began = time.monotonic()
    for i in range(20):
        logger.info("%d번째", i)
    assert time.monotonic() - began < 1
    gate.set()
    queue.flush()
    kept = [line for line in out if "번째" in line]
    assert 5 <= len(kept) <= 6 and kept == [f"{i}번째\n" for i in range(len(kept))]
    assert out[-1] == f"로그가 밀려 {20 - len(kept)}줄을 버렸습니다\n"
    try:
        raise ValueError("까닭")
    except ValueError:
        logger.exception("오류")
    queue.flush()
    assert out[-1].startswith("오류\nTraceback") and out[-1].endswith("ValueError: 까닭\n")


def test_ending_does_not_wait_for_a_blocked_log(monkeypatch):
    monkeypatch.setattr(logs, "FLUSH_S", 0.2)
    gate = threading.Event()
    queue = logs.LogQueue(lambda data: gate.wait(10))
    queue.handle(logging.makeLogRecord({"msg": "가"}))
    began = time.monotonic()
    queue.flush()
    assert 0.1 < time.monotonic() - began < 2
    gate.set()


# --- 겹친 설정 저장 -------------------------------------------------------------------------


@pytest.fixture
def slow_save(monkeypatch):
    """설정 파일을 쓰는 데 0.4초 걸린다. 쓰기 시작한 것을 알 수 있는 표시를 준다."""
    real, writing = runtime_module.save_config, threading.Event()

    def save(config, path):
        writing.set()
        time.sleep(0.4)
        real(config, path)

    monkeypatch.setattr(runtime_module, "save_config", save)
    return writing


@pytest.fixture
def savable(cfg3, tmp_path):
    """화면에서 그대로 저장할 수 있는(범위 안의) 설정으로 도는 프로그램. 쉬는 시간만 줄인다."""
    p = quick(cfg3).pump
    p.min_off_s, p.start_grace_s, p.no_flow_delay_s = 10, 60, 15
    p.stop_pressure_delay_s, p.stop_temp_delay_s = 2, 10
    p.pressure_sensor_delay_s, p.flow_sensor_delay_s, p.volume_unknown_delay_s = 5, 10, 10
    cfg3.sample_interval_s = 0.2
    client, storage = make(cfg3, tmp_path)
    client.rt.config.pump.min_off_s = 0.3
    with client:
        assert until(lambda: not client.rt.pump.blockers(), 8), client.rt.pump.blockers()
        yield client
    storage.close()


def test_a_save_cannot_undo_an_unpair(savable, slow_save):
    rt, body = savable.rt, savable.get("/api/config").json()
    body["display"]["pressure_unit"] = "kPa"
    done, t = in_thread(rt.pump_setup.unpair)
    assert slow_save.wait(10)
    answer = savable.put("/api/config", json=body)  # 연결을 끊기 전에 읽은 설정으로 저장한다
    t.join(10)
    assert done == [None] and answer.status_code == 422, answer.text
    assert not rt.config.pump.enabled and not rt.file_config.pump.enabled
    assert not load_config(rt.config_path).pump.enabled


def test_two_saves_at_once_keep_both_changes(savable, slow_save):
    rt = savable.rt
    done, t = in_thread(rt.set_pin_hash, "가짜")
    assert slow_save.wait(5)
    rt.calibrate_current("PT1", 4.1, 20.1)
    t.join(5)
    assert done == [None]
    for config in (rt.file_config, load_config(rt.config_path)):
        assert config.security.pin_hash == "가짜"
        assert config.channels["PT1"].cal_offset_mA != 0


def test_many_slow_saves_do_not_hold_up_the_end_of_a_test(savable, monkeypatch):
    """저장이 아주 느린데 저장 요청이 몰려도, 시험 종료가 펌프를 바로 끈다."""
    rt, real = savable.rt, runtime_module.save_config
    body = savable.get("/api/config").json()
    started = savable.post("/api/tests", json={"name": "필터A", "pump": True})
    assert started.status_code == 201, started.text
    assert until(lambda: rt.pump.status()["state"] == "on", 8)
    writing = threading.Event()

    def slow(config, path):
        writing.set()
        time.sleep(1)
        real(config, path)

    monkeypatch.setattr(runtime_module, "save_config", slow)
    codes = []
    many = [
        threading.Thread(
            target=lambda: codes.append(savable.put("/api/config", json=body).status_code)
        )
        for _ in range(45)
    ]
    for t in many:
        t.start()
    assert writing.wait(10)
    begin = time.monotonic()
    ending = threading.Thread(
        target=savable.post, args=(f"/api/tests/{started.json()['id']}/stop",)
    )
    ending.start()
    assert until(lambda: rt.pump.confirmed_off, 8)
    took = time.monotonic() - begin
    for t in (*many, ending):
        t.join(30)
    assert took < 3 and codes.count(409) >= 45 - SAVES_MAX - 1 and 200 in codes, (took, codes)


def test_a_restore_cannot_undo_an_unpair(savable):
    """백업을 읽고 나서 되살리기까지 사이에 연결을 끊었다."""
    rt = savable.rt
    backup = rt.file_config.model_copy(deep=True)

    def load(name):
        rt.pump_setup.unpair()
        return backup

    rt.exporter.load_backup_config = load
    answer = savable.post("/api/system/restore", json={"name": "가", "confirm": True})
    assert answer.status_code == 409 and answer.json()["code"] == "changed", answer.text
    assert not rt.file_config.pump.enabled and rt.pump.held is None


@pytest.mark.parametrize("how", ["save", "remove", "calibrate"])
def test_the_pump_cannot_start_while_a_sensor_change_is_saved(savable, slow_save, how):
    rt = savable.rt
    body = savable.get("/api/config").json()
    body["channels"]["PT1"]["unit_id"] = 77
    work = {
        "save": lambda: savable.put("/api/config", json=body).status_code,
        "remove": lambda: savable.post("/api/modules/remove", json={"key": "TT2"}).status_code,
        "calibrate": lambda: rt.calibrate_current("PT1", 4.1, 20.1) and 200,
    }[how]
    out, t = in_thread(work)
    assert slow_save.wait(5)
    pressed = savable.post("/api/pump/on")
    t.join(5)
    assert pressed.status_code == 409 and pressed.json()["code"] == "pump_busy"
    assert out == [200] and "ON" not in states(rt) and not rt.pump.busy


def test_limits_can_still_be_changed_while_the_pump_is_being_switched_on(savable):
    rt, body = savable.rt, savable.get("/api/config").json()
    body["pump"]["stop_pressure_bar"] = 3.0
    rt.sim_breaker.set_fault(delay_s=0.5)
    out, t = in_thread(lambda: savable.post("/api/pump/on").status_code)
    assert until(lambda: "ON" in states(rt), 3)
    assert rt.pump.busy and savable.put("/api/config", json=body).status_code == 200
    t.join(5)
    assert out == [200] and rt.config.pump.stop_pressure_bar == 3.0


def test_sensors_removed_while_pairing_stop_the_pairing(cfg3):
    """확인과 저장 사이에 뺐더라도, 다시 읽을 수 없는 설정을 저장하지 않는다."""
    with running(quick(cfg3, enabled=False)) as rt:
        rt.file_config.unused_sensors = rt.config.unused_sensors = ["PT1"]
        with pytest.raises(PumpError) as err:
            rt._apply_pump(True, "0x00124b0000000001", "시험")
        assert err.value.code == "pump_sensors" and not rt.file_config.pump.enabled


# --- 통째로 멈췄다 풀린 프로그램 ----------------------------------------------------------------


def test_only_a_real_stall_makes_the_order_doubtful():
    async def scene():
        watch = LoopWatch()
        assert not watch.near_stall(time.monotonic())
        task = asyncio.create_task(watch.run())
        for _ in range(5):  # 바쁘지만 멈추지는 않았다
            await asyncio.sleep(0.01)
            time.sleep(0.15)
        busy = watch.near_stall(time.monotonic())
        before = time.monotonic()
        await asyncio.sleep(0.15)
        time.sleep(0.9)
        during = watch.near_stall(time.monotonic())
        await asyncio.sleep(0.15)
        after, old = watch.near_stall(time.monotonic()), watch.near_stall(before)
        await asyncio.sleep(AFTER_STALL_S)
        later = watch.near_stall(time.monotonic())
        task.cancel()
        return busy, during, after, old, later

    assert asyncio.run(scene()) == (False, True, True, False, False)


@needs_broker
@pytest.mark.parametrize(
    "path,body",
    [("/api/pump/on", b"{}"), ("/api/tests", b'{"name":"a","pump":true}')],
)
def test_a_stop_pressed_last_wins_after_the_program_was_frozen(tmp_path, broker, z2m, path, body):
    app = App(tmp_path, broker)

    def connect():
        return socket.create_connection(("127.0.0.1", app.port), 10)

    try:
        app.start().ready()
        for _ in range(2):
            off = connect()
            off.sendall(f"GET /api/pump HTTP/1.1\r\nHost: 127.0.0.1:{app.port}\r\n\r\n".encode())
            assert read_answer(off)[0] == 200
            app.proc.send_signal(signal.SIGSTOP)
            time.sleep(0.2)
            on = connect()  # 새 연결로 켜기, 그 뒤에 쓰던 연결로 정지
            request = raw_post(app.port, path).replace(b"Length: 2", b"Length: %d" % len(body))
            on.sendall(request[:-2] + body)
            time.sleep(0.3)
            off.sendall(raw_post(app.port, "/api/pump/off"))
            time.sleep(0.3)
            app.proc.send_signal(signal.SIGCONT)
            status, text = read_answer(on)
            assert status == 409 and "다시 누르세요" in text, text
            assert read_answer(off)[0] == 200
            time.sleep(1.0)
            assert not z2m.relay and "ON" not in published(z2m)
            on.close()
            off.close()
        time.sleep(AFTER_STALL_S)
        app.ready().on()  # 그 뒤에 누른 것은 켜진다
        assert z2m.relay
    finally:
        app.kill()


# --- 막힌 연결과 막힌 로그 앞의 프로그램 --------------------------------------------------------


def stalled_request(port):
    """머리말만 보내고 멈춘 다른 기기."""
    s = socket.create_connection(("127.0.0.1", port), 5)
    s.sendall(raw_post(port, "/api/pump/off")[:-2])
    return s


@pytest.mark.parametrize("how", ["restart", "sigterm"])
def test_one_stalled_client_does_not_keep_the_program_from_ending(tmp_path, how):
    config = write_config(tmp_path, tmp_path / "data")
    port = load_config(config).server.port
    code = "import sys; from flowrig import main as m; m.GRACE_S = 1; sys.exit(m.main())"
    app = App.__new__(App)
    app.port = port
    app.proc = subprocess.Popen(
        [sys.executable, "-c", code, "--config", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert until(lambda: app.call("/api/status")[0] == 200, 20, 0.1)
        with contextlib.closing(stalled_request(port)):
            time.sleep(0.3)
            if how == "sigterm":
                app.proc.send_signal(signal.SIGTERM)
                app.proc.wait(10)
            else:
                assert app.call("/api/system/restart", {}, "POST")[0] == 200
                assert until(lambda: app.call("/api/status")[0] == 0, 5, 0.02)
                assert until(lambda: app.call("/api/status")[0] == 200, 20, 0.1)
        store = Storage(tmp_path / "data" / "flowrig.db")
        kinds = [r["kind"] for r in reversed(store.list_events(10))]
        store.close()
        assert kinds == ["start", "stop", "start"][: 2 if how == "sigterm" else 3]
    finally:
        app.kill()


def open_live(port):
    s = socket.create_connection(("127.0.0.1", port), 5)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(
        f"GET /ws/live HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n".encode()
    )
    return s


@needs_broker
def test_a_live_screen_does_not_block_the_stop_when_the_lock_is_stuck(
    tmp_path, broker, z2m, monkeypatch
):
    app, jam, log = App(tmp_path, broker), tmp_path / "jam", tmp_path / "log.txt"
    app.env["FLOWRIG_TEST_JAM"] = str(jam)
    with open(log, "wb") as err:
        real = subprocess.Popen
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: real(*a, **{**k, "stderr": err}))
        app.start()
        monkeypatch.undo()
    try:
        app.ready().on()
        jam.touch()
        time.sleep(0.3)
        live = open_live(app.port)
        time.sleep(0.2)
        began = time.monotonic()
        assert app.call("/api/pump/off", {}, "POST")[0] == 200
        assert until(lambda: not z2m.relay, 1) and time.monotonic() - began < 1.7
        assert app.proc.wait(20) == 70
        live.close()
        assert "풀리지 않습니다" in log.read_text(encoding="utf-8")  # 마지막 말도 남는다
    finally:
        app.kill()


@needs_broker
def test_a_blocked_log_output_stops_nothing(tmp_path, broker, z2m, monkeypatch):
    app = App(tmp_path, broker)
    read, write = os.pipe()
    fcntl.fcntl(write, fcntl.F_SETPIPE_SZ, 4096)
    os.set_blocking(write, False)
    with contextlib.suppress(BlockingIOError):
        while True:
            os.write(write, b"x")
    os.set_blocking(write, True)
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: real(*a, **{**k, "stderr": write}))
    app.start()
    monkeypatch.undo()
    try:
        app.ready().on()
        assert z2m.relay
        began = time.monotonic()
        assert app.call("/api/pump/off", {}, "POST")[1]["sent"] is True
        assert until(lambda: not z2m.relay, 1) and time.monotonic() - began < 2
        assert app.ready().pump()["state"] == "off"
        app.proc.send_signal(signal.SIGTERM)
        app.proc.wait(20)
        assert json.dumps(published(z2m)).count('"ON"') == 1
    finally:
        app.kill()
        os.close(read)
        os.close(write)
