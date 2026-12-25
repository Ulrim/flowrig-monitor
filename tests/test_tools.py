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


# --- 잠금 번호 지우기, 백업 되살리기 ------------------------------------------------------


def example_config(tmp_path, port: int = 1) -> Path:
    """자료 위치를 임시 폴더로 돌린 설정 파일. 포트 1에는 아무것도 떠 있지 않다."""
    text = EXAMPLE.read_text(encoding="utf-8")
    text = text.replace("./data", str(tmp_path / "data")).replace("port: 8080", f"port: {port}")
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_reset_pin_clears_a_forgotten_lock(tmp_path, capsys):
    from flowrig.config import save_config
    from flowrig.lock import hash_pin

    path = example_config(tmp_path)
    tool = load_tool("reset_pin")
    assert tool.main(["--config", str(path)]) == 0
    assert "켜져 있지 않습니다" in capsys.readouterr().out
    config = load_config(path)
    config.security.pin_hash = hash_pin("1234")
    config.channels["PT1"].zero = 0.25
    save_config(config, path)
    assert tool.main(["--config", str(path)]) == 0
    assert "잠금을 껐습니다" in capsys.readouterr().out
    after = load_config(path)
    assert after.security.pin_hash == "" and after.channels["PT1"].zero == 0.25  # 다른 값은 그대로
    assert tool.main(["--config", str(tmp_path / "none.yaml")]) == 2


def make_backup(tmp_path, name="필터A") -> Path:
    from flowrig.storage import Storage

    folder = tmp_path / "usb" / "flowrig" / "backup_20261225_143000"
    folder.mkdir(parents=True)
    storage = Storage(folder / "flowrig.db")
    storage.stop_test(storage.start_test(name).id)
    storage.close()
    return folder


def test_restore_puts_the_backup_in_place_and_keeps_the_old_data(tmp_path, capsys):
    from flowrig.storage import Storage

    path = example_config(tmp_path)
    current = Storage(tmp_path / "data" / "flowrig.db")
    current.stop_test(current.start_test("지금 자료").id)
    current.close()
    backup = make_backup(tmp_path)
    (backup / "config.yaml").write_text(
        path.read_text(encoding="utf-8")
        .replace("temp_high_c: 40.0", "temp_high_c: 46.0")
        .replace("mode: sim", "mode: real"),
        encoding="utf-8",
    )
    tool = load_tool("restore")
    assert tool.main([str(backup), "--config", str(path), "--with-config"]) == 0
    out = capsys.readouterr().out
    assert "측정 자료를 되살렸습니다" in out and "옮겨 두었습니다" in out
    restored = Storage(tmp_path / "data" / "flowrig.db")
    assert [t.name for t in restored.list_tests()] == ["필터A"]
    restored.close()
    kept = list((tmp_path / "data").glob("flowrig.db.before-restore-*"))
    assert len([p for p in kept if not p.name.endswith(("-wal", "-shm"))]) == 1  # 지우지 않았다
    config = load_config(path)
    assert config.alarms.temp_high_c == 46.0 and config.mode == "sim"  # 설치 항목은 이 장치의 값


def test_restore_refuses_while_running_or_with_a_broken_backup(tmp_path, capsys):
    import http.server
    import threading

    tool = load_tool("restore")
    backup = make_backup(tmp_path)
    server = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        path = example_config(tmp_path, port=server.server_address[1])
        assert tool.main([str(backup), "--config", str(path)]) == 1
        assert "먼저 멈추세요" in capsys.readouterr().out
    finally:
        server.shutdown()
        server.server_close()
    assert not (tmp_path / "data" / "flowrig.db").exists()

    path = example_config(tmp_path)
    (backup / "flowrig.db").write_bytes(b"SQLite format 3\x00" + b"\x01" * 4000)
    assert tool.main([str(backup), "--config", str(path)]) == 1
    assert "온전하지 않아" in capsys.readouterr().out
    assert tool.main([str(tmp_path / "없는 폴더"), "--config", str(path)]) == 2
    assert not (tmp_path / "data" / "flowrig.db").exists()
