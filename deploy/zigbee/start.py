#!/usr/bin/python3
"""펌프 차단기 통신(Zigbee2MQTT)을 켠다. flowrig-zigbee.service가 실행한다.

켤 때마다 Zigbee 동글을 찾아(이름으로만 찾고, 통신 포트를 열어 보지 않는다) 자리와 종류를 정한 뒤
Zigbee2MQTT로 바뀐다(exec). 동글이 없으면 꺼지지 않고 꽂을 때까지 조용히 기다린다. 동글을 뽑으면
Zigbee2MQTT가 스스로 꺼지고, systemd가 이 파일을 다시 실행해 또 기다린다.

직접 정하기: /etc/flowrig/zigbee.conf (글자로만 읽는다. 실행하지 않는다)
    PORT=/dev/serial/by-id/usb-...    동글의 자리
    ADAPTER=zstack                    동글의 종류. zstack: ZBDongle-P 등 TI 칩,
                                      ember: ZBDongle-E 등 Silicon Labs 칩

지금 상황은 /run/flowrig-zigbee/status.json에 남긴다(누구나 읽을 수 있고 비밀 값은 없다).
표준 라이브러리만 쓴다.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

ENV = os.environ.get
DEV = Path(ENV("FLOWRIG_ZB_DEV", "/dev"))
SYS = Path(ENV("FLOWRIG_ZB_SYS", "/sys"))
CONF = Path(ENV("FLOWRIG_ZB_CONF", "/etc/flowrig/zigbee.conf"))
HOME = Path(ENV("FLOWRIG_ZB_HOME", "/opt/flowrig-zigbee"))
DATA = Path(ENV("FLOWRIG_ZB_DATA", "/var/lib/flowrig-zigbee"))
RUN = Path(ENV("FLOWRIG_ZB_RUN", "/run/flowrig-zigbee"))
JOURNALCTL = ENV("FLOWRIG_ZB_JOURNALCTL", "/usr/bin/journalctl")
BROKER = ("127.0.0.1", int(ENV("FLOWRIG_ZB_BROKER_PORT", "1883")))
POLL_S = float(ENV("FLOWRIG_ZB_POLL_S", "2"))
QUICK_EXIT_S = 90.0  # 이보다 빨리 꺼지면 '켜자마자 꺼짐'으로 센다
SLOW_AFTER = 6  # 연달아 이만큼 켜자마자 꺼지면
SLOW_WAIT_S = 50.0  # 다시 켜기 전에 더 쉰다(기록과 SD 카드를 채우지 않게)

ADAPTERS = ("zstack", "ember")
ZIGBEE_TEXT = re.compile(r"sonoff|itead|zigbee|zbdongle|dongle.*(mg21|mg24|cc2652|cc2674)")
# ZBDongle-E가 쓰는 변환 칩. 이름이 'USB Single Serial'로만 나오기도 하고, 같은 칩을 쓰는 센서용
# RS485 컨버터도 있다. 이 번호만으로는 동글이라고 하지 않는다(flowrig의 serialports와 같은 규칙)
CH9102 = "1a86:55d4"
# Zigbee2MQTT가 펌웨어 때문에 동글을 거절할 때 남기는 말(EZSP 13 = 펌웨어 7.4)
EZSP_REFUSED = re.compile(
    r"EZSP protocol version \((\d+)\) is not supported by Host \[(\d+)-(\d+)\]"
)


# --- 동글 찾기 ------------------------------------------------------------------


def usb_info(tty: str) -> dict[str, str]:
    """sysfs에서 USB 장치의 제조사·제품 이름·번호를 읽는다(포트를 열지 않는다)."""
    here = (SYS / "class/tty" / tty / "device").resolve()
    for folder in (here, *here.parents):
        if (folder / "idVendor").is_file():
            info = {}
            for key in ("idVendor", "idProduct", "manufacturer", "product"):
                try:
                    info[key] = (folder / key).read_text(errors="replace").strip()
                except OSError:
                    info[key] = ""
            return info
        if folder == SYS:
            break
    return {}


def list_ports() -> list[dict[str, str]]:
    """꽂혀 있는 USB 직렬 장치들. by-id 이름을 먼저 쓴다(꽂는 순서에 따라 바뀌지 않는다)."""
    ports, seen = [], set()
    by_id = DEV / "serial/by-id"
    names = sorted(by_id.iterdir()) if by_id.is_dir() else []
    names += sorted([*DEV.glob("ttyUSB*"), *DEV.glob("ttyACM*")])
    for path in names:
        real = path.resolve()
        if real in seen or not real.exists():
            continue
        seen.add(real)
        info = usb_info(real.name)
        text = " ".join((path.name, info.get("manufacturer", ""), info.get("product", ""))).lower()
        usb_id = f"{info.get('idVendor', '')}:{info.get('idProduct', '')}".lower()
        ports.append({"port": str(path), "text": text, "usb_id": usb_id})
    return ports


def is_zigbee(port: dict[str, str]) -> bool:
    return bool(ZIGBEE_TEXT.search(port["text"])) or port["usb_id"] == CH9102


def adapter_of(port: dict[str, str]) -> str | None:
    """동글의 종류. 이름으로 알 수 없으면 None(짐작하지 않는다)."""
    text = port["text"]
    if re.search(r"(^|[ _])cc26\d\d", text):
        return "zstack"
    if re.search(r"mg21|mg24|plus[ _]v2(\b|_)", text) or port["usb_id"] == CH9102:
        return "ember"
    if re.search(r"sonoff.*plus|zbdongle-p", text):
        return "zstack"
    if "zbdongle-e" in text:
        return "ember"
    return None


def read_override() -> dict[str, str]:
    """zigbee.conf의 PORT·ADAPTER. 없거나 읽지 못하면 빈 값."""
    try:
        lines = CONF.read_text(errors="replace").splitlines()
    except OSError:
        return {}
    found = {}
    for line in lines:
        key, sep, value = line.partition("=")
        value = value.split("#")[0].strip().strip("\"'")
        if sep and key.strip() in ("PORT", "ADAPTER") and value:
            found[key.strip()] = value
    return found


def choose() -> dict:
    """쓸 동글을 정한다. state가 ok일 때만 port·adapter가 모두 있다."""
    ports = list_ports()
    override = read_override()
    port, adapter = override.get("PORT"), override.get("ADAPTER")
    result = {
        "port": port,
        "adapter": adapter,
        "source": "manual" if override else "auto",
        "candidates": [
            {"port": p["port"], "zigbee": is_zigbee(p), "adapter": adapter_of(p)} for p in ports
        ],
    }

    def answer(state: str, message: str) -> dict:
        return {**result, "state": state, "message": message}

    if adapter is not None and adapter not in ADAPTERS:
        return answer("bad_override", f"{CONF}의 ADAPTER는 zstack 또는 ember여야 합니다: {adapter}")
    if port is not None:
        if not re.fullmatch(re.escape(str(DEV)) + r"/[\w./:+-]+", port) or ".." in port:
            return answer("bad_override", f"{CONF}의 PORT가 올바르지 않습니다: {port}")
        if not Path(port).exists():
            return answer(
                "no_dongle",
                f"정해 둔 자리에 Zigbee 동글이 없습니다({port}). 꽂을 때까지 기다립니다.",
            )
        same = [p for p in ports if Path(p["port"]).resolve() == Path(port).resolve()]
        chosen = same[0] if same else {"port": port, "text": port.lower(), "usb_id": ":"}
    else:
        found = [p for p in ports if is_zigbee(p)]
        named = [p for p in found if ZIGBEE_TEXT.search(p["text"])]
        if len(named) == 1:  # 이름이 분명한 것이 하나면 번호만 비슷한 것은 보지 않는다
            found = named
        if not found:
            return answer(
                "no_dongle",
                "Zigbee 동글을 찾지 못했습니다. USB에 꽂을 때까지 기다립니다"
                "(센서 값에는 영향이 없습니다).",
            )
        if not named and len(found) == len(ports):
            # 센서용 컨버터일 수도 있다. 잘못 열면 센서 통신이 망가지므로 짐작하지 않는다
            return answer(
                "choose_dongle",
                "꽂혀 있는 장치가 Zigbee 동글인지 센서용 변환기인지 알 수 없습니다"
                f"({', '.join(p['port'] for p in found)}). 둘 다 꽂으면 스스로 가려냅니다. "
                f"그래도 같으면 {CONF}에 PORT=를 적으세요.",
            )
        if len(found) > 1:
            names = ", ".join(p["port"] for p in found)
            return answer(
                "choose_dongle",
                f"Zigbee 동글로 보이는 장치가 여러 개입니다({names}). {CONF}에 PORT=를 적으세요.",
            )
        chosen = found[0]
    result["port"] = chosen["port"]
    result["adapter"] = adapter or adapter_of(chosen)
    if result["adapter"] is None:
        return answer(
            "choose_adapter",
            f"동글의 종류를 알 수 없습니다({chosen['port']}). "
            f"{CONF}에 ADAPTER=zstack 또는 ember를 적으세요.",
        )
    if not os.access(chosen["port"], os.R_OK | os.W_OK):
        return answer("no_permission", f"동글을 쓸 권한이 없습니다: {chosen['port']}")
    return answer("ok", f"Zigbee 동글: {chosen['port']} (종류 {result['adapter']})")


# --- 상태 파일 ------------------------------------------------------------------


def read_status() -> dict:
    try:
        data = json.loads((RUN / "status.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(data: dict) -> None:
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        tmp = RUN / "status.json.tmp"
        at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        tmp.write_text(json.dumps({**data, "at": at}, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o644)
        tmp.replace(RUN / "status.json")
    except OSError as err:
        print(f"상태 파일을 쓰지 못했습니다: {err}", flush=True)


class Reporter:
    """같은 말을 되풀이하지 않는다: 상황이 바뀔 때만 기록과 상태 파일에 남긴다."""

    def __init__(self, quick_exits: int) -> None:
        self.last: dict | None = None
        self.quick_exits = quick_exits

    def __call__(self, info: dict, **extra) -> None:
        if info != self.last:
            print(info["message"], flush=True)
            self.last = info
        elif not extra:
            return
        write_status({**info, "quick_exits": self.quick_exits, **extra})


# --- 설정 파일 ------------------------------------------------------------------


def looks_whole(path: Path) -> bool:
    """설정 파일이 온전한가. 쓰는 중에 전원이 나가면 비거나 0으로 채워진 파일이 남는다."""
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    return b"\0" not in raw and b"network_key:" in raw and b"mqtt:" in raw


def copy_private(source: Path, dest: Path) -> None:
    """이 서비스 사용자만 읽게 복사한다(통신망 암호가 있다). 끊겨도 반쪽이 남지 않는다."""
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(source.read_bytes())
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(dest)


def prepare_config() -> None:
    """설정 파일이 없으면 만들고, 깨졌으면 마지막으로 온전했던 것으로 되돌린다."""
    config, good = DATA / "configuration.yaml", DATA / "configuration.yaml.good"
    if looks_whole(config):
        if not good.is_file() or good.read_bytes() != config.read_bytes():
            copy_private(config, good)
        return
    if looks_whole(good):
        print("설정 파일이 깨져 있어 마지막으로 온전했던 것으로 되돌립니다", flush=True)
        copy_private(good, config)
        return
    if config.exists():
        config.replace(DATA / "configuration.yaml.broken")
        print("설정 파일이 깨져 새로 만듭니다. 차단기를 다시 연결해야 합니다", flush=True)
    copy_private(Path(__file__).resolve().parent / "configuration.yaml", config)


def z2m_env(port: str, adapter: str) -> dict[str, str]:
    """Zigbee2MQTT에 넘길 환경. 안전에 관계된 설정은 파일에 무엇이 적혀 있든 여기 값이 이긴다."""
    forced = {
        "SERIAL_PORT": port,
        "SERIAL_ADAPTER": adapter,
        "MQTT_BASE_TOPIC": "zigbee2mqtt",
        "MQTT_SERVER": f"mqtt://{BROKER[0]}:{BROKER[1]}",
        "FRONTEND_ENABLED": "false",
        "HOMEASSISTANT_ENABLED": "false",
        "AVAILABILITY_ENABLED": "false",
        "OTA_DISABLE_AUTOMATIC_UPDATE_CHECK": "true",
        "DEVICE_OPTIONS": '{"optimistic": false, "retain": false}',
        "ADVANCED_CACHE_STATE": "false",
        "ADVANCED_CACHE_STATE_PERSISTENT": "false",
        "ADVANCED_CACHE_STATE_SEND_ON_STARTUP": "false",
        "ADVANCED_OUTPUT": "json",
        "ADVANCED_LAST_SEEN": "disable",
        "ADVANCED_ENABLE_EXTERNAL_JS": "false",
        "ADVANCED_LOG_OUTPUT": '["console"]',
    }
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(DATA),
        "LANG": "C.UTF-8",
        "NODE_ENV": "production",
        "ZIGBEE2MQTT_DATA": str(DATA),
        # 설정이 잘못됐을 때 안내 웹 화면(0.0.0.0:8080, flowrig와 같은 포트)을 열지 않는다
        "Z2M_ONBOARD_NO_SERVER": "1",
        "Z2M_ONBOARD_NO_FAILURE_PAGE": "1",
        **{f"ZIGBEE2MQTT_CONFIG_{k}": v for k, v in forced.items()},
    }


# --- 순서 -----------------------------------------------------------------------


def broker_ready() -> bool:
    try:
        with socket.create_connection(BROKER, timeout=2):
            return True
    except OSError:
        return False


def count_quick_exits(before: dict) -> int:
    """바로 앞 실행이 켜자마자 꺼졌으면 그 횟수를 하나 올린다(제대로 돌았으면 0)."""
    started = before.get("started_mono")
    if before.get("state") != "started" or not isinstance(started, (int, float)):
        return 0
    if 0 <= time.monotonic() - started < QUICK_EXIT_S:
        return int(before.get("quick_exits") or 0) + 1
    return 0


def firmware_problem(run_id: object) -> str | None:
    """바로 앞 실행이 동글 펌웨어 때문에 꺼졌으면 할 일을 알려 준다(기록을 못 읽으면 None)."""
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        return None
    command = [JOURNALCTL, "-q", "-o", "cat", "-n", "300", f"_SYSTEMD_INVOCATION_ID={run_id}"]
    try:
        done = subprocess.run(command, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    found = EZSP_REFUSED.search(done.stdout.decode(errors="replace"))
    if not found:
        return None
    if int(found[1]) < int(found[2]):
        return "동글 펌웨어가 오래되었습니다. PC에서 7.4 이상으로 올린 뒤 다시 꽂으세요."
    return "동글 펌웨어가 이 프로그램보다 새것입니다. 프로그램을 업데이트해야 합니다."


def main() -> int:
    if "--check" in sys.argv[1:]:  # 진단용: 무엇을 고르는지 보여 주기만 한다
        print(json.dumps(choose(), ensure_ascii=False, indent=1))
        return 0
    node, app = HOME / "node/bin/node", HOME / "app/node_modules/zigbee2mqtt"
    before = read_status()
    quick = count_quick_exits(before)
    report = Reporter(quick)
    if not node.exists() or not (app / "index.js").exists():
        message = "Zigbee 통신 프로그램이 설치되지 않았습니다. install-pump.sh를 다시 실행하세요."
        report({"state": "not_installed", "message": message})
        return 1
    problem = firmware_problem(before.get("run_id")) if quick else None
    if problem:
        print(problem, flush=True)
    if quick >= SLOW_AFTER:
        print(f"켜자마자 꺼지는 일이 {quick}번 이어져 잠시 쉬었다가 다시 켭니다", flush=True)
        time.sleep(SLOW_WAIT_S)
    while True:
        info = choose()
        if info["state"] == "ok":
            if broker_ready():
                break
            message = "이 장치 안의 중계(mosquitto)가 아직 응답하지 않습니다. 기다립니다."
            info = {**info, "state": "waiting_broker", "message": message}
        report(info)
        time.sleep(POLL_S)
    prepare_config()
    report(
        {**info, "state": "started"},
        started_mono=time.monotonic(),
        run_id=ENV("INVOCATION_ID"),
        firmware=problem,
    )
    os.chdir(app)
    os.execve(node, [str(node), "index.js"], z2m_env(info["port"], info["adapter"]))


if __name__ == "__main__":
    sys.exit(main())
