import json
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from flowrig.config import load_config
from flowrig.main import EXIT_RECOVERED, create_error_app, main, serve_storage_error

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


def events(db_path) -> list[str]:
    db = sqlite3.connect(db_path)
    try:
        return [row[0] for row in db.execute("SELECT kind FROM events ORDER BY id")]
    finally:
        db.close()


def test_main_records_stop_once_on_normal_exit(tmp_path, caplog):
    config = write_config(tmp_path, tmp_path / "data")
    with caplog.at_level("INFO"):
        assert main(["--config", str(config), "--duration", "0.6"]) == 0
    assert events(tmp_path / "data" / "flowrig.db") == ["start", "stop"]
    assert caplog.text.count("수집 종료:") == 1


def test_sigterm_still_runs_the_shutdown_cleanup(tmp_path):
    """서비스 중지·갱신·장치 끄기(SIGTERM) 때도 종료 기록이 남고 저장 파일이 닫힌다."""
    config = write_config(tmp_path, tmp_path / "data")
    port = load_config(config).server.port
    proc = subprocess.Popen(
        [sys.executable, "-m", "flowrig", "--config", str(config)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1) as r:
                    if json.load(r)["values"]:
                        break
            except (OSError, ValueError):
                pass
            assert proc.poll() is None and time.monotonic() < deadline, "프로그램이 뜨지 않았다"
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert "수집 종료:" in output
    db_path = tmp_path / "data" / "flowrig.db"
    assert events(db_path) == ["start", "stop"]
    assert not db_path.with_name("flowrig.db-wal").exists()  # 깨끗이 닫혔다


def test_error_page_is_served_when_storage_cannot_be_opened(tmp_path, caplog):
    """저장 파일을 못 열면 조용히 죽는 대신 안내 화면을 띄운다(화면이 비지 않게)."""
    from fastapi.testclient import TestClient

    with TestClient(create_error_app("/var/lib/flowrig/flowrig.db: <읽기 전용>")) as client:
        status = client.get("/api/status")
        assert status.status_code == 503 and status.json()["fatal"] is True
        assert status.json()["code"] == "storage_unavailable"
        page = client.get("/")
        assert page.status_code == 503 and "저장할 수 없어" in page.text
        assert "&lt;읽기 전용&gt;" in page.text and "<읽기 전용>" not in page.text
        assert client.get("/js/app.js").status_code == 503


def test_error_page_ends_when_storage_becomes_available(tmp_path, monkeypatch):
    """저장할 수 있게 되면 스스로 끝내 서비스가 정상 실행으로 다시 띄우게 한다."""
    import flowrig.main as main_module

    monkeypatch.setattr(main_module, "STORAGE_RETRY_S", 0.2)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    config = load_config(write_config(tmp_path, blocker / "data"))
    seen = {}

    def look() -> None:
        url = f"http://127.0.0.1:{config.server.port}/api/status"
        for _ in range(100):
            try:
                urllib.request.urlopen(url, timeout=1)
            except urllib.error.HTTPError as exc:
                seen["status"] = exc.code
                break
            except OSError:
                time.sleep(0.05)
        blocker.unlink()  # 막고 있던 것이 사라졌다

    watcher = threading.Thread(target=look)
    watcher.start()
    assert serve_storage_error(config, "열지 못함", duration=15) == EXIT_RECOVERED
    watcher.join()
    assert seen["status"] == 503
