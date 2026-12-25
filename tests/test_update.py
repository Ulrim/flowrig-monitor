"""자동 갱신: 판·결과 읽기, API, 그리고 deploy/update.sh를 가짜 저장소로 실제 실행."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flowrig.api import create_app
from flowrig.runtime import Runtime
from flowrig.storage import Storage
from flowrig.update import UpdateError, read_status, read_version, start_update

SCRIPT = Path(__file__).parent.parent / "deploy" / "update.sh"


def test_read_version_and_status(tmp_path):
    assert read_version(tmp_path) == {"commit": None, "installed_at": None}
    (tmp_path / "VERSION").write_text("abc123 2026-12-25T10:00:00+09:00\n")
    assert read_version(tmp_path) == {
        "commit": "abc123",
        "installed_at": "2026-12-25T10:00:00+09:00",
    }
    assert read_status(tmp_path) is None
    (tmp_path / "update_status.json").write_text("{깨진 파일")
    assert read_status(tmp_path) is None
    (tmp_path / "update_status.json").write_text('{"result": "updated"}')
    assert read_status(tmp_path) == {"result": "updated"}


def test_start_update_reports_failure():
    calls = []
    start_update(lambda args: calls.append(args) or subprocess.CompletedProcess(args, 0))
    assert calls == [["start", "--no-block", "flowrig-update-now.service"]]
    with pytest.raises(UpdateError):
        start_update(lambda args: subprocess.CompletedProcess(args, 1))

    def missing(args):
        raise FileNotFoundError("systemctl")

    with pytest.raises(UpdateError, match="설치된 장치"):
        start_update(missing)


def test_update_api(cfg, tmp_path):
    cfg.sample_interval_s = 0.05
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, tmp_path / "config.yaml", storage, env={})
    started = []
    app = create_app(rt)
    app.state.start_update = lambda: started.append(1)
    with TestClient(app) as client:
        info = client.get("/api/system/update").json()
        assert info["auto"] is True and info["status"] is None and "commit" in info
        assert "build" in client.get("/api/status").json()
        # 자동 갱신 끄기는 설정 저장으로 한다. 다시 시작이 필요 없다
        body = client.get("/api/config").json()
        body["update"] = {"auto": False}
        assert client.put("/api/config", json=body).json()["restart_required"] is False
        assert client.get("/api/system/update").json()["auto"] is False
        # 시험 중에는 거부
        test = client.post("/api/tests", json={"name": "필터A"}).json()
        assert client.post("/api/system/update").status_code == 409
        client.post(f"/api/tests/{test['id']}/stop")
        assert client.post("/api/system/update").json() == {"started": True}
        assert started == [1]
        (cfg.data_dir / "update_status.json").write_text('{"result": "updated", "message": "ok"}')
        assert client.get("/api/system/update").json()["status"]["result"] == "updated"
    storage.close()


# --- update.sh를 실제로 돌린다 ---------------------------------------------------

pytestmark_sh = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("git", "rsync", "flock", "bash")), reason="git·rsync 필요"
)


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


class Rig:
    """가짜 저장소 + 가짜 설치 폴더. 장치에 손대는 부분은 hooks로 바꿔 끼운다."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.repo, self.app, self.state = tmp / "repo", tmp / "app", tmp / "state"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.commit("v1")
        # v1이 설치된 상태
        shutil.copytree(self.repo, self.app, ignore=shutil.ignore_patterns(".git"))
        (self.app / ".venv").mkdir()
        (self.app / ".venv" / "keep").write_text("환경은 그대로 둔다")
        (self.app / "VERSION").write_text(f"{self.head()} 2026-12-01T00:00:00+09:00\n")
        (tmp / "etc").mkdir()
        (tmp / "etc" / "update.conf").write_text(f"REPO={self.repo}\n")
        self.hooks = {
            "auto_enabled": "true",
            "test_running": "false",
            "install_deps": "true",
            "restart_service": 'echo restart >> "$STATE/calls"',
            "health_ok": "true",
        }

    def commit(self, text):
        (self.repo / "deploy").mkdir(exist_ok=True)
        (self.repo / "tools").mkdir(exist_ok=True)
        (self.repo / "app.txt").write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", text)

    def head(self):
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True
        )
        return out.stdout.strip()

    def run(self, *args):
        hooks = self.tmp / "hooks.sh"
        hooks.write_text("".join(f"{name}() {{ {body}; }}\n" for name, body in self.hooks.items()))
        env = {
            "PATH": "/usr/bin:/bin",
            "FLOWRIG_APP": str(self.app),
            "FLOWRIG_PREV": str(self.tmp / "prev"),
            "FLOWRIG_ETC": str(self.tmp / "etc"),
            "FLOWRIG_STATE": str(self.state),
            "FLOWRIG_UPDATE_WORK": str(self.tmp / "work"),
            "FLOWRIG_UPDATE_HOOKS": str(hooks),
        }
        done = subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr
        return json.loads((self.state / "update_status.json").read_text())

    @property
    def installed(self):
        return (self.app / "app.txt").read_text()

    @property
    def restarts(self):
        calls = self.state / "calls"
        return len(calls.read_text().split()) if calls.exists() else 0


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


@pytestmark_sh
def test_update_script_installs_new_version(rig):
    assert rig.run()["result"] == "up_to_date" and rig.restarts == 0
    rig.commit("v2")
    status = rig.run()
    assert status["result"] == "updated" and status["version"] == rig.head()
    assert rig.installed == "v2" and rig.restarts == 1
    assert (rig.app / ".venv" / "keep").exists()  # 파이썬 환경은 지우지 않는다
    assert (rig.app / "VERSION").read_text().split()[0] == rig.head()
    assert rig.run()["result"] == "up_to_date" and rig.restarts == 1


@pytestmark_sh
def test_update_script_waits_for_running_test(rig):
    rig.commit("v2")
    rig.hooks["test_running"] = "true"
    status = rig.run("--force")  # '지금 갱신'이어도 시험 중에는 하지 않는다
    assert status["result"] == "available" and "시험" in status["message"]
    assert status["available"] == rig.head()
    assert rig.installed == "v1" and rig.restarts == 0


@pytestmark_sh
def test_update_script_respects_auto_off(rig):
    rig.commit("v2")
    rig.hooks["auto_enabled"] = "false"
    assert rig.run()["result"] == "available" and rig.installed == "v1"
    assert rig.run("--force")["result"] == "updated" and rig.installed == "v2"


@pytestmark_sh
@pytest.mark.parametrize("broken", ["health_ok", "install_deps"])
def test_update_script_rolls_back(rig, broken):
    old = (rig.app / "VERSION").read_text()
    rig.commit("v2")
    rig.hooks[broken] = "false"
    status = rig.run()
    assert status["result"] == "rolled_back" and "이전 판" in status["message"]
    assert rig.installed == "v1" and (rig.app / "VERSION").read_text() == old
    assert rig.restarts >= 1  # 되돌린 뒤 다시 시작했다


@pytestmark_sh
def test_update_script_reports_unreachable_server(rig):
    (rig.tmp / "etc" / "update.conf").write_text(f"REPO={rig.tmp}/없는저장소\n")
    status = rig.run()
    assert status["result"] == "failed" and "연결" in status["message"]
    assert rig.installed == "v1"
