"""7단계 도구를 가짜 직렬 포트 건너편의 모의 모듈로 확인한다."""

import importlib.util
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from flowrig.config import load_config
from tests.test_modbus_ai import FakeModules

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="pty가 필요하다")

TOOLS = Path(__file__).parent.parent / "tools"
EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"


def load_tool(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def modules():
    m = FakeModules()
    yield m
    m.close()


@pytest.fixture(autouse=True)
def no_default_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # ./config/config.yaml을 우연히 집지 않게 한다
    monkeypatch.delenv("FLOWRIG_CONFIG", raising=False)


def test_probe_finds_modules_and_prints_table(modules, capsys):
    modules.values = {1: 0x7EEE, 3: 34980}
    probe = load_tool("probe_modbus")
    code = probe.main(["--port", modules.port, "--timeout", "0.1", "--last", "4", "--count", "2",
                       "--interval", "0.01"])  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0
    assert "국번  1: 응답" in out and "국번  2: 응답 없음" in out and "국번  3: 응답" in out
    assert "찾은 모듈: 국번 1, 3" in out
    assert out.count("32494     10.016") == 2 and "34980     20.000" in out


def test_probe_reports_nothing_found(modules, capsys):
    modules.values = {}
    probe = load_tool("probe_modbus")
    assert probe.main(["--port", modules.port, "--timeout", "0.05", "--last", "2"]) == 1
    assert "응답하는 모듈이 없습니다" in capsys.readouterr().out


def test_probe_requires_port(capsys):
    probe = load_tool("probe_modbus")
    with pytest.raises(SystemExit) as exc:
        probe.main([])
    assert "--port" in str(exc.value)


def test_set_address_writes_register_and_tells_to_power_cycle(modules, capsys):
    modules.values = {1: 31000}
    tool = load_tool("set_address")
    assert tool.main(["--port", modules.port, "--timeout", "0.1", "--new", "3", "--yes"]) == 0
    out = capsys.readouterr().out
    assert out.index("하나만") < out.index("응답 확인")  # 경고를 먼저 보여 준다
    assert "여러 개를 동시에 연결" in out
    assert modules.written == [(1, 0x0032, b"\x00\x03")]
    assert "껐다가" in out and "probe_modbus.py" in out


def test_set_address_asks_before_writing(modules, capsys, monkeypatch):
    modules.values = {1: 31000}
    tool = load_tool("set_address")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert tool.main(["--port", modules.port, "--timeout", "0.1", "--new", "2"]) == 1
    assert modules.written == []
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert tool.main(["--port", modules.port, "--timeout", "0.1", "--new", "2"]) == 0
    assert modules.written == [(1, 0x0032, b"\x00\x02")]


def test_set_address_refuses_when_two_modules_answer(modules, capsys):
    modules.values = {1: 31000, 2: 31000}
    tool = load_tool("set_address")
    assert tool.main(["--port", modules.port, "--timeout", "0.1", "--new", "2", "--yes"]) == 1
    assert "둘 이상" in capsys.readouterr().out and modules.written == []


def test_set_address_bad_inputs(modules, capsys):
    tool = load_tool("set_address")
    assert tool.main(["--port", modules.port, "--new", "300", "--yes"]) == 2
    assert tool.main(["--port", modules.port, "--new", "1", "--yes"]) == 2
    modules.values = {}
    assert tool.main(["--port", modules.port, "--timeout", "0.05", "--new", "2", "--yes"]) == 1
    assert "읽지 못했습니다" in capsys.readouterr().out


def test_calibrate_with_given_values_saves_config(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    tool = load_tool("calibrate")
    args = ["--config", str(config), "--channel", "PT2", "--m4", "4.05", "--m20", "19.90"]
    assert tool.main([*args, "--dry-run"]) == 0
    assert load_config(config).channels["PT2"].cal_gain == 1.0
    assert tool.main([*args, "--yes"]) == 0
    ch = load_config(config).channels["PT2"]
    assert ch.cal_gain * 4.05 + ch.cal_offset_mA == pytest.approx(4.0, abs=1e-3)
    assert ch.cal_gain * 19.90 + ch.cal_offset_mA == pytest.approx(20.0, abs=1e-3)
    assert load_config(config).channels["PT1"].cal_gain == 1.0  # 다른 채널은 그대로
    assert tool.main(["--config", str(config), "--channel", "PT2", "--m4", "10", "--m20", "11",
                      "--yes"]) == 1  # fmt: skip
    assert "너무 멉니다" in capsys.readouterr().out


def test_calibrate_reads_from_module(tmp_path, modules, monkeypatch, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    tool = load_tool("calibrate")
    steps = iter([30996 + 12, 34980 - 25])  # 4.048 mA, 19.900 mA로 읽히는 모듈

    def fake_input(prompt):
        value = next(steps, None)
        if value is not None:
            modules.values = {3: value}  # FT1은 국번 3
        return "y"

    monkeypatch.setattr("builtins.input", fake_input)
    code = tool.main(["--config", str(config), "--channel", "FT1", "--port", modules.port,
                      "--timeout", "0.2", "--seconds", "0.2"])  # fmt: skip
    assert code == 0
    ch = load_config(config).channels["FT1"]
    assert ch.cal_gain == pytest.approx(16 / ((34955 - 31008) / 249), abs=1e-4)
    assert ch.cal_gain * (1008 / 249) + ch.cal_offset_mA == pytest.approx(4.0, abs=1e-3)


def test_check_loss(tmp_path, capsys):
    db_path = tmp_path / "flowrig.db"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE samples (ts TEXT, test_id INTEGER, status INTEGER)")
    t0 = datetime(2026, 12, 21, 9, 0, 0).astimezone()
    rows = [((t0 + timedelta(seconds=i)).isoformat(timespec="milliseconds"), 1, 0)
            for i in range(1000) if not 500 <= i < 505]  # fmt: skip
    db.executemany("INSERT INTO samples VALUES (?,?,?)", rows)
    db.commit()
    db.close()
    tool = load_tool("check_loss")
    assert tool.main([str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "측정 995건 / 예상 1000건" in out and "누락 5건 (0.500%)" in out
    assert "09:08:19부터 6.0초" in out and "통과" in out
    assert tool.main([str(db_path), "--limit-pct", "0.1"]) == 1
