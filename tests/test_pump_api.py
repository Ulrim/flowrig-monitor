"""펌프 API: 본체 화면만, 다시 시작·끄기·갱신·되살리기와의 관계, 옛 저장 파일."""

import copy
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from flowrig.api import create_app
from flowrig.config import PumpConfig, load_config
from flowrig.pump.simbreaker import SIM_IEEE
from flowrig.runtime import Runtime
from flowrig.storage import Storage
from tests.pump_helpers import FAST, quick, until


def make(cfg, tmp_path):
    path = tmp_path / "config.yaml"
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, path, storage, env={}, pump_timing=FAST)
    rt.usb_roots = (tmp_path / "media",)
    rt.sim_breaker.poll_interval_s, rt.sim_breaker.flow_tau_s = 0.1, 0.1
    rt.sim_breaker.command_timeout_s = 1.0
    app = create_app(rt)
    app.state.restarts = []
    app.state.request_restart = lambda: app.state.restarts.append(1)
    app.state.start_update = lambda: app.state.restarts.append("update")
    screen = TestClient(app, client=("127.0.0.1", 50000))
    screen.rt, screen.remote = rt, TestClient(app)
    return screen, storage


@pytest.fixture
def screen(cfg3, tmp_path):
    client, storage = make(quick(cfg3), tmp_path)
    with client:
        assert until(lambda: not client.rt.pump.blockers(), 8)
        yield client
    storage.close()


@pytest.fixture
def plain(cfg3, tmp_path):
    client, storage = make(quick(cfg3, enabled=False), tmp_path)
    with client:
        yield client
    storage.close()


def pump(client):
    return client.get("/api/status").json()["pump"]


def test_on_off_ack_from_the_screen(screen):
    assert screen.get("/api/tests/precheck").json()["pump"]["can_start"] is True
    r = screen.post("/api/pump/on")
    assert r.status_code == 200 and r.json()["pump"]["state"] == "on"
    r = screen.post("/api/pump/off")
    assert r.status_code == 200 and r.json()["sent"] is True
    assert until(lambda: pump(screen)["state"] == "off")
    screen.rt.pump.request_off("pressure")
    screen.post("/api/pump/on")
    assert until(lambda: not screen.rt.pump.blockers(), 5)
    screen.post("/api/pump/on")
    screen.rt.pump.request_off("pressure", 3.6, 3.43)
    assert until(lambda: pump(screen)["state"] == "off")
    assert pump(screen)["need_ack"] is True
    assert "3.67 kgf/cm²" in pump(screen)["auto_stop"]["detail"]
    r = screen.post("/api/pump/on")
    assert r.status_code == 409 and r.json()["code"].startswith("pump_")
    assert "need_ack" in {b["code"] for b in r.json()["blockers"]}
    assert screen.post("/api/pump/ack").json()["acknowledged"] is True
    assert pump(screen)["need_ack"] is False and pump(screen)["state"] == "off"


REMOTE_REFUSED = [
    ("POST", "/api/pump/on", None),
    ("POST", "/api/pump/off", None),
    ("POST", "/api/pump/ack", None),
    ("GET", "/api/pump/setup", None),
    ("POST", "/api/pump/setup/pair", None),
    ("POST", "/api/pump/setup/cancel", None),
    ("POST", "/api/pump/setup/unpair", {}),
    ("POST", "/api/pump/setup/memory-ack", None),
    ("POST", "/api/pump/setup/dongle", {"port": "/dev/x", "adapter": "ember"}),
    ("POST", "/api/pump/check/start", None),
    ("POST", "/api/pump/check/answer", {"yes": True}),
    ("POST", "/api/pump/timer-check/start", None),
    ("POST", "/api/sim/pump", {}),
    ("POST", "/api/tests", {"name": "가", "pump": True}),
    ("POST", "/api/tests", {"name": "가", "target_duration_s": 60}),
]


@pytest.mark.parametrize("method,path,body", REMOTE_REFUSED)
def test_other_devices_only_see_the_state(screen, method, path, body):
    r = screen.remote.request(method, path, json=body)
    assert r.status_code == 403 and r.json()["code"] == "local_only"
    assert screen.remote.get("/api/pump").json()["pump"]["state"] == "off"
    assert not screen.rt.sim_breaker.relay_log


