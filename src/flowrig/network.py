"""망 연결(이더넷·와이파이) 상태 보기와 와이파이 연결.

라즈베리파이 OS의 NetworkManager(nmcli)를 쓴다. 이더넷은 선을 꽂으면 자동으로 잡히므로
보여 주기만 하고, 와이파이는 화면에서 고르고 비밀번호를 넣어 연결한다.
nmcli가 없는 곳(개발 PC 등)에서는 '지원하지 않음'으로 알린다.
"""

from __future__ import annotations

import re
import shutil
import socket
import subprocess
from collections.abc import Callable
from typing import Any

Runner = Callable[[list[str], float], tuple[int, str]]

_SPLIT = re.compile(r"(?<!\\):")
_TYPE_TEXT = {"ethernet": "이더넷", "wifi": "와이파이"}


class NetworkError(Exception):
    pass


def run_nmcli(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        done = subprocess.run(
            ["nmcli", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        return 124, "시간이 초과되었습니다"
    except OSError as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout if done.returncode == 0 else done.stderr or done.stdout)


def _fields(line: str) -> list[str]:
    """nmcli -t 출력 한 줄을 나눈다. 값 안의 ':'는 '\\:'로 온다."""
    return [part.replace("\\:", ":").replace("\\\\", "\\") for part in _SPLIT.split(line)]


class Network:
    def __init__(self, runner: Runner | None = None, available: bool | None = None) -> None:
        self._run = runner or run_nmcli
        self.available = (shutil.which("nmcli") is not None) if available is None else available

    def _nmcli(self, args: list[str], timeout: float = 10.0) -> str:
        if not self.available:
            raise NetworkError("이 기기에서는 와이파이 설정을 지원하지 않습니다")
        code, out = self._run(args, timeout)
        if code != 0:
            raise NetworkError(out.strip() or f"nmcli 오류 {code}")
        return out

    def status(self) -> dict[str, Any]:
        """이더넷·와이파이 장치별 연결 상태와 주소."""
        if not self.available:
            return {"available": False, "devices": []}
        try:
            out = self._nmcli(
                [
                    "-t",
                    "-f",
                    "GENERAL.DEVICE,GENERAL.TYPE,GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS",
                    "device",
                    "show",
                ]
            )
        except NetworkError as exc:
            return {"available": True, "devices": [], "error": str(exc)}
        devices: list[dict[str, Any]] = []
        current: dict[str, Any] = {}
        for line in [*out.splitlines(), ""]:
            if not line.strip():
                if current.get("type") in _TYPE_TEXT:
                    devices.append(current)
                current = {}
                continue
            key, _, value = line.partition(":")
            value = value.replace("\\:", ":")
            if key == "GENERAL.DEVICE":
                current = {"device": value, "addresses": [], "connected": False, "name": None}
            elif key == "GENERAL.TYPE":
                current["type"] = value
                current["type_text"] = _TYPE_TEXT.get(value, value)
            elif key == "GENERAL.STATE":
                current["connected"] = value.startswith("100")
            elif key == "GENERAL.CONNECTION":
                current["name"] = value if value not in ("", "--") else None
            elif key.startswith("IP4.ADDRESS"):
                current.setdefault("addresses", []).append(value.split("/")[0])
        devices.sort(key=lambda d: d["type"])
        return {"available": True, "devices": devices}

    def scan(self) -> list[dict[str, Any]]:
        """주변 와이파이 목록(센 것부터). 같은 이름은 가장 센 것 하나만."""
        out = self._nmcli(
            [
                "-t",
                "-f",
                "IN-USE,SSID,SIGNAL,SECURITY",
                "device",
                "wifi",
                "list",
                "--rescan",
                "yes",
            ],
            timeout=25.0,
        )
        best: dict[str, dict[str, Any]] = {}
        for line in out.splitlines():
            parts = _fields(line)
            if len(parts) < 4 or not parts[1]:
                continue
            signal = int(parts[2]) if parts[2].isdigit() else 0
            item = {
                "ssid": parts[1],
                "signal": signal,
                "secured": parts[3] not in ("", "--"),
                "in_use": parts[0].strip() == "*",
            }
            old = best.get(item["ssid"])
            if old is None or item["in_use"] or (signal > old["signal"] and not old["in_use"]):
                best[item["ssid"]] = item
        return sorted(best.values(), key=lambda n: (not n["in_use"], -n["signal"]))

    def connect(self, ssid: str, password: str | None = None) -> None:
        if not ssid or len(ssid.encode("utf-8")) > 32:
            raise NetworkError("와이파이 이름이 올바르지 않습니다")
        if password is not None and not 8 <= len(password) <= 63:
            raise NetworkError("비밀번호는 8~63자입니다")
        args = ["device", "wifi", "connect", ssid]
        if password:
            args += ["password", password]
        try:
            self._nmcli(args, timeout=45.0)
        except NetworkError as exc:
            text = str(exc)
            if "Secrets were required" in text or "property is invalid" in text:
                raise NetworkError("비밀번호가 맞지 않습니다") from exc
            if "No network with SSID" in text:
                raise NetworkError("그 와이파이를 찾지 못했습니다. 다시 찾아보세요") from exc
            if "not authorized" in text.lower():
                raise NetworkError(
                    "와이파이를 바꿀 권한이 없습니다. 설치 스크립트를 다시 실행하세요"
                ) from exc
            raise NetworkError(f"연결하지 못했습니다: {text.strip().splitlines()[-1]}") from exc


def lan_addresses() -> list[str]:
    """이 기기가 망에서 쓰는 IPv4 주소. 망에 연결되어 있지 않으면 빈 목록."""
    found: list[str] = []
    # 실제로 보내지는 것은 없다. 바깥으로 나갈 때 쓰는 주소만 알아낸다
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("10.254.254.254", 9))
            found.append(sock.getsockname()[0])
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    return [ip for ip in dict.fromkeys(found) if not ip.startswith("127.")]
