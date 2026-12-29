"""설치·제거·진단·전체화면 스크립트(deploy/*.sh)를 가짜 루트 폴더에서 실제로 돌려 본다.

장치에 손대는 명령(systemctl, apt-get, raspi-config 등)은 PATH 앞에 둔 가짜 명령이 대신 받고,
root 확인·소유자 바꾸기·꾸러미 받기는 hooks 파일로 바꿔 끼운다.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

import pytest

from flowrig.config import load_config

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "deploy"
SCRIPTS = sorted(DEPLOY.glob("*.sh"))

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("git", "rsync", "flock", "bash")), reason="git·rsync 필요"
)

STUBBED = (
    "systemctl apt-get raspi-config usermod timedatectl udevadm journalctl hostname "
    "locale-gen update-locale chromium"
).split()


def site_packages() -> str:
    out = subprocess.run(
        [sys.executable, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def make_stubs(directory: Path, log: Path, names=STUBBED) -> Path:
    """부르면 기록만 남기는 가짜 명령들."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        stub = directory / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n')
        stub.chmod(0o755)
    return directory


class FakePi:
    """가짜 루트 폴더에 install.sh를 돌린다."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.root = tmp / "root"
        self.root.mkdir()
        self.log = tmp / "calls.log"
        self.stubs = make_stubs(tmp / "bin", self.log)
        self.app = self.root / "opt/flowrig"
        self.etc = self.root / "etc/flowrig"
        self.home = self.root / "home/tester"
        self.hooks = {
            "need_root": "true",
            "detect_user": "RUN_USER=tester; RUN_GROUP=tester; RUN_HOME=/home/tester",
            "chown_to": 'echo "chown $*" >> "$CALLS"',
            "own_root": "true",
            "test_running": "false",
            "wait_for_program": "true",
            # 꾸러미 받기(PyPI)만 흉내 낸다: 시험용 환경의 꾸러미 폴더를 걸어 준다
            "make_venv": f'"{sys.executable}" -m venv --without-pip "$1"',
            "pip_install": 'echo "pip" >> "$CALLS"; echo "$SITE" > "$("$1/.venv/bin/python" -c '
            '\'import sysconfig; print(sysconfig.get_paths()["purelib"])\')/deps.pth"',
        }

    def run(self, *args, env=None, script=None):
        hooks = self.tmp / "install-hooks.sh"
        hooks.write_text("".join(f"{n}() {{ {b}; }}\n" for n, b in self.hooks.items()))
        full_env = {
            "PATH": f"{self.stubs}:{os.environ['PATH']}",
            "FLOWRIG_SYSROOT": str(self.root),
            "FLOWRIG_INSTALL_HOOKS": str(hooks),
            "CALLS": str(self.log),
            "SITE": site_packages(),
            "LANG": "C.UTF-8",
            **(env or {}),
        }
        return subprocess.run(
            ["bash", str(script or DEPLOY / "install.sh"), *args],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=180,
        )

    @property
    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def version(self) -> list[str]:
        return (self.app / "VERSION").read_text().split()


@pytest.fixture
def pi(tmp_path):
    return FakePi(tmp_path)


def test_install_creates_working_layout_and_config(pi):
    """처음 설치: 판 폴더 + 링크, 장치용 설정, 서비스·권한 파일, 끝의 결과 요약."""
    done = pi.run()
    assert done.returncode == 0, done.stdout + done.stderr
    # 판 폴더와 링크, VERSION 세 칸
    assert pi.app.is_symlink() and pi.app.resolve().parent == pi.root / "opt/flowrig-releases"
    commit, installed_at, tag = pi.version()
    assert len(commit) >= 7 and installed_at.startswith("20") and (tag == "-" or tag[0] == "v")
    assert not (pi.app / ".git").exists() and not (pi.app / "node_modules").exists()
    # 새 판의 파이썬이 그 판 폴더의 프로그램을 읽는다
    where = subprocess.run(
        [str(pi.app / ".venv/bin/python"), "-c", "import flowrig; print(flowrig.__file__)"],
        capture_output=True,
        text=True,
        cwd="/",
    ).stdout.strip()
    assert where.startswith(str(pi.app.resolve() / "src"))
    # 설정: 실제 장비 모드, 데이터 폴더, 다른 기기 접속 허용, 외부 저장은 기본 켬이고 분명히 알린다
    cfg = load_config(pi.etc / "config.yaml")
    assert cfg.mode == "real" and str(cfg.data_dir) == "/var/lib/flowrig"
    assert cfg.server.lan_access is True and cfg.cloud.enabled is True
    assert "외부 저장: 켬" in done.stdout and "--cloud=off" in done.stdout
    assert (pi.etc / "update.conf").read_text().startswith("REPO=https://")
    assert (pi.etc / "kiosk.conf").exists()
    assert (pi.etc.stat().st_mode & 0o7777) == 0o1775  # 남의(root) 파일을 지우지 못하는 폴더
    assert "chown root:root " + str(pi.etc / "update.conf") in pi.calls
    # 서비스·권한 파일
    unit = (pi.root / "etc/systemd/system/flowrig.service").read_text()
    assert "User=tester" in unit and "@USER@" not in unit and "NoNewPrivileges=yes" in unit
    for name in ("flowrig-update.service", "flowrig-update-now.service", "flowrig-update.timer"):
        assert (pi.root / "etc/systemd/system" / name).exists()
    assert (pi.root / "etc/udev/rules.d/90-flowrig-backlight.rules").exists()
    policy = json.loads((pi.root / "etc/chromium/policies/managed/flowrig.json").read_text())
    assert policy["DownloadRestrictions"] == 3 and policy["PromptForDownloadLocation"] is False
    # 전체화면 자동 실행, USB를 꽂아도 창이 뜨지 않게
    assert (pi.home / ".config/autostart/flowrig-kiosk.desktop").exists()
    pcmanfm = (pi.home / ".config/pcmanfm/LXDE-pi/pcmanfm.conf").read_text()
    assert "autorun=0" in pcmanfm and "mount_removable=1" in pcmanfm
    # 장치 명령
    assert "systemctl restart flowrig.service" in pi.calls
    assert "systemctl enable --now flowrig-update.timer" in pi.calls
    assert "usermod -aG dialout,video tester" in pi.calls
    # 결과 요약
    assert "설치 결과" in done.stdout and " ✔ 8/8" in done.stdout and "✘ 8/8" not in done.stdout
    assert "설치 완료: 프로그램이 응답합니다." in done.stdout


def test_new_config_has_no_pump_block_so_older_versions_can_read_it(pi):
    """새 설정 파일에 펌프 묶음을 적지 않는다: 펌프를 모르는 옛 판은 그것이 있으면 뜨지 않는다."""
    import yaml

    from flowrig.config import PumpConfig

    done = pi.run("--cloud=off")
    assert done.returncode == 0, done.stdout + done.stderr
    text = (pi.etc / "config.yaml").read_text(encoding="utf-8")
    made = yaml.safe_load(text)
    example = yaml.safe_load((ROOT / "config/config.example.yaml").read_text(encoding="utf-8"))
    # 1.0.0(펌프가 없던 판)이 아는 묶음뿐이다
    known = "mode sample_interval_s data_dir serial modbus_ai channels temperature display alarms"
    known += " retention server cloud update security sim"
    assert set(made) == set(known.split()) == set(example) - {"pump"}
    # 앞뒤의 묶음은 그대로다. 펌프는 예시에 적힌 값과 같은 기본값으로 돈다
    assert made["update"] == example["update"] and made["sim"] == example["sim"]
    assert made["cloud"] == example["cloud"]
    cfg = load_config(pi.etc / "config.yaml")
    assert cfg.pump == PumpConfig(**example["pump"]) and cfg.pump.enabled is False
    # 어디서 바꾸는지와 항목을 볼 곳을 알려 준다
    assert "펌프 연결" in text and "/opt/flowrig/config/config.example.yaml" in text
    assert (pi.app / "config/config.example.yaml").is_file()


def test_install_cloud_choice_and_rerun_keeps_config(pi):
    """외부 저장을 끄고 설치할 수 있고, 다시 실행해도 기존 설정을 건드리지 않는다."""
    done = pi.run("--cloud=off")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "외부 저장: 끔" in done.stdout
    assert load_config(pi.etc / "config.yaml").cloud.enabled is False
    first = pi.app.resolve()
    assert pi.calls.count("pip") == 1
    # 운영 중 고친 설정
    config = pi.etc / "config.yaml"
    config.write_text(config.read_text().replace("port: 8080", "port: 8111"))
    (pi.etc / "update.conf").write_text("REPO=https://example.com/custom.git\n")
    (pi.etc / "update.conf").chmod(0o644)
    done = pi.run()  # 기본(켬)으로 다시 실행해도 기존 설정은 그대로다
    assert done.returncode == 0, done.stdout + done.stderr
    cfg = load_config(config)
    assert cfg.server.port == 8111 and cfg.cloud.enabled is False
    assert "기존 설정을 그대로 둡니다" in done.stdout and "외부 저장: 꺼짐" in done.stdout
    assert (pi.etc / "update.conf").read_text() == "REPO=https://example.com/custom.git\n"
    # 새 판 폴더로 바뀌고, 꾸러미 구성이 같으므로 다시 받지 않는다. 폴더는 둘만 남는다
    second = pi.app.resolve()
    assert second != first and first.exists()
    assert pi.calls.count("pip") == 1 and "인터넷 불필요" in done.stdout
    done = pi.run()
    assert done.returncode == 0
    dirs = [p for p in (pi.root / "opt/flowrig-releases").iterdir() if p.is_dir()]
    assert len(dirs) == 2 and not first.exists()


def test_install_rerun_from_installed_folder_keeps_version(pi):
    """설치된 폴더(/opt/flowrig)의 install.sh를 다시 돌려도 판 정보를 잃지 않는다."""
    assert pi.run().returncode == 0
    commit, _, tag = pi.version()
    first = pi.app.resolve()
    done = pi.run(script=pi.app / "deploy/install.sh")
    assert done.returncode == 0, done.stdout + done.stderr
    assert pi.app.resolve() != first and pi.version()[0] == commit and pi.version()[2] == tag


def test_new_release_dir_never_reuses_existing_folder(tmp_path):
    """같은 초에 두 번 만들어도 이미 있는 판 폴더와 겹치지 않는다."""
    script = (
        'RELEASES="$1"; a=$(new_release_dir v1.0.0 abcdef); mkdir -p "$a"; '
        'new_release_dir v1.0.0 abcdef; echo "$a"'
    )
    for _ in range(3):
        b, a = run_lib(script, str(tmp_path)).stdout.split()
        assert a != b and not Path(b).exists() and b.startswith(a[:-2])


def test_install_refuses_while_test_is_running(pi):
    """시험 중에는 설치(서비스 다시 시작)를 하지 않는다. FLOWRIG_FORCE=1이면 하고 경고를 남긴다."""
    assert pi.run().returncode == 0
    before, calls = pi.app.resolve(), len(pi.calls)
    pi.hooks["test_running"] = "true"
    done = pi.run()
    assert done.returncode != 0 and "시험이 진행 중입니다" in done.stderr
    assert pi.app.resolve() == before and len(pi.calls) == calls
    assert "✘ 준비" in done.stdout
    done = pi.run(env={"FLOWRIG_FORCE": "1"})
    assert done.returncode == 0 and pi.app.resolve() != before
    assert "확인이 필요한 항목" in done.stdout and "중단됨" in done.stdout


def test_install_failure_keeps_previous_version_and_says_where(pi):
    """도중에 실패하면 쓰던 판은 그대로이고, 어느 단계에서 멈췄는지 알려 준다."""
    assert pi.run().returncode == 0
    before = pi.app.resolve()
    restarts = pi.calls.count("systemctl restart flowrig.service")
    pi.hooks["install_deps"] = "echo 꾸러미를 받지 못했다 >&2; return 1"
    done = pi.run()
    assert done.returncode != 0
    assert " ✘ 2/8" in done.stdout and "쓰던 판과 설정은 그대로입니다" in done.stdout
    assert pi.app.resolve() == before
    assert pi.calls.count("systemctl restart flowrig.service") == restarts
    dirs = [p for p in (pi.root / "opt/flowrig-releases").iterdir() if p.is_dir()]
    assert dirs == [before]  # 만들다 만 폴더를 남기지 않는다


def test_install_reports_program_not_responding(pi):
    pi.hooks["wait_for_program"] = "false"
    done = pi.run()
    assert done.returncode == 0
    assert " ✘ 프로그램이 60초 안에 응답하지 않았습니다" in done.stdout
    assert "설치는 끝났지만" in done.stdout
    assert any(c.startswith("journalctl -u flowrig") for c in pi.calls)


def test_install_from_untagged_source_is_not_reported_as_a_problem(pi):
    """출시 태그가 없는 판은 알리기만 한다. 그대로 써도 되므로 ✘나 '확인이 필요한 항목'이 아니다."""
    src = pi.tmp / "src"
    shutil.copytree(
        ROOT, src, ignore=shutil.ignore_patterns(".git", ".venv", "node_modules", "data", "VERSION")
    )
    done = pi.run("--cloud=off", script=src / "deploy/install.sh")
    assert done.returncode == 0, done.stdout + done.stderr
    assert pi.version()[2] == "-"
    line = next(x for x in done.stdout.splitlines() if "출시 태그(vX.Y.Z)가 없는 판" in x)
    assert line.startswith(" · ") and "그대로 써도 됩니다" in line


def test_install_migrates_old_layout(pi):
    """옛 구조(/opt/flowrig가 진짜 폴더)에서 다시 설치하면 링크 구조로 옮긴다."""
    pi.app.mkdir(parents=True)
    (pi.app / "old.txt").write_text("옛 판")
    (pi.app / "VERSION").write_text("abc 2026-12-01T00:00:00+09:00\n")
    done = pi.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert pi.app.is_symlink() and not (pi.app / "old.txt").exists()
    assert len(pi.version()) == 3


def run_system_files(root: Path, stubs: Path, user="tester"):
    return subprocess.run(
        ["bash", str(DEPLOY / "system-files.sh"), str(ROOT), user],
        env={"PATH": f"{stubs}:{os.environ['PATH']}", "FLOWRIG_SYSROOT": str(root)},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_system_files_grant_only_needed_actions(tmp_path):
    """권한 규칙은 필요한 동작만 나열하고, 내용이 같으면 다시 쓰지 않는다."""
    log = tmp_path / "calls.log"
    stubs = make_stubs(tmp_path / "bin", log, ("systemctl", "udevadm"))
    root = tmp_path / "root"
    old = root / "etc/polkit-1/rules.d/50-flowrig-network.rules"
    old.parent.mkdir(parents=True)
    old.write_text("옛 규칙: NetworkManager 전체 허용")
    assert run_system_files(root, stubs).returncode == 0
    rules = (root / "etc/polkit-1/rules.d/50-flowrig.rules").read_text()
    assert not old.exists()
    assert 'subject.user != "tester"' in rules
    assert 'indexOf("org.freedesktop.NetworkManager.")' not in rules  # 전체 허용이 아니다
    for action in (
        "org.freedesktop.NetworkManager.wifi.scan",
        "org.freedesktop.NetworkManager.network-control",
        "org.freedesktop.login1.power-off",
        "org.freedesktop.login1.reboot",
        "org.freedesktop.timedate1.set-time",
        "org.freedesktop.timedate1.set-ntp",
        "flowrig-update-now.service",
    ):
        assert action in rules
    udev = (root / "etc/udev/rules.d/90-flowrig-backlight.rules").read_text()
    assert 'SUBSYSTEM=="backlight"' in udev and "brightness" in udev
    journal = (root / "etc/systemd/journald.conf.d/flowrig.conf").read_text()
    assert "[Journal]" in journal and "SystemMaxUse=200M" in journal  # 기록이 SD 카드를 채우지 않게
    calls = log.read_text().splitlines()
    assert calls.count("systemctl daemon-reload") == 1
    # 다시 돌려도 바뀐 것이 없으면 systemd를 다시 읽히지 않는다
    assert run_system_files(root, stubs).returncode == 0
    assert log.read_text().splitlines().count("systemctl daemon-reload") == 1
    # 이상한 사용자 이름은 거부한다(규칙 파일에 그대로 들어가기 때문)
    assert run_system_files(root, stubs, user='x"; evil').returncode != 0


def test_service_unit_keeps_devices_reachable():
    """통신 포트·USB 쓰기를 깨뜨리는 격리 설정이 켜져 있지 않다."""
    active = [
        line.strip()
        for line in (DEPLOY / "flowrig.service").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    for forbidden in ("PrivateDevices=", "ProtectClock=", "DeviceAllow=", "ProtectSystem="):
        assert not any(line.startswith(forbidden) for line in active), forbidden
    assert "NoNewPrivileges=yes" in active
    assert "SupplementaryGroups=dialout video" in active
    for name in ("flowrig-update.service", "flowrig-update-now.service"):
        text = (DEPLOY / name).read_text(encoding="utf-8")
        assert "TimeoutStartSec=" in text and "Wants=network-online.target" in text


def run_lib(script: str, *args: str):
    return subprocess.run(
        ["bash", "-c", f'. "{DEPLOY / "lib.sh"}"; {script}', "lib", *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_set_ini_changes_only_the_key(tmp_path):
    conf = tmp_path / "pcmanfm.conf"
    conf.write_text(
        "[config]\nbm_open_method=0\n\n[volume]\nmount_on_startup=1\nautorun=1\n\n[ui]\nx=1\n"
    )
    assert run_lib('set_ini "$1" volume autorun 0', str(conf)).returncode == 0
    assert conf.read_text() == (
        "[config]\nbm_open_method=0\n\n[volume]\nmount_on_startup=1\nautorun=0\n\n[ui]\nx=1\n"
    )
    assert run_lib('set_ini "$1" volume mount_removable 1', str(conf)).returncode == 0
    text = conf.read_text()
    assert "mount_removable=1" in text.split("[volume]")[1].split("[ui]")[0]
    empty = tmp_path / "new.conf"
    assert run_lib('set_ini "$1" volume autorun 0', str(empty)).returncode == 0
    assert empty.read_text() == "[volume]\nautorun=0\n"


# --- 전체화면(kiosk.sh) -----------------------------------------------------------

WLR_LANDSCAPE = """DSI-1 "(null) (null) (DSI-1)"
  Enabled: yes
  Modes:
    800x480 px, 60.029999 Hz (preferred, current)
  Transform: normal