def test_every_pump_route_is_covered_by_the_remote_check(screen):
    """새 펌프 API를 만들고 막는 것을 잊지 않게."""
    listed = {(m, p) for m, p, _ in REMOTE_REFUSED}
    spec = screen.get("/openapi.json").json()["paths"]
    for path, methods in spec.items():
        if path.startswith("/api/pump/") or path.startswith("/api/sim/"):
            for method in methods:
                assert (method.upper(), path) in listed


def test_remote_cannot_stop_a_running_pump_indirectly(screen):
    test = screen.post("/api/tests", json={"name": "가", "pump": True}).json()
    assert test["pump"]["with_pump"] is True
    remote = screen.remote
    assert remote.post(f"/api/tests/{test['id']}/stop").status_code == 403
    assert screen.post(f"/api/tests/{test['id']}/stop").status_code == 200
    assert until(lambda: not screen.rt.pump.blockers(), 5)
    screen.post("/api/pump/on")
    for path in ("/api/system/restart", "/api/system/update"):
        assert remote.post(path).json()["code"] == "local_only"
    assert screen.rt.pump.confirmed_on
    screen.post("/api/pump/off")
    assert until(lambda: pump(screen)["state"] == "off")
    assert remote.post("/api/system/restart").status_code == 200  # 꺼져 있으면 예전 그대로


@pytest.mark.parametrize("path", ["/api/system/restart", "/api/system/update"])
def test_restart_and_update_switch_off_first(screen, path):
    screen.post("/api/pump/on")
    assert pump(screen)["blocks_update"] is True
    assert screen.post(path).status_code == 200
    assert screen.rt.pump.confirmed_off and pump(screen)["blocks_update"] is False
    assert screen.app.state.restarts
    r = screen.post("/api/pump/on")  # 받아들인 뒤에는 켤 수 없다
    assert r.status_code == 409 and "hold" in {b["code"] for b in r.json()["blockers"]}


@pytest.mark.parametrize("path", ["/api/system/restart", "/api/system/update"])
def test_unconfirmed_off_needs_a_second_request(screen, path):
    screen.post("/api/pump/on")
    screen.post("/api/sim/pump", json={"unreachable": True})
    r = screen.post(path, json={"confirm": True})  # 안내를 보기 전의 확인은 쓰지 않는다
    assert r.status_code == 409 and r.json()["code"] == "pump_not_confirmed"
    assert "직접 내리세요" in r.json()["detail"] and not screen.app.state.restarts
    assert screen.post(path).status_code == 409
    assert screen.post(path, json={"confirm": True}).status_code == 200


@pytest.mark.parametrize("action", ["poweroff", "reboot"])
def test_power_actions_switch_off_first(screen, action, monkeypatch):
    order = []
    monkeypatch.setattr(
        screen.rt, "power", lambda what: order.append((what, screen.rt.pump.confirmed_off))
    )
    screen.post("/api/pump/on")
    assert screen.post(f"/api/system/{action}").status_code == 200
    assert order == [(action, True)]


def test_failed_power_action_allows_on_again(screen):
    screen.post("/api/pump/on")
    r = screen.post("/api/system/poweroff")  # 모의 모드에서는 끄지 않는다
    assert r.status_code >= 400
    assert until(lambda: not screen.rt.pump.blockers(), 5)


def test_restoring_settings_switches_off_first(screen, monkeypatch):
    screen.post("/api/pump/on")
    kept = screen.rt.file_config.model_copy(deep=True)
    monkeypatch.setattr(screen.rt.exporter, "load_backup_config", lambda name: kept)
    r = screen.post("/api/system/restore", json={"name": "backup_20261225_143000"})
    assert r.status_code == 200, r.text
    assert screen.rt.pump.confirmed_off
    assert until(lambda: not screen.rt.pump.blockers(), 5)


