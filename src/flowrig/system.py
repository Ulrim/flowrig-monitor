"""장치 자체에 관한 일: 끄기·다시 켜기, 시각, 화면 밝기, 시스템 정보, 살아 있음 알림.

권한은 설치 스크립트가 넣는 polkit·udev 규칙으로 받는다(서비스는 일반 사용자로 돈다).
개발 PC처럼 그런 것이 없는 곳에서는 모두 '이 실행 방식에서는 할 수 없습니다'로 알린다.
"""

from __future__ import annotations

import logging
import os
import platform
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Runner = Callable[[list[str], float], tuple[int, str]]

BACKLIGHT_ROOT = Path("/sys/class/backlight")
THERMAL_FILE = Path("/sys/class/thermal/thermal_zone0/temp")
BOOT_ID_FILE = Path("/proc/sys/kernel/random/boot_id")
CLOCK_REFRESH_S = 30.0
MIN_BRIGHTNESS_PCT = 10  # 화면이 꺼진 것처럼 보이지 않게 이보다 어둡게는 하지 않는다
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
EARLIEST_YEAR = 2025  # 이 프로그램이 나오기 전의 시각은 틀린 것이다
LATEST_YEAR = 2099
FAR_JUMP = timedelta(days=366)  # 이보다 크게 옮기려면 한 번 더 확인받는다


class DeviceError(Exception):
    """장치 동작을 수행하지 못했다. code로 까닭을 구분한다(화면이 분기하는 데 쓴다)."""

    def __init__(self, message: str, code: str = "failed") -> None:
        super().__init__(message)
        self.code = code


def run_command(args: list[str], timeout: float) -> tuple[int, str]:
    """명령을 실행해 (종료 코드, 출력)을 돌려준다. 없으면 127, 시간 초과면 124."""
    try:
        done = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return 124, "시간이 초과되었습니다"
    except OSError as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout if done.returncode == 0 else done.stderr or done.stdout)


