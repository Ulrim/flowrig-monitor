"""장치 동작: 끄기·다시 켜기, 시각 맞추기, 화면 밝기, 장치 정보. 명령은 가짜로 바꿔 끼운다."""

# ruff: noqa: F811  (test_api의 app·local 픽스처를 가져다 쓴다)

import os
import socket
from datetime import datetime

import pytest

from flowrig.system import DeviceError, SystemControl, parse_local_time, sd_notify
from tests.test_api import app, local, wait_for  # noqa: F401


class FakeCommands:
    """systemctl·timedatectl 흉내."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.synced = False
        self.ntp = True
        self.fail: dict[str, tuple[int, str]] = {}

    def __call__(self, args: list[str], timeout: float) -> tuple[int, str]:
        self.calls.append(args)
        key = " ".join(args[:2])
        if key in self.fail:
            return self.fail[key]
        if args[:2] == ["timedatectl", "show"]:
            yes = {True: "yes", False: "no"}
            text = f"Timezone=Asia/Seoul\nNTP={yes[self.ntp]}\nNTPSynchronized={yes[self.synced]}\n"
            return 0, text
        if args[:2] == ["timedatectl", "set-ntp"]:
            self.ntp = args[2] == "true"
        return 0, ""


def backlight(tmp_path, value=255, top=255):
    entry = tmp_path / "backlight" / "10-0045"
    entry.mkdir(parents=True)
    (entry / "max_brightness").write_text(f"{top}\n")
    (entry / "brightness").write_text(f"{value}\n")
    return entry


def use_fake_system(client, tmp_path, **kwargs):
    """실행 중인 앱의 장치 제어를 가짜 명령으로 바꾼다."""
    rt = client.rt
    rt._clock_stop.set()
    rt._clock_thread.join()
    commands = FakeCommands()
    rt.system = SystemControl(
        commands, backlight_root=tmp_path / "backlight", boot_id="boot-1", **kwargs
    )
    rt.system.refresh_clock()
    return commands


# --- 끄기·다시 켜기 --------------------------------------------------------------------


def test_poweroff_and_reboot_only_from_the_device_screen(app, local, tmp_path):
    commands = use_fake_system(local, tmp_path)
    remote = app.post("/api/system/poweroff")
    assert remote.status_code == 403 and remote.json()["code"] == "local_only"
    out = local.post("/api/system/poweroff").json()
    assert out["ok"] is True and out["action"] == "poweroff" and "전원을 내리세요" in out["message"]
    assert ["systemctl", "poweroff"] in commands.calls
    assert local.post("/api/system/reboot").json()["action"] == "reboot"
    assert ["systemctl", "reboot"] in commands.calls
    kinds = [e["kind"] for e in local.rt.storage.list_events()]
    assert kinds.count("power") == 2


def test_poweroff_during_a_test_needs_confirmation(local, tmp_path):
    commands = use_fake_system(local, tmp_path)
    test = local.post("/api/tests", json={"name": "필터A"}).json()
    r = local.post("/api/system/poweroff")
    assert r.status_code == 409 and r.json()["code"] == "test_running"
    assert "이어서 기록" in r.json()["detail"] and ["systemctl", "poweroff"] not in commands.calls
    assert local.post("/api/system/reboot", json={"confirm": False}).status_code == 409
    assert local.post("/api/system/poweroff", json={"confirm": True}).status_code == 200
    assert ["systemctl", "poweroff"] in commands.calls
    assert local.get("/api/status").json()["test"]["id"] == test["id"]  # 시험을 끝내지는 않는다


def test_power_fails_gracefully(local, tmp_path):
    # 모의 모드: 개발 PC를 끄지 않도록 명령을 아예 내리지 않는다
    r = local.post("/api/system/poweroff")
    assert r.status_code == 501 and "모의 모드" in r.json()["detail"]
    commands = use_fake_system(local, tmp_path)
    commands.fail["systemctl poweroff"] = (127, "No such file")  # systemctl이 없는 곳
    r = local.post("/api/system/poweroff")
    assert r.status_code == 501 and "설치된 장치에서만" in r.json()["detail"]
    commands.fail["systemctl reboot"] = (1, "Interactive authentication required.")  # 권한 없음
    r = local.post("/api/system/reboot")
    assert r.status_code == 500 and r.json()["code"] == "denied"
    assert "설치 스크립트" in r.json()["detail"] and "Interactive" not in r.json()["detail"]
    # 「바뀐 내역」에 끈 것처럼만 남지 않게, 못 껐다는 줄이 이어서 적힌다
    events = [e["detail"] for e in local.get("/api/events?limit=20").json() if e["kind"] == "power"]
    assert sum("실패" in e for e in events) == 3 and any(e == "장치 끄기" for e in events)


# --- 시각 ---------------------------------------------------------------------------


def test_time_status_and_unsynced_flag(app, tmp_path):
    commands = use_fake_system(app, tmp_path)
    info = app.get("/api/system/time").json()
    assert info["ntp_synchronized"] is False and info["ntp_enabled"] is True
    assert info["ok"] is False and info["manual"] is False and info["can_set"] is True
    assert abs(info["epoch"] - datetime.now().timestamp()) < 5 and info["now"]
    assert app.get("/api/status").json()["clock"] == {
        "synced": False,
        "manual": False,
        "ok": False,
        "suspect": False,
    }
    commands.synced = True
    app.rt.system.refresh_clock()
    info = app.get("/api/system/time").json()
    assert info["ok"] is True and info["can_set"] is False
    assert app.get("/api/status").json()["clock"]["synced"] is True


def test_set_time_by_hand(app, local, tmp_path):
    commands = use_fake_system(local, tmp_path)
    body = {"time": "2026-12-25 14:30:00"}
    assert app.post("/api/system/time", json=body).status_code == 403  # 본체 화면에서만
    out = local.post("/api/system/time", json=body)
    assert out.status_code == 200
    # 자동 맞춤을 잠깐 끄고 맞춘 뒤 다시 켠다
    order = [c for c in commands.calls if c[0] == "timedatectl" and c[1] != "show"]
    assert order == [
        ["timedatectl", "set-ntp", "false"],
        ["timedatectl", "set-time", "2026-12-25 14:30:00"],
        ["timedatectl", "set-ntp", "true"],
    ]
    # 인터넷이 없어도 '손으로 맞춤'이면 시각 경고를 띄우지 않는다
    assert out.json()["manual"] is True and out.json()["ok"] is True
    clock = local.get("/api/status").json()["clock"]
    assert clock["synced"] is False and clock["manual"] is True and clock["ok"] is True
    events = [e for e in local.rt.storage.list_events() if e["kind"] == "clock_set"]
    assert "2026-12-25 14:30:00" in events[0]["detail"]
    assert local.rt.storage.kv_get("clock_manual_boot") == "boot-1"


def test_manual_clock_flag_lasts_only_until_reboot(cfg, tmp_path):
    """전지가 없어 껐다 켜면 시각이 다시 틀어진다. '손으로 맞춤'은 그 부팅에서만 유효하다."""
    from flowrig.runtime import Runtime
    from flowrig.storage import Storage

    storage = Storage(cfg.db_path)
    storage.kv_set("clock_manual_boot", "boot-1")
    rt = Runtime(cfg, None, storage, env={})
    rt.system = SystemControl(FakeCommands(), boot_id="boot-2")
    assert rt.clock_state()["manual"] is False
    same = Runtime(cfg, None, storage, env={})
    same.system.boot_id = "boot-1"
    same._clock_manual = storage.kv_get("clock_manual_boot") == same.system.boot_id
    assert same.clock_state()["manual"] is True
    storage.close()


def test_set_time_is_refused_when_it_makes_no_sense(local, tmp_path):
    commands = use_fake_system(local, tmp_path)

    def set_calls():
        return [c for c in commands.calls if c[1] == "set-time"]

    for bad in ("내일", "2026-13-01 10:00:00", "25/12/2026"):
        r = local.post("/api/system/time", json={"time": bad})
        assert r.status_code == 400 and r.json()["code"] == "bad_time", bad
    r = local.post("/api/system/time", json={"time": "1999-01-01 00:00:00"})
    assert r.status_code == 400 and "2025년부터" in r.json()["detail"]
    far = {"time": f"{datetime.now().year + 3}-01-01 00:00:00"}
    r = local.post("/api/system/time", json=far)  # 너무 먼 시각은 한 번 더 확인
    assert r.status_code == 409 and r.json()["code"] == "confirm_required"
    assert set_calls() == []
    assert local.post("/api/system/time", json={**far, "confirm": True}).status_code == 200

    test = local.post("/api/tests", json={"name": "필터A"}).json()  # 시험 중에는 못 바꾼다
    r = local.post("/api/system/time", json={"time": "2026-12-25 14:30:00"})
    assert r.status_code == 409 and r.json()["code"] == "test_running"
    local.post(f"/api/tests/{test['id']}/stop")

    commands.synced = True  # 인터넷 시각과 맞아 있으면 손댈 필요가 없다
    r = local.post("/api/system/time", json={"time": "2026-12-25 14:30:00"})
    assert r.status_code == 409 and r.json()["code"] == "synced"
    assert len(set_calls()) == 1


def test_set_time_failures_turn_auto_sync_back_on(tmp_path):
    commands = FakeCommands()
    commands.fail["timedatectl set-time"] = (1, "Failed to set time: Access denied")
    system = SystemControl(commands)
    with pytest.raises(DeviceError, match="맞추지 못했습니다"):
        system.set_time(datetime(2026, 12, 25, 14, 30))
    assert commands.calls[-1] == ["timedatectl", "set-ntp", "true"] and commands.ntp is True

    missing = SystemControl(lambda args, timeout: (127, "없음"))
    with pytest.raises(DeviceError, match="설치된 장치에서만"):
        missing.set_time(datetime(2026, 12, 25, 14, 30))
    assert missing.refresh_clock() == {"ntp_synchronized": None, "ntp_enabled": None}
    with pytest.raises(DeviceError, match="모의 모드"):
        SystemControl(commands, allow_power=False).set_time(datetime(2026, 12, 25))
    assert parse_local_time("2026-12-25T14:30") == datetime(2026, 12, 25, 14, 30)


# --- 밝기 ---------------------------------------------------------------------------


def test_brightness_read_and_set(app, local, tmp_path):
    entry = backlight(tmp_path)
    use_fake_system(local, tmp_path)
    assert local.get("/api/system/brightness").json()["percent"] == 100
    remote = app.post("/api/system/brightness", json={"percent": 50})
    assert remote.status_code == 403  # 다른 기기에서 본체 화면을 어둡게 하지 못한다
    out = local.post("/api/system/brightness", json={"percent": 40}).json()
    assert out["available"] is True and out["percent"] == 40 and out["saved_percent"] == 40
    assert (entry / "brightness").read_text() == "102"
    # 꺼진 것처럼 보이지 않게 하한이 있다
    assert local.post("/api/system/brightness", json={"percent": 1}).json()["percent"] == 10
    assert int((entry / "brightness").read_text()) >= 1
    assert local.post("/api/system/brightness", json={"percent": 0}).status_code == 422
    assert local.rt.storage.kv_get("brightness_pct") == "10"


def test_dimmed_screen_comes_back_on_a_new_alarm(local, tmp_path):
    entry = backlight(tmp_path)
    use_fake_system(local, tmp_path)
    local.post("/api/system/brightness", json={"percent": 80})
    out = local.post("/api/system/brightness", json={"percent": 15, "dim": True}).json()
    assert out["dimmed"] is True and out["percent"] == 15 and out["saved_percent"] == 80
    assert local.rt.storage.kv_get("brightness_pct") == "80"  # 잠시 어둡게는 저장하지 않는다
    local.rt.config.sim.wire_break = ["PT1"]  # 새 경보
    wait_for(lambda: local.get("/api/status").json()["alarms"])
    wait_for(lambda: (entry / "brightness").read_text() == "204")
    assert local.get("/api/system/brightness").json()["dimmed"] is False


def test_brightness_is_reapplied_at_start_and_unsupported_screens_say_so(cfg, tmp_path, local):
    assert local.get("/api/system/brightness").json() == {
        "available": False,
        "percent": None,
        "min_percent": 10,
    }
    use_fake_system(local, tmp_path)  # 밝기 파일이 없는 화면
    r = local.post("/api/system/brightness", json={"percent": 50})
    assert r.status_code == 501 and "지원하지 않습니다" in r.json()["detail"]

    entry = backlight(tmp_path)
    system = SystemControl(FakeCommands(), backlight_root=tmp_path / "backlight")
    system.remember_brightness(60)  # 부팅하면 기본 밝기로 돌아가므로 다시 적용한다
    assert (entry / "brightness").read_text() == "153"
    (entry / "brightness").chmod(0o444)
    if os.geteuid() != 0:  # root는 읽기 전용 파일에도 쓸 수 있다
        with pytest.raises(DeviceError, match="권한"):
            system.set_brightness(30)


# --- 정보 ---------------------------------------------------------------------------


def test_system_info(app, tmp_path):
    use_fake_system(app, tmp_path, thermal_file=tmp_path / "temp")
    (tmp_path / "temp").write_text("48312\n")
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    wait_for(lambda: app.get("/api/status").json()["test"])
    app.post(f"/api/tests/{test['id']}/stop")
    info = app.get("/api/system/info").json()
    assert info["version"] is None and "개발" in info["version_text"]
    assert info["program_version"] and info["mode"] == "sim"
    assert info["device_name"] == "수류 시험장치" and info["cloud_code"] is None
    assert info["port"] == 8080 and isinstance(info["addresses"], list)
    assert info["uptime_s"] >= 0 and info["hostname"] == socket.gethostname()
    disk = info["disk"]
    assert disk["total_bytes"] == disk["free_bytes"] + disk["used_bytes"] and disk["free_bytes"] > 0
    assert info["db_bytes"] > 0 and info["storage_ok"] is True
    assert info["counts"]["tests"] == 1 and info["counts"]["samples_written"] > 0
    assert info["cpu_temp_c"] == 48.3 and info["python"].count(".") == 2 and info["os"]
    assert info["clock"]["synced"] is False and info["last_backup_at"] is None
    assert SystemControl(FakeCommands(), thermal_file=tmp_path / "none").cpu_temp_c() is None


# --- systemd 알림 --------------------------------------------------------------------


def test_sd_notify_is_silent_without_a_socket_and_sends_when_present(tmp_path):
    assert sd_notify("WATCHDOG=1", env={}) is False  # 지금 유닛(Type=simple)에서는 아무 일도 없다
    path = str(tmp_path / "notify.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(path)
        assert sd_notify("WATCHDOG=1", env={"NOTIFY_SOCKET": path}) is True
        assert server.recv(100) == b"WATCHDOG=1"
    assert sd_notify("READY=1", env={"NOTIFY_SOCKET": str(tmp_path / "gone")}) is False
