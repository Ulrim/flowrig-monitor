"""펌프 시험에서 함께 쓰는 것: 시간을 줄인 설정, 진짜 mosquitto, 거기에 붙는 가짜 Zigbee2MQTT."""

import contextlib
import shutil
import socket
import subprocess
import time

import paho.mqtt.client as mqtt

from flowrig.pump.core import Timing
from flowrig.pump.simbreaker import SIM_IEEE, FakeZigbee, make_device
from flowrig.runtime import Runtime
from flowrig.storage import Storage

FAST = Timing().scaled(0.1)  # 10초 → 1초


def quick(cfg, enabled=True):
    """펌프를 연결한 설정. 기다리는 시간을 줄인다(설정 범위보다 작아 값만 바꿔 끼운다)."""
    cfg.sample_interval_s = 0.05
    p = cfg.pump
    if enabled:
        p.enabled, p.ieee_address = True, SIM_IEEE
    p.min_off_s, p.start_grace_s, p.no_flow_delay_s = 0.3, 1.5, 0.6
    p.stop_pressure_delay_s, p.stop_temp_delay_s = 0.2, 0.3
    p.pressure_sensor_delay_s, p.flow_sensor_delay_s, p.volume_unknown_delay_s = 0.4, 0.5, 0.5
    p.sim.delay_s = 0.01
    return cfg


def until(check, timeout=5.0, step=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(step)
    return bool(check())


@contextlib.contextmanager
def running(cfg, timing=FAST, env=None, ready=True, drivers=None):
    """실제 스레드로 도는 Runtime. 켤 수 있게 될 때까지 기다린다."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, None, storage, drivers=drivers, env=env or {}, pump_timing=timing)
    # 설정 객체는 복사되므로 줄인 값을 다시 넣는다
    if rt.sim_breaker is not None:
        rt.sim_breaker.poll_interval_s, rt.sim_breaker.flow_tau_s = 0.1, 0.1
        rt.sim_breaker.command_timeout_s = 1.0
    rt.start()
    try:
        if ready and cfg.pump.enabled:
            assert until(lambda: not rt.pump.blockers(), 8), rt.pump.blockers()
        yield rt
    finally:
        rt.stop()
        storage.close()


def finished(rt, timeout=8.0):
    """목표에 닿은 시험이 저장까지 끝났는가(번호는 저장보다 먼저 비워진다)."""
    return until(lambda: rt.recorder.current_test_id is None and rt.pump.test is None, timeout)


def details(rt, kind="pump"):
    if rt.pump.is_open:
        assert until(lambda: not rt.pump._events), "기록 스레드가 밀려 있습니다"
    return [r["detail"] for r in reversed(rt.storage.list_events(200)) if r["kind"] == kind]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Broker:
    """시험용 mosquitto. 제 포트에서만 돌고, 껐다 켤 수 있다."""

    def __init__(self, folder):
        self.port = free_port()
        self.conf = folder / "mosquitto.conf"
        self.conf.write_text(
            f"listener {self.port} 127.0.0.1\nallow_anonymous true\npersistence false\n"
        )
        self.proc = None

    @staticmethod
    def available():
        return shutil.which("mosquitto") is not None

    def start(self):
        self.proc = subprocess.Popen(
            [shutil.which("mosquitto"), "-c", str(self.conf)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert until(self._answers, 10), "mosquitto가 뜨지 않았습니다"
        return self

    def _answers(self):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.port), 0.5):
            return True
        return False

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(10)
            self.proc = None


class FakeZ2M:
    """진짜 중계에 붙는 가짜 Zigbee2MQTT. 유언·retain까지 실제처럼 한다."""

    def __init__(self, port, paired=True, **kw):
        devices = [make_device(SIM_IEEE, "flowrig_pump")] if paired else []
        kw.setdefault("poll_interval_s", 0.2)
        self.fake = FakeZigbee(devices=devices, **kw)
        self.fake.faults.delay_s = 0.01
        self.fake.breaker.memory = "off" if paired else "restore"
        self.port = port
        self.seen = []  # /set에 실린 모든 것: (시각, 내용, retain)
        self.client = None

    @property
    def relay(self):
        return self.fake.breaker.relay

    def states(self):
        """차단기에 보낸 켜기·끄기만 차례로."""
        return [d["state"] for _, d in self.fake.set_log if "state" in d]

    def start(self):
        c = self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="fake-z2m")
        c.will_set("zigbee2mqtt/bridge/state", '{"state":"offline"}', retain=True)
        c.reconnect_delay_set(1, 1)

        def on_connect(client, *_):
            client.subscribe("zigbee2mqtt/#")
            self.fake.announce()

        def on_message(client, userdata, msg):
            if msg.topic.endswith(("/set", "/get")) or "/request/" in msg.topic:
                if msg.topic.endswith("/set"):
                    self.seen.append((time.monotonic(), msg.payload.decode(), msg.retain))
                self.fake.handle(msg.topic, msg.payload.decode())

        c.on_connect, c.on_message = on_connect, on_message
        self.fake.start(lambda topic, text, retain: c.publish(topic, text, retain=retain))
        c.connect("127.0.0.1", self.port, keepalive=5)
        c.loop_start()
        return self

    def stop(self, crash=False):
        if self.client is None:
            return
        self.fake.stop()
        if not crash:
            self.client.publish("zigbee2mqtt/bridge/state", '{"state":"offline"}', retain=True)
            self.client.disconnect()
        self.client.loop_stop()
        self.client = None