def test_settings_keep_the_pump_and_only_the_screen_changes_limits(screen):
    body = screen.get("/api/config").json()
    # 시험용으로 줄인 값은 설정 범위 밖이라 되돌려 보낸다
    body["pump"].update(min_off_s=30, start_grace_s=60, no_flow_delay_s=15, stop_pressure_bar=3.0)
    for key in ("pressure_sensor_delay_s", "flow_sensor_delay_s", "volume_unknown_delay_s"):
        body["pump"][key] = 10
    body["sample_interval_s"] = 1.0
    r = screen.remote.put("/api/config", json=body)
    assert r.status_code == 403 and r.json()["code"] == "local_only"
    r = screen.put("/api/config", json=body)
    assert r.status_code == 200, r.text
    assert screen.rt.config.pump.stop_pressure_bar == 3.0
    assert load_config(screen.rt.config_path).pump.ieee_address == SIM_IEEE
    old_screen = {k: v for k, v in body.items() if k != "pump"}  # 펌프를 모르는 옛 화면
    assert screen.remote.put("/api/config", json=old_screen).status_code == 200
    assert screen.rt.config.pump.enabled and screen.rt.config.pump.stop_pressure_bar == 3.0
    old_screen["alarms"]["temp_high_c"] = 80  # 정지 수온이 이 값을 따라간다
    assert screen.remote.put("/api/config", json=old_screen).status_code == 403
    body["pump"]["enabled"] = False  # 연결 여부는 설정 저장으로 바꿀 수 없다
    screen.put("/api/config", json=body)
    assert screen.rt.config.pump.enabled


def test_locked_settings_guard_the_setup_but_not_the_buttons(screen):
    assert screen.post("/api/system/lock", json={"pin": "1234"}).status_code == 200
    assert screen.post("/api/pump/check/start").status_code == 423
    assert screen.post("/api/pump/setup/unpair").status_code == 423
    assert screen.post("/api/pump/on").status_code == 200
    assert screen.post("/api/pump/off").status_code == 200


def test_live_screen_hears_about_the_pump_at_once(screen):
    with screen.websocket_connect("/ws/live", headers={"host": "127.0.0.1"}) as ws:
        ws.receive_json()
        screen.post("/api/pump/on")
        assert until(lambda: ws.receive_json()["pump"]["state"] == "on", 2, 0)


def test_samples_carry_pump_series_only_with_a_pump(screen, plain):
    assert until(lambda: len(screen.get("/api/samples?minutes=5").json()["t"]) > 3)
    assert "pump_power_w" in screen.get("/api/samples?minutes=5").json()


def test_without_a_pump_every_answer_is_as_before(plain):
    assert until(lambda: plain.get("/api/status").json()["values"])
    assert plain.get("/api/pump").json() == {"configured": False, "pump": None}
    assert plain.get("/api/status").json()["pump"] is None
    assert "pump" not in plain.get("/api/tests/precheck").json()
    assert not [k for k in plain.get("/api/samples?minutes=5").json() if k.startswith("pump")]
    for path in ("/api/pump/on", "/api/pump/off"):
        r = plain.post(path)
        assert r.status_code == 409 and r.json()["code"] == "pump_not_configured"
    r = plain.post("/api/tests", json={"name": "가", "pump": True})
    assert r.status_code == 409 and r.json()["code"] == "pump_not_configured"
    test = plain.remote.post("/api/tests", json={"name": "가"}).json()  # 다른 기기도 예전처럼
    assert "pump" not in test
    time.sleep(0.3)
    done = plain.remote.post(f"/api/tests/{test['id']}/stop").json()
    assert "pump" not in done and "pump" not in done["summary"]
    assert "펌프" not in plain.get(f"/api/tests/{test['id']}/export.csv").text
    assert plain.remote.post("/api/system/restart").status_code == 200


def test_setup_screen_opens_before_anything_is_paired(plain):
    info = plain.get("/api/pump/setup").json()
    assert info["configured"] is False and info["device"] is None and info["pump"] is None
    assert until(lambda: plain.get("/api/pump/setup").json()["link"]["bridge"])
    assert plain.post("/api/pump/check/start").json()["code"] == "pump_not_configured"


