import socket
from pathlib import Path

from flowrig.main import main

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_config(tmp_path, data_dir) -> Path:
    text = EXAMPLE.read_text(encoding="utf-8")
    text = text.replace("./data", str(data_dir)).replace("port: 8080", f"port: {free_port()}")
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_main_runs_and_logs_sim_values(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("FLOWRIG_SIM_NO_RESPONSE", "FT1")
    config = write_config(tmp_path, tmp_path / "data")
    with caplog.at_level("INFO"):
        assert main(["--config", str(config), "--duration", "1.2", "--verbose"]) == 0
    assert "전단 2." in caplog.text and "수온 22." in caplog.text
    assert "유량 -- L/min" in caplog.text and "FT1=무응답" in caplog.text
    assert "전도도" not in caplog.text  # 예시 설정에는 전도도가 없다
    assert "수집 종료:" in caplog.text
    assert (tmp_path / "data" / "flowrig.db").exists()


def test_main_reports_missing_config(tmp_path, caplog):
    assert main(["--config", str(tmp_path / "none.yaml")]) == 2
    assert "설정 파일이 없습니다" in caplog.text


def test_main_reports_unwritable_data_dir(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    config = write_config(tmp_path, blocker / "data")
    assert main(["--config", str(config), "--duration", "0.1"]) == 2
    assert "data_dir" in caplog.text