"""
WLR_PORTRAIT = WLR_LANDSCAPE.replace("800x480", "720x1280")


@pytest.mark.parametrize(("randr", "expected"), [(WLR_LANDSCAPE, "normal"), (WLR_PORTRAIT, "90")])
def test_kiosk_rotates_portrait_screen_and_opens_wait_page(tmp_path, randr, expected):
    """세로형 화면만 돌리고, 대기 화면을 먼저 연다(주소는 설정의 포트로 정한다)."""
    log = tmp_path / "calls.log"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (tmp_path / "randr.txt").write_text(randr)
    (stubs / "wlr-randr").write_text(
        f'#!/bin/sh\n[ $# -eq 0 ] && cat "{tmp_path}/randr.txt" || echo "wlr-randr $*" >> "{log}"\n'
    )
    (stubs / "chromium").write_text(f'#!/bin/sh\necho "chromium $*" >> "{log}"\n')
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    app, etc = tmp_path / "app", tmp_path / "etc"
    (app / "deploy").mkdir(parents=True)
    shutil.copy(DEPLOY / "wait.html", app / "deploy")
    (app / ".venv/bin").mkdir(parents=True)
    (app / ".venv/bin/python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (app / ".venv/bin/python").chmod(0o755)
    etc.mkdir()
    (etc / "config.yaml").write_text("server:\n  port: 8123\n")
    (etc / "kiosk.conf").write_text("ROTATE=auto\n")
    env = {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "XDG_RUNTIME_DIR": str(tmp_path),
        "WAYLAND_DISPLAY": "wayland-0",
        "FLOWRIG_APP": str(app),
        "FLOWRIG_ETC": str(etc),
        "FLOWRIG_KIOSK_ONCE": "1",
    }
    done = subprocess.run(
        ["bash", str(DEPLOY / "kiosk.sh")], env=env, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    calls = log.read_text().splitlines()
    assert f"wlr-randr --output DSI-1 --transform {expected}" in calls
    chromium = next(c for c in calls if c.startswith("chromium "))
    assert f"--kiosk file://{app}/deploy/wait.html?to=http://127.0.0.1:8123/" in chromium
    # kiosk.conf에 주소를 적었으면 그 주소를 쓴다
    (etc / "kiosk.conf").write_text("ROTATE=normal\nURL=http://127.0.0.1:9000/\n")
    subprocess.run(["bash", str(DEPLOY / "kiosk.sh")], env=env, check=True, timeout=30)
    assert "wait.html?to=http://127.0.0.1:9000/ " in log.read_text().splitlines()[-1]


def test_wait_page_is_self_contained_korean():
    """대기 화면은 한국어이고 외부 자원(CDN 등)을 쓰지 않으며 계속 다시 확인한다."""
    html = (DEPLOY / "wait.html").read_text(encoding="utf-8")
    assert "프로그램을 시작하는 중입니다" in html and 'lang="ko"' in html
    assert "<script src" not in html and "<link" not in html and "//cdn" not in html
    assert "api/status" in html and "location.replace" in html and "setTimeout(check" in html


# --- 진단·제거 ---------------------------------------------------------------------


def test_diagnose_collects_archive_with_secrets_redacted(tmp_path):
    """진단 묶음에 설정이 들어가되 비밀 값은 가리고, 외부 저장 등록 정보는 넣지 않는다."""
    app, etc, state, dest = (tmp_path / n for n in ("app", "etc", "state", "usb"))
    for d in (app, etc, state, dest):
        d.mkdir()
    (app / "VERSION").write_text("abc123 2026-12-25T10:00:00+09:00 v1.0.0\n")
    (etc / "config.yaml").write_text(
        'mode: real\ncloud:\n  enabled: true\n  key: "비밀키-12345"\n  device_name: 장치\n'
        "wifi_password: hunter2\n"
    )
    (state / "cloud_device.json").write_text('{"device_secret": "절대-나가면-안됨"}')
    (state / "update_status.json").write_text('{"result": "updated"}')
    done = subprocess.run(
        ["bash", str(DEPLOY / "diagnose.sh"), str(dest)],
        env={
            "PATH": os.environ["PATH"],
            "FLOWRIG_APP": str(app),
            "FLOWRIG_ETC": str(etc),
            "FLOWRIG_STATE": str(state),
            "LANG": "C.UTF-8",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    archives = list(dest.glob("flowrig-diag-*.tar.gz"))
    assert len(archives) == 1 and str(archives[0]) in done.stdout
    with tarfile.open(archives[0]) as tar:
        names = tar.getnames()
        everything = b"".join(
            tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()
        ).decode("utf-8", "replace")
    assert any(n.endswith("/config.yaml") for n in names)
    assert any(n.endswith("/version.txt") for n in names)
    assert any(n.endswith("/update_status.json") for n in names)
    assert not any("cloud_device" in n for n in names)
    assert "비밀키-12345" not in everything and "hunter2" not in everything
    assert "절대-나가면-안됨" not in everything
    assert "가림" in everything and "device_name: 장치" in everything
    assert "abc123" in everything and "v1.0.0" in everything


def test_uninstall_keeps_data_unless_purged(tmp_path):
    """제거는 프로그램만 지우고 설정·데이터는 남긴다. --purge는 한 번 더 확인받는다."""
    log = tmp_path / "calls.log"
    stubs = make_stubs(tmp_path / "bin", log, ("systemctl", "udevadm"))
    root = tmp_path / "root"
    made = [
        "opt/flowrig-releases/v1/app.txt",
        "var/cache/flowrig-update/lock",
        "etc/systemd/system/flowrig.service",
        "etc/systemd/system/flowrig-update.timer",
        "etc/polkit-1/rules.d/50-flowrig.rules",
        "etc/udev/rules.d/90-flowrig-backlight.rules",
        "etc/chromium/policies/managed/flowrig.json",
        "etc/systemd/journald.conf.d/flowrig.conf",
        "home/tester/.config/autostart/flowrig-kiosk.desktop",
        "etc/flowrig/config.yaml",
        "var/lib/flowrig/flowrig.db",
    ]
    for rel in made:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    (root / "opt/flowrig").symlink_to(root / "opt/flowrig-releases/v1")
    env = {"PATH": f"{stubs}:{os.environ['PATH']}", "FLOWRIG_SYSROOT": str(root)}

    def run(*args, extra=None, stdin=""):
        return subprocess.run(
            ["bash", str(DEPLOY / "uninstall.sh"), *args],
            env={**env, **(extra or {})},
            input=stdin,
            capture_output=True,
            text=True,
            timeout=30,
        )

    done = run()
    assert done.returncode == 0, done.stderr
    for rel in made[:8]:
        assert not (root / rel).exists(), rel
    assert not (root / "opt/flowrig").is_symlink()
    assert (root / "etc/flowrig/config.yaml").exists() and (
        root / "var/lib/flowrig/flowrig.db"
    ).exists()
    assert "남겨 두었습니다" in done.stdout
    assert "systemctl disable --now flowrig.service" in log.read_text()
    # --purge: 확인 글자를 넣지 않으면 지우지 않는다
    done = run("--purge", stdin="아니오\n")
    assert done.returncode != 0 and (root / "var/lib/flowrig/flowrig.db").exists()
    done = run("--purge", stdin="지우기\n")
    assert done.returncode == 0
    assert not (root / "etc/flowrig").exists() and not (root / "var/lib/flowrig").exists()


# --- update.sh의 장치 쪽 함수를 실제 프로그램에 대고 돌린다 ---------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http(method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read() or b"null")


def test_update_script_real_checks_against_running_program(tmp_path):
    """update.sh의 실제 확인 함수: /api/status로 '시험 중'·'새 판 응답', 설정에서 자동 갱신·포트.

    바꿔 끼우는 것은 꾸러미 받기와 서비스 다시 시작뿐이다.
    """
    from tests.test_update import Rig

    rig = Rig(tmp_path)
    rev1 = rig.release("v1.0.0")
    port = free_port()
    example = (ROOT / "config/config.example.yaml").read_text(encoding="utf-8")
    config = rig.etc / "config.yaml"
    config.write_text(
        example.replace("data_dir: ./data", f"data_dir: {tmp_path}/data").replace(
            "port: 8080", f"port: {port}"
        )
    )
    # 이미 v1.0.0으로 다시 시작한 프로그램을 흉내 낸다: 그 판의 VERSION이 있는 폴더에서 띄운다
    served = tmp_path / "served"
    served.mkdir()
    (served / "VERSION").write_text(f"{rev1} 2026-12-25T10:00:00+09:00 v1.0.0\n")
    wrapper = (
        'mkdir -p "$1/.venv/bin" && '
        f'printf \'#!/bin/sh\\nexec "{sys.executable}" "$@"\\n\' > "$1/.venv/bin/python"'
        ' && chmod +x "$1/.venv/bin/python"'
    )
    subprocess.run(["bash", "-c", wrapper, "x", str(rig.app)], check=True)
    for name in ("auto_enabled", "test_running", "health_ok"):
        del rig.hooks[name]  # 실제 함수를 쓴다
    rig.hooks["install_deps"] = wrapper
    rig.extra_env["FLOWRIG_HEALTH_TRIES"] = "3"
    env = dict(os.environ)
    env.pop("FLOWRIG_APP", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "flowrig", "--config", str(config), "--duration", "120"],
        cwd=served,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                assert http("GET", f"{base}/api/status")["build"] == rev1
                break
            except OSError:
                time.sleep(0.2)
        else:
            pytest.fail("프로그램이 뜨지 않았다")
        # 새 판의 프로그램이 응답한다(build가 같다) → 갱신 완료
        status = rig.run()
        assert status["result"] == "updated", status
        # 다음 판: 시험 중이면 미룬다
        rig.release("v1.0.1")
        test = http("POST", f"{base}/api/tests", {"name": "필터A"})
        status = rig.run("--force")
        assert status["result"] == "available" and "시험" in status["message"]
        http("POST", f"{base}/api/tests/{test['id']}/stop")
        # 자동 갱신을 끄면 알리기만 한다
        config.write_text(config.read_text().replace("auto: true", "auto: false"))
        status = rig.run()
        assert status["result"] == "available" and "꺼져" in status["message"]
        # '지금 갱신': 떠 있는 프로그램은 옛 판(build가 다르다)이므로 응답 확인에 실패해 되돌린다
        status = rig.run("--force")
        assert status["result"] == "rolled_back" and rig.installed == "v1.0.0"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# --- 문법·정적 검사 -----------------------------------------------------------------


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_shell_scripts_parse(script):
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0


def test_shell_scripts_pass_shellcheck():
    shellcheck = shutil.which("shellcheck") or str(Path(sys.executable).parent / "shellcheck")
    if not Path(shellcheck).exists():
        pytest.skip("shellcheck 없음")
    done = subprocess.run(
        [shellcheck, "-S", "warning", "-x", *map(str, SCRIPTS)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert done.returncode == 0, done.stdout