V2 = """
CREATE TABLE tests (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, condition TEXT,
  note TEXT, started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL, summary_json TEXT);
CREATE TABLE alarms (id INTEGER PRIMARY KEY AUTOINCREMENT, test_id INTEGER, code TEXT NOT NULL,
  message TEXT NOT NULL, value REAL, threshold REAL, raised_at TEXT NOT NULL, cleared_at TEXT);
CREATE TABLE samples (ts TEXT NOT NULL, test_id INTEGER, p_in_bar REAL, p_out_bar REAL,
  dp_bar REAL, flow_lpm REAL, total_l REAL, temp_in_c REAL, temp_tank_c REAL, cond_us REAL,
  ma_pt1 REAL, ma_pt2 REAL, ma_ft1 REAL, ma_ct1 REAL, status INTEGER NOT NULL DEFAULT 0,
  elapsed_s REAL);
CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE TABLE test_alarms (test_id INTEGER NOT NULL, alarm_id INTEGER NOT NULL,
  PRIMARY KEY (test_id, alarm_id)) WITHOUT ROWID;
CREATE INDEX idx_samples_ts ON samples(ts);
CREATE INDEX idx_samples_test_row ON samples(test_id) WHERE test_id IS NOT NULL;
INSERT INTO tests VALUES (7, '옛 시험', NULL, NULL, '2026-12-01T09:00:00.000+09:00',
  '2026-12-01T09:00:02.000+09:00', 'done', NULL);
INSERT INTO samples VALUES ('2026-12-01T09:00:01.000+09:00', 7, 2.5, 2.3, 0.2, 8.0, 0.1, 22, 22,
  NULL, 8, 7.7, 9.1, NULL, 0, 1.0);
PRAGMA user_version = 2;
"""


def test_version_2_file_is_upgraded_and_old_tests_read_the_same(tmp_path):
    path = tmp_path / "flowrig.db"
    db = sqlite3.connect(path)
    db.executescript(V2)
    db.close()
    for _ in range(2):  # 두 번째 열 때는 할 일이 없다
        s = Storage(path)
        old = s.get_test(7)
        assert old.name == "옛 시험" and old.pump is None
        text = s.csv_text(7)
        assert "펌프" not in text and ",8.00," in text
        s.set_test_pump(7, {"run_s": 1.0})
        assert s.get_test(7).pump == {"run_s": 1.0}
        s.set_test_pump(7, None)
        s.close()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 4
    db.close()


# --- 다른 기기에서 센서 설정으로 자동 정지를 속이지 못하는가 ---------------------------------


def savable(client):
    """저장할 수 있는 설정. 시험용으로 줄인 펌프 시간을 원래 값으로 되돌려 저장해 둔다."""
    body = client.get("/api/config").json()
    kept = {k: body["pump"][k] for k in ("enabled", "ieee_address", "mqtt", "sim")}
    body["pump"] = {**PumpConfig().model_dump(mode="json"), **kept}
    assert client.put("/api/config", json=body).status_code == 200
    return client.get("/api/config").json()


# 펌프를 연결한 장치에서도 다른 기기가 바꿀 수 있는 것. 여기 없는 항목은 모두 막혀야 한다
REMOTE_FREE = (
    "data_dir",
    "display.",
    "retention.",
    "cloud.",
    "update.",
    "server.port",
    "server.allowed_hosts",
)


def leaves(node, path=()):
    if isinstance(node, dict) and node:
        for key, value in node.items():
            yield from leaves(value, (*path, key))
    else:
        yield path, node


def other_value(value):
    """같은 꼴의 다른 값들. 검증을 지나는 것이 하나는 있게 여러 개를 준다."""
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, int | float):
        return [value + 1, value * 1.01, value - 1, 1, 2, value + 100]
    if isinstance(value, str):
        texts = ["real", "sim", "28-0000000000ff", "0x00124b00000000aa", "tuya", "E", "bar", "kPa"]
        return [*texts, "/tmp/x", "https://x.example", value + "x"]
    if value is None:
        return [1.0, "x", {"unit_id": 9, "min": 0, "max": 50}]
    return [["PT1"], ["TT1"], []]


