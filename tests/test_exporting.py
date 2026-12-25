"""내보내기·백업: 요약 CSV, USB가 없을 때의 보관, 한꺼번에 내보내기, 백업과 설정 되살리기."""

# ruff: noqa: F811  (test_api의 app·local 픽스처를 가져다 쓴다)

import csv
import io
import json
import os
import sqlite3
from datetime import datetime, timedelta

import pytest

from flowrig.config import load_config
from flowrig.exporting import filesystem_type, format_duration, safe_cell
from tests.test_api import app, local, wait_for  # noqa: F401


class Usb:
    def __init__(self, path) -> None:
        self.path = path
        self.plugged = True


@pytest.fixture
def usb(tmp_path, monkeypatch):
    """꽂혀 있는 USB 저장장치 흉내. plugged를 False로 하면 뽑힌 상태."""
    stick = Usb(tmp_path / "media" / "pi" / "USB1")
    stick.path.mkdir(parents=True)
    real = os.path.ismount
    monkeypatch.setattr(
        os.path, "ismount", lambda p: (stick.plugged and str(p) == str(stick.path)) or real(p)
    )
    return stick


def run_test(client, name="필터A", samples=3, **extra):
    test = client.post("/api/tests", json={"name": name, **extra}).json()
    wait_for(lambda: len(client.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= samples)
    return client.post(f"/api/tests/{test['id']}/stop").json()


def read_csv(data: bytes) -> list[list[str]]:
    assert data.startswith(b"\xef\xbb\xbf")  # 엑셀에서 한글이 깨지지 않게
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


def wait_job(client):
    return wait_for(
        lambda: (j := client.get("/api/export/job").json())["state"] != "running" and j, timeout=20
    )


# --- 요약 CSV ------------------------------------------------------------------------


def test_summary_csv_carries_test_info_statistics_and_alarms(app):
    app.rt.config.alarms.module_timeout_s = 0.1
    app.rt.config.sim.no_response = ["CT1"]
    wait_for(lambda: app.get("/api/status").json()["alarms"])
    done = run_test(app, "=필터 A/1", condition="8 L/min, 25℃", note="첫 시험", confirm=True)
    r = app.get(f"/api/tests/{done['id']}/summary.csv")
    assert r.status_code == 200 and "text/csv" in r.headers["content-type"]
    assert "_%EC%9A%94%EC%95%BD.csv" in r.headers["content-disposition"]  # ..._요약.csv
    rows = read_csv(r.content)
    cells: dict[str, list[str]] = {}
    for row in rows:
        if row:
            cells.setdefault(row[0], row[1:])  # 같은 이름이 뒤(센서 설정 표)에도 나온다
    assert cells["시험 번호"] == [str(done["id"])]
    assert cells["시편명"] == ["'=필터 A/1"]  # 엑셀에서 수식으로 실행되지 않게 한다
    assert cells["시험 조건"] == ["8 L/min, 25℃"] and cells["메모"] == ["첫 시험"]
    assert cells["상태"] == ["완료"] and int(cells["측정 수"][0]) >= 3
    assert cells["시험 시간(시:분:초)"][0].startswith("0:00:0")
    assert cells["시작"][0][:4].isdigit() and cells["종료"][0]
    # 압력은 화면과 같은 단위(kgf/cm²)로 적는다
    assert cells["전단 압력"][0] == "kgf/cm²"
    assert float(cells["전단 압력"][1]) == pytest.approx(2.5 / 0.980665, abs=0.06)
    assert cells["유량"][0] == "L/min" and float(cells["유량"][1]) == pytest.approx(8.0, abs=0.3)
    assert cells["적산 유량"][0] == "L" and float(cells["적산 유량"][1]) > 0
    assert len(cells["전도도"]) == 6  # 재지 못한 항목은 요약에서 뺀다(센서 설정 표에만 있다)
    alarm = cells["전도도 모듈 무응답"]
    assert alarm[0] and alarm[-1] == "시험을 시작할 때 이미 떠 있던 경보"
    assert cells["전단 압력"] and cells["유량"]
    sensors = [row for row in rows if row and row[0] == "유량" and len(row) == 7]
    assert sensors[0][1:4] == ["0", "25", "L/min"]  # 센서 범위
    assert cells["장치 이름"] == ["수류 시험장치"] and "개발" in cells["프로그램 판"][0]
    assert app.get("/api/tests/999/summary.csv").status_code == 404


def test_csv_default_is_the_plain_table_and_report_adds_the_summary(app):
    """기본 CSV는 요청서대로 첫 줄이 머리글이다. report=1이면 요약을 앞에 붙인 한 파일."""
    done = run_test(app)
    plain = app.get(f"/api/tests/{done['id']}/csv")
    same = app.get(f"/api/tests/{done['id']}/csv?plain=1")
    assert plain.content == same.content and read_csv(plain.content)[0][0] == "시각"
    report = app.get(f"/api/tests/{done['id']}/csv?report=1")
    assert "_%EB%B3%B4%EA%B3%A0.csv" in report.headers["content-disposition"]  # ..._보고.csv
    rows = read_csv(report.content)
    assert rows[0] == ["시험 정보"] and ["시편명", "필터A"] in rows
    start = rows.index(["측정값"])
    assert rows[start + 1] == read_csv(plain.content)[0]
    assert rows[start + 2 :] == read_csv(plain.content)[1:]


def test_summary_of_a_running_test_and_small_helpers(app):
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    wait_for(lambda: len(app.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= 3)
    cells = {
        row[0]: row[1:]
        for row in read_csv(app.get(f"/api/tests/{test['id']}/summary.csv").content)
        if row
    }
    assert cells["상태"] == ["진행 중"] and cells["종료"] == [""] and cells["경보 내역"] == []
    assert format_duration(3725.4) == "1:02:05" and format_duration(None) == ""
    assert safe_cell("+82") == "'+82" and safe_cell("필터") == "필터" and safe_cell(3) == 3


# --- USB가 없을 때 ---------------------------------------------------------------------


def test_export_without_usb_is_kept_on_the_device_and_copied_later(local, usb):
    done = run_test(local)
    usb.plugged = False  # 아직 USB가 없다
    targets = local.get("/api/export/targets").json()
    assert targets["usb"] == [] and targets["local_screen"] is True and targets["pending"] == 0
    out = local.post(f"/api/tests/{done['id']}/export").json()
    assert out["target"] == "local" and out["pending"] is True and out["local_screen"] is True
    assert "USB를 꽂은 뒤" in out["message"] and len(out["files"]) == 2
    pending = local.get("/api/export/pending").json()
    assert [p["name"] for p in pending["items"]] == sorted(out["files"])
    assert all(p["bytes"] > 0 and p["saved_at"] for p in pending["items"])
    assert local.get("/api/export/targets").json()["pending"] == 2
    r = local.post("/api/export/pending/copy")
    assert r.status_code == 409 and r.json()["code"] == "no_usb" and "USB" in r.json()["detail"]

    usb.plugged = True  # USB를 꽂았다
    copied = local.post("/api/export/pending/copy").json()
    assert sorted(copied["copied"]) == sorted(out["files"]) and "뽑아도 됩니다" in copied["message"]
    assert sorted(p.name for p in (usb.path / "flowrig").iterdir()) == sorted(out["files"])
    assert local.get("/api/export/pending").json()["items"] == []  # 옮긴 것은 장치에서 지운다
    data = (usb.path / "flowrig" / out["files"][0]).read_bytes()
    assert data == local.get(f"/api/tests/{done['id']}/csv").content


def test_export_to_usb_writes_data_and_summary(app, usb):
    done = run_test(app)
    out = app.post(f"/api/tests/{done['id']}/export").json()
    assert out["target"] == "usb" and out["pending"] is False and out["local_screen"] is False
    assert "뽑아도 됩니다" in out["message"]
    names = sorted(p.name for p in (usb.path / "flowrig").iterdir())
    assert names == sorted(out["files"]) and names[1].endswith("_요약.csv")
    assert not list((usb.path / "flowrig").glob("*.part"))


def test_pending_files_can_be_cleared_with_confirmation(app):
    done = run_test(app)
    app.post(f"/api/tests/{done['id']}/export")
    assert app.delete("/api/export/pending").status_code == 409
    assert app.delete("/api/export/pending?confirm=true").json() == {"removed": 2}
    assert app.get("/api/export/pending").json()["items"] == []


# --- 한꺼번에 내보내기 -------------------------------------------------------------------


def test_export_all_tests_in_a_date_range(app, usb):
    first, second = run_test(app, "필터A"), run_test(app, "필터B")
    today = datetime.now().date()
    old = (today - timedelta(days=30)).isoformat()
    r = app.post("/api/tests/export-all", json={"from": old, "to": old})
    assert r.status_code == 409 and r.json()["code"] == "empty"
    r = app.post("/api/tests/export-all", json={"from": "어제"})
    assert r.status_code == 400 and "날짜" in r.json()["detail"]
    r = app.post("/api/tests/export-all", json={"from": today.isoformat(), "to": old})
    assert r.status_code == 400

    started = app.post("/api/tests/export-all", json={"from": today.isoformat()}).json()
    assert started["state"] == "running" and started["total"] == 2 and started["target"] == "usb"
    job = wait_job(app)
    assert job["state"] == "done" and job["done"] == 2 and len(job["files"]) == 4
    names = sorted(p.name for p in (usb.path / "flowrig").iterdir())
    assert names == sorted(job["files"])
    assert sum(name.startswith(f"{first['id']:04d}_") for name in names) == 2
    assert sum(name.startswith(f"{second['id']:04d}_") for name in names) == 2

    only_b = app.post("/api/tests/export-all", json={"search": "필터B"}).json()
    assert only_b["total"] == 1
    assert wait_job(app)["state"] == "done"


def test_export_all_reports_a_removed_usb(app, usb, monkeypatch):
    run_test(app)
    (usb.path / "flowrig").write_text("폴더 자리에 파일이 있다")  # 쓸 수 없는 USB
    app.post("/api/tests/export-all", json={})
    job = wait_job(app)
    assert job["state"] == "error" and job["code"] == "io" and "저장장치" in job["error"]


# --- 백업·되살리기 ---------------------------------------------------------------------


def test_backup_to_usb_and_restore_settings(app, local, usb):
    done = run_test(local)
    body = local.get("/api/config").json()
    body["channels"]["PT1"]["zero"] = 0.123
    body["alarms"]["temp_high_c"] = 47.0
    assert local.put("/api/config", json=body).status_code == 200

    assert app.post("/api/system/backup").status_code == 403  # 본체 화면에서만
    started = local.post("/api/system/backup").json()
    assert started["state"] == "running" and started["kind"] == "backup"
    job = wait_job(local)
    assert job["state"] == "done" and job["db_bytes"] > 0, job
    folder = usb.path / "flowrig" / job["name"]
    assert sorted(p.name for p in folder.iterdir()) == [
        "backup_info.json",
        "config.yaml",
        "flowrig.db",
    ]
    assert not (folder / "cloud_device.json").exists()  # 장치 비밀값은 USB에 담지 않는다
    info = json.loads((folder / "backup_info.json").read_text(encoding="utf-8"))
    assert info["includes_data"] is True and info["device_name"] == "수류 시험장치"
    # 사본은 그대로 열리는 온전한 저장 파일이다(수집이 도는 중에 떴다)
    copy = sqlite3.connect(folder / "flowrig.db")
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT name FROM tests WHERE id = ?", (done["id"],)).fetchone() == (
        "필터A",
    )
    assert copy.execute("SELECT COUNT(*) FROM samples").fetchone()[0] > 0
    copy.close()
    listing = local.get("/api/system/backups").json()
    assert listing["items"][0]["name"] == job["name"] and listing["items"][0]["includes_data"]
    assert listing["last_backup_at"] and local.get("/api/system/info").json()["last_backup_at"]

    # 설정을 바꾼 뒤 백업에서 되살린다
    body["channels"]["PT1"]["zero"] = 0.0
    body["alarms"]["temp_high_c"] = 40.0
    local.put("/api/config", json=body)
    assert app.post("/api/system/restore", json={"name": job["name"]}).status_code == 403
    out = local.post("/api/system/restore", json={"name": job["name"]})
    assert out.status_code == 200 and out.json()["config"]["channels"]["PT1"]["zero"] == 0.123
    saved = load_config(local.config_path)
    assert saved.channels["PT1"].zero == 0.123 and saved.alarms.temp_high_c == 47.0
    events = [e["detail"] for e in local.rt.storage.list_events() if e["kind"] == "config"]
    assert "백업에서 설정 되살림" in events[0]


def test_restore_keeps_install_level_settings_and_validates(local, usb):
    """다른 장치의 백업을 되살려도 데이터 위치·통신 포트 같은 설치 항목은 이 장치 것을 둔다."""
    local.post("/api/system/backup", json={"include_data": False})
    job = wait_job(local)
    assert job["state"] == "done" and job["db_bytes"] is None
    folder = usb.path / "flowrig" / job["name"]
    assert not (folder / "flowrig.db").exists()
    text = (folder / "config.yaml").read_text(encoding="utf-8")
    text = text.replace("mode: sim", "mode: real").replace("port: 8080", "port: 9999")
    text = text.replace("temp_high_c: 40.0", "temp_high_c: 43.0")
    (folder / "config.yaml").write_text(text, encoding="utf-8")
    out = local.post("/api/system/restore", json={"name": job["name"]}).json()
    assert out["config"]["mode"] == "sim" and out["config"]["server"]["port"] == 8080
    assert out["config"]["alarms"]["temp_high_c"] == 43.0

    (folder / "config.yaml").write_text("channels: 엉터리", encoding="utf-8")
    bad = local.post("/api/system/restore", json={"name": job["name"]})
    assert bad.status_code == 409 and "읽지 못했습니다" in bad.json()["detail"]
    assert load_config(local.config_path).alarms.temp_high_c == 43.0  # 그대로다
    for name in ("../../etc", "backup_1", "backup_20260101_000000"):
        r = local.post("/api/system/restore", json={"name": name})
        assert r.status_code in (400, 404), name

    test = local.post("/api/tests", json={"name": "필터A"}).json()
    r = local.post("/api/system/restore", json={"name": job["name"]})
    assert r.status_code == 409 and r.json()["code"] == "test_running"
    local.post(f"/api/tests/{test['id']}/stop")


def test_backup_needs_a_usb_with_room(local, usb, monkeypatch):
    import flowrig.exporting as exporting

    usb.plugged = False
    r = local.post("/api/system/backup")
    assert r.status_code == 409 and r.json()["code"] == "no_usb"
    usb.plugged = True
    small = type("U", (), {"total": 10**9, "free": 1024})()
    monkeypatch.setattr(exporting.shutil, "disk_usage", lambda path: small)
    r = local.post("/api/system/backup")
    assert r.status_code == 409 and r.json()["code"] == "usb_full" and "부족" in r.json()["detail"]
    assert local.get("/api/system/backups").json()["items"] == []


def test_only_one_long_job_at_a_time(local, usb, monkeypatch):
    import threading

    import flowrig.exporting as exporting

    gate = threading.Event()
    real = exporting.backup_database
    monkeypatch.setattr(
        exporting, "backup_database", lambda src, dst: (gate.wait(10), real(src, dst))[1]
    )
    assert local.post("/api/system/backup").json()["state"] == "running"
    busy = local.post("/api/system/backup")
    assert busy.status_code == 409 and busy.json()["code"] == "busy"
    gate.set()
    assert wait_job(local)["state"] == "done"


def test_filesystem_type_reads_the_mount_table(tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text(f"/dev/root / ext4 rw 0 0\n/dev/sda1 {tmp_path}/usb\\040disk vfat rw 0 0\n")
    (tmp_path / "usb disk" / "flowrig").mkdir(parents=True)
    assert filesystem_type(tmp_path / "usb disk" / "flowrig", mounts) == "vfat"
    assert filesystem_type(tmp_path, mounts) == "ext4"
    assert filesystem_type(tmp_path, tmp_path / "없는 파일") is None
