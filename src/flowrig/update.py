"""프로그램 갱신: 지금 판, 마지막 갱신 결과, '지금 갱신' 실행.

실제 갱신은 root로 도는 deploy/update.sh가 한다. 여기서는 그 결과 파일을 읽고,
systemd에 갱신 서비스를 시작해 달라고 부탁만 한다.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

UPDATE_UNIT = "flowrig-update-now.service"
STATUS_FILE = "update_status.json"


class UpdateError(Exception):
    """갱신을 시작하지 못했을 때."""


def app_dir() -> Path:
    """설치 폴더. 서비스는 /opt/flowrig에서 실행된다."""
    return Path(os.environ.get("FLOWRIG_APP", Path.cwd()))


def read_version(directory: Path | None = None) -> dict[str, str | None]:
    """설치할 때 적어 둔 판(커밋)과 설치 시각. 개발 실행처럼 파일이 없으면 None."""
    try:
        parts = ((directory or app_dir()) / "VERSION").read_text(encoding="utf-8").split()
    except OSError:
        parts = []
    return {
        "commit": parts[0] if parts else None,
        "installed_at": parts[1] if len(parts) > 1 else None,
    }


def read_status(data_dir: Path) -> dict[str, Any] | None:
    """update.sh가 남긴 마지막 결과. 아직 한 번도 돌지 않았으면 None."""
    try:
        data = json.loads((data_dir / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _systemctl(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=10)


def start_update(run: Callable[[list[str]], Any] = _systemctl) -> None:
    """갱신 서비스를 시작한다(끝나기를 기다리지 않는다)."""
    try:
        result = run(["start", "--no-block", UPDATE_UNIT])
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(
            "이 실행 방식에서는 갱신할 수 없습니다(설치된 장치에서만 됩니다)."
        ) from exc
    if result.returncode != 0:
        raise UpdateError("갱신을 시작하지 못했습니다. 설치 스크립트를 다시 실행해 보세요.")
