import csv
import dataclasses
import io
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flowrig.api import create_app
from flowrig.config import load_config
from flowrig.runtime import Runtime
from flowrig.storage import Storage


def make_client(cfg, tmp_path, **kwargs):
    cfg.sample_interval_s = 0.05
    config_path = tmp_path / "config.yaml"
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, config_path, storage, env={})
    rt.usb_roots = (tmp_path / "media",)
    client = TestClient(create_app(rt), **kwargs)
    client.rt = rt
    client.config_path = config_path
    return client, storage


@pytest.fixture
def app(cfg, tmp_path):
    """다른 기기(내부망)에서 접속한 브라우저."""
    client, storage = make_client(cfg, tmp_path)
    with client:
        yield client
    storage.close()


@pytest.fixture
def local(cfg, tmp_path):
    """장치 본체의 화면(127.0.0.1)에서 온 요청."""
    client, storage = make_client(cfg, tmp_path, client=("127.0.0.1", 50000))
    with client:
        yield client
    storage.close()


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("기다리던 상태가 되지 않았습니다")


def test_status(app):
    s = wait_for(lambda: (r := app.get("/api/status").json())["values"] and r)
    assert s["mode"] == "sim" and s["pressure_unit"] == "kgf/cm2"
    assert s["values"]["p_in_bar"] == pytest.approx(2.5, abs=0.05)
    assert s["values"]["flow_lpm"] == pytest.approx(8.0, abs=0.3)
    assert s["values"]["temp_in_c"] == pytest.approx(22.0, abs=0.3)
    assert s["channels"]["PT1"]["state"] == "ok"
    assert s["test"] is None and s["interrupted"] is None and s["alarms"] == []


def test_websocket_sends_every_cycle(app):
    with app.websocket_connect("/ws/live") as ws:
        first = ws.receive_json()
        assert "values" in first
        stamps = {ws.receive_json()["ts"] for _ in range(5)}
        assert len(stamps) == 5


