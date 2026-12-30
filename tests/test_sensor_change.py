"""센서 설정을 바꾼 앞뒤의 값이 섞이지 않는지: 읽는 도중, 영점, 시험 중, 중단된 시험."""

import json
import threading
import time

import pytest

from flowrig import runtime as runtime_module
from flowrig.config import assign_module, parse_config, remove_sensor, sensor_texts
from flowrig.drivers.base import DriverError
from flowrig.modscan import ModuleScanner
from flowrig.recorder import NOTE_MAX
from flowrig.runtime import RequestError, Runtime
from flowrig.storage import Storage
from tests.test_api import app, local, wait_for  # noqa: F401
from tests.test_collector import FixedTemp, ScriptedAI
from tests.test_pump_api import screen  # noqa: F401

LEVEL = {"name": "수위", "unit": "cm", "min": 0, "max": 100}


def raw(ma):
    return round(30000 + ma * 249)


class Rig:
    """값을 정해 줄 수 있는 모듈을 단 프로그램. 주기는 손으로 돌린다."""

    def __init__(self, cfg, clock) -> None:
        self.cfg, self.clock = cfg, clock
        self.boot()

    def boot(self) -> None:
        self.ai, self.temp = ScriptedAI(), FixedTemp()
        self.ai.values = {1: raw(5), 2: raw(5.2), 3: raw(19), 4: raw(4), 5: raw(12), 7: raw(4.9)}
        self.storage = Storage(self.cfg.db_path)
        self.rt = Runtime(self.cfg, None, self.storage, (self.ai, self.temp), self.clock, env={})

    def run(self, seconds: int) -> None:
        for _ in range(seconds):
            self.rt.poller.poll_once()
            self.rt.collector._publish(self.rt.collector.run_cycle())
            self.clock.now += 1

    def change(self, make) -> None:
        self.rt.apply_config(make(self.rt.file_config))

    def during(self, unit: int, act) -> None:
        """unit번 모듈을 읽는 순간에 한 번 act를 한다."""
        value, done = self.ai.values[unit], []

        def hook():
            if not done:
                done.append(True)
                act()
            return value

        self.ai.values[unit] = hook

    def reboot(self) -> None:
        self.cfg = self.rt.file_config
        self.storage.close()
        self.boot()


@pytest.fixture
def rig(cfg3, clock):
    r = Rig(cfg3, clock)
    yield r
    r.storage.close()


def edited(cfg, **channels):
    data = cfg.model_dump(mode="json", by_alias=True)
    for key, fields in channels.items():
        data["channels"][key].update(fields)
    return parse_config(data)


# --- 영점 ---------------------------------------------------------------------


def test_zero_does_not_use_values_from_before_the_change(rig):
    rig.change(lambda c: assign_module(c, 7, "PT2"))
    rig.run(12)
    rig.clock.now += 0.5
    rig.change(lambda c: assign_module(c, 2, "PT2"))
    rig.run(2)
    with pytest.raises(RequestError) as refused:
        rig.rt.zero(force=True)
    assert refused.value.code == "just_changed"
    rig.run(5)
    rig.rt.zero(force=True)
    rig.run(1)
    assert rig.rt.status()["values"]["dp_bar"] == pytest.approx(0, abs=1e-4)


def test_other_settings_do_not_make_zero_wait(rig):
    rig.run(12)
    cfg = rig.rt.file_config.model_copy(deep=True)
    cfg.alarms.temp_high_c = 50
    rig.rt.apply_config(cfg)
    assert "zero_after" in rig.rt.zero(force=True)


# --- 읽는 도중 -------------------------------------------------------------------


def test_change_in_the_middle_of_a_cycle_gives_no_mixed_row(rig):
    """전단 압력과 유량을 서로 바꾸고 같은 주기에 시험을 시작한다."""

    def act():
        rig.change(lambda c: assign_module(c, 3, "PT1"))
        rig.rt.start_test("즉시", None, None)

    rig.during(2, act)
    rig.run(3)
    rows = [(round(r["ma_pt1"], 1), round(r["ma_ft1"], 1)) for r in rig.storage.iter_samples()]
    assert rows == [(19.0, 5.0)] * 2  # 바꾼 주기의 값은 버린다
    assert {r["test_id"] for r in rig.storage.iter_samples()} == {1}


