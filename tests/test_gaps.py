"""다른 시험 파일이 지나치는 위험 경로를 메운다.

경보 경계값, 표시 단위로 고친 경보 기준, 기본값과 예시 설정의 일치, 화면의 「다시 시작」이 실제로
새 프로세스를 띄우는지, USB 찾기(읽기 전용·중첩 폴더), 망 주소 찾기, 통신 변환기가 도중에 빠졌을 때.
"""

import dataclasses
import os
import socket
import sys

import pytest

from flowrig import network
from flowrig.alarm import build_conditions
from flowrig.collector import Collector, TemperaturePoller
from flowrig.config import AlarmConfig, Config, ModbusAiConfig, SerialConfig, load_config
from flowrig.convert import BAR_PER_KGF_CM2
from flowrig.drivers.base import DriverError
from flowrig.drivers.modbus_ai import ModbusAnalogInput
from tests.conftest import EXAMPLE
from tests.test_api import app, local, wait_for  # noqa: F401
from tests.test_collector import FixedTemp, ScriptedAI
from tests.test_main import write_config

# ---------- 기본값 ----------


def test_code_defaults_match_the_example_file_and_the_manual():
    """설정 파일에서 절을 통째로 빼도 예시 설정·사용설명서와 같은 기준이 된다."""
    example = load_config(EXAMPLE)
    assert AlarmConfig() == example.alarms
    # 사용설명서의 '기본 1 kgf/cm², 5 kgf/cm²'
    assert AlarmConfig().dp_high_bar == pytest.approx(1.0 * BAR_PER_KGF_CM2)
    assert AlarmConfig().p_in_high_bar == pytest.approx(5.0 * BAR_PER_KGF_CM2)
    data = example.model_dump(mode="json", by_alias=True)
    for section in ("serial", "alarms", "update", "display", "server", "cloud", "retention"):
        del data[section]
    bare = Config.model_validate(data)
    assert bare.serial.port == "auto"
    assert bare.update.auto is True
    assert bare.display.pressure_unit == "kgf/cm2"
    assert bare.server.lan_access is False and bare.cloud.enabled is False
    assert bare.alarms.temp_high_c == 40.0 and bare.alarms.flow_low_lpm == 1.0
    assert bare.retention.idle_days == 30


# ---------- 경보 경계값 ----------


@pytest.fixture
def sample(cfg, clock):
    poller = TemperaturePoller(cfg, FixedTemp(), clock=clock)
    poller.poll_once()
    return Collector(cfg, ScriptedAI(clock), poller, clock=clock).run_cycle()


def active_codes(cfg, sample, running=False):
    silent = {"TT1": 0.0, "TT2": 0.0}
    return {c.code for c in build_conditions(cfg, sample, running, {}, silent) if c.active}


def test_temperature_alarm_is_at_or_above_the_limit(cfg, sample):
    """수온은 기준 '이상'이면 경보다(사용설명서: 40 ℃ 이상)."""
    limit = cfg.alarms.temp_high_c
    below = dataclasses.replace(sample, temp_in_c=limit - 0.01, temp_tank_c=20.0)
    at = dataclasses.replace(sample, temp_in_c=limit, temp_tank_c=20.0)
    tank = dataclasses.replace(sample, temp_in_c=20.0, temp_tank_c=limit)  # 둘 중 높은 쪽으로 본다
    assert "TEMP_HIGH" not in active_codes(cfg, below)
    assert "TEMP_HIGH" in active_codes(cfg, at)
    assert "TEMP_HIGH" in active_codes(cfg, tank)


def test_pressure_alarms_are_strictly_above_and_flow_strictly_below(cfg, sample):
    """차압·전단 압력은 기준을 '넘어야', 유량은 기준 '미만'이어야 경보다."""
    a = cfg.alarms
    at = dataclasses.replace(
        sample, dp_bar=a.dp_high_bar, p_in_bar=a.p_in_high_bar, flow_lpm=a.flow_low_lpm
    )
    over = dataclasses.replace(
        sample,
        dp_bar=a.dp_high_bar + 0.001,
        p_in_bar=a.p_in_high_bar + 0.001,
        flow_lpm=a.flow_low_lpm - 0.001,
    )
    assert not {"DP_HIGH", "PIN_HIGH", "FLOW_LOW"} & active_codes(cfg, at, running=True)
    assert {"DP_HIGH", "PIN_HIGH", "FLOW_LOW"} <= active_codes(cfg, over, running=True)
    # 유량 낮음은 시험 중에만 본다
    assert "FLOW_LOW" not in active_codes(cfg, over, running=False)