def test_full_test_flow(app):
    assert app.post("/api/tests", json={"name": " "}).status_code == 409
    r = app.post("/api/tests", json={"name": "필터A", "condition": "8 L/min", "note": "메모"})
    assert r.status_code == 201
    test = r.json()
    assert test["status"] == "running" and test["name"] == "필터A"
    assert app.post("/api/tests", json={"name": "필터B"}).status_code == 409  # 동시에 하나만

    live = wait_for(lambda: (s := app.get("/api/status").json())["test"] and s)
    assert live["test"]["id"] == test["id"] and live["test"]["elapsed_s"] >= 0

    r = app.patch(f"/api/tests/{test['id']}", json={"name": "필터A-1", "note": "고침"})
    assert r.json()["name"] == "필터A-1" and r.json()["note"] == "고침"
    wait_for(lambda: app.get("/api/status").json()["test"]["name"] == "필터A-1")

    wait_for(lambda: len(app.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= 5)
    done = app.post(f"/api/tests/{test['id']}/stop").json()
    assert done["status"] == "done" and done["ended_at"]
    assert done["summary"]["samples"] >= 5
    assert done["summary"]["flow_lpm"]["avg"] == pytest.approx(8.0, abs=0.3)
    assert done["summary"]["total_l"] > 0
    assert app.post(f"/api/tests/{test['id']}/stop").status_code == 409
    assert app.post("/api/tests/999/stop").status_code == 404
    wait_for(lambda: app.get("/api/status").json()["test"] is None)

    listing = app.get("/api/tests").json()
    assert listing["total"] == 1 and listing["items"][0]["name"] == "필터A-1"
    assert app.get("/api/tests?search=없는이름").json() == {"total": 0, "items": []}
    detail = app.get(f"/api/tests/{test['id']}").json()
    assert detail["summary"] == done["summary"] and detail["alarms"] == []
    assert app.get("/api/tests/999").status_code == 404

    r = app.post(f"/api/tests/{test['id']}/stop", json={"aborted": True})
    assert r.status_code == 409


def test_csv_download_and_export(app, tmp_path):
    test = app.post("/api/tests", json={"name": "필터 A/1"}).json()
    wait_for(lambda: len(app.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= 3)
    app.post(f"/api/tests/{test['id']}/stop")

    r = app.get(f"/api/tests/{test['id']}/csv")
    assert r.status_code == 200 and r.content.startswith(b"\xef\xbb\xbf")
    assert "filename*=UTF-8''0001_" in r.headers["content-disposition"]
    assert "%ED%95%84%ED%84%B0_A_1" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0][0] == "시각" and len(rows) >= 4 and rows[1][-1] == "정상"

    # USB가 없으면 내보내기 폴더에
    assert app.get("/api/export/targets").json()["usb"] == []
    out = app.post(f"/api/tests/{test['id']}/export").json()
    assert out["target"] == "local" and out["path"].startswith(str(app.rt.config.export_dir))
    assert Path(out["path"]).read_bytes() == r.content

    # USB가 꽂혀 있으면 USB에
    usb = tmp_path / "media" / "pi" / "USB1"
    usb.mkdir(parents=True)
    real_ismount = os.path.ismount
    try:
        os.path.ismount = lambda p: str(p) == str(usb) or real_ismount(p)
        assert app.get("/api/export/targets").json()["usb"] == [str(usb)]
        out = app.post(f"/api/tests/{test['id']}/export").json()
        assert out["target"] == "usb" and out["path"].startswith(str(usb / "flowrig"))
        out = app.post(f"/api/tests/{test['id']}/export", json={"path": str(usb / "x")}).json()
        assert out["path"].startswith(str(usb / "x"))
        r = app.post(f"/api/tests/{test['id']}/export", json={"path": "/etc"})
        assert r.status_code == 409  # 아무 데나 쓰지 못한다
    finally:
        os.path.ismount = real_ismount
    assert app.post("/api/tests/999/export").status_code == 404


def test_samples_query(app):
    wait_for(lambda: len(app.get("/api/samples").json()["t"]) >= 10)
    data = app.get("/api/samples").json()
    assert data["step"] is None
    assert len(data["t"]) == len(data["p_in_bar"]) == len(data["status"])
    assert data["t"] == sorted(data["t"])
    assert abs(data["t"][-1] - time.time()) < 5  # 유닉스 초

    mid = data["t"][len(data["t"]) // 2]
    later = app.get(f"/api/samples?from={mid}").json()
    assert later["t"][0] >= mid - 0.001 and len(later["t"]) < len(
        app.get("/api/samples").json()["t"]
    )
    assert app.get(f"/api/samples?to={mid}&from={data['t'][0]}").json()["t"][-1] <= mid + 0.001
    assert (
        app.get("/api/samples?from=2000-01-01T00:00:00Z&to=2000-01-02T00:00:00Z").json()["t"] == []
    )
    assert app.get("/api/samples?from=어제").status_code == 400
    assert app.get("/api/samples?test_id=999").status_code == 404

    coarse = app.get("/api/samples?step=0.2").json()
    assert coarse["step"] == 0.2 and 0 < len(coarse["t"]) < len(data["t"])


def test_config_get_put(app):
    cfg = app.get("/api/config").json()
    assert cfg["modbus_ai"]["register"] == 0 and cfg["channels"]["FT1"]["max"] == 25

    cfg["alarms"]["dp_high_bar"] = 0.05
    cfg["display"]["pressure_unit"] = "kPa"
    r = app.put("/api/config", json=cfg)
    assert r.status_code == 200 and r.json()["restart_required"] is False
    # 파일에 저장되고
    assert load_config(app.config_path).alarms.dp_high_bar == 0.05
    # 실행 중인 판정에도 바로 반영된다
    wait_for(lambda: [a["code"] for a in app.get("/api/status").json()["alarms"]] == ["DP_HIGH"])
    assert app.get("/api/status").json()["pressure_unit"] == "kPa"
    active = app.get("/api/alarms?active=true").json()
    assert [a["code"] for a in active] == ["DP_HIGH"] and active[0]["threshold"] == 0.05
    assert app.get("/api/alarms?active=false").json() == []

    cfg["sample_interval_s"] = 0.5
    assert app.put("/api/config", json=cfg).json()["restart_required"] is True


def test_config_put_validation_reasons(app):
    cfg = app.get("/api/config").json()
    cfg["channels"]["PT1"]["max"] = -1
    cfg["alarms"]["temp_high_c"] = "뜨거움"
    r = app.put("/api/config", json=cfg)
    assert r.status_code == 422
    reasons = " / ".join(r.json()["detail"])
    assert (
        "max는 min보다 커야 합니다" in reasons and "alarms.temp_high_c: 숫자여야 합니다" in reasons
    )
    assert not app.config_path.exists()  # 저장하지 않는다
    assert app.get("/api/config").json()["channels"]["PT1"]["max"] == 10


def test_zero_calibration(app):
    wait_for(lambda: len(app.rt._recent) >= 8)
    r = app.post("/api/calibration/zero")
    assert r.status_code == 409 and "유량" in r.json()["detail"]  # 펌프가 돌고 있다

    out = app.post("/api/calibration/zero", json={"force": True}).json()
    assert out["dp_before_bar"] == pytest.approx(0.2, abs=0.02)
    assert out["zero_before"] == {"PT1": 0.0, "PT2": 0.0}
    assert out["zero_after"]["PT1"] == pytest.approx(-0.1 / 0.980665, abs=0.01)
    assert out["zero_after"]["PT2"] == pytest.approx(0.1 / 0.980665, abs=0.01)
    time.sleep(0.3)
    wait_for(lambda: abs(app.get("/api/status").json()["values"]["dp_bar"]) < 0.02)
    assert load_config(app.config_path).channels["PT1"].zero == out["zero_after"]["PT1"]
    events = [e["detail"] for e in app.rt.storage.list_events() if e["kind"] == "config"]
    assert "영점 맞춤" in events[0] and "PT1 zero 0 →" in events[0]


def test_zero_needs_valid_pressure(app):
    app.rt.config.sim.wire_break = ["PT1"]
    time.sleep(0.8)
    app.rt._recent.clear()
    time.sleep(0.2)
    r = app.post("/api/calibration/zero", json={"force": True})
    assert r.status_code == 409 and "부족" in r.json()["detail"]


def test_current_calibration(app):
    wait_for(lambda: len(app.rt._recent) >= 5)
    m = app.get("/api/calibration/measure?channel=FT1").json()
    assert m["ma_measured"] == pytest.approx(9.12, abs=0.1)
    assert app.get("/api/calibration/measure?channel=XX").status_code == 400

    body = {"channel": "FT1", "measured_at_4": 4.05, "measured_at_20": 19.90}
    out = app.post("/api/calibration/current", json=body).json()
    assert out["before"] == {"cal_gain": 1.0, "cal_offset_mA": 0.0}
    assert out["after"]["cal_gain"] == pytest.approx(16 / 15.85, abs=1e-5)
    saved = load_config(app.config_path).channels["FT1"]
    assert saved.cal_gain * 4.05 + saved.cal_offset_mA == pytest.approx(4.0, abs=1e-3)
    assert saved.cal_gain * 19.90 + saved.cal_offset_mA == pytest.approx(20.0, abs=1e-3)

    bad = {"channel": "FT1", "measured_at_4": 12.0, "measured_at_20": 12.5}
    assert app.post("/api/calibration/current", json=bad).status_code == 409
    bad = {"channel": "FT1", "measured_at_4": 20.0, "measured_at_20": 4.0}
    assert app.post("/api/calibration/current", json=bad).status_code == 409


def test_diagnostics(app):
    app.rt.config.sim.no_response = ["CT1"]
    d = wait_for(
        lambda: (r := app.get("/api/diagnostics").json())["modules"][3]["error_count"] > 2 and r
    )
    assert [m["key"] for m in d["modules"]] == ["PT1", "PT2", "FT1", "CT1"]
    pt1, ct1 = d["modules"][0], d["modules"][3]
    assert pt1["state"] == "ok" and pt1["unit_id"] == 1 and pt1["error_count"] == 0
    assert pt1["ma"] == pytest.approx(8.08, abs=0.1) and pt1["last_response_ms"] is not None
    assert ct1["state"] == "no_response" and ct1["failing_s"] > 0
    sensors = {s["w1_id"]: s for s in d["temperature_sensors"]}
    assert sensors["28-000000000001"]["assigned"] == "TT1"
    assert sensors["28-000000000001"]["present"] is True
    assert sensors["28-000000000002"]["temp_c"] == pytest.approx(22.4, abs=0.3)
    assert d["timing"]["cycles"] > 0


def test_interrupted_test_resume_via_api(cfg, tmp_path):
    cfg.sample_interval_s = 0.05
    storage = Storage(cfg.db_path)
    with TestClient(create_app(Runtime(cfg, None, storage, env={}))) as client:
        test = client.post("/api/tests", json={"name": "필터A"}).json()
        wait_for(lambda: len(client.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= 3)
    storage.close()  # 시험을 끝내지 않고 꺼짐

    storage = Storage(cfg.db_path)
    with TestClient(create_app(Runtime(cfg, None, storage, env={}))) as client:
        s = client.get("/api/status").json()
        assert s["interrupted"]["id"] == test["id"] and s["interrupted"]["status"] == "interrupted"
        assert s["test"] is None
        assert client.post("/api/tests", json={"name": "필터B"}).status_code == 409
        assert client.post(f"/api/tests/{test['id']}/resume").json()["status"] == "running"
        s = wait_for(lambda: (r := client.get("/api/status").json())["test"] and r)
        assert s["interrupted"] is None and s["test"]["id"] == test["id"]
        assert client.post(f"/api/tests/{test['id']}/resume").status_code == 409
        assert client.post(f"/api/tests/{test['id']}/stop").json()["status"] == "done"
    storage.close()


def test_docs_list_every_path(app):
    assert app.get("/docs").status_code == 200  # 모의 모드에서만 열린다
    paths = app.get("/openapi.json").json()["paths"]
    expected = {
        "/api/status": {"get"},
        "/api/samples": {"get"},
        "/api/tests": {"get", "post"},
        "/api/tests/{test_id}/stop": {"post"},
        "/api/tests/{test_id}": {"get", "patch"},
        "/api/tests/{test_id}/csv": {"get"},
        "/api/tests/{test_id}/export": {"post"},
        "/api/alarms": {"get"},
        "/api/config": {"get", "put"},
        "/api/calibration/zero": {"post"},
        "/api/calibration/current": {"post"},
        "/api/diagnostics": {"get"},
        "/api/system/network": {"get"},
        "/api/network": {"get"},
        "/api/network/wifi": {"get", "post"},
        "/api/cloud": {"get"},
        "/api/system/restart": {"post"},
    }
    for path, methods in expected.items():
        assert methods <= set(paths[path]), path


def test_static_index_is_served(app):
    r = app.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]


def test_network_reports_saved_and_active_state(local):
    app = local
    net = app.get("/api/system/network").json()
    assert net["lan_access"] is False and net["active"] is False
    assert all(a.startswith("http://") and a.endswith(":8080/") for a in net["addresses"])
    config = app.get("/api/config").json()
    config["server"]["lan_access"] = True
    assert app.put("/api/config", json=config).json()["restart_required"] is True
    net = app.get("/api/system/network").json()
    assert net["lan_access"] is True and net["active"] is False  # 다시 시작해야 적용


def test_restart_is_refused_during_test_and_calls_hook(app):
    assert app.post("/api/system/restart").status_code == 501  # 다시 시작 수단이 없을 때
    calls = []
    app.app.state.request_restart = lambda: calls.append(1)
    test_id = app.post("/api/tests", json={"name": "필터A"}).json()["id"]
    assert app.post("/api/system/restart").status_code == 409
    assert calls == []
    app.post(f"/api/tests/{test_id}/stop")
    assert app.post("/api/system/restart").json() == {"restarting": True}
    assert calls == [1]


def test_cloud_status_is_off_by_default(app):
    status = app.get("/api/cloud").json()
    assert status["state"] == "off" and status["code"] is None


def test_wifi_connect_only_from_the_device_itself(cfg, tmp_path):
    from flowrig.network import Network

    calls = []
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, tmp_path / "config.yaml", storage, env={})
    rt.network = Network(lambda args, timeout: (calls.append(args), (0, ""))[1], available=True)
    body = {"ssid": "Factory", "password": "password1"}
    with TestClient(create_app(rt)) as remote:  # 다른 기기에서 온 요청
        assert remote.post("/api/network/wifi", json=body).status_code == 403
        assert calls == []
        assert remote.get("/api/network").json()["available"] is True
    rt2 = Runtime(cfg, tmp_path / "config.yaml", storage, env={})
    rt2.network = rt.network
    with TestClient(create_app(rt2), client=("127.0.0.1", 50000)) as local:
        assert local.post("/api/network/wifi", json=body).status_code == 200
    assert ["device", "wifi", "connect", "Factory", "password", "password1"] in calls
    storage.close()


# --- 시험 시작 전 확인 ------------------------------------------------------------------


def test_start_warns_about_failing_sensors_and_needs_confirmation(app):
    """센서가 응답하지 않으면 시작 전에 알리고, 확인을 받은 뒤에만 시작한다."""
    assert app.get("/api/tests/precheck").json()["blockers"] == []
    app.rt.config.sim.no_response = ["FT1"]
    app.rt.config.sim.wire_break = ["PT1"]
    wait_for(lambda: app.get("/api/status").json()["channels"]["FT1"]["state"] == "no_response")
    check = app.get("/api/tests/precheck").json()
    assert check["can_start"] is True  # 막지는 않는다(일부만 재는 시험도 있다)
    codes = {w["code"]: w["message"] for w in check["warnings"]}
    assert codes["COMM_FT1"] == "유량 센서: 응답 없음"
    assert codes["WIRE_BREAK_PT1"] == "전단 압력 센서: 단선"
    assert "COMM_CT1" not in codes and "TEMP_COMM_TT1" not in codes  # 정상인 것은 없다

    r = app.post("/api/tests", json={"name": "필터A", "confirm": False})
    assert r.status_code == 409 and r.json()["code"] == "confirm_required"
    assert {w["code"] for w in r.json()["warnings"]} >= {"COMM_FT1", "WIRE_BREAK_PT1"}
    assert "유량 센서: 응답 없음" in r.json()["detail"]
    assert app.get("/api/status").json()["test"] is None  # 시작하지 않았다

    r = app.post("/api/tests", json={"name": "필터A", "confirm": True})
    assert r.status_code == 201 and r.json()["status"] == "running"
    assert {w["code"] for w in r.json()["warnings"]} >= {"COMM_FT1", "WIRE_BREAK_PT1"}
    check = app.get("/api/tests/precheck").json()
    assert check["can_start"] is False and check["blockers"][0]["code"] == "test_running"


def test_start_without_problems_needs_no_confirmation(app):
    wait_for(lambda: app.get("/api/status").json()["values"])
    assert app.get("/api/tests/precheck").json()["warnings"] == []
    r = app.post("/api/tests", json={"name": "필터A", "confirm": False})
    assert r.status_code == 201 and r.json()["warnings"] == []


def test_start_warns_when_the_clock_is_not_set(app):
    wait_for(lambda: app.get("/api/status").json()["values"])
    app.rt._clock_stop.set()  # 뒤에서 도는 시각 확인이 끼어들지 않게 멈춘다
    app.rt._clock_thread.join()
    app.rt.system._run = lambda args, timeout: (0, "NTP=yes\nNTPSynchronized=no\n")
    app.rt.system.refresh_clock()
    assert app.get("/api/status").json()["clock"]["ok"] is False
    codes = [w["code"] for w in app.get("/api/tests/precheck").json()["warnings"]]
    assert codes == ["CLOCK"]


def test_alarm_active_at_start_shows_in_the_test_record_with_advice(app):
    """시작할 때 이미 떠 있던 경보도 그 시험의 경보 내역에 나온다(조치 안내 포함)."""
    app.rt.config.alarms.module_timeout_s = 0.1
    app.rt.config.sim.no_response = ["FT1"]
    live = wait_for(lambda: (s := app.get("/api/status").json())["alarms"] and s)
    alarm = next(a for a in live["alarms"] if a["code"] == "COMM_FT1")
    assert "3번 변환 모듈" in alarm["advice"]
    test = app.post("/api/tests", json={"name": "필터A", "confirm": True}).json()
    detail = app.get(f"/api/tests/{test['id']}").json()
    linked = [a for a in detail["alarms"] if a["code"] == "COMM_FT1"]
    assert linked and linked[0]["active_at_start"] is True and "변환 모듈" in linked[0]["advice"]
    app.post(f"/api/tests/{test['id']}/stop")


def test_alarm_history_is_paged(app):
    for i in range(5):
        alarm_id = app.rt.storage.raise_alarm("TEMP_HIGH", "수온이 높습니다", 41.0 + i, 40.0, None)
        app.rt.storage.clear_alarm(alarm_id)
    app.rt.storage.raise_alarm("WIRE_BREAK_PT1", "전단 압력 센서 단선", 0.0, 3.6, None)
    page = app.get("/api/alarms/history?limit=2").json()
    assert page["total"] == 6 and len(page["items"]) == 2
    assert page["items"][0]["code"] == "WIRE_BREAK_PT1"  # 최신순
    assert "배선" in page["items"][0]["advice"] and "식을 때까지" in page["items"][1]["advice"]
    last = app.get("/api/alarms/history?limit=2&offset=4").json()
    assert [a["value"] for a in last["items"]] == [42.0, 41.0]
    assert app.get("/api/alarms/history?active=true").json()["total"] == 1
    assert app.get("/api/alarms/history?active=false").json()["total"] == 5
    assert len(app.get("/api/alarms?limit=3&offset=1").json()) == 3
    assert app.get("/api/alarms/history?limit=500").status_code == 422


def test_events_list_recent_changes(app):
    body = app.get("/api/config").json()
    body["alarms"]["temp_high_c"] = 44.0
    app.put("/api/config", json=body)
    events = app.get("/api/events?limit=5").json()
    assert events[0]["kind"] == "config" and events[-1]["kind"] == "start"
    assert set(events[0]) >= {"ts", "kind", "detail"}


# --- 영점 ---------------------------------------------------------------------------


def test_zero_cannot_be_applied_twice_in_a_row(app):
    """맞춘 직후 다시 누르면 같은 보정이 한 번 더 들어가지 않는다."""
    wait_for(lambda: len(app.rt._recent) >= 8)
    first = app.post("/api/calibration/zero", json={"force": True}).json()
    again = app.post("/api/calibration/zero", json={"force": True})
    assert again.status_code == 409 and again.json()["code"] == "just_zeroed"
    assert "방금 영점을 맞췄습니다" in again.json()["detail"]
    assert load_config(app.config_path).channels["PT1"].zero == first["zero_after"]["PT1"]


def test_zero_refuses_unknown_flow_and_large_difference_unless_forced(app):
    app.rt.config.sim.no_response = ["FT1"]
    wait_for(lambda: app.get("/api/status").json()["channels"]["FT1"]["state"] == "no_response")
    time.sleep(
        0.7
    )  # 최근 10초 표본에서 유량이 모두 빠질 때까지는 아니어도, 유량 없는 표본이 쌓인다
    app.rt._recent.clear()
    wait_for(lambda: len(app.rt._recent) >= 8)
    r = app.post("/api/calibration/zero")
    assert r.status_code == 409 and r.json()["code"] == "flow_unknown"
    assert "유량을 읽지 못해" in r.json()["detail"]
    assert not app.config_path.exists()

    app.rt.config.sim.no_response = []
    app.rt.config.sim.dp_high = True  # 차압 1.3 bar: 센서 오차로 볼 수 없는 크기
    app.rt._recent.clear()
    wait_for(lambda: len(app.rt._recent) >= 8)
    r = app.post("/api/calibration/zero")
    assert r.status_code == 409 and r.json()["code"] in ("flow_not_zero", "dp_too_large")
    app.rt._recent.clear()
    wait_for(lambda: len(app.rt._recent) >= 8)
    app.rt.collector.stop()  # 새 값이 더 들어오지 않게 멈추고, 펌프가 멈춘 상태(유량 0)를 흉내 낸다
    stopped = [dataclasses.replace(sample, flow_lpm=0.0) for sample in app.rt._recent]
    app.rt._recent.clear()
    app.rt._recent.extend(stopped)
    r = app.post("/api/calibration/zero")
    assert r.status_code == 409 and r.json()["code"] == "dp_too_large"
    assert r.json()["dp_bar"] == pytest.approx(1.3, abs=0.1)


def test_calibration_is_refused_during_a_test(app):
    wait_for(lambda: len(app.rt._recent) >= 8)
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    r = app.post("/api/calibration/zero", json={"force": True})
    assert r.status_code == 409 and r.json()["code"] == "test_running"
    cal = {"channel": "FT1", "measured_at_4": 4.05, "measured_at_20": 19.90}
    r = app.post("/api/calibration/current", json=cal)
    assert r.status_code == 409 and "시험 중" in r.json()["detail"]
    assert not app.config_path.exists()
    app.post(f"/api/tests/{test['id']}/stop")
    assert app.post("/api/calibration/current", json=cal).status_code == 200


# --- 저장 상태·시험 지우기 ---------------------------------------------------------------


def test_status_carries_storage_health_version_and_age(app):
    s = wait_for(lambda: (r := app.get("/api/status").json())["values"] and r)
    assert s["storage"]["ok"] is True and s["storage"]["low_space"] is False
    assert s["storage"]["free_bytes"] > 0 and s["storage"]["recovered_from"] is None
    assert s["version"] is None and "build" in s  # 개발 실행에는 출시 판 이름이 없다
    assert 0 <= s["last_sample_age_s"] < 2
    assert set(s["clock"]) == {"synced", "manual", "ok", "suspect"}


def test_start_is_refused_when_storage_is_failing_or_full(app):
    wait_for(lambda: app.get("/api/status").json()["values"])
    app.rt.storage._disk_usage = lambda path: type("U", (), {"total": 10**10, "free": 10**8})()
    app.rt.storage._disk = None
    r = app.post("/api/tests", json={"name": "필터A"})
    assert r.status_code == 409 and "저장 공간이 부족" in r.json()["detail"]
    check = app.get("/api/tests/precheck").json()
    assert check["can_start"] is False and check["blockers"][0]["code"] == "disk_low"
    live = wait_for(lambda: (s := app.get("/api/status").json())["alarms"] and s)
    alarm = next(a for a in live["alarms"] if a["code"] == "DISK_LOW")
    assert "USB로 내보낸 뒤" in alarm["advice"] and live["storage"]["low_space"] is True


def test_recovery_notice_can_be_acknowledged(app):
    app.rt.storage.kv_set("recovered_from", "flowrig.db.corrupt-20261225-100000")
    app.rt.storage.recovered_from = "flowrig.db.corrupt-20261225-100000"
    assert app.rt.storage.health()["recovered_from"]
    assert app.post("/api/system/storage/ack-recovery").json() == {"ok": True}
    assert app.rt.storage.health()["recovered_from"] is None


def test_delete_test_needs_confirmation_and_a_finished_test(app):
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    wait_for(lambda: len(app.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= 3)
    running = app.delete(f"/api/tests/{test['id']}?confirm=true")
    assert running.status_code == 409 and "진행 중" in running.json()["detail"]
    app.post(f"/api/tests/{test['id']}/stop")
    ask = app.delete(f"/api/tests/{test['id']}")
    assert ask.status_code == 409 and ask.json()["code"] == "confirm_required"
    assert "되돌릴 수 없습니다" in ask.json()["detail"]
    assert app.get(f"/api/tests/{test['id']}").status_code == 200
    done = app.delete(f"/api/tests/{test['id']}?confirm=true")
    assert done.status_code == 200 and done.json()["deleted"]["id"] == test["id"]
    assert app.get(f"/api/tests/{test['id']}").status_code == 404
    assert app.get("/api/tests").json()["total"] == 0
    assert app.delete("/api/tests/999?confirm=true").status_code == 404
    # 번호는 다시 쓰지 않는다
    assert app.post("/api/tests", json={"name": "필터B"}).json()["id"] == test["id"] + 1


def test_samples_for_a_test_use_elapsed_time(app):
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    data = wait_for(
        lambda: len((d := app.get(f"/api/samples?test_id={test['id']}").json())["t"]) >= 5 and d
    )
    assert data["elapsed_s"] == sorted(data["elapsed_s"]) and data["t"] == sorted(data["t"])
    assert len(data["elapsed_s"]) == len(data["flow_lpm"]) and data["clamped"] is False
    assert app.get("/api/samples").json()["elapsed_s"] is None
    app.post(f"/api/tests/{test['id']}/stop")


def test_update_info_shows_release_tag(cfg, tmp_path, monkeypatch):
    (tmp_path / "VERSION").write_text("abc1234 2026-12-25T10:00:00+09:00 v1.4.2\n")
    monkeypatch.setenv("FLOWRIG_APP", str(tmp_path))
    client, storage = make_client(cfg, tmp_path)
    with client:
        info = client.get("/api/system/update").json()
        assert info["tag"] == "v1.4.2" and info["version"] == "v1.4.2"
        assert info["commit"] == "abc1234" and info["program_version"]
        status = client.get("/api/status").json()
        assert status["build"] == "abc1234" and status["version"] == "v1.4.2"
    storage.close()


# --- 화면이 쓰는 작은 추가 항목 ----------------------------------------------------------


def test_setup_flag_is_kept_and_shown_in_status(app):
    """처음 설정을 마쳤는지는 설정 파일이 아니라 저장소에 적고, 상태에 함께 실린다."""
    assert app.get("/api/system/setup").json() == {"done": False, "done_at": None}
    assert app.get("/api/status").json()["setup_done"] is False
    done = app.post("/api/system/setup", json={"done": True, "skipped": True}).json()
    assert done["done"] is True and done["done_at"]
    assert app.get("/api/status").json()["setup_done"] is True
    assert app.rt.storage.kv_get("setup_done")
    events = [e for e in app.get("/api/events?limit=5").json() if e["kind"] == "setup"]
    assert "건너뜀" in events[0]["detail"]
    assert app.post("/api/system/setup", json={"done": False}).json()["done"] is False
    assert app.get("/api/status").json()["setup_done"] is False
    assert app.post("/api/system/setup", json={}).status_code == 422


def test_measure_reports_the_recent_range(app):
    """전류 보정 화면이 '값이 안정됐는가'를 보여 줄 수 있게 최근 최소·최대를 함께 준다."""
    wait_for(lambda: app.get("/api/calibration/measure?channel=FT1").status_code == 200)
    m = app.get("/api/calibration/measure?channel=FT1").json()
    assert m["ma_min"] <= m["ma_measured"] <= m["ma_max"]
    assert m["ma_max"] - m["ma_min"] < 0.5


def test_wifi_connect_refuses_a_second_request_while_connecting(cfg, tmp_path):
    """연결이 끝나기 전에 또 누르면 겹쳐 보내지 않고 409로 돌려보낸다."""
    import threading

    from flowrig.network import Network

    started, release, calls = threading.Event(), threading.Event(), []

    def slow(args, timeout):
        if "connect" in args:
            calls.append(args)
            started.set()
            release.wait(5)
        return 0, ""

    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, tmp_path / "config.yaml", storage, env={})
    rt.network = Network(slow, available=True)
    body = {"ssid": "Factory", "password": "  pass word  "}
    with TestClient(create_app(rt), client=("127.0.0.1", 50000)) as local:
        results = []
        first = threading.Thread(
            target=lambda: results.append(local.post("/api/network/wifi", json=body))
        )
        first.start()
        assert started.wait(5)
        second = local.post("/api/network/wifi", json=body)
        assert second.status_code == 409 and second.json()["code"] == "busy"
        release.set()
        first.join(10)
        assert results[0].status_code == 200
        # 끝난 뒤에는 다시 받는다
        assert local.post("/api/network/wifi", json=body).status_code == 200
    # 비밀번호의 앞뒤 공백은 그대로 전달된다
    assert calls[0][-1] == "  pass word  " and len(calls) == 2
    storage.close()
