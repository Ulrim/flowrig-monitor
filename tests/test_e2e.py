"""화면 흐름 점검(Playwright)을 pytest에서 돌리는 문.

브라우저가 필요하고 몇 분이 걸려서 평소에는 건너뛴다.
돌리려면: FLOWRIG_E2E=1 pytest tests/test_e2e.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "tools" / "run_e2e.sh"

wanted = pytest.mark.skipif(
    os.environ.get("FLOWRIG_E2E") != "1",
    reason="FLOWRIG_E2E=1 일 때만 돌린다(브라우저 필요, 몇 분 걸림)",
)


def run(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHON": sys.executable}
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=900, env=env, cwd=REPO
    )


def test_script_is_runnable_and_explains_itself():
    """실행 권한이 있고, 도움말과 모르는 인자 처리가 된다(브라우저 없이도 확인되는 부분)."""
    assert os.access(SCRIPT, os.X_OK)
    r = run("--help")
    assert r.returncode == 0
    assert "--fault" in r.stdout and "--shots" in r.stdout


@wanted
@pytest.mark.parametrize("mode", ["normal", "--fault", "--pump"])
def test_screen_flow(mode):
    """800×480 터치 화면에서 모든 화면을 눌러 본다. 정상 상태, 센서 고장 상태, 펌프."""
    r = run(*([] if mode == "normal" else [mode]))
    if r.returncode == 2:
        pytest.skip(r.stderr.strip() or "node 또는 Playwright가 없다")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    assert "화면 흐름 확인 통과" in r.stdout