def test_missing_values_never_raise_limit_alarms(cfg, sample):
    """값을 못 읽은 주기('--')에는 높음·낮음 경보를 만들지 않는다."""
    blank = dataclasses.replace(
        sample, dp_bar=None, p_in_bar=None, flow_lpm=None, temp_in_c=None, temp_tank_c=None
    )
    assert not {"DP_HIGH", "PIN_HIGH", "FLOW_LOW", "TEMP_HIGH"} & active_codes(cfg, blank, True)


def test_limit_saved_in_bar_round_trips_through_the_api(app):  # noqa: F811
    """화면에서 0.2 kgf/cm²로 고친 차압 기준은 bar로 저장되고 그 값으로 판정된다.

    모의 장치의 차압은 약 0.2 bar다.
    """
    config = app.get("/api/config").json()
    assert config["alarms"]["dp_high_bar"] == pytest.approx(BAR_PER_KGF_CM2)
    config["alarms"]["dp_high_bar"] = 0.19 * BAR_PER_KGF_CM2  # 0.186 bar: 모의 차압보다 낮다
    assert app.put("/api/config", json=config).status_code == 200
    assert load_config(app.config_path).alarms.dp_high_bar == pytest.approx(0.19 * BAR_PER_KGF_CM2)
    alarm = wait_for(
        lambda: next(
            (a for a in app.get("/api/status").json()["alarms"] if a["code"] == "DP_HIGH"), None
        )
    )
    assert alarm["threshold"] == pytest.approx(0.19 * BAR_PER_KGF_CM2)
    assert alarm["value"] > alarm["threshold"]
    assert alarm["advice"]  # 조치 안내가 함께 온다


# ---------- 화면의 「프로그램만 다시 시작」 ----------


def test_restart_request_reexecutes_the_program_with_the_same_arguments(tmp_path, monkeypatch):
    """다시 시작을 요청하면 수집을 정리한 뒤 같은 인자로 새 프로세스를 띄운다(os.execv)."""
    import uvicorn

    from flowrig import main as main_module

    config = write_config(tmp_path, tmp_path / "data")
    argv = ["--config", str(config)]
    calls = []

    def fake_run(self):
        # 서버가 떠 있는 동안 화면에서 「다시 시작」을 누른 것과 같다
        self.config.app.state.request_restart()
        assert self.should_exit is True

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    monkeypatch.setattr(main_module.os, "execv", lambda exe, args: calls.append((exe, args)))
    monkeypatch.setattr(sys, "argv", ["flowrig", *argv])
    assert main_module.main(argv) == 0
    assert calls == [(sys.executable, [sys.executable, "-m", "flowrig", *argv])]
    # 새 프로세스로 넘어가기 전에 종료 기록을 남기고 저장 파일을 닫았다
    import sqlite3

    db = sqlite3.connect(tmp_path / "data" / "flowrig.db")
    kinds = [row[0] for row in db.execute("SELECT kind FROM events ORDER BY rowid")]
    db.close()
    assert kinds[-1] == "stop"


def test_normal_exit_does_not_reexecute(tmp_path, monkeypatch):
    from flowrig import main as main_module

    config = write_config(tmp_path, tmp_path / "data")
    monkeypatch.setattr(
        main_module.os, "execv", lambda *a: pytest.fail("다시 시작을 요청하지 않았는데 실행됨")
    )
    assert main_module.main(["--config", str(config), "--duration", "0.3"]) == 0


# ---------- USB 저장장치 찾기 ----------


def test_usb_targets_finds_both_layouts_and_skips_unusable_ones(app, tmp_path, monkeypatch):  # noqa: F811
    """/media/<사용자>/<이름>과 /media/<이름> 모두 찾고, 붙지 않은 폴더와 쓸 수 없는 USB는 뺀다."""
    media = tmp_path / "media"
    nested = media / "pi" / "USB1"
    flat = media / "USB2"
    readonly = media / "pi" / "LOCKED"
    plain = media / "pi" / "그냥폴더"
    for p in (nested, flat, readonly, plain):
        p.mkdir(parents=True)
    mounted = {str(nested), str(flat), str(readonly)}
    real_ismount, real_access = os.path.ismount, os.access
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) in mounted or real_ismount(p))
    # 쓰기 금지 스위치를 켠 USB(읽기 전용으로 붙는다).
    # root로 시험을 돌려도 같게 보이도록 바꿔 끼운다
    monkeypatch.setattr(
        os, "access", lambda p, mode, **kw: str(p) != str(readonly) and real_access(p, mode, **kw)
    )
    assert app.rt.usb_targets() == sorted([flat, nested])
    assert app.get("/api/export/targets").json()["usb"] == sorted([str(flat), str(nested)])
    # USB 폴더가 아예 없는 장치(개발 PC)에서도 오류 없이 빈 목록이다
    app.rt.usb_roots = (tmp_path / "없는폴더",)
    assert app.rt.usb_targets() == []


