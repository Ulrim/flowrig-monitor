"""펌프 차단기 통신 프로그램의 설치·실행·제거 (deploy/install-pump.sh, deploy/zigbee/, 서비스 파일).

내려받기와 장치 명령은 가짜로 바꾸고, 나머지는 실제 스크립트를 가짜 루트 폴더에서 돌린다.
동글·차단기가 있어야 아는 것은 여기서 시험하지 못한다(장치에서 확인).
"""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from flowrig import serialports
from tests.test_deploy import DEPLOY, ROOT, FakePi, free_port, make_stubs, run_lib, run_system_files

ZIGBEE = DEPLOY / "zigbee"
INSTALL_PUMP = DEPLOY / "install-pump.sh"
P_NAME = "usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_b8b49abd27a6ed11a280eba32981d111-if00-port0"
E_NAME = (
    "usb-Itead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_V2_a6ee897e4d1fef11aa004ad0639e525b-if00-port0"
)
RS485_NAME = "usb-1a86_USB_Serial-if00-port0"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("git", "rsync", "flock", "bash", "xz")),
    reason="git·rsync·xz 필요",
)


def load_start():
    spec = importlib.util.spec_from_file_location("zigbee_start", ZIGBEE / "start.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


start = load_start()


def wait_until(check, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


# --- 고정한 판 -------------------------------------------------------------------


def test_zigbee_packages_are_pinned_with_checksums():
    """받는 꾸러미가 모두 정확한 판·지문으로 고정돼 있고, 공식 npm에서만 받는다."""
    wanted = json.loads((ZIGBEE / "package.json").read_text())["dependencies"]
    lock = json.loads((ZIGBEE / "package-lock.json").read_text())["packages"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", wanted["zigbee2mqtt"])
    assert lock[""]["dependencies"] == wanted
    assert lock["node_modules/zigbee2mqtt"]["version"] == wanted["zigbee2mqtt"]
    for name, item in lock.items():
        if name:
            assert item["integrity"].startswith("sha512-"), name
            assert item["resolved"].startswith("https://registry.npmjs.org/"), name
    # Node.js의 큰 번호가 이 Zigbee2MQTT가 받아 주는 것이다
    script = INSTALL_PUMP.read_text(encoding="utf-8")
    node = re.search(r"^NODE_VERSION=(\d+)\.\d+\.\d+$", script, re.M).group(1)
    assert f"^{node}" in lock["node_modules/zigbee2mqtt"]["engines"]["node"]
    assert len(re.findall(r"^NODE_SHA256_\w+=[0-9a-f]{64}$", script, re.M)) == 2
    # 컴파일이 필요한 꾸러미는 고르는 것(optional)뿐이고, 통신 포트 꾸러미는 미리 만든 것을 쓴다
    scripts = {n for n, i in lock.items() if i.get("hasInstallScript") and not i.get("optional")}
    assert scripts == {"node_modules/@serialport/bindings-cpp"}
    assert "--ignore-scripts" in script and "npm ci " in script


def test_notices_name_the_installed_versions():
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    lock = json.loads((ZIGBEE / "package-lock.json").read_text())["packages"]
    script = INSTALL_PUMP.read_text(encoding="utf-8")
    assert re.search(r"^NODE_VERSION=(.+)$", script, re.M).group(1) in text
    for name in ("zigbee2mqtt", "zigbee-herdsman", "zigbee-herdsman-converters"):
        assert lock[f"node_modules/{name}"]["version"] in text, name
    assert "GPL-3.0" in text


# --- install-pump.sh ------------------------------------------------------------


class PumpPi(FakePi):
    """flowrig가 설치된 가짜 장치에 install-pump.sh를 돌린다."""

    def __init__(self, tmp: Path):
        super().__init__(tmp)
        make_stubs(self.stubs, self.log, ("useradd", "userdel", "runuser", "mosquitto_sub"))
        self.zhome = self.root / "opt/flowrig-zigbee"
        self.conf_dir = self.root / "etc/mosquitto/conf.d"
        self.conf_dir.mkdir(parents=True)
        (self.root / "etc/mosquitto/mosquitto.conf").write_text(
            "persistence true\npersistence_location /var/lib/mosquitto/\n"
            f"include_dir {self.conf_dir}\n"
        )
        # nodejs.org의 압축 파일 흉내
        node = tmp / "node-v0/bin"
        node.mkdir(parents=True)
        version = re.search(r"^NODE_VERSION=(.+)$", INSTALL_PUMP.read_text(), re.M).group(1)
        self.node = f"node-v{version}"
        (node / "node").write_text(f'#!/bin/sh\n[ "$1" = -v ] && echo v{version}\nexit 0\n')
        (node / "node").chmod(0o755)
        (tmp / "node-v0/include").mkdir()
        (tmp / "node-v0/include/node.h").write_text("x")
        self.tarball = tmp / "node.tar.xz"
        with tarfile.open(self.tarball, "w:xz") as tar:
            tar.add(tmp / "node-v0", arcname=f"{self.node}-linux-arm64")
        digest = hashlib.sha256(self.tarball.read_bytes()).hexdigest()
        self.pump_hooks = {
            "need_root": "true",
            "machine": "echo aarch64",
            "free_mb": "echo 5000",
            "chown_to": 'echo "chown $*" >> "$CALLS"',
            "status_json": "true",
            "download": f'echo "download $1" >> "$CALLS"; cp "{self.tarball}" "$2"',
            "install_packages": 'echo "npm" >> "$CALLS"; '
            'mkdir -p "$1/node_modules/zigbee2mqtt"; touch "$1/node_modules/zigbee2mqtt/index.js"',
            "as_zigbee_user": 'echo "as_user $1" >> "$CALLS"; "$@"',
            "broker_answers": "true",
            "broker_listeners": "echo 127.0.0.1:1883",
            "bridge_state": 'echo \'{"state":"online"}\'',
        }
        self.sha_line = f"NODE_SHA256_ARM64={digest}\n"

    def status(self, **data):
        run = self.root / "run/flowrig-zigbee"
        run.mkdir(parents=True, exist_ok=True)
        (run / "status.json").write_text(json.dumps(data))

    def install_pump(self, *args, env=None):
        hooks = self.tmp / "pump-hooks.sh"
        hooks.write_text(
            self.sha_line + "".join(f"{n}() {{ {b}; }}\n" for n, b in self.pump_hooks.items())
        )
        return self.run(
            *args,
            script=self.app / "deploy/install-pump.sh",
            env={
                "FLOWRIG_PUMP_HOOKS": str(hooks),
                "FLOWRIG_WAIT_S": "3",
                "FLOWRIG_TICK_S": "0",
                **(env or {}),
            },
        )


@pytest.fixture
def pump_pi(tmp_path):
    pi = PumpPi(tmp_path)
    done = pi.run()
    assert done.returncode == 0, done.stdout + done.stderr
    return pi


def test_device_without_pump_gets_nothing_new(pump_pi):
    """펌프를 설치하지 않은 장치: 통신 프로그램·중계 설정·서비스가 생기지 않는다."""
    root = pump_pi.root
    assert not pump_pi.zhome.exists() and list(pump_pi.conf_dir.iterdir()) == []
    assert not (root / "etc/systemd/system/flowrig-zigbee.service").exists()
    assert not (root / "etc/systemd/system.conf.d").exists()
    assert not any("mosquitto" in c or "zigbee" in c for c in pump_pi.calls)


def test_install_pump_lays_out_programs_and_services(pump_pi):
    pi = pump_pi
    pi.status(state="started", port="/dev/serial/by-id/usb-x", adapter="zstack", message="m")
    before = len(pi.calls)
    done = pi.install_pump()
    assert done.returncode == 0, done.stdout + done.stderr
    calls = pi.calls[before:]
    assert (pi.zhome / "node").resolve().name == pi.node
    assert (pi.zhome / "app/node_modules/zigbee2mqtt/index.js").exists()
    assert not (pi.zhome / pi.node / "include").exists()  # 쓰지 않는 것은 풀지 않는다
    assert not list(pi.zhome.glob("*.new"))
    assert any(c.startswith(f"download https://nodejs.org/dist/v{pi.node[6:]}/") for c in calls)
    assert any(c.startswith("useradd --system") and "nologin" in c for c in calls)
    # 서비스·중계 설정
    unit = (pi.root / "etc/systemd/system/flowrig-zigbee.service").read_text()
    assert "User=flowrig-zigbee" in unit
    assert "listener 1883 127.0.0.1" in (pi.conf_dir / "flowrig.conf").read_text()
    watchdog = pi.root / "etc/systemd/system.conf.d/flowrig-watchdog.conf"
    assert "RuntimeWatchdogSec=15" in watchdog.read_text()
    broker = pi.root / "etc/systemd/system/mosquitto.service.d/flowrig.conf"
    assert "Restart=always" in broker.read_text()
    order = [c for c in calls if c.startswith("systemctl restart")]
    assert order == [
        "systemctl restart mosquitto.service",
        "systemctl restart flowrig-zigbee.service",
    ]
    # 화면에서 동글을 고를 수 있게 flowrig 사용자의 파일로 둔다. 기본은 비어 있다
    conf = pi.etc / "zigbee.conf"
    assert f"chown tester {conf}" in calls
    assert not [ln for ln in conf.read_text().splitlines() if ln and not ln.startswith("#")]
    assert "✔ Zigbee 동글과 통신합니다: /dev/serial/by-id/usb-x (zstack)" in done.stdout
    assert not (pi.root / "var/cache/flowrig-update/pump").exists()

    # 다시 실행: 받지 않고, 적어 둔 동글 설정을 건드리지 않는다
    conf.write_text("ADAPTER=ember\n")
    before = len(pi.calls)
    old = pi.zhome / "app-0123456789ab"
    old.mkdir()
    pi.status(state="no_dongle", message="없음")
    done = pi.install_pump()
    assert done.returncode == 0, done.stdout + done.stderr
    again = pi.calls[before:]
    assert "npm" not in again and not any(c.startswith("download") for c in again)
    assert conf.read_text() == "ADAPTER=ember\n" and not old.exists()
    assert "아직 꽂혀 있지 않습니다" in done.stdout
    # install.sh를 다시 돌리면 펌프 쪽도 새 판에 맞춘다(인자가 없어도)
    before = len(pi.calls)
    done = pi.run(env={"FLOWRIG_PUMP_HOOKS": str(pi.tmp / "pump-hooks.sh"), "FLOWRIG_WAIT_S": "3"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "systemctl restart flowrig-zigbee.service" in pi.calls[before:]


def test_install_with_pump_option_and_failure_keeps_sensor_screen(tmp_path):
    """install.sh --pump: 펌프 쪽이 실패해도 센서 화면 설치는 끝나고, 다시 할 방법을 알린다."""
    pi = PumpPi(tmp_path)
    pi.status(state="started", port="/dev/x", adapter="zstack")
    pi.pump_hooks["download"] = "return 22"
    hooks = tmp_path / "pump-hooks.sh"
    hooks.write_text("".join(f"{n}() {{ {b}; }}\n" for n, b in pi.pump_hooks.items()))
    done = pi.run("--pump", env={"FLOWRIG_PUMP_HOOKS": str(hooks)})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "설치 완료: 프로그램이 응답합니다." in done.stdout
    assert "펌프 통신 프로그램을 설치하지 못했습니다" in done.stdout
    assert "sudo /opt/flowrig/deploy/install-pump.sh" in done.stdout
    assert not (pi.zhome / "app").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"sha": "0" * 64}, "정해 둔 것과 다릅니다"),
        ({"machine": "echo armv7l"}, "64비트"),
        ({"free_mb": "echo 100"}, "저장 공간이 모자랍니다"),
        ({"as_zigbee_user": "return 1"}, "통신 포트 부분"),
        ({"install_packages": "return 1"}, "✘ 3/5"),
        ({"broker_listeners": "echo 0.0.0.0:1883"}, "이 장치 안에서만"),
        ({"broker_listeners": "true"}, "이 장치 안에서만"),
        ({"broker_answers": "false"}, "응답하지 않습니다"),
        ({"status_json": 'echo \'{"test": {"id": 1}}\''}, "시험이 진행 중입니다"),
        ({"status_json": 'echo \'{"test": null, "pump": {"blocks_update": true}}\''}, "펌프를 끈"),
    ],
)
def test_install_pump_stops_safely(pump_pi, change, message):
    """확인이 하나라도 어긋나면 멈추고, 통신 서비스를 켜지 않는다."""
    pi = pump_pi
    if "sha" in change:
        pi.sha_line = f"NODE_SHA256_ARM64={change['sha']}\n"
    else:
        pi.pump_hooks.update(change)
    pi.pump_hooks["broker_answers"] = f"sleep() {{ :; }}; {pi.pump_hooks['broker_answers']}"
    done = pi.install_pump()
    assert done.returncode != 0 and message in done.stdout + done.stderr
    assert "systemctl restart flowrig-zigbee.service" not in pi.calls
    if "broker" not in "".join(change):
        assert not (pi.zhome / "app").exists()  # 반쯤 된 것을 쓰게 두지 않는다
        assert "systemctl restart mosquitto.service" not in pi.calls


def test_install_pump_does_not_mix_with_another_broker_setup(pump_pi):
    """mosquitto를 다른 일에 쓰고 있으면 그 설정을 풀어 버리지 않게 멈춘다."""
    other = pump_pi.conf_dir / "home.conf"
    other.write_text("listener 1884\npassword_file /etc/mosquitto/passwd\n")
    done = pump_pi.install_pump()
    assert done.returncode != 0 and str(other) in done.stderr
    assert not (pump_pi.conf_dir / "flowrig.conf").exists()


def test_system_files_add_pump_parts_only_when_installed(tmp_path):
    """자동 갱신이 부르는 system-files.sh도 펌프가 있는 장치에서만 그 파일들을 맞춘다."""
    log = tmp_path / "calls.log"
    stubs = make_stubs(tmp_path / "bin", log, ("systemctl", "udevadm"))
    root = tmp_path / "root"
    assert run_system_files(root, stubs).returncode == 0
    unit = root / "etc/systemd/system/flowrig-zigbee.service"
    assert not unit.exists() and not (root / "etc/mosquitto").exists()
    (root / "opt/flowrig-zigbee/app").mkdir(parents=True)
    assert run_system_files(root, stubs).returncode == 0
    assert unit.exists() and (root / "etc/mosquitto/conf.d/flowrig.conf").exists()
    count = log.read_text().count("daemon-reload")
    assert run_system_files(root, stubs).returncode == 0
    assert log.read_text().count("daemon-reload") == count == 2


# --- 동글 찾기 (start.py) ----------------------------------------------------------


class FakeUsb:
    """가짜 /dev와 /sys. 장치 파일은 보통 파일이라, 열려고 하면 시험이 알아챈다."""

    def __init__(self, tmp: Path):
        self.dev, self.sys = tmp / "dev", tmp / "sys"
        (self.dev / "serial/by-id").mkdir(parents=True)
        self.count = 0

    def plug(self, by_id, usb_id, product="", manufacturer="", tty=None):
        tty = tty or f"ttyUSB{self.count}"
        self.count += 1
        (self.dev / tty).write_text("")
        if by_id:
            (self.dev / "serial/by-id" / by_id).symlink_to(f"../../{tty}")
        usb = self.sys / f"devices/usb1/1-{self.count}"
        port = usb / f"1-{self.count}:1.0/{tty}"
        port.mkdir(parents=True)
        vendor, item = usb_id.split(":")
        for key, value in {
            "idVendor": vendor,
            "idProduct": item,
            "product": product,
            "manufacturer": manufacturer,
        }.items():
            (usb / key).write_text(value + "\n")
        (self.sys / "class/tty" / tty).mkdir(parents=True)
        (self.sys / "class/tty" / tty / "device").symlink_to(port)
        return str(self.dev / "serial/by-id" / by_id) if by_id else str(self.dev / tty)


@pytest.fixture
def usb(tmp_path, monkeypatch):
    fake = FakeUsb(tmp_path)
    monkeypatch.setattr(start, "DEV", fake.dev)
    monkeypatch.setattr(start, "SYS", fake.sys)
    monkeypatch.setattr(start, "CONF", tmp_path / "zigbee.conf")
    return fake


# zigbee-herdsman의 adapterDiscovery.js에 적힌 실제 by-id 이름들과 흔한 RS485 컨버터
NAMES = [
    (P_NAME, "10c4:ea60", "zstack"),
    ("usb-Silicon_Labs_Sonoff_Zigbee_3.0_USB_Dongle_Plus_0111-if00-port0", "10c4:ea60", "zstack"),
    (E_NAME, "10c4:ea60", "ember"),
    # 같은 'Plus'라도 CH9102F를 쓰는 것은 ZBDongle-E다(이름에 V2가 없다)
    (
        "usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_186ff44314e2ed11b891eb5162c61111-if00",
        "1a86:55d4",
        "ember",
    ),
    ("usb-ITEAD_SONOFF_Zigbee_3.0_USB_Dongle_Plus_V2_20240122184111-if00", "1a86:55d4", "ember"),
    ("usb-1a86_USB_Single_Serial_54DD002111-if00", "1a86:55d4", "ember"),
    (
        "usb-SONOFF_SONOFF_Dongle_Plus_MG24_b023a583a66bef118e30a3adc169b110-if00-port0",
        "10c4:ea60",
        "ember",
    ),
    (
        "usb-SONOFF_SONOFF_Dongle_Lite_MG21_c82fc0a1a36bef11a026a1adc169b110-if00-port0",
        "10c4:ea60",
        "ember",
    ),
    (
        "usb-SONOFF_SONOFF_Dongle_Max_MG24_08965d6b0674ef11b2f4e61e313510fd-if00-port0",
        "10c4:ea60",
        "ember",
    ),
    (
        "usb-SONOFF_SONOFF_Dongle_Plus_CC2674P10_141ff85f6b12f011b6500514773d9da9-if00-port0",
        "10c4:ea60",
        "zstack",
    ),
    (RS485_NAME, "1a86:7523", None),
    ("usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0", "0403:6001", None),
    (
        "usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0",
        "10c4:ea60",
        None,
    ),
]


@pytest.mark.parametrize(("name", "usb_id", "adapter"), NAMES)
def test_dongle_and_sensor_converter_are_told_apart(usb, name, usb_id, adapter):
    """동글만 고르고 종류를 맞힌다. flowrig(센서 쪽)도 똑같이 가려낸다."""
    port = usb.plug(name, usb_id)
    if "Single_Serial" in name:  # 이름에 단서가 없으면 센서용 변환기가 함께 있어야 가려낸다
        usb.plug(RS485_NAME, "1a86:7523")
    info = start.choose()
    if adapter is None:
        assert info["state"] == "no_dongle"
    else:
        assert (info["state"], info["port"], info["adapter"]) == ("ok", port, adapter)
    [other] = [
        p for p in serialports.list_ports(usb.dev, usb.sys, reserved=set()) if p.port == port
    ]
    assert other.kind == ("other" if adapter is None else "zigbee")
    assert other.adapter == adapter


def test_unnamed_chip_is_not_taken_from_the_sensors(usb, tmp_path):
    """CH9102만으로는 동글인지 RS485 컨버터인지 모른다. 센서 통신을 빼앗지 않는다."""
    unnamed = usb.plug("usb-1a86_USB_Single_Serial_99-if00", "1a86:55d4")
    info = start.choose()
    assert info["state"] == "choose_dongle" and unnamed in info["message"]
    (tmp_path / "zigbee.conf").write_text(f"PORT={unnamed}\n")  # 사람이 정하면 쓴다
    assert (start.choose()["state"], start.choose()["adapter"]) == ("ok", "ember")
    (tmp_path / "zigbee.conf").unlink()
    named = usb.plug(E_NAME, "10c4:ea60")  # 이름이 분명한 동글이 있으면 그것이다
    assert start.choose()["port"] == named


@pytest.mark.parametrize("dongle_first", [True, False])
def test_dongle_next_to_sensor_converter(usb, dongle_first):
    """둘 다 꽂혀 있어도(어느 순서로 꽂아도) 센서용 컨버터를 고르지 않는다."""
    plugs = [(P_NAME, "10c4:ea60"), (RS485_NAME, "1a86:7523")]
    ports = [usb.plug(*p) for p in (plugs if dongle_first else plugs[::-1])]
    assert start.choose()["port"] == next(p for p in ports if "Sonoff" in p)


def test_dongle_without_by_id_names_uses_sysfs(usb):
    """by-id 폴더가 없어도 sysfs의 제품 이름으로 찾는다."""
    shutil.rmtree(usb.dev / "serial")
    usb.plug(None, "1a86:7523", "USB Serial")
    port = usb.plug(None, "10c4:ea60", "Sonoff Zigbee 3.0 USB Dongle Plus V2", "Itead")
    info = start.choose()
    assert (info["state"], info["port"], info["adapter"]) == ("ok", port, "ember")


def test_dongle_is_not_guessed(usb, tmp_path):
    """동글이 여럿이거나 종류를 모르면 고르지 않고 물어본다. 직접 정하면 그것을 쓴다."""
    unknown = usb.plug("usb-Acme_Zigbee_Stick_1-if00", "10c4:ea60")
    assert start.choose()["state"] == "choose_adapter"
    conf = tmp_path / "zigbee.conf"
    conf.write_text("# 설명\nADAPTER=ember\n")
    info = start.choose()
    assert (info["state"], info["adapter"], info["source"]) == ("ok", "ember", "manual")
    second = usb.plug(P_NAME, "10c4:ea60")
    info = start.choose()
    assert info["state"] == "choose_dongle"
    assert unknown in info["message"] and second in info["message"]
    conf.write_text(f"PORT={second}\n")
    info = start.choose()
    assert (info["state"], info["port"], info["adapter"]) == ("ok", second, "zstack")


@pytest.mark.parametrize(
    ("text", "state"),
    [
        ("ADAPTER=deconz\n", "bad_override"),
        ("PORT=/etc/passwd\n", "bad_override"),
        ("PORT={dev}/../secret\n", "bad_override"),
        ("PORT={dev}/x y;reboot\n", "bad_override"),
        ("PORT={dev}/serial/by-id/usb-gone\n", "no_dongle"),
    ],
)
def test_dongle_override_is_checked(usb, tmp_path, text, state):
    usb.plug(P_NAME, "10c4:ea60")
    (tmp_path / "zigbee.conf").write_text(text.format(dev=usb.dev))
    assert start.choose()["state"] == state


# --- 켜기 (start.py를 실제로 돌린다) ---------------------------------------------------


class Starter:
    """start.py를 가짜 /dev, 가짜 node로 돌린다. node는 받은 환경을 적고 끝난다."""

    def __init__(self, tmp: Path):
        self.tmp, self.usb = tmp, FakeUsb(tmp)
        self.home, self.data, self.run = tmp / "home", tmp / "data", tmp / "run"
        (self.home / "node/bin").mkdir(parents=True)
        (self.home / "app/node_modules/zigbee2mqtt").mkdir(parents=True)
        (self.home / "app/node_modules/zigbee2mqtt/index.js").touch()
        self.data.mkdir()
        self.seen = tmp / "seen.json"
        node = self.home / "node/bin/node"
        node.write_text(
            f"#!{sys.executable}\nimport json, os, sys\n"
            "seen = [sys.argv[1:], os.getcwd(), dict(os.environ)]\n"
            f"json.dump(seen, open({str(self.seen)!r}, 'w'))\n"
        )
        node.chmod(0o755)
        self.broker = socket.create_server(("127.0.0.1", 0))
        self.env = {
            "FLOWRIG_ZB_DEV": str(self.usb.dev),
            "FLOWRIG_ZB_SYS": str(self.usb.sys),
            "FLOWRIG_ZB_CONF": str(tmp / "zigbee.conf"),
            "FLOWRIG_ZB_HOME": str(self.home),
            "FLOWRIG_ZB_DATA": str(self.data),
            "FLOWRIG_ZB_RUN": str(self.run),
            "FLOWRIG_ZB_BROKER_PORT": str(self.broker.getsockname()[1]),
            "FLOWRIG_ZB_POLL_S": "0.05",
            "SECRET_FROM_OUTSIDE": "x",
        }

    def popen(self):
        return subprocess.Popen(
            [sys.executable, "-I", str(ZIGBEE / "start.py")],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def status(self):
        try:
            return json.loads((self.run / "status.json").read_text())
        except OSError:
            return {}


@pytest.fixture
def starter(tmp_path):
    made = Starter(tmp_path)
    yield made
    made.broker.close()


def test_start_waits_quietly_for_dongle_and_continues_when_plugged(starter):
    """동글이 없으면 꺼지지 않고 한 번만 알린 뒤 기다리고, 꽂으면 이어서 켠다."""
    proc = starter.popen()
    try:
        assert wait_until(lambda: starter.status().get("state") == "no_dongle")
        time.sleep(0.5)
        assert proc.poll() is None and not starter.seen.exists()
        port = starter.usb.plug(P_NAME, "10c4:ea60")
        out, _ = proc.communicate(timeout=10)
    finally:
        proc.kill()
    assert proc.returncode == 0, out
    assert out.count("찾지 못했습니다") == 1 and len(out.splitlines()) == 2
    argv, cwd, env = json.loads(starter.seen.read_text())
    assert argv == ["index.js"] and cwd.endswith("/zigbee2mqtt")
    assert env["ZIGBEE2MQTT_CONFIG_SERIAL_PORT"] == port
    assert env["ZIGBEE2MQTT_CONFIG_SERIAL_ADAPTER"] == "zstack"
    # 파일에 무엇이 적혀 있든 이기는 안전 설정
    for name in (
        "FRONTEND_ENABLED",
        "ADVANCED_CACHE_STATE",
        "ADVANCED_CACHE_STATE_PERSISTENT",
        "ADVANCED_CACHE_STATE_SEND_ON_STARTUP",
        "ADVANCED_ENABLE_EXTERNAL_JS",
        "HOMEASSISTANT_ENABLED",
    ):
        assert env[f"ZIGBEE2MQTT_CONFIG_{name}"] == "false"
    assert json.loads(env["ZIGBEE2MQTT_CONFIG_DEVICE_OPTIONS"]) == {
        "optimistic": False,
        "retain": False,
    }
    assert env["Z2M_ONBOARD_NO_SERVER"] == env["Z2M_ONBOARD_NO_FAILURE_PAGE"] == "1"
    assert "SECRET_FROM_OUTSIDE" not in env
    status = starter.status()
    assert status["state"] == "started" and status["quick_exits"] == 0
    assert (starter.run / "status.json").stat().st_mode & 0o777 == 0o644
    # 통신망 암호가 들어갈 파일은 이 사용자만 읽는다
    assert (starter.data / "configuration.yaml").stat().st_mode & 0o777 == 0o600
    # 바로 꺼졌으므로(가짜 node) 다음 번에는 '켜자마자 꺼짐'으로 센다
    starter.popen().communicate(timeout=10)
    assert starter.status()["quick_exits"] == 1


@pytest.mark.parametrize(
    ("version", "word"), [(8, "7.4 이상"), (12, "7.4 이상"), (20, "업데이트"), (13, None)]
)
def test_start_explains_refused_dongle_firmware(starter, version, word):
    """앞 실행이 펌웨어 때문에 꺼졌으면 다음 실행이 기록에서 읽어 까닭을 남긴다."""
    starter.usb.plug(E_NAME, "1a86:55d4")
    line = f"Error: Adapter EZSP protocol version ({version}) is not supported by Host [13-19]."
    if word is None:
        line = "Error: 다른 까닭"
    journal = starter.tmp / "journalctl"
    asked = starter.tmp / "asked"
    journal.write_text(f'#!/bin/sh\necho "$@" >> {asked}\necho "{line}"\n')
    journal.chmod(0o755)
    starter.env |= {"FLOWRIG_ZB_JOURNALCTL": str(journal), "INVOCATION_ID": "a" * 32}
    starter.popen().communicate(timeout=10)
    assert starter.status()["firmware"] is None and not asked.exists()  # 처음에는 읽지 않는다
    starter.env["INVOCATION_ID"] = "b" * 32
    starter.popen().communicate(timeout=10)
    status = starter.status()
    assert f"_SYSTEMD_INVOCATION_ID={'a' * 32}" in asked.read_text()  # 바로 앞 실행의 기록만
    assert status["state"] == "started" and status["quick_exits"] == 1
    if word is None:
        assert status["firmware"] is None
    else:
        assert word in status["firmware"]


@pytest.mark.parametrize("run_id", [None, "", "a b", "../x", 3])
def test_firmware_reason_ignores_strange_run_id(run_id):
    assert start.firmware_problem(run_id) is None


def test_start_waits_for_broker_and_stops_on_signal(starter):
    starter.usb.plug(P_NAME, "10c4:ea60")
    starter.env["FLOWRIG_ZB_BROKER_PORT"] = str(free_port())  # 아무도 듣지 않는다
    proc = starter.popen()
    try:
        assert wait_until(lambda: starter.status().get("state") == "waiting_broker")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=5)
    finally:
        proc.kill()
    assert not starter.seen.exists()


def test_start_restores_config_broken_by_power_cut(starter):
    """쓰는 중에 전원이 나가 깨진 설정은 마지막으로 온전했던 것으로 되돌린다(차단기 연결 유지)."""
    starter.usb.plug(P_NAME, "10c4:ea60")
    config = starter.data / "configuration.yaml"
    whole = (
        (ZIGBEE / "configuration.yaml")
        .read_text()
        .replace("network_key: GENERATE", "network_key: [1, 2, 3]")
    )
    config.write_text(whole)
    starter.popen().communicate(timeout=10)
    good = starter.data / "configuration.yaml.good"
    assert good.read_text() == whole and good.stat().st_mode & 0o777 == 0o600
    for broken in (b"", b"\0" * 200):
        config.write_bytes(broken)
        out, _ = starter.popen().communicate(timeout=10)
        assert config.read_text() == whole and "되돌립니다" in out
    # 되돌릴 것도 없으면 새로 만들고, 다시 연결해야 한다고 알린다
    good.unlink()
    config.write_bytes(b"")
    out, _ = starter.popen().communicate(timeout=10)
    assert "network_key: GENERATE" in config.read_text() and "다시 연결" in out


def test_start_reports_missing_program(starter):
    shutil.rmtree(starter.home / "app")
    proc = starter.popen()
    out, _ = proc.communicate(timeout=10)
    assert proc.returncode == 1 and "install-pump.sh" in out
    assert starter.status()["state"] == "not_installed"


# --- 서비스 파일 -------------------------------------------------------------------


def unit_lines(name: str) -> list[str]:
    text = (DEPLOY / name).read_text(encoding="utf-8")
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


def test_flowrig_service_switches_pump_off_and_is_not_tied_to_zigbee():
    """멈출 때 펌프 끄기를 보내고, 끄는 차례가 맞으며, 동글이 없어도 센서 화면은 뜬다."""
    lines = unit_lines("flowrig.service")
    assert "ExecStopPost=-/opt/flowrig/.venv/bin/python -m flowrig.pump_off" in lines
    after = next(ln for ln in lines if ln.startswith("After=mosquitto"))
    assert after == "After=mosquitto.service flowrig-zigbee.service"
    assert "Wants=mosquitto.service flowrig-zigbee.service" in lines
    for forbidden in ("Requires=", "Requisite=", "BindsTo=", "PartOf=", "Upholds="):
        assert not any(ln.startswith(forbidden) for ln in lines), forbidden
    stop = next(ln for ln in lines if ln.startswith("TimeoutStopSec="))
    assert 45 <= int(stop.split("=")[1]) <= 90


def test_zigbee_service_recovers_without_blocking_or_spinning():
    lines = unit_lines("flowrig-zigbee.service")
    for wanted in (
        "Type=simple",
        "User=flowrig-zigbee",
        "SupplementaryGroups=dialout systemd-journal",
        "Restart=always",
        "RestartSec=10",
        "StartLimitIntervalSec=0",
        "StateDirectoryMode=0700",
        "ProtectSystem=strict",
        "IPAddressDeny=any",
        "IPAddressAllow=localhost",
        "After=mosquitto.service",
    ):
        assert wanted in lines, wanted
    # 켜면 동글을 쓰지 못하거나 Node.js가 돌지 않는 것
    for forbidden in (
        "PrivateDevices=", "ProtectClock=", "DeviceAllow=", "DevicePolicy=",
        "MemoryDenyWriteExecute=", "Requires=", "BindsTo=",
    ):  # fmt: skip
        assert not any(ln.startswith(forbidden) for ln in lines), forbidden


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd-analyze 없음")
def test_units_are_accepted_by_systemd(tmp_path):
    """systemd가 모르는 항목이나 잘못된 값이 없다(실행 파일이 없다는 말은 뺀다)."""
    text = (DEPLOY / "flowrig.service").read_text(encoding="utf-8").replace("@USER@", "root")
    (tmp_path / "flowrig.service").write_text(text)
    shutil.copy(DEPLOY / "flowrig-zigbee.service", tmp_path)
    done = subprocess.run(
        ["systemd-analyze", "verify", "--man=no", *map(str, tmp_path.glob("*.service"))],
        capture_output=True,
        text=True,
        timeout=60,
    )
    bad = [
        ln
        for ln in done.stderr.splitlines()
        if str(tmp_path) in ln and "is not executable" not in ln
    ]
    assert not bad, done.stderr


@pytest.mark.skipif(not shutil.which("mosquitto"), reason="mosquitto 없음")
def test_broker_config_is_accepted_and_local_only(tmp_path):
    """데비안 기본 설정과 함께 켜지고, 127.0.0.1에서만 받으며, 디스크에 남기지 않는다."""
    port = free_port()
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    ours = (ZIGBEE / "mosquitto.conf").read_text(encoding="utf-8")
    assert "listener 1883 127.0.0.1" in ours
    (conf_dir / "flowrig.conf").write_text(ours.replace("listener 1883", f"listener {port}"))
    (tmp_path / "mosquitto.conf").write_text(
        f"persistence true\npersistence_location {tmp_path}/\nlog_dest stdout\n"
        f"user {os.environ.get('USER') or 'root'}\ninclude_dir {conf_dir}\n"
    )
    proc = subprocess.Popen(
        ["mosquitto", "-c", str(tmp_path / "mosquitto.conf")],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    def open_port():
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            return False

    try:
        assert wait_until(open_port)
        with Path("/proc/net/tcp").open() as f:
            listening = [ln.split()[1] for ln in f if ln.split()[3] == "0A"]
        assert [a for a in listening if a.endswith(f":{port:04X}")] == [f"0100007F:{port:04X}"]
    finally:
        proc.terminate()
        out, _ = proc.communicate(timeout=10)
    assert "Error" not in out and not (tmp_path / "mosquitto.db").exists()


# --- 진단·제거 ---------------------------------------------------------------------


def test_diagnose_hides_zigbee_network_key(tmp_path):
    """Zigbee2MQTT는 통신망 암호를 여러 줄 목록으로 적는다. 그 숫자가 하나도 나가지 않아야 한다."""
    dirs = {n: tmp_path / n for n in ("app", "etc", "state", "usb", "zhome", "zdata", "zrun")}
    for d in dirs.values():
        d.mkdir()
    (dirs["zhome"] / "app-abc").mkdir()
    (dirs["zhome"] / "app").symlink_to("app-abc")
    (dirs["zdata"] / "configuration.yaml").write_text(
        "version: 5\nmqtt:\n  base_topic: zigbee2mqtt\nadvanced:\n  network_key:\n"
        + "".join(f"    - {n}\n" for n in range(9001, 9017))
        + "  pan_id: 9100\n  ext_pan_id: [9201,\n    9202, 9203]\n  cache_state: false\n"
        "devices:\n  '0xa4c1380000000001':\n    friendly_name: flowrig_pump\n"
    )
    (dirs["zdata"] / "coordinator_backup.json").write_text('{"network_key": {"key": "9301"}}')
    (dirs["zrun"] / "status.json").write_text('{"state": "no_dongle"}')
    (dirs["etc"] / "zigbee.conf").write_text("ADAPTER=ember\n")
    done = subprocess.run(
        ["bash", str(DEPLOY / "diagnose.sh"), str(dirs["usb"])],
        env={
            "PATH": os.environ["PATH"],
            "FLOWRIG_APP": str(dirs["app"]),
            "FLOWRIG_ETC": str(dirs["etc"]),
            "FLOWRIG_STATE": str(dirs["state"]),
            "FLOWRIG_ZIGBEE_HOME": str(dirs["zhome"]),
            "FLOWRIG_ZIGBEE_DATA": str(dirs["zdata"]),
            "FLOWRIG_ZIGBEE_RUN": str(dirs["zrun"]),
            "LANG": "C.UTF-8",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    [archive] = dirs["usb"].glob("*.tar.gz")
    with tarfile.open(archive) as tar:
        texts = {
            Path(m.name).name: tar.extractfile(m).read().decode("utf-8", "replace")
            for m in tar.getmembers()
            if m.isfile()
        }
    config = texts["zigbee2mqtt-configuration.yaml"]
    assert not re.search(r"9[0123]\d\d", config), config
    assert "cache_state: false" in config and "friendly_name: flowrig_pump" in config
    assert "9301" not in "".join(texts.values())
    assert "no_dongle" in texts["pump.txt"] and "app-abc" in texts["pump.txt"]
    assert texts["zigbee.conf"] == "ADAPTER=ember\n"


def make_installed(root: Path) -> list[str]:
    parts = [
        "opt/flowrig-zigbee/app/x",
        "etc/systemd/system/flowrig-zigbee.service",
        "etc/systemd/system/mosquitto.service.d/flowrig.conf",
        "etc/systemd/system.conf.d/flowrig-watchdog.conf",
        "etc/mosquitto/conf.d/flowrig.conf",
    ]
    for rel in [
        *parts, "var/lib/flowrig-zigbee/configuration.yaml", "opt/flowrig/VERSION",
        "etc/flowrig/config.yaml", "etc/flowrig/zigbee.conf",
        "etc/systemd/system/flowrig.service", "var/lib/flowrig/flowrig.db",
    ]:  # fmt: skip
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    return parts


def uninstall(tmp: Path, *args, stdin=""):
    log = tmp / "calls.log"
    stubs = make_stubs(tmp / "bin", log, ("systemctl", "udevadm", "curl"))
    done = subprocess.run(
        ["bash", str(DEPLOY / "uninstall.sh"), *args],
        env={"PATH": f"{stubs}:{os.environ['PATH']}", "FLOWRIG_SYSROOT": str(tmp / "root")},
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return done, log.read_text().splitlines() if log.exists() else []


def test_uninstall_stops_flowrig_before_the_pump_link(tmp_path):
    """flowrig를 먼저 멈춘다(그때 펌프 끄기가 나간다). 연결 정보는 --purge에서만 지운다."""
    root = tmp_path / "root"
    parts = make_installed(root)
    done, calls = uninstall(tmp_path)
    assert done.returncode == 0, done.stderr
    assert not [p for p in parts if (root / p).exists()]
    stops = [c.split()[-1] for c in calls if c.startswith("systemctl disable --now")]
    assert stops.index("flowrig.service") < stops.index("flowrig-zigbee.service")
    assert "차단기를 직접 내리세요" in done.stdout
    assert (root / "var/lib/flowrig-zigbee/configuration.yaml").exists()
    done, _ = uninstall(tmp_path, "--purge", stdin="지우기\n")
    assert done.returncode == 0 and not (root / "var/lib/flowrig-zigbee").exists()


def test_uninstall_pump_only_keeps_sensor_program(tmp_path):
    root = tmp_path / "root"
    parts = make_installed(root)
    done, calls = uninstall(tmp_path, "--pump")
    assert done.returncode == 0, done.stderr
    assert not [p for p in parts if (root / p).exists()]
    for kept in ("opt/flowrig/VERSION", "etc/flowrig/config.yaml", "var/lib/flowrig/flowrig.db"):
        assert (root / kept).exists()
    assert (root / "etc/systemd/system/flowrig.service").exists()
    assert calls.index("systemctl try-restart flowrig.service") < calls.index(
        "systemctl disable --now flowrig-zigbee.service"
    )


# --- 지금 멈추면 안 되는가 -------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        ({"test": None}, ""),  # 펌프를 모르는 옛 판, 펌프가 없는 장치
        ({"test": None, "pump": None}, ""),
        ({"test": None, "pump": {"configured": False, "blocks_update": False}}, ""),
        ({"test": {"id": 1}, "pump": {"blocks_update": True}}, "test"),
        ({"test": None, "interrupted": {"id": 1}}, "test"),
        ({"test": None, "pump": {"blocks_update": True}}, "pump"),
        (None, ""),  # 응답이 없다
    ],
)
def test_busy_kind(status, kind):
    text = "" if status is None else json.dumps(status)
    done = run_lib('printf %s "$1" | busy_kind', text)
    assert done.stdout.strip() == kind and done.stderr == ""


def test_install_refuses_while_pump_is_on(pump_pi):
    """펌프가 켜져 있으면 설치(다시 시작)하지 않는다."""
    pi = pump_pi
    del pi.hooks["test_running"]  # 실제 함수를 쓴다
    pi.hooks["status_json"] = 'echo \'{"test": null, "pump": {"blocks_update": true}}\''
    before = pi.app.resolve()
    done = pi.run()
    assert done.returncode != 0 and "펌프를 끈 뒤에" in done.stderr
    assert pi.app.resolve() == before
    done = pi.run("--force")
    assert done.returncode == 0 and "펌프를 끕니다" in done.stdout
