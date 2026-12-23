import csv
import io
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flowrig.api import create_app, thin
from flowrig.config import load_config
from flowrig.runtime import Runtime
from flowrig.storage import Storage


@pytest.fixture
def app(cfg, tmp_path):
    cfg.sample_interval_s = 0.05
    config_path = tmp_path / "config.yaml"
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, config_path, storage, env={})
    rt.usb_roots = (tmp_path / "media",)
    with TestClient(create_app(rt)) as client:
        client.rt = rt
        client.config_path = config_path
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


def test_thin_buckets_and_limits_points():
    rows = [
        {"ts": f"2026-12-21T09:{m:02d}:{s:02d}.000+09:00", "status": 1 if s == 3 else 0,
         "p_in_bar": 2.0 if s % 2 else None, "p_out_bar": None, "dp_bar": 0.1, "flow_lpm": float(s),
         "total_l": m * 60.0 + s, "temp_in_c": 20.0, "temp_tank_c": 20.0, "cond_us": 250.0}
        for m in range(60) for s in range(60)
    ]  # fmt: skip
    auto = thin(rows, None)
    assert auto["step"] == 3 and len(auto["t"]) == 1200  # 3600점 → 1500점 이하
    out = thin(rows[:60], 10)
    assert len(out["t"]) == 6
    assert out["flow_lpm"][0] == pytest.approx(4.5)
    assert out["p_in_bar"][0] == 2.0  # 빈 값은 평균에서 뺀다
    assert out["p_out_bar"][0] is None
    assert out["total_l"][0] == 9.0  # 적산은 구간의 마지막 값
    assert out["status"][:2] == [1, 0]  # 상태는 구간 안의 것을 모두 합친다
    assert thin([], None)["t"] == []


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

    cfg["serial"]["baudrate"] = 19200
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
    assert app.get("/docs").status_code == 200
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


def test_network_reports_saved_and_active_state(app):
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