def test_export_falls_back_to_the_device_when_the_only_usb_is_read_only(
    local,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """읽기 전용 USB만 꽂혀 있으면 USB가 없는 것으로 보고 장치 안에 보관한다(기록을 잃지 않는다)."""
    stick = tmp_path / "media" / "pi" / "LOCKED"
    stick.mkdir(parents=True)
    real_ismount, real_access = os.path.ismount, os.access
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == str(stick) or real_ismount(p))
    monkeypatch.setattr(
        os, "access", lambda p, mode, **kw: str(p) != str(stick) and real_access(p, mode, **kw)
    )
    test = local.post("/api/tests", json={"name": "읽기전용"}).json()
    wait_for(lambda: len(local.get(f"/api/samples?test_id={test['id']}").json()["t"]) >= 2)
    local.post(f"/api/tests/{test['id']}/stop")
    result = local.post(f"/api/tests/{test['id']}/export").json()
    assert result["target"] == "local" and result["pending"] is True
    assert list(stick.iterdir()) == []


# ---------- 망 주소 ----------


class _FakeSocket:
    def __init__(self, address=None) -> None:
        self.address = address

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def connect(self, target):
        if self.address is None:
            raise OSError("Network is unreachable")

    def getsockname(self):
        return (self.address, 12345)


def test_lan_addresses_lists_real_addresses_once_without_loopback(monkeypatch):
    monkeypatch.setattr(network.socket, "socket", lambda *a: _FakeSocket("192.168.0.20"))
    monkeypatch.setattr(
        network.socket,
        "getaddrinfo",
        lambda *a: [
            (socket.AF_INET, 0, 0, "", ("127.0.1.1", 0)),  # Raspberry Pi OS의 /etc/hosts 항목
            (socket.AF_INET, 0, 0, "", ("192.168.0.20", 0)),
            (socket.AF_INET, 0, 0, "", ("10.0.0.7", 0)),
        ],
    )
    assert network.lan_addresses() == ["192.168.0.20", "10.0.0.7"]


def test_lan_addresses_is_empty_when_offline(monkeypatch):
    """망에 연결되어 있지 않아도 오류 없이 빈 목록이다(랜선·와이파이 없이 켠 장치)."""

    def no_name(*a):
        raise socket.gaierror("이름을 찾지 못함")

    monkeypatch.setattr(network.socket, "socket", lambda *a: _FakeSocket(None))
    monkeypatch.setattr(network.socket, "getaddrinfo", no_name)
    assert network.lan_addresses() == []


# ---------- 통신 변환기가 도중에 빠졌을 때 ----------


class _Reply:
    registers = [32000]

    def isError(self):  # noqa: N802 (pymodbus의 이름)
        return False


class _FakeClient:
    """USB-RS485 변환기 흉내. unplugged이면 읽을 때 장치가 사라진 것처럼 OSError를 낸다."""

    def __init__(self, log) -> None:
        self.connected = False
        self.unplugged = False
        self.close_fails = False
        self.log = log
        log.append("open")

    def connect(self):
        self.connected = True
        return True

    def close(self):
        self.log.append("close")
        self.connected = False
        if self.close_fails:
            raise OSError("장치가 이미 없음")

    def read_input_registers(self, address, count=1, slave=1):
        if self.unplugged:
            raise OSError(5, "Input/output error")
        return _Reply()


def test_converter_unplugged_mid_read_is_dropped_and_reopened():
    log, clients = [], []

    def factory(serial):
        clients.append(_FakeClient(log))
        return clients[-1]

    driver = ModbusAnalogInput(SerialConfig(port="/dev/ttyUSB0"), ModbusAiConfig(), factory)
    assert driver.read_raw(1) == 32000
    clients[0].unplugged = True
    clients[0].close_fails = True  # 사라진 장치를 닫다가 나는 오류도 삼킨다
    with pytest.raises(DriverError, match="통신 포트 오류"):
        driver.read_raw(1)
    assert log == ["open", "close"]
    # 다시 꽂으면 다음 읽기에서 포트를 새로 연다(프로그램을 다시 시작할 필요가 없다)
    assert driver.read_raw(2) == 32000
    assert log == ["open", "close", "open"] and len(clients) == 2
    driver.close()
    assert log[-1] == "close"
    driver.close()  # 두 번 닫아도 된다
