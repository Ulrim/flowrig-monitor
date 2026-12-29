"""진짜 mosquitto와 가짜 Zigbee2MQTT로 처음부터 끝까지.

앞쪽은 프로그램 안에서(시간 10분의 1), 뒤쪽은 프로그램을 따로 띄워 죽이고 멈추고 다시 시작해 본다.
진짜 Zigbee2MQTT·동글·차단기로 확인한 것은 아니다.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest
import yaml

from flowrig.pump.controller import PumpError
from flowrig.pump.simbreaker import SIM_IEEE
from flowrig.pump_off import OffLoop, read_target, send_off
from flowrig.runtime import RequestError
from tests.pump_helpers import FAST, Broker, FakeZ2M, details, free_port, quick, running, until

pytestmark = pytest.mark.skipif(not Broker.available(), reason="mosquitto가 없습니다")
MQTT = {"FLOWRIG_SIM_PUMP": "mqtt"}
SET = "zigbee2mqtt/flowrig_pump/set"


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
def pumped(cfg3, broker):
    quick(cfg3).pump.mqtt.port = broker.port
    return cfg3


def published(z2m):
    return [json.loads(text).get("state") for _, text, _ in z2m.seen]


def side_client(broker, name="side"):
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=name)
    c.connect("127.0.0.1", broker.port)
    c.loop_start()
    return c


# --- 프로그램 안에서 --------------------------------------------------------------------


def test_on_off_over_a_real_broker(pumped, z2m):
    with running(pumped, env=MQTT) as rt:
        rt.pump.turn_on()
        assert z2m.relay and rt.status()["pump"]["state"] == "on"
        assert until(lambda: rt.status()["pump"]["power_w"] == 380.0)
        rt.pump.request_off("user")
        assert rt.pump.wait_off(3) and not z2m.relay
        assert details(rt) == ["펌프 켜짐: 화면 조작", "펌프 꺼짐: 화면 조작"]
    assert not any(retain for _, _, retain in z2m.seen)  # 남겨 두는 명령은 없다


def test_no_answer_to_reads_means_on_fails_and_off_raises_the_alarm(pumped, z2m):
    """명령은 듣지만 상태를 알려 오지 않는다: 켜졌다고도 꺼졌다고도 하지 않는다."""
    with running(pumped, env=MQTT) as rt:
        z2m.fake.set_fault(no_get_answer=True)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code in ("pump_on_failed", "pump_no_answer")
        assert until(lambda: rt.status()["pump"]["stop_fail"], 5)
        assert rt.status()["pump"]["label"] != "꺼짐"
        z2m.fake.set_fault(no_get_answer=False)
        assert until(lambda: rt.pump.confirmed_off, 5) and not z2m.relay


def test_retained_and_power_only_messages_prove_nothing(pumped, broker, z2m):
    with running(pumped, env=MQTT) as rt:
        rt.pump.turn_on()
        side = side_client(broker)
        z2m.fake.set_fault(ignore_commands=True, no_get_answer=True)
        rt.pump.request_off("user")
        # 남아 있던 옛 상태(retained)와 전력만 있는 메시지
        side.publish("zigbee2mqtt/flowrig_pump", '{"state":"OFF"}', retain=True)
        rt.pump._transport._client.reconnect()  # 다시 구독하면 retained가 배달된다
        for _ in range(10):
            side.publish("zigbee2mqtt/flowrig_pump", '{"power":0}')
            time.sleep(0.05)
        assert not rt.pump.confirmed_off
        assert until(lambda: rt.status()["pump"]["stop_fail"], 5)
        side.publish("zigbee2mqtt/flowrig_pump", "", retain=True)
        side.loop_stop()
        z2m.fake.set_fault(ignore_commands=False, no_get_answer=False)
        assert until(lambda: rt.pump.confirmed_off, 5)


def test_broker_restart_while_on_stops_latches_and_never_restarts(pumped, broker, z2m):
    with running(pumped, env=MQTT) as rt:
        rt.pump.turn_on()
        broker.stop()
        assert until(lambda: rt.pump.core.latched is not None, 3)
        assert rt.pump.core.latched.cause == "link_lost"
        with pytest.raises(PumpError) as err:  # 끊긴 동안 누른 켜기
            rt.pump.turn_on()
        assert "link" in {b["code"] for b in err.value.extra["blockers"]}
        assert rt.pump.request_off("user") is False
        ons = published(z2m).count("ON")
        broker.start()
        assert until(lambda: rt.pump.confirmed_off, 15) and not z2m.relay
        time.sleep(0.5)
        assert published(z2m).count("ON") == ons  # 늦게 배달된 켜기가 없다
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert "need_ack" in {b["code"] for b in err.value.extra["blockers"]}
        assert rt.status()["pump"]["last_stop"]["cause"] == "link_lost"
        assert "펌프 자동 정지: 통신 끊김" in details(rt)
        rt.pump.ack()
        assert until(lambda: not rt.pump.blockers(), 5)
        rt.pump.turn_on()
        assert z2m.relay


@pytest.mark.parametrize("crash", [True, False])
def test_bridge_going_away_while_on_is_a_stop(pumped, broker, z2m, crash):
    with running(pumped, env=MQTT) as rt:
        rt.pump.turn_on()
        z2m.stop()
        assert until(lambda: rt.pump.core.latched is not None, 3)
        assert rt.pump.core.latched.cause == "link_lost"
        if crash:
            z2m.fake.breaker.relay = True
        z2m.start()
        assert until(lambda: rt.pump.confirmed_off, 10) and not z2m.relay
        assert published(z2m)[-1] == "OFF"


def test_error_inside_a_handler_does_not_kill_the_link(pumped, z2m):
    with running(pumped, env=MQTT) as rt:
        real, hits = rt.pump._on_device, []

        def broken(now, data):
            hits.append(1)
            if len(hits) < 4:
                raise RuntimeError("시험")
            real(now, data)

        rt.pump._on_device = broken
        assert until(lambda: len(hits) > 6, 5)
        assert rt.pump._transport.alive() and not rt.pump.core.stop_fail
        rt.pump.turn_on()


def test_values_are_served_without_any_broker(cfg3):
    """펌프 통신이 통째로 없어도 센서 화면은 그대로 뜬다."""
    quick(cfg3).pump.mqtt.port = free_port()
    with running(cfg3, env=MQTT, ready=False) as rt:
        assert until(lambda: (rt.status()["values"] or {}).get("temp_in_c") is not None)
        pump = rt.status()["pump"]
        assert pump["state"] == "unknown" and not pump["link"]["ok"] and not pump["can_start"]
        test = rt.start_test("가", None, None)  # 펌프 없이 하는 시험도 된다
        rt.stop_test(test.id)
        with pytest.raises((PumpError, RequestError)):
            rt.start_test("나", None, None, pump=True)


def test_random_requests_from_many_threads_end_off(pumped, z2m):
    import random

    with running(pumped, env=MQTT) as rt:
        z2m.fake.command_timeout_s = 1.0
        rt.config.pump.min_off_s = 0.1
        stop = threading.Event()

        def press(seed):
            rng = random.Random(seed)
            while not stop.is_set():
                with contextlib.suppress(PumpError, RequestError, Exception):
                    what = rng.choice(["on", "off", "test", "end", "trip", "ack"])
                    if what == "on":
                        rt.pump.turn_on()
                    elif what == "off":
                        rt.pump.request_off("user")
                    elif what == "test":
                        rt.start_test("가", None, None, pump=True)
                    elif what == "end" and rt.recorder.current_test_id is not None:
                        rt.stop_test(rt.recorder.current_test_id)
                    elif what == "trip":
                        rt.pump.request_off("pressure")
                    else:
                        rt.pump.ack()
                z2m.fake.set_fault(delay_s=rng.choice([0.0, 0.05, 0.3]))
                time.sleep(rng.random() * 0.1)

        threads = [threading.Thread(target=press, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        time.sleep(6)
        stop.set()
        for t in threads:
            t.join(10)
        assert "ON" in published(z2m)
        rt.pump.request_off("user")
        assert rt.pump.wait_off(15)
        time.sleep(0.5)
        assert not z2m.relay
        assert [s for s in published(z2m) if s][-1] == "OFF"


def test_off_command_and_off_loop(tmp_path, broker, z2m):
    from flowrig.config import PumpMqttConfig

    target = PumpMqttConfig(port=broker.port)
    z2m.fake.set_relay(True)
    assert send_off(target) and not z2m.relay
    z2m.fake.set_relay(True)
    loop = OffLoop(target, FAST).start()
    try:
        assert until(lambda: loop.confirmed, 5) and not z2m.relay
        z2m.fake.toggle(True)  # 감시할 수 없는 동안에는 손으로 켜도 다시 끈다
        assert until(lambda: not z2m.relay, 3)
    finally:
        loop.stop()
    z2m.stop()
    began = time.monotonic()
    assert send_off(target) is False and time.monotonic() - began < 8
    broker.stop()
    began = time.monotonic()
    assert send_off(target) is False and time.monotonic() - began < 8


def test_off_command_reads_only_the_pump_part(tmp_path, monkeypatch):
    monkeypatch.delenv("FLOWRIG_SIM_PUMP", raising=False)
    path = tmp_path / "c.yaml"
    path.write_text("mode: real\n", encoding="utf-8")
    assert read_target(path) is None
    path.write_text("channels: 엉터리\npump: {enabled: true, mqtt: {port: 1999}}\n", "utf-8")
    assert read_target(path).port == 1999
    path.write_text("mode: sim\npump: {enabled: true}\n", encoding="utf-8")
    assert read_target(path) is None  # 모의 모드의 가짜 차단기에는 보낼 곳이 없다
    path.write_text("pump: {enabled: true, mqtt: {port: 엉터리}}\n", encoding="utf-8")
    assert read_target(path).port == 1883
    path.write_text(": : [", encoding="utf-8")
    assert read_target(path).port == 1883  # 읽을 수 없으면 기본값으로 끄기를 보낸다


# --- 프로그램을 따로 띄워서 ----------------------------------------------------------------


class App:
    def __init__(self, tmp_path, broker):
        example = Path(__file__).parent.parent / "config" / "config.example.yaml"
        data = yaml.safe_load(example.read_text(encoding="utf-8"))
        self.port = free_port()
        self.data_dir = tmp_path / "data"
        data["data_dir"], data["server"]["port"] = str(self.data_dir), self.port
        data["mode"], data["sample_interval_s"] = "sim", 0.2
        data["pump"].update(enabled=True, ieee_address=SIM_IEEE, stop_on_no_flow=False)
        data["pump"]["mqtt"]["port"] = broker.port
        data["cloud"].update(enabled=False, url="http://127.0.0.1:9")  # 실제 저장소로 나가지 않게
        self.config = tmp_path / "config.yaml"
        self.config.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        self.env = {**os.environ, **MQTT}
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tests.pump_app", "--config", str(self.config)],
            env=self.env,
            cwd=Path(__file__).parent.parent,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return self

    def call(self, path, body=None, method=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read() or b"{}")
        except OSError:
            return 0, {}

    def pump(self):
        return self.call("/api/status")[1].get("pump") or {}

    def ready(self):
        assert until(lambda: self.pump().get("can_start"), 20, 0.1), self.pump()
        return self

    def on(self):
        status, body = self.call("/api/pump/on", {}, "POST")
        assert status == 200, body
        return self

    def kill(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGCONT)
            self.proc.kill()
        if self.proc is not None:
            self.proc.wait(10)


@pytest.fixture
def app(tmp_path, broker, z2m):
    a = App(tmp_path, broker)
    yield a
    a.kill()


def test_kill_9_switches_off_by_last_will(app, z2m):
    app.start().ready().on()
    assert z2m.relay
    began = time.monotonic()
    app.proc.kill()
    assert until(lambda: not z2m.relay, 5)
    assert time.monotonic() - began < 2.0
    assert published(z2m)[-1] == "OFF"


def test_frozen_program_is_cut_off_by_the_broker(app, z2m):
    app.start().ready().on()
    app.proc.send_signal(signal.SIGSTOP)
    began = time.monotonic()
    assert until(lambda: not z2m.relay, 30, 0.05), "30초 안에 꺼지지 않았습니다"
    print(f"멈춘 프로그램: {time.monotonic() - began:.1f}초 뒤 꺼짐")


def test_sigterm_switches_off_at_once_and_leaves_no_doubt(app, z2m):
    app.start().ready().on()
    began = time.monotonic()
    app.proc.send_signal(signal.SIGTERM)
    assert until(lambda: not z2m.relay, 3)
    assert time.monotonic() - began < 1.0
    app.proc.wait(20)
    assert published(z2m)[-1] == "OFF"


def test_restart_from_the_screen_ends_off(app, z2m):
    app.start().ready().on()
    status, _ = app.call("/api/system/restart", {}, "POST")
    assert status == 200 and not z2m.relay
    ons = published(z2m).count("ON")
    assert until(lambda: app.pump() == {}, 10, 0.05)  # 내려갔다가
    assert until(lambda: app.pump().get("state") == "off", 30, 0.1)  # 새 프로그램이 꺼짐을 확인
    assert not z2m.relay and published(z2m).count("ON") == ons == 1


def test_start_with_the_relay_already_on(app, z2m):
    z2m.fake.set_relay(True)
    app.start().ready()
    assert not z2m.relay and "ON" not in published(z2m)


def test_unreadable_database_still_keeps_the_pump_off(app, z2m):
    app.data_dir.mkdir()
    (app.data_dir / "flowrig.db").mkdir()  # 저장 파일을 열 수 없다
    z2m.fake.set_relay(True)
    app.start()
    assert until(lambda: not z2m.relay, 15)
    status, body = app.call("/api/status")
    assert status == 503 and body["code"] == "storage_unavailable"
    assert "ON" not in published(z2m)


def test_bad_config_then_the_off_command(app, z2m):
    text = app.config.read_text(encoding="utf-8")
    app.config.write_text(text + "\nno_such_key: 1\n", encoding="utf-8")
    z2m.fake.set_relay(True)
    app.start()
    assert app.proc.wait(20) == 2  # 프로그램은 뜨지 못한다
    done = subprocess.run(
        [sys.executable, "-m", "flowrig.pump_off", "--config", str(app.config)],
        env=app.env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert done.returncode == 0 and "꺼짐을 확인" in done.stdout, done.stderr
    assert not z2m.relay and "ON" not in published(z2m)