def test_one_cycle_uses_one_set_of_sensors(rig):
    rig.change(lambda c: assign_module(c, 5, extra=LEVEL))
    renamed = {**LEVEL, "name": "pH", "max": 10}
    rig.during(5, lambda: rig.change(lambda c: assign_module(c, 5, extra=renamed)))
    old = rig.rt.collector.run_cycle()
    assert old.extras == {"수위(cm)": pytest.approx(50, abs=0.1)}
    assert rig.rt.collector.run_cycle().extras == {"pH(cm)": pytest.approx(5, abs=0.1)}


def test_threshold_change_does_not_drop_a_row(rig):
    """경보 기준은 시험 중에도 바꾼다. 그 주기의 값이 빠지면 안 된다."""
    rig.rt.start_test("필터A", None, None)

    def act():
        cfg = rig.rt.file_config.model_copy(deep=True)
        cfg.alarms.temp_high_c = 50
        rig.rt.apply_config(cfg)

    rig.during(2, act)
    rig.run(3)
    assert len(list(rig.storage.iter_samples(test_id=1))) == 3


def test_temperature_from_the_old_sensor_is_not_shown(rig):
    rig.run(1)
    assert rig.rt.status()["values"]["temp_in_c"] == 21.0
    data = rig.rt.file_config.model_dump(mode="json", by_alias=True)
    a, b = data["temperature"]["TT1"], data["temperature"]["TT2"]
    a["w1_id"], b["w1_id"] = b["w1_id"], a["w1_id"]
    rig.rt.apply_config(parse_config(data))
    s = rig.rt.collector.run_cycle()  # 아직 새 센서를 읽기 전
    assert (s.temp_in_c, s.temp_tank_c) == (None, None)
    rig.run(1)
    assert rig.rt.status()["values"]["temp_in_c"] == 22.0
    # 대답하지 않는 모듈로 옮겨도 옛 값이 남지 않는다
    rig.ai.values[6] = DriverError("무응답")
    rig.change(lambda c: assign_module(c, 6, "TT1"))
    assert rig.rt.collector.run_cycle().temp_in_c is None


# --- 막 추가한 센서 ------------------------------------------------------------------


def test_measuring_a_sensor_that_was_just_added(rig):
    rig.change(lambda c: remove_sensor(c, "PT2"))
    rig.run(6)
    rig.change(lambda c: assign_module(c, 2, "PT2"))
    with pytest.raises(RequestError, match="최근 값"):
        rig.rt.measure_current("PT2")
    rig.run(3)
    assert rig.rt.measure_current("PT2")["ma_measured"] == pytest.approx(5.2, abs=0.01)


# --- 시험 중 ----------------------------------------------------------------------


def test_sensor_wiring_cannot_change_during_a_test(local):  # noqa: F811
    test = local.post("/api/tests", json={"name": "필터A"}).json()
    before = local.get("/api/config").json()

    def swap(body, group, field):
        a, b = list(body[group].values())[:2]
        a[field], b[field] = b[field], a[field]

    def module(body):
        body["temperature"]["TT1"]["module"] = {"unit_id": 9, "min": 0, "max": 50}

    changes = {
        "PT1.unit_id": lambda b: swap(b, "channels", "unit_id"),
        "TT1.w1_id": lambda b: swap(b, "temperature", "w1_id"),
        "TT1.module": module,
        "직접 입력한 센서": lambda b: b["extra_sensors"].append({**LEVEL, "unit_id": 8}),
        "PT2": lambda b: b["unused_sensors"].append("PT2"),
        "modbus_ai": lambda b: b["modbus_ai"].update(raw_offset=0),
    }
    for name, change in changes.items():
        body = local.get("/api/config").json()
        change(body)
        r = local.put("/api/config", json=body)
        assert r.status_code == 409 and r.json()["code"] == "test_running", name
        assert name in r.json()["detail"] and "시험을 종료한 뒤" in r.json()["detail"]
    assert local.get("/api/config").json() == before
    local.post(f"/api/tests/{test['id']}/stop")
    body = local.get("/api/config").json()
    changes["TT1.w1_id"](body)
    assert local.put("/api/config", json=body).status_code == 200


