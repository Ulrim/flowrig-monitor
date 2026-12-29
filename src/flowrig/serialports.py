"""꽂혀 있는 USB 직렬 장치를 가려낸다: 센서용 RS485 컨버터인가, 펌프 차단기용 Zigbee 동글인가.

포트를 열어 보지 않고 이름(/dev/serial/by-id)과 sysfs의 제조사·제품 글자·번호만 본다.
Zigbee 동글을 센서 포트로 잘못 열면 차단기 통신이 끊기고, 반대로 두 개가 꽂혔다고 멈추면
센서 값이 모두 사라진다. deploy/zigbee/start.py도 같은 규칙을 쓴다.

변환 칩 CH9102(1a86:55d4)는 ZBDongle-E에도, 시중의 RS485 컨버터에도 쓰인다. 이름에 단서가
없으면 이것만으로 동글이라고 하지 않고, 함께 꽂힌 것을 보고 정한다(_settle 참조).

확인:  python -m flowrig.serialports     (포트를 열지 않고 가려낸 결과만 보여 준다)
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ZIGBEE = "zigbee"
OTHER = "other"

DEV_ROOT = Path("/dev")
SYS_ROOT = Path("/sys")
# 펌프 통신 서비스(flowrig-zigbee)가 쓰는 동글의 자리. 이름만으로 알 수 없는 동글도 여기로 안다
ZIGBEE_CONF = Path("/etc/flowrig/zigbee.conf")
ZIGBEE_STATUS = Path("/run/flowrig-zigbee/status.json")

_ZIGBEE_TEXT = re.compile(r"sonoff|itead|zigbee|zbdongle|dongle.*(mg21|mg24|cc2652|cc2674)")
# ZBDongle-E가 쓰는 변환 칩(CH9102F). 이름이 'USB Single Serial'로만 나오기도 한다.
# 같은 칩을 쓰는 RS485 컨버터도 있으므로 이 번호는 '동글일 수 있다'는 뜻일 뿐이다
_MAYBE_ZIGBEE_USB_IDS = frozenset({"1a86:55d4"})


@dataclass(frozen=True)
class PortInfo:
    port: str  # 쓸 경로(by-id가 있으면 by-id)
    real: str  # 실제 장치 파일
    kind: str  # zigbee | other
    adapter: str | None  # zstack | ember | None(모름). zigbee일 때만 뜻이 있다
    text: str  # 이름·제조사·제품 글자(소문자)
    usb_id: str  # "10c4:ea60"


def _usb_info(tty: str, sys_root: Path) -> dict[str, str]:
    here = (sys_root / "class/tty" / tty / "device").resolve()
    for folder in (here, *here.parents):
        if (folder / "idVendor").is_file():
            info = {}
            for key in ("idVendor", "idProduct", "manufacturer", "product"):
                try:
                    info[key] = (folder / key).read_text(errors="replace").strip()
                except OSError:
                    info[key] = ""
            return info
        if folder == sys_root:
            break
    return {}


def is_zigbee(text: str) -> bool:
    """이름만으로 Zigbee 동글이 분명한가."""
    return bool(_ZIGBEE_TEXT.search(text.lower()))


def _settle(sure: list[bool], maybe: list[bool], reserved: bool, pump: bool) -> list[bool]:
    """꽂힌 것들을 함께 보고 동글인지 정한다. maybe는 번호만으로는 알 수 없는 것.

    - 동글이 따로 분명하면(이름, 또는 펌프 통신이 쓰기로 한 자리) 남은 것은 센서용이다.
    - 다른 컨버터가 함께 꽂혀 있으면 그쪽이 센서용이고 이것이 동글이다.
    - 이것뿐이면, 펌프 부품을 설치한 장치에서는 동글일 수 있어 열지 않는다. 펌프를 쓰지 않는
      장치에서는 센서용 컨버터다.
    """
    if any(sure) or reserved:
        dongle = False
    elif any(not s and not m for s, m in zip(sure, maybe, strict=True)):
        dongle = True
    else:
        dongle = pump
    return [s or (m and dongle) for s, m in zip(sure, maybe, strict=True)]


def adapter_of(text: str, usb_id: str) -> str | None:
    """동글의 칩 종류. 이름으로 알 수 없으면 None(짐작하지 않는다)."""
    text = text.lower()
    if re.search(r"(^|[ _])cc26\d\d", text):
        return "zstack"
    if re.search(r"mg21|mg24|plus[ _]v2(\b|_)", text) or usb_id.lower() in _MAYBE_ZIGBEE_USB_IDS:
        return "ember"
    if re.search(r"sonoff.*plus|zbdongle-p", text):
        return "zstack"
    if "zbdongle-e" in text:
        return "ember"
    return None


def reserved_ports(conf: Path | None = None, status: Path | None = None) -> set[str]:
    """펌프 통신 서비스가 쓰기로 한(쓰고 있는) 포트의 실제 경로. 파일이 없으면 빈 집합."""
    found: set[str] = set()
    try:
        for line in (conf or ZIGBEE_CONF).read_text(errors="replace").splitlines():
            key, sep, value = line.partition("=")
            value = value.split("#")[0].strip().strip("\"'")
            if sep and key.strip() == "PORT" and value:
                found.add(str(Path(value).resolve()))
    except OSError:
        pass
    data = service_status(status)
    if data.get("port"):
        found.add(str(Path(str(data["port"])).resolve()))
    return found


def service_status(path: Path | None = None) -> dict[str, Any]:
    """펌프 통신 서비스가 남긴 상황(state, message, port, adapter …). 없으면 빈 값."""
    try:
        data = json.loads((path or ZIGBEE_STATUS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def list_ports(
    dev_root: Path | None = None,
    sys_root: Path | None = None,
    reserved: set[str] | None = None,
    pump: bool | None = None,
) -> list[PortInfo]:
    """꽂혀 있는 USB 직렬 장치 전부. by-id 이름을 먼저 쓰고 같은 장치는 한 번만 준다.

    pump는 펌프 통신 부품을 설치한 장치인가(비우면 설치 때 생기는 파일로 안다).
    """
    dev = dev_root or DEV_ROOT
    sys_dir = sys_root or SYS_ROOT
    taken = reserved_ports() if reserved is None else reserved
    by_id = dev / "serial/by-id"
    try:
        paths = sorted(by_id.iterdir())
    except OSError:
        paths = []
    paths += sorted(dev.glob("ttyUSB*")) + sorted(dev.glob("ttyACM*"))
    if pump is None:
        pump = ZIGBEE_CONF.exists() or ZIGBEE_STATUS.exists()
    found: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for path in paths:
        real = path.resolve()
        if str(real) in seen or not real.exists():
            continue
        seen.add(str(real))
        info = _usb_info(real.name, sys_dir)
        text = " ".join((path.name, info.get("manufacturer", ""), info.get("product", ""))).lower()
        usb_id = f"{info.get('idVendor', '')}:{info.get('idProduct', '')}".lower()
        found.append((str(path), str(real), text, usb_id))
    sure = [is_zigbee(text) or real in taken for _, real, text, _ in found]
    maybe = [
        usb_id in _MAYBE_ZIGBEE_USB_IDS and not s
        for (*_, usb_id), s in zip(found, sure, strict=True)
    ]
    return [
        PortInfo(
            port,
            real,
            ZIGBEE if zigbee else OTHER,
            adapter_of(text, usb_id) if zigbee else None,
            text,
            usb_id,
        )
        for (port, real, text, usb_id), zigbee in zip(
            found, _settle(sure, maybe, bool(taken), pump), strict=True
        )
    ]


def sensor_ports() -> list[str]:
    """센서용(RS485)으로 볼 수 있는 포트. Zigbee 동글은 뺀다.

    by-id 이름이 있는 것을 먼저 쓴다(꽂는 순서에 따라 바뀌지 않는다). 하나도 없을 때만
    ttyUSB, 그다음 ttyACM을 본다.
    """
    others = [p.port for p in list_ports() if p.kind == OTHER]
    for mark in ("/serial/by-id/", "/ttyUSB", "/ttyACM"):
        found = [p for p in others if mark in p]
        if found:
            return found
    return []


def choose_dongle(port: str, adapter: str, conf: Path | None = None) -> None:
    """작업자가 고른 동글을 적어 둔다. 통신 서비스가 몇 초 안에 읽어 쓴다.

    지금 꽂혀 있는 것 중에서만 고를 수 있다. 쓸 수 없으면 ValueError·OSError.
    """
    if adapter not in ("zstack", "ember"):
        raise ValueError("동글의 종류는 zstack 또는 ember여야 합니다")
    if port not in {p.port for p in list_ports()}:
        raise ValueError("고른 자리에 USB 장치가 없습니다")
    path = conf or ZIGBEE_CONF
    # 폴더는 root의 것이라 새 파일을 만들 수 없다. 있는 파일의 내용만 고친다
    path.write_text(
        f"# 설정 화면에서 고른 Zigbee 동글\nPORT={port}\nADAPTER={adapter}\n", encoding="utf-8"
    )


def zigbee_real_ports() -> set[str]:
    """설정에 직접 적었더라도 센서용으로 열면 안 되는 포트.

    이름이 분명하거나 펌프 통신이 쓰기로 한 것만이다. 짐작한 것까지 막으면 센서용 컨버터를
    직접 적어 바로잡을 길이 없어진다.
    """
    return {p.real for p in list_ports() if is_zigbee(p.text)} | reserved_ports()


if __name__ == "__main__":
    print(json.dumps([asdict(p) for p in list_ports()], ensure_ascii=False, indent=1))