def read_boot_id(path: Path = BOOT_ID_FILE) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def parse_local_time(text: str) -> datetime:
    """'YYYY-MM-DD HH:MM[:SS]'(T로 이어도 된다)를 장치 시간대의 시각으로 읽는다."""
    cleaned = text.strip().replace("T", " ")
    for fmt in (TIME_FORMAT, "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise DeviceError("날짜와 시각은 '2026-12-25 14:30:00'처럼 적어야 합니다.", code="bad_time")


class SystemControl:
    def __init__(
        self,
        runner: Runner | None = None,
        *,
        backlight_root: Path = BACKLIGHT_ROOT,
        thermal_file: Path = THERMAL_FILE,
        boot_id: str | None = None,
        now: Callable[[], datetime] = datetime.now,
        clock: Callable[[], float] = time.monotonic,
        allow_power: bool = True,
    ) -> None:
        self._run = runner or run_command
        self._backlight_root = backlight_root
        self._thermal_file = thermal_file
        self.boot_id = boot_id if boot_id is not None else read_boot_id()
        self._now = now
        self._clock = clock
        # 모의 모드에서는 개발 PC가 꺼지지 않게 전원·시각 명령을 아예 내리지 않는다
        self.allow_power = allow_power
        self._lock = threading.Lock()
        self._clock_info: dict[str, Any] = {"ntp_synchronized": None, "ntp_enabled": None}
        self._clock_read_at: float | None = None
        self._saved_pct: int | None = None  # 작업자가 정한 밝기(어둡게 하기 전의 값)
        self.dimmed = False

    # --- 전원 -------------------------------------------------------------------

    def power(self, action: str) -> None:
        """장치를 끄거나(poweroff) 다시 켠다(reboot)."""
        if action not in ("poweroff", "reboot"):
            raise ValueError(action)
        word = "끌" if action == "poweroff" else "다시 켤"
        if not self.allow_power:
            raise DeviceError(f"모의 모드에서는 장치를 {word} 수 없습니다.", code="unsupported")
        code, out = self._run(["systemctl", action], 15.0)
        if code == 127:
            raise DeviceError(
                f"이 실행 방식에서는 장치를 {word} 수 없습니다(설치된 장치에서만 됩니다).",
                code="unsupported",
            )
        if code != 0:
            log.error("systemctl %s 실패(%d): %s", action, code, out.strip())
            raise DeviceError(
                f"장치를 {word} 수 없습니다. 권한이 없거나 시스템이 거부했습니다. "
                "설치 스크립트를 다시 실행해 보세요.",
                code="denied",
            )

    # --- 시각 -------------------------------------------------------------------

    def refresh_clock(self) -> dict[str, Any]:
        """timedatectl로 인터넷 시각 맞춤 상태를 읽어 둔다. 명령이 없으면 모름(None)."""
        info: dict[str, Any] = {"ntp_synchronized": None, "ntp_enabled": None}
        code, out = self._run(["timedatectl", "show"], 5.0)
        if code == 0:
            values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            if "NTPSynchronized" in values:
                info["ntp_synchronized"] = values["NTPSynchronized"].strip() == "yes"
            if "NTP" in values:
                info["ntp_enabled"] = values["NTP"].strip() == "yes"
        with self._lock:
            self._clock_info = info
            self._clock_read_at = self._clock()
        return info

    def clock_info(self, max_age_s: float | None = None) -> dict[str, Any]:
        """마지막으로 읽어 둔 상태. max_age_s를 주면 그보다 오래됐을 때 다시 읽는다."""
        with self._lock:
            read_at = self._clock_read_at
            info = dict(self._clock_info)
        if max_age_s is not None and (read_at is None or self._clock() - read_at > max_age_s):
            return self.refresh_clock()
        return info

    def check_new_time(self, text: str, confirm: bool = False) -> datetime:
        """손으로 넣은 시각이 말이 되는지 본다."""
        new = parse_local_time(text)
        if not EARLIEST_YEAR <= new.year <= LATEST_YEAR:
            raise DeviceError(
                f"연도는 {EARLIEST_YEAR}년부터 {LATEST_YEAR}년 사이여야 합니다.", code="bad_time"
            )
        if not confirm and abs(new - self._now()) > FAR_JUMP:
            raise DeviceError(
                f"지금 장치 시각과 1년 넘게 다릅니다({new:%Y-%m-%d %H:%M}). "
                "맞으면 한 번 더 확인하세요.",
                code="confirm_required",
            )
        return new

    def set_time(self, new: datetime) -> None:
        """장치 시각을 손으로 맞춘다. 자동 맞춤을 잠깐 끄고 맞춘 뒤 다시 켠다."""
        if not self.allow_power:
            raise DeviceError("모의 모드에서는 장치 시각을 바꾸지 않습니다.", code="unsupported")
        code, out = self._run(["timedatectl", "set-ntp", "false"], 10.0)
        if code == 127:
            raise DeviceError(
                "이 실행 방식에서는 시각을 맞출 수 없습니다(설치된 장치에서만 됩니다).",
                code="unsupported",
            )
        try:
            if code != 0:
                log.error("timedatectl set-ntp false 실패(%d): %s", code, out.strip())
                raise DeviceError(
                    "시각을 맞출 권한이 없습니다. 설치 스크립트를 다시 실행해 보세요.",
                    code="denied",
                )
            code, out = self._run(["timedatectl", "set-time", new.strftime(TIME_FORMAT)], 10.0)
            if code != 0:
                log.error("timedatectl set-time 실패(%d): %s", code, out.strip())
                raise DeviceError("시각을 맞추지 못했습니다. 다시 시도해 보세요.", code="denied")
        finally:
            # 인터넷이 연결되면 다시 스스로 맞추도록 자동 맞춤은 늘 켜 둔다
            again, text = self._run(["timedatectl", "set-ntp", "true"], 10.0)
            if again != 0:
                log.warning("timedatectl set-ntp true 실패(%d): %s", again, text.strip())
        self.refresh_clock()

    # --- 화면 밝기 ----------------------------------------------------------------

    def _backlight(self) -> Path | None:
        try:
            entries = sorted(p for p in self._backlight_root.iterdir() if p.is_dir())
        except OSError:
            return None
        for entry in entries:
            if (entry / "brightness").exists() and (entry / "max_brightness").exists():
                return entry
        return None

    def brightness(self) -> dict[str, Any]:
        """지금 밝기. 이 화면이 밝기 조절을 지원하지 않으면 available이 False."""
        entry = self._backlight()
        off = {"available": False, "percent": None, "min_percent": MIN_BRIGHTNESS_PCT}
        if entry is None:
            return off
        try:
            top = int((entry / "max_brightness").read_text().strip())
            raw = int((entry / "brightness").read_text().strip())
        except (OSError, ValueError):
            return off
        if top <= 0:
            return off
        return {
            "available": True,
            "percent": max(0, min(100, round(raw * 100 / top))),
            "min_percent": MIN_BRIGHTNESS_PCT,
            "saved_percent": self._saved_pct,
            "dimmed": self.dimmed,
        }

    def set_brightness(self, percent: int, dim: bool = False) -> dict[str, Any]:
        """밝기를 바꾼다. dim이면 '잠시 어둡게'라서 작업자가 정한 값은 그대로 기억한다."""
        entry = self._backlight()
        if entry is None:
            raise DeviceError("이 화면은 밝기 조절을 지원하지 않습니다.", code="unsupported")
        percent = max(MIN_BRIGHTNESS_PCT, min(100, int(percent)))
        try:
            top = int((entry / "max_brightness").read_text().strip())
            raw = max(1, round(top * percent / 100))  # 0(꺼짐)은 절대 쓰지 않는다
            (entry / "brightness").write_text(str(raw))
        except (OSError, ValueError) as exc:
            log.warning("밝기 변경 실패: %s", exc)
            raise DeviceError(
                "밝기를 바꾸지 못했습니다. 권한이 없으면 설치 스크립트를 다시 실행해 보세요.",
                code="denied",
            ) from exc
        if dim:
            self.dimmed = True
        else:
            self._saved_pct, self.dimmed = percent, False
        return self.brightness()

    def restore_brightness(self) -> None:
        """잠시 어둡게 한 화면을 작업자가 정한 밝기로 돌린다(새 경보가 났을 때 등)."""
        if not self.dimmed:
            return
        self.dimmed = False
        try:
            self.set_brightness(self._saved_pct or 100)
        except DeviceError:
            pass

    def remember_brightness(self, percent: int | None) -> None:
        """지난 실행에서 정한 밝기를 다시 적용한다(부팅하면 밝기가 기본값으로 돌아간다)."""
        if percent is None:
            return
        try:
            self.set_brightness(percent)
        except DeviceError:
            self._saved_pct = max(MIN_BRIGHTNESS_PCT, min(100, int(percent)))

    # --- 정보 -------------------------------------------------------------------

    def cpu_temp_c(self) -> float | None:
        try:
            return round(int(self._thermal_file.read_text().strip()) / 1000, 1)
        except (OSError, ValueError):
            return None

    @staticmethod
    def system_uptime_s() -> float | None:
        try:
            return float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    @staticmethod
    def os_name() -> str:
        try:
            for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
        return platform.system()

    @staticmethod
    def model() -> str | None:
        try:
            text = Path("/proc/device-tree/model").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return text.strip("\x00 \n") or None

    def info(self) -> dict[str, Any]:
        return {
            "hostname": socket.gethostname(),
            "model": self.model(),
            "os": self.os_name(),
            "kernel": platform.release(),
            "python": platform.python_version(),
            "cpu_temp_c": self.cpu_temp_c(),
            "system_uptime_s": self.system_uptime_s(),
        }


# --- systemd에 살아 있음을 알리기 ---------------------------------------------------


def sd_notify(state: str, env: dict[str, str] | None = None) -> bool:
    """systemd 알림 소켓에 한 줄을 보낸다. NOTIFY_SOCKET이 없으면 아무것도 하지 않는다.

    서비스 유닛이 Type=notify / WatchdogSec을 쓰도록 바뀌었을 때만 뜻이 있다.
    지금 유닛(Type=simple)에서는 소켓이 없어 그냥 False를 돌려준다.
    """
    address = (os.environ if env is None else env).get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode("utf-8"), address)
    except OSError:
        return False
    return True
