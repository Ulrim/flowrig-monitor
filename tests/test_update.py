"""자동 갱신: 판·결과 읽기, API, 그리고 deploy/update.sh를 가짜 저장소로 실제 실행."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flowrig.api import create_app
from flowrig.runtime import Runtime
from flowrig.storage import Storage
from flowrig.update import UpdateError, read_status, read_version, start_update

SCRIPT = Path(__file__).parent.parent / "deploy" / "update.sh"


def test_read_version_and_status(tmp_path):
    assert read_version(tmp_path) == {"commit": None, "installed_at": None, "tag": None}
    # 옛 파일: 두 칸(커밋, 설치 시각)
    (tmp_path / "VERSION").write_text("abc123 2026-12-25T10:00:00+09:00\n")
    assert read_version(tmp_path) == {
        "commit": "abc123",
        "installed_at": "2026-12-25T10:00:00+09:00",
        "tag": None,
    }
    # 새 파일: 세 칸째가 출시 판 이름. 출시 판이 아니면 '-'
    (tmp_path / "VERSION").write_text("abc123 2026-12-25T10:00:00+09:00 v1.2.3\n")
    assert read_version(tmp_path)["tag"] == "v1.2.3"
    (tmp_path / "VERSION").write_text("abc123 2026-12-25T10:00:00+09:00 -\n")
    assert read_version(tmp_path)["tag"] is None
    (tmp_path / "VERSION").write_text("abc123 2026-12-25T10:00:00+09:00 main\n")
    assert read_version(tmp_path)["tag"] is None  # 출시 판 이름 꼴이 아니면 믿지 않는다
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
LIB = SCRIPT.parent / "lib.sh"


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


class Rig:
    """가짜 저장소 + 가짜 설치 폴더. 장치에 손대는 부분은 hooks로 바꿔 끼운다.

    처음에는 옛 구조(설치 폴더가 링크가 아닌 진짜 폴더, VERSION 두 칸)로 v1이 설치돼 있다.
    """

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.repo, self.app, self.state = tmp / "repo", tmp / "app", tmp / "state"
        self.releases, self.work, self.etc = tmp / "releases", tmp / "work", tmp / "etc"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.commit("v1")
        shutil.copytree(self.repo, self.app, ignore=shutil.ignore_patterns(".git"))
        (self.app / ".venv").mkdir()
        (self.app / ".venv" / "keep").write_text("옛 환경")
        (self.app / "VERSION").write_text(f"{self.head()} 2026-12-01T00:00:00+09:00\n")
        self.etc.mkdir()
        (self.etc / "update.conf").write_text(f"REPO={self.repo}\n")
        self.extra_env: dict[str, str] = {}
        self.hooks = {
            "auto_enabled": "true",
            "test_running": "false",
            "install_deps": 'mkdir -p "$1/.venv" && echo deps >> "$STATE/calls"',
            "own_root": "true",
            "apply_system_files": 'echo "sysfiles:$1" >> "$STATE/calls"',
            "restart_service": 'echo restart >> "$STATE/calls"',
            "health_ok": "true",
        }

    def commit(self, text):
        (self.repo / "deploy").mkdir(exist_ok=True)
        (self.repo / "tools").mkdir(exist_ok=True)
        (self.repo / "deploy" / "keep.sh").write_text("#!/bin/sh\n")
        (self.repo / "app.txt").write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", text)

    def release(self, tag, text=None, annotated=True):
        """새 커밋을 만들고 태그를 단다(= 판을 출시한다)."""
        self.commit(text or tag)
        git(self.repo, "tag", *(["-a", "-m", tag] if annotated else []), tag)
        return self.head()

    def head(self):
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True
        )
        return out.stdout.strip()

    def command(self, *args):
        """(명령, 환경 변수)를 만든다."""
        hooks = self.tmp / "hooks.sh"
        hooks.write_text(
            "ALLOW_LOCAL_REPO=1\n"
            + "".join(f"{name}() {{ {body}; }}\n" for name, body in self.hooks.items())
        )
        env = {
            "PATH": os.environ["PATH"],
            "FLOWRIG_APP": str(self.app),
            "FLOWRIG_RELEASES": str(self.releases),
            "FLOWRIG_ETC": str(self.etc),
            "FLOWRIG_STATE": str(self.state),
            "FLOWRIG_UPDATE_WORK": str(self.work),
            "FLOWRIG_UPDATE_HOOKS": str(hooks),
            **self.extra_env,
        }
        return ["bash", str(SCRIPT), *args], env

    def exec(self, *args):
        cmd, env = self.command(*args)
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)

    def run(self, *args):
        done = self.exec(*args)
        assert done.returncode == 0, done.stderr
        return self.status()

    def status(self):
        return json.loads((self.state / "update_status.json").read_text())

    @property
    def installed(self):
        return (self.app / "app.txt").read_text()

    @property
    def calls(self):
        calls = self.state / "calls"
        return calls.read_text().split() if calls.exists() else []

    @property
    def restarts(self):
        return self.calls.count("restart")

    @property
    def release_dirs(self):
        return sorted(p.name for p in self.releases.iterdir() if p.is_dir())


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


@pytestmark_sh
def test_update_script_does_nothing_without_release_tag(rig):
    """태그가 하나도 없으면 브랜치에 새 커밋이 있어도 아무것도 바꾸지 않는다."""
    rig.commit("작업 중인 내용")
    status = rig.run()
    assert status["result"] == "up_to_date" and status["message"] == "출시된 판이 없습니다."
    assert rig.run("--force")["message"] == "출시된 판이 없습니다."
    assert rig.installed == "v1" and rig.calls == [] and not rig.app.is_symlink()


@pytestmark_sh
def test_update_script_installs_only_tagged_release(rig):
    """태그가 달린 판만 설치하고, 그 뒤 브랜치에 올라간 커밋은 설치하지 않는다."""
    rev = rig.release("v1.0.0", "출시 1.0.0")
    rig.commit("출시 뒤 작업 중인 내용")
    status = rig.run()
    assert status["result"] == "updated" and status["version"] == rev
    assert rig.installed == "출시 1.0.0" and rig.restarts == 1
    # 설치 폴더는 판 폴더를 가리키는 링크가 되고, 옛 폴더는 되돌릴 수 있게 판 폴더로 옮겨진다
    assert rig.app.is_symlink() and rig.app.resolve().parent == rig.releases
    assert len(rig.release_dirs) == 2 and any(n.startswith("legacy-") for n in rig.release_dirs)
    commit, installed_at, tag = (rig.app / "VERSION").read_text().split()
    assert (commit, tag) == (rev, "v1.0.0") and installed_at.startswith("20")
    assert f"sysfiles:{rig.app.resolve()}" in rig.calls
    assert not (rig.work / "pending").exists()
    # 바뀐 것이 없으면 다시 시작하지 않는다
    before = rig.calls
    assert rig.run()["result"] == "up_to_date" and rig.calls == before


@pytestmark_sh
def test_update_script_picks_highest_version(rig):
    """번호가 가장 높은 vX.Y.Z를 고른다(글자 순서가 아니라 수 크기). 시험판 태그는 건너뛴다."""
    rig.release("v1.2.0", annotated=False)
    best = rig.release("v1.10.0")
    rig.release("v1.9.9", annotated=False)
    rig.release("v2.0.0-rc1")
    rig.release("nightly")
    status = rig.run()
    assert status["result"] == "updated" and status["version"] == best
    assert rig.installed == "v1.10.0"
    assert (rig.app / "VERSION").read_text().split()[2] == "v1.10.0"
    # 높은 판의 태그가 저장소에서 사라져도 낮은 판으로 내리지 않는다
    git(rig.repo, "tag", "-d", "v1.10.0")
    assert rig.run()["result"] == "up_to_date" and rig.installed == "v1.10.0"
    # 다음 판이 나오면 올린다. 판 폴더는 지금 판과 바로 앞 판만 남긴다
    rig.release("v1.11.0")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.11.0"
    assert len(rig.release_dirs) == 2 and not any(n.startswith("legacy") for n in rig.release_dirs)


@pytestmark_sh
def test_update_script_waits_for_running_test(rig):
    rig.release("v1.0.0")
    rig.hooks["test_running"] = "true"
    status = rig.run("--force")  # '지금 갱신'이어도 시험 중에는 하지 않는다
    assert status["result"] == "available" and "시험" in status["message"]
    assert status["available"] == "v1.0.0"
    assert rig.installed == "v1" and rig.calls == []


@pytestmark_sh
def test_update_script_waits_for_pump(rig):
    """펌프가 꺼진 것이 확인되지 않으면 갱신하지 않는다. 받는 사이에 켜도 다시 보고 미룬다."""
    api = rig.tmp / "api.json"
    # 프로그램의 응답(curl)만 파일로 바꾸고 test_running은 실제 함수를 쓴다
    del rig.hooks["test_running"]
    rig.hooks["curl"] = f'cat "{api}"'
    python = (
        'mkdir -p "$1/.venv/bin" && '
        f'printf \'#!/bin/sh\\nexec "{sys.executable}" "$@"\\n\' > "$1/.venv/bin/python"'
        ' && chmod +x "$1/.venv/bin/python"'
    )
    subprocess.run(["bash", "-c", python, "x", str(rig.app)], check=True)
    running = '{"test": null, "pump": {"blocks_update": true}}'
    stopped = '{"test": null, "pump": {"blocks_update": false}}'
    rig.release("v1.0.0")
    api.write_text(running)
    status = rig.run("--force")
    assert status["result"] == "available" and "펌프를 끈 뒤에" in status["message"]
    assert rig.installed == "v1" and rig.calls == []
    # 구성 요소를 받는 동안 펌프를 켰다
    api.write_text(stopped)
    rig.hooks["install_deps"] = f"{python}; echo '{running}' > \"{api}\""
    status = rig.run()
    assert status["result"] == "available" and "펌프를 끈 뒤에" in status["message"]
    assert rig.installed == "v1" and rig.restarts == 0 and rig.release_dirs == []
    # 펌프가 꺼졌다
    api.write_text(stopped)
    rig.hooks["install_deps"] = python
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.0"
    # 되돌리기도 마찬가지다
    api.write_text(running)
    status = rig.run("--rollback")
    assert status["result"] == "failed" and "펌프를 끈 뒤에" in status["message"]
    assert rig.installed == "v1.0.0"


@pytestmark_sh
def test_update_script_respects_auto_off(rig):
    rig.release("v1.0.0")
    rig.hooks["auto_enabled"] = "false"
    status = rig.run()
    assert status["result"] == "available" and status["available"] == "v1.0.0"
    assert rig.installed == "v1"
    assert rig.run("--force")["result"] == "updated" and rig.installed == "v1.0.0"


@pytestmark_sh
def test_update_script_rolls_back_and_remembers_bad_release(rig):
    """응답하지 않는 판은 되돌리고, 자동으로는 다시 시도하지 않는다(다시 시작도 하지 않는다)."""
    old = (rig.app / "VERSION").read_text()
    rig.release("v1.0.0")
    rig.hooks["health_ok"] = "false"
    status = rig.run()
    assert status["result"] == "rolled_back" and "이전 판" in status["message"]
    assert rig.installed == "v1" and (rig.app / "VERSION").read_text() == old
    assert rig.restarts == 2  # 새 판으로 한 번, 되돌린 뒤 한 번
    assert len(rig.release_dirs) == 1  # 실패한 판 폴더는 지운다
    before = rig.calls
    for _ in range(3):
        status = rig.run()
        assert status["result"] == "failed" and status["available"] == "v1.0.0"
        assert "관리자" in status["message"]
    assert rig.calls == before and rig.installed == "v1"
    # '지금 갱신'은 다시 시도한다
    rig.hooks["health_ok"] = "true"
    assert rig.run("--force")["result"] == "updated" and rig.installed == "v1.0.0"
    assert not (rig.work / "failed").exists()


@pytestmark_sh
def test_update_script_bad_release_is_forgotten_when_newer_release_comes(rig):
    rig.release("v1.0.0")
    rig.hooks["health_ok"] = "false"
    assert rig.run()["result"] == "rolled_back"
    rig.hooks["health_ok"] = "true"
    rig.release("v1.0.1")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.1"


@pytestmark_sh
def test_update_script_dependency_failure_touches_nothing(rig):
    """구성 요소를 받지 못하면 쓰던 판·서비스를 건드리지 않고, 하루 뒤에야 다시 시도한다."""
    old = (rig.app / "VERSION").read_text()
    rig.release("v1.0.0")
    rig.hooks["install_deps"] = 'echo deps >> "$STATE/calls"; false'
    status = rig.run()
    assert status["result"] == "failed" and "그대로" in status["message"]
    assert rig.installed == "v1" and (rig.app / "VERSION").read_text() == old
    assert rig.restarts == 0 and not rig.app.is_symlink() and rig.release_dirs == []
    status = rig.run()
    assert status["result"] == "failed" and "하루" in status["message"]
    assert rig.calls == ["deps"]  # 다시 받지 않았다
    # 하루가 지나면 다시 시도한다
    rev, kind, at = (rig.work / "failed").read_text().split()
    (rig.work / "failed").write_text(f"{rev} {kind} {int(at) - 90000}\n")
    rig.hooks["install_deps"] = 'mkdir -p "$1/.venv"'
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.0"


@pytestmark_sh
def test_update_script_recovers_when_killed_while_staging(rig):
    """설치 준비 중에 강제 종료돼도 쓰던 판은 온전하고, 다음 실행이 치우고 다시 설치한다."""
    old = (rig.app / "VERSION").read_text()
    rev = rig.release("v1.0.0")
    rig.hooks["install_deps"] = "kill -9 $$"
    assert rig.exec().returncode in (-9, 137)
    assert rig.installed == "v1" and (rig.app / "VERSION").read_text() == old
    assert rig.status()["result"] == "running"  # 끊긴 흔적
    assert rig.release_dirs != []  # 만들다 만 폴더가 남아 있다
    rig.hooks["install_deps"] = 'mkdir -p "$1/.venv"'
    status = rig.run()
    assert status["result"] == "updated" and status["version"] == rev
    assert rig.installed == "v1.0.0" and rig.restarts == 1
    assert len(rig.release_dirs) == 2  # 지금 판 + 바로 앞 판(옛 폴더)만


@pytestmark_sh
@pytest.mark.parametrize("healthy", [True, False])
def test_update_script_finishes_update_interrupted_after_switch(rig, healthy):
    """링크를 바꾼 뒤 응답 확인 전에 끊겼으면, 다음 실행이 확인해서 마무리하거나 되돌린다."""
    rev = rig.release("v1.0.0")
    rig.hooks["health_ok"] = "kill -9 $$"
    assert rig.exec().returncode in (-9, 137)
    assert rig.installed == "v1.0.0" and (rig.work / "pending").exists()
    rig.hooks["health_ok"] = "true" if healthy else "false"
    before = rig.restarts
    status = rig.run()
    assert not (rig.work / "pending").exists()
    # 이미 새 판으로 떠 있으면 다시 시작하지 않고, 응답이 없을 때만 다시 시작해 본 뒤 되돌린다
    assert rig.restarts - before == (0 if healthy else 2)
    if healthy:
        assert status["result"] == "updated" and "마무리" in status["message"]
        assert status["version"] == rev and rig.installed == "v1.0.0"
        assert rig.run()["result"] == "up_to_date"
    else:
        assert status["result"] == "rolled_back" and rig.installed == "v1"
        assert rig.run()["result"] == "failed"  # 그 판은 자동으로 다시 시도하지 않는다
        assert rig.installed == "v1"


@pytestmark_sh
@pytest.mark.parametrize("stage", ["install_deps", "health_ok"])
def test_update_script_cleans_up_when_terminated(rig, stage):
    """시간 제한(systemd의 종료 신호)으로 끊기면 쓰던 판을 지키고 결과를 남긴 뒤 끝낸다."""
    old = (rig.app / "VERSION").read_text()
    rig.release("v1.0.0")
    marker = rig.tmp / "reached"
    # health_ok의 첫 인자는 폴더가 아니라 커밋이다. 환경 폴더는 설치 단계에서만 만든다.
    make_env = 'mkdir -p "$1/.venv"; ' if stage == "install_deps" else ""
    rig.hooks[stage] = f'{make_env}touch "{marker}"; sleep 30'
    cmd, env = rig.command()
    proc = subprocess.Popen(
        cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
    )
    try:
        for _ in range(200):
            if marker.exists():
                break
            time.sleep(0.05)
        assert marker.exists()
        os.killpg(proc.pid, signal.SIGTERM)  # systemd처럼 자식까지 함께 끝낸다
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
    status = rig.status()
    assert rig.installed == "v1" and (rig.app / "VERSION").read_text() == old
    assert not (rig.work / "pending").exists()
    if stage == "install_deps":
        # 바꾸기 전: 아무것도 건드리지 않았다
        assert status["result"] == "failed" and "끊겼" in status["message"]
        assert rig.restarts == 0 and rig.release_dirs == []
    else:
        # 바꾼 뒤: 이전 판으로 되돌렸다
        assert status["result"] == "rolled_back" and rig.restarts == 2


@pytestmark_sh
def test_update_script_rolls_back_on_request(rig):
    """--rollback으로 바로 앞 판으로 되돌릴 수 있고, 자동 갱신이 곧바로 다시 깔지 않는다."""
    rig.release("v1.0.0")
    assert rig.run()["result"] == "updated"
    rig.release("v1.0.1")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.1"
    status = rig.run("--rollback")
    assert status["result"] == "rolled_back" and rig.installed == "v1.0.0"
    assert rig.run()["result"] == "failed" and rig.installed == "v1.0.0"
    assert rig.run("--force")["result"] == "updated" and rig.installed == "v1.0.1"


# --- 태그 없이 설치한 판(시험판) ----------------------------------------------------


def untagged(rig, number: str | None = "1.0.0", rev: str | None = None):
    """지금 저장소의 내용이 태그 없이 설치돼 있는 것으로 만든다."""
    if number:
        code = rig.app / "src" / "flowrig" / "__init__.py"
        code.parent.mkdir(parents=True, exist_ok=True)
        code.write_text(f'"""판 번호."""\n\n__version__ = "{number}"\n')
    (rig.app / "app.txt").write_text("시험판")
    (rig.app / "VERSION").write_text(f"{rev or rig.head()} 2026-12-20T00:00:00+09:00 -\n")


def commit_at(rig, monkeypatch, day: str, tag: str | None = None):
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{day}T12:00:00+0900")
    rig.release(tag) if tag else rig.commit(f"작업 {day}")


def stays(rig, *words):
    """자동으로도 '지금 갱신'으로도 바꾸지 않고, 까닭을 그대로 말한다."""
    for args in ((), ("--force",)):
        status = rig.run(*args)
        assert all(w in status["message"] for w in words), status
        assert "인터넷" not in status["message"] and status["available"] == ""
    assert rig.installed == "시험판" and rig.calls == []
    assert not rig.app.is_symlink() and rig.release_dirs == []
    assert not (rig.work / "history.git").exists()
    return status["result"]


@pytest.fixture(params=["path", "url"])
def remote_rig(rig, request):
    """저장소를 폴더로, 그리고 GitHub처럼 '커밋만 받기'를 지원하는 주소로 읽는다."""
    if request.param == "url":
        git(rig.repo, "config", "uploadpack.allowFilter", "true")
        (rig.etc / "update.conf").write_text(f"REPO=file://{rig.repo}\n")
    return rig


@pytestmark_sh
def test_untagged_build_does_not_go_back_to_the_release_it_came_from(remote_rig):
    """출시 뒤의 커밋을 설치했는데 판 번호가 같아도, 앞서 나온 출시 판으로 내리지 않는다."""
    rig = remote_rig
    rig.release("v1.0.0")
    rig.commit("출시 뒤 더한 기능")
    untagged(rig, "1.0.0")
    assert stays(rig, "v1.0.0", "새 판이라 바꾸지 않았습니다") == "up_to_date"
    # 자동 갱신이 꺼져 있어도 '새 판이 있다'고 하지 않는다
    rig.hooks["auto_enabled"] = "false"
    assert rig.run()["result"] == "up_to_date"
    rig.hooks["auto_enabled"] = "true"
    # 다음 판이 나오면 그 판으로 간다
    rig.release("v1.0.1")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.1"


@pytestmark_sh
@pytest.mark.parametrize("number", ["1.0.0", None])
def test_untagged_build_moves_to_later_release_of_the_same_number(remote_rig, number):
    """같은 번호로 나중에 출시한 판에는 올라간다(판 번호를 읽지 못해도 커밋 순서로 안다)."""
    rig = remote_rig
    untagged(rig, number)
    rig.commit("출시 준비")
    rig.release("v1.0.0")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.0"


@pytestmark_sh
def test_untagged_build_stays_when_its_own_commit_is_tagged(rig):
    """쓰던 커밋에 그대로 태그를 달면 다시 설치하지 않는다(같은 내용이다)."""
    untagged(rig, "1.0.0")
    git(rig.repo, "tag", "v1.0.0")
    assert rig.run()["message"] == "최신 판입니다." and rig.installed == "시험판"
    assert rig.calls == []


@pytestmark_sh
def test_untagged_build_compares_version_numbers_first(rig):
    """번호가 다르면 번호로 정한다: 낮은 판으로 내리지 않고(1.10 > 1.9) 높은 판에는 올라간다."""
    untagged(rig, "1.10.0", rev="f" * 40)  # 저장소에 없는 커밋이어도 번호로 안다
    rig.release("v1.9.0")
    assert stays(rig, "v1.10.0", "v1.9.0", "새 판이라") == "up_to_date"
    rig.release("v1.11.0")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.11.0"


@pytestmark_sh
@pytest.mark.parametrize("released_on, moves", [("2026-12-22", True), ("2026-12-18", False)])
def test_untagged_build_from_another_branch(remote_rig, monkeypatch, released_on, moves):
    """출시 판과 갈라진 가지에서 만든 판은 커밋한 때로 견준다."""
    rig = remote_rig
    git(rig.repo, "switch", "-q", "-c", "work")
    commit_at(rig, monkeypatch, "2026-12-20")
    untagged(rig, "1.0.0")
    git(rig.repo, "switch", "-q", "main")
    commit_at(rig, monkeypatch, released_on, "v1.0.0")
    if moves:
        assert rig.run()["result"] == "updated" and rig.installed == "v1.0.0"
    else:
        assert stays(rig, "새 판이라") == "up_to_date"


@pytestmark_sh
@pytest.mark.parametrize("rev", ["f" * 40, "unknown"])
def test_untagged_build_not_in_the_repository(rig, monkeypatch, rev):
    """저장소에 없는 판: 설치한 뒤에 나온 판에만 올라가고, 아니면 알 수 없다고 하고 그대로 둔다."""
    untagged(rig, "1.0.0", rev=rev)  # 12월 20일에 설치
    commit_at(rig, monkeypatch, "2026-12-18", "v1.0.0")
    assert stays(rig, "알 수 없어 바꾸지 않았습니다", "관리자") == "failed"
    git(rig.repo, "tag", "-d", "v1.0.0")
    commit_at(rig, monkeypatch, "2026-12-21")
    commit_at(rig, monkeypatch, "2026-12-22", "v1.0.0")
    assert rig.run()["result"] == "updated" and rig.installed == "v1.0.0"


@pytestmark_sh
def test_untagged_build_reports_network_failure_while_comparing(rig):
    """견줄 커밋 목록을 받다가 끊기면 인터넷 문제라고 하고 아무것도 바꾸지 않는다."""
    untagged(rig, "1.0.0")
    rig.release("v1.0.0")
    stub = rig.tmp / "bin" / "git"
    stub.parent.mkdir()
    real = shutil.which("git")
    stub.write_text(f'#!/bin/sh\ncase " $* " in *" --bare "*) exit 128;; esac\nexec {real} "$@"\n')
    stub.chmod(0o755)
    rig.extra_env["PATH"] = f"{stub.parent}:{os.environ['PATH']}"
    status = rig.run()
    assert status["result"] == "failed" and "연결" in status["message"]
    assert rig.installed == "시험판" and rig.calls == []


@pytestmark_sh
def test_update_script_reports_unreachable_server(rig):
    (rig.etc / "update.conf").write_text(f"REPO={rig.tmp}/없는저장소\n")
    status = rig.run()
    assert status["result"] == "failed" and "연결" in status["message"]
    assert rig.installed == "v1"


@pytestmark_sh
def test_update_script_refuses_unsigned_release_when_key_installed(rig):
    """공개키 파일이 있으면 서명이 확인되지 않는 판은 설치하지 않는다."""
    rig.release("v1.0.0")
    (rig.etc / "release.pub").write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ000000000000000000000000000000000000000000 release\n"
    )
    status = rig.run("--force")
    assert status["result"] == "failed" and "서명" in status["message"]
    assert rig.installed == "v1" and rig.calls == []


@pytestmark_sh
def test_update_script_status_file_does_not_follow_symlinks(rig):
    """데이터 폴더에 놓인 링크를 따라가 다른 파일을 덮어쓰지 않는다."""
    victim = rig.tmp / "victim"
    victim.write_text("건드리면 안 되는 파일")
    rig.state.mkdir()
    (rig.state / "update_status.json").symlink_to(victim)
    (rig.state / "update_status.json.tmp").symlink_to(victim)
    assert rig.run()["result"] == "up_to_date"
    assert victim.read_text() == "건드리면 안 되는 파일"
    assert not (rig.state / "update_status.json").is_symlink()
    assert (rig.state / "update_status.json").stat().st_mode & 0o777 == 0o644


def run_lib(script: str, *args: str, env: dict | None = None):
    """lib.sh의 함수를 직접 부른다."""
    return subprocess.run(
        ["bash", "-c", f'. "{LIB}"; {script}', "lib", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": os.environ["PATH"], **(env or {})},
    )


@pytestmark_sh
def test_lib_trusted_file(tmp_path):
    """root가 실행하는 스크립트는 남이 고칠 수 있는 파일·링크를 믿지 않는다."""
    good, loose, link = tmp_path / "good", tmp_path / "loose", tmp_path / "link"
    good.write_text("REPO=x\n")
    good.chmod(0o644)
    loose.write_text("REPO=x\n")
    loose.chmod(0o664)
    link.symlink_to(good)
    assert run_lib('trusted_file "$1"', str(good)).returncode == 0
    assert run_lib('trusted_file "$1"', str(loose)).returncode != 0
    assert run_lib('trusted_file "$1"', str(link)).returncode != 0
    assert run_lib('trusted_file "$1"', str(tmp_path / "없음")).returncode != 0


@pytestmark_sh
def test_lib_version_helpers(tmp_path):
    (tmp_path / "VERSION").write_text("abc 2026-12-25T10:00:00+09:00\n")  # 옛 두 칸 파일
    env = {"APP": str(tmp_path)}
    assert run_lib("current_version; current_tag", env=env).stdout.split() == ["abc"]
    done = run_lib('write_version "$APP" def v1.2.3; current_version; current_tag', env=env)
    assert done.stdout.split() == ["def", "v1.2.3"]
    assert len((tmp_path / "VERSION").read_text().split()) == 3
    assert run_lib("version_newer v1.10.0 v1.9.0").returncode == 0
    assert run_lib("version_newer v1.9.0 v1.10.0").returncode != 0
    assert run_lib("version_newer v1.0.0 v1.0.0").returncode != 0
    # 프로그램에 적힌 판 번호: 지금 저장소의 것도 읽힌다. 파일이 없으면 빈 값
    from flowrig import __version__

    root = str(Path(__file__).parent.parent)
    assert run_lib('program_version "$1"', root).stdout.split() == [f"v{__version__}"]
    done = run_lib('program_version "$1"', str(tmp_path))
    assert done.stdout == "" and done.returncode == 0


@pytestmark_sh
def test_lib_install_deps_reuses_environment_when_dependencies_unchanged(tmp_path):
    """꾸러미 구성이 같으면 지금 환경을 베껴 쓰고(인터넷 불필요), 달라지면 새로 받는다."""
    root = Path(__file__).parent.parent
    site = subprocess.run(
        [sys.executable, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    releases = tmp_path / "releases"
    for name in ("a", "b", "c"):
        rel = releases / name
        (rel / "deploy").mkdir(parents=True)
        shutil.copy(root / "pyproject.toml", rel)
        shutil.copy(root / "deploy" / "constraints.txt", rel / "deploy")
        shutil.copytree(
            root / "src", rel / "src", ignore=shutil.ignore_patterns("__pycache__", "static")
        )
        (rel / "src" / "flowrig" / "marker.py").write_text(f"NAME = {name!r}\n")
    with (releases / "c" / "deploy" / "constraints.txt").open("a") as f:
        f.write("some-new-package==1.0\n")
    # 꾸러미 받기(PyPI)만 흉내 낸다: 시험용 환경의 꾸러미 폴더를 걸어 준다
    script = (
        f'make_venv() {{ "{sys.executable}" -m venv --without-pip "$1"; }}\n'
        'pip_install() { echo pip >> "$WORK/calls"; [ -z "${NO_NET:-}" ] || return 1; '
        'echo "$SITE" > "$("$1/.venv/bin/python" -c '
        '\'import sysconfig; print(sysconfig.get_paths()["purelib"])\')/deps.pth"; }\n'
        'install_deps "$1" "${2:-}"'
    )
    env = {"WORK": str(tmp_path), "SITE": site}
    a, b, c = (str(releases / n) for n in "abc")

    def marker(rel):
        out = subprocess.run(
            [f"{rel}/.venv/bin/python", "-c", "from flowrig import marker; print(marker.NAME)"],
            capture_output=True,
            text=True,
            cwd="/",
        )
        return out.stdout.strip()

    done = run_lib(script, a, env=env)
    assert done.returncode == 0, done.stderr + done.stdout
    assert marker(a) == "a" and (tmp_path / "calls").read_text().split() == ["pip"]
    # 같은 구성: 인터넷이 없어도 된다. 프로그램은 새 판 폴더의 것을 읽는다
    done = run_lib(script, b, a, env={**env, "NO_NET": "1"})
    assert done.returncode == 0, done.stderr + done.stdout
    assert marker(b) == "b" and marker(a) == "a"
    assert (tmp_path / "calls").read_text().split() == ["pip"]
    # 구성이 달라졌다: 새로 받아야 하고, 받지 못하면 실패로 끝난다(완성 표시를 남기지 않는다)
    done = run_lib(script, c, b, env={**env, "NO_NET": "1"})
    assert done.returncode != 0
    assert (tmp_path / "calls").read_text().split() == ["pip", "pip"]
    assert not (releases / "c" / ".venv" / ".flowrig-deps").exists()


def test_constraints_pin_every_runtime_dependency():
    """deploy/constraints.txt가 pyproject의 실행용 꾸러미를 모두 정확한 판으로 고정한다."""
    import re
    import tomllib

    root = Path(__file__).parent.parent
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    def norm(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    pins = {}
    for line in (root / "deploy" / "constraints.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line:
            name, _, version = line.partition("==")
            assert version, f"정확한 판(==)으로 적어야 한다: {line}"
            pins[norm(name)] = version
    for dep in project["dependencies"]:
        name = norm(re.match(r"[A-Za-z0-9_.-]+", dep).group(0))
        assert name in pins, f"{name} 고정 판이 없다"
    # 풀려 들어오는 꾸러미도 빠짐없이 고정돼 있어야 한다
    for name in ("starlette", "pydantic-core", "pyserial", "anyio", "h11", "click"):
        assert name in pins
    # 프로그램 판 번호는 한 곳(pyproject)과 __init__이 같아야 한다
    from flowrig import __version__

    assert project["version"] == __version__
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