@pytest.mark.parametrize("how", ["save", "calibrate", "restore"])
def test_a_test_does_not_start_while_a_sensor_change_is_saved(local, monkeypatch, how):  # noqa: F811
    """시험은 바뀐 설정으로 시작한다. 바꾸는 사이에 시작하면 앞뒤 값이 다르고 까닭도 남지 않는다."""
    rt, real, writing = local.rt, runtime_module.save_config, threading.Event()

    def slow(config, path):
        writing.set()
        time.sleep(0.4)
        real(config, path)

    monkeypatch.setattr(runtime_module, "save_config", slow)
    changed = edited(rt.file_config, PT1={"max": 20})
    work = {
        "save": lambda: rt.change_config(changed),
        "calibrate": lambda: rt.calibrate_current("PT1", 4.1, 20.1),
        "restore": lambda: rt.restore_config(changed, "되살림"),
    }[how]
    saving = threading.Thread(target=work)
    saving.start()
    assert writing.wait(5)
    assert local.post("/api/tests", json={"name": "필터A"}).status_code == 201
    noted = json.loads(rt.storage.kv_get("test_sensors"))["sensors"]
    saving.join(5)
    assert noted == sensor_texts(rt.config)


@pytest.mark.parametrize("how", ["zero", "calibrate", "restore"])
def test_a_test_started_just_before_stops_the_sensor_change(local, how):  # noqa: F811
    """시험 중이 아닌 것을 보고 나서 바꾸기까지 사이에 시험이 시작됐다."""
    rt, real = local.rt, local.rt.config_lock
    changed = edited(rt.file_config, PT1={"max": 20})

    class Late:
        def __enter__(self):
            if rt.recorder.current_test_id is None:
                rt.start_test("필터A", None, None)
            real.acquire()

        def __exit__(self, *_):
            real.release()

    rt.config_lock = Late()
    before = sensor_texts(rt.config)
    with pytest.raises(RequestError) as refused:
        {
            "zero": lambda: rt.zero(force=True),
            "calibrate": lambda: rt.calibrate_current("PT1", 4.1, 20.1),
            "restore": lambda: rt.restore_config(changed, "되살림"),
        }[how]()
    assert refused.value.code == "test_running" and sensor_texts(rt.config) == before


# --- 중단된 시험 --------------------------------------------------------------------


def test_sensor_change_while_interrupted_is_noted_on_resume(rig):
    rig.rt.start_test("필터A", None, "현장 메모")
    rig.run(4)
    rig.reboot()
    rig.change(lambda c: assign_module(remove_sensor(c, "TT2"), 4, "FT1"))
    test = rig.rt.resume_test(1)
    first, line = test.note.split("\n")
    assert first == "현장 메모" and line.startswith("[이어서 기록] 3초부터 센서 설정이 다름: ")
    assert "3번 0~25 L/min → 4번 0~25 L/min" in line and "TT2" in line and "→ 없음" in line
    assert "PT1" not in line
    assert rig.rt.status()["test"]["note"] == test.note
    # 그대로 두고 다시 이어서 기록하면 더 적지 않는다
    rig.run(2)
    rig.reboot()
    assert rig.rt.resume_test(1).note == test.note


def test_renaming_a_sensor_is_not_a_sensor_change(rig):
    rig.rt.start_test("필터A", None, "현장 메모")
    rig.run(2)
    rig.reboot()
    rig.change(lambda c: edited(c, PT1={"name": "입구 압력"}))
    assert rig.rt.resume_test(1).note == "현장 메모"