def test_no_setting_that_guards_the_pump_can_be_changed_from_another_device(screen):
    """설정 항목 전부를 하나씩 다른 기기에서 바꿔 본다. 새 항목을 만들고 막는 것을 잊지 않게."""
    before = savable(screen)
    refused, allowed = set(), set()
    for path, value in list(leaves(before)):
        name = ".".join(path)
        # security는 이 경로로 바뀌지 않는다. cloud를 켜면 실제 외부 저장소에 등록하려 든다
        if name.startswith(("security", *REMOTE_FREE)):
            continue
        for wanted in other_value(value):
            body = copy.deepcopy(before)
            node = body
            for key in path[:-1]:
                node = node[key]
            if name == "extra_sensors":
                wanted = [{"unit_id": 9, "name": "예비", "unit": "", "min": 0, "max": 1}]
            if node[path[-1]] == wanted:
                continue
            node[path[-1]] = wanted
            r = screen.remote.put("/api/config", json=body)
            if r.status_code == 422 and r.json()["code"] == "invalid":
                continue
            (allowed if r.status_code == 200 else refused).add(name)
            assert r.status_code in (200, 403) or r.json()["code"] == "install_level", (
                name,
                r.text,
            )
            screen.put("/api/config", json=before)
            break
        else:
            raise AssertionError(f"{name}: 바꿔 볼 값을 만들지 못했다")
    assert allowed == set()
    assert refused >= {
        "modbus_ai.raw_per_mA",
        "modbus_ai.raw_offset",
        "channels.PT1.unit_id",
        "channels.PT1.zero",
        "temperature.TT1.offset",
        "temperature.TT1.w1_id",
        "temperature.TT1.module",
        "extra_sensors",
        "alarms.temp_high_c",
        "sample_interval_s",
        "pump.stop_pressure_bar",
    }


CALIBRATIONS = [
    ("/api/calibration/zero", {"force": True}),
    ("/api/calibration/current", {"channel": "PT1", "measured_at_4": 4.1, "measured_at_20": 20.1}),
]


@pytest.mark.parametrize("path,body", CALIBRATIONS)
def test_calibration_is_for_the_screen_even_while_the_pump_is_off(screen, path, body):
    r = screen.remote.post(path, json=body)
    assert r.status_code == 403 and r.json()["code"] == "local_only"


def test_sensor_settings_without_a_pump_are_as_before(plain):
    for path, body in CALIBRATIONS:
        assert plain.remote.post(path, json=body).status_code != 403
    body = savable(plain)
    body["sample_interval_s"] = 60
    assert plain.remote.put("/api/config", json=body).status_code == 200


def test_sampling_stays_fast_enough_for_the_pump(screen):
    body = savable(screen)
    body["sample_interval_s"] = 3600
    r = screen.put("/api/config", json=body)
    assert r.status_code == 409 and "2초" in r.json()["detail"]
    body["sample_interval_s"] = 2
    assert screen.put("/api/config", json=body).status_code == 200


def test_sensor_settings_wait_until_the_pump_is_off(screen):
    body = savable(screen)
    screen.rt.config.pump.min_off_s = 0.3
    assert until(lambda: pump(screen)["can_start"])
    assert screen.post("/api/pump/on").status_code == 200
    body["channels"]["PT1"]["unit_id"] = 77
    r = screen.put("/api/config", json=body)
    assert r.status_code == 409 and r.json()["code"] == "pump_running"
    assert (
        screen.post("/api/calibration/zero", json={"force": True}).json()["code"] == "pump_running"
    )
    screen.post("/api/pump/off")
    assert until(lambda: pump(screen)["state"] == "off")
    assert screen.put("/api/config", json=body).status_code == 200


def without_temperature(client):
    savable(client)
    assert until(lambda: not client.rt.pump.enabled or client.rt.pump.confirmed_off, 8)
    for key in ("TT1", "TT2"):
        assert client.post("/api/modules/remove", json={"key": key}).status_code == 200
    return {w["code"] for w in client.get("/api/tests/precheck").json()["warnings"]}


def test_missing_temperature_stop_is_said_before_a_test(screen):
    """수온 센서를 모두 빼면 수온으로 멈출 수 없다. 말없이 넘어가지 않는다."""
    before = screen.get("/api/tests/precheck").json()["warnings"]
    assert "PUMP_NO_TEMP" not in {w["code"] for w in before}
    assert "PUMP_NO_TEMP" in without_temperature(screen)


def test_missing_temperature_is_no_warning_without_a_pump(plain):
    assert "PUMP_NO_TEMP" not in without_temperature(plain)