def test_the_resume_note_never_outgrows_what_can_be_saved(rig):
    rig.rt.start_test("필터A", None, "가" * NOTE_MAX)
    rig.run(2)
    rig.reboot()
    rig.change(lambda c: edited(c, FT1={"max": 40}))
    note = rig.rt.resume_test(1).note
    assert len(note) <= NOTE_MAX and note.startswith("가가") and note.endswith("0~40 L/min")


def test_resume_without_a_change_leaves_the_note_alone(rig):
    rig.rt.start_test("필터A", None, None)
    rig.run(2)
    rig.reboot()
    assert rig.rt.resume_test(1).note is None


def test_test_started_by_an_older_version_is_watched_from_the_first_start(rig):
    rig.rt.start_test("필터A", None, None)
    rig.run(2)
    rig.storage.kv_set("test_sensors", "")  # 옛 판은 적어 두지 않는다
    rig.reboot()
    rig.change(lambda c: edited(c, FT1={"max": 40}))
    assert "0~25 L/min → 3번 0~40 L/min" in rig.rt.resume_test(1).note


# --- 모듈 찾기 ---------------------------------------------------------------------


class SlowBus(ScriptedAI):
    """모듈마다 대답하는 데 시간이 걸리는 통신선."""

    def __init__(self) -> None:
        super().__init__()
        self.probed, self.written = [], []

    def probe(self, unit_id):
        self.probed.append(unit_id)
        time.sleep(0.02)
        return (raw(4), b"\x00" * 7) if unit_id in (1, 2) else (None, b"")

    def set_address(self, current, new):
        self.written.append((current, new))


def test_running_scan_stops_when_the_line_is_needed(cfg3):
    bus, busy = SlowBus(), []
    scanner = ModuleScanner(bus, lambda: cfg3, lambda: bool(busy))
    scanner.start(247)
    wait_for(lambda: len(bus.probed) > 3)
    busy.append(True)
    wait_for(lambda: not scanner.status()["running"], timeout=1)
    assert len(bus.probed) < 30 and scanner.status()["result"] is None  # 반쪽 결과는 버린다
    busy.clear()
    scanner.start()
    assert wait_for(lambda: scanner.status()["result"])["scanned_to"] == 10


def test_number_is_not_changed_when_the_check_was_cut_short(cfg3):
    """확인을 다 못 했으면 다른 모듈이 있는지 모른다. 2번이 함께 꽂혀 있다."""
    bus = SlowBus()
    scanner = ModuleScanner(bus, lambda: cfg3, lambda: len(bus.probed) >= 3)
    with pytest.raises(DriverError, match="바꾸지 않았습니다"):
        scanner.change_number(1, 3)
    assert not bus.written and not scanner.status()["running"]


def slow_scan(client):
    rt = client.rt
    probe = rt.ai.probe
    rt.ai.probe = lambda unit: (time.sleep(0.02), probe(unit))[1]
    assert client.post("/api/modules/scan", json={"full": True}).json()["running"]
    wait_for(lambda: rt.modules.status()["at"] > 1)


def test_starting_a_test_stops_the_scan(local):  # noqa: F811
    slow_scan(local)
    assert local.post("/api/tests", json={"name": "필터A"}).status_code == 201
    wait_for(lambda: not local.rt.modules.status()["running"], timeout=1)
    assert local.rt.modules.status()["result"] is None


def test_switching_the_pump_on_stops_the_scan(screen):  # noqa: F811
    slow_scan(screen)
    assert screen.post("/api/pump/on").status_code == 200
    wait_for(lambda: not screen.rt.modules.status()["running"], timeout=1)


def test_sensor_texts_tell_sensors_with_the_same_name_apart(cfg3):
    cfg = assign_module(assign_module(cfg3, 5, extra=LEVEL), 6, extra=LEVEL)
    texts = sensor_texts(remove_sensor(cfg, "PT2"))
    assert not any(k.startswith("PT2") for k in texts)
    assert texts["수위(cm)"] == "5번 0~100" and texts["수위(cm) 6번"] == "6번 0~100"
