"""본체 화면(정적 파일)의 기본 약속을 지키는지 본다.

화면을 실제로 눌러 보는 확인은 tests/e2e/screen_flow.js(Playwright)가 하고,
여기서는 브라우저 없이 확인할 수 있는 것만 본다.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from flowrig.advice import alarm_advice

STATIC = Path(__file__).resolve().parents[1] / "src" / "flowrig" / "static"
INDEX = (STATIC / "index.html").read_text(encoding="utf-8")
STYLE = (STATIC / "style.css").read_text(encoding="utf-8")
SCRIPTS = re.findall(r'<script src="([^"]+)"', INDEX)


def own_scripts() -> list[Path]:
    return [STATIC / s for s in SCRIPTS if not s.startswith("vendor/")]


def test_every_script_in_index_exists_and_order_is_explicit():
    """index.html이 읽는 스크립트가 모두 있고, 의존 순서(공통 → 화면 → 시작)대로다."""
    assert SCRIPTS, "스크립트가 하나도 없다"
    for src in SCRIPTS:
        assert (STATIC / src).is_file(), src
    names = [Path(s).name for s in SCRIPTS]
    assert names.index("hangul.js") < names.index("keyboard.js") < names.index("core.js")
    assert names.index("core.js") < names.index("chart.js") < names.index("monitor.js")
    assert names.index("settings.js") < names.index("settings_system.js") < names.index("setup.js")
    assert names[-1] == "app.js"
    # static/js에 있는데 index.html이 읽지 않는 파일이 없어야 한다(빠뜨린 파일)
    assert {p.name for p in (STATIC / "js").glob("*.js")} == {
        n for n in names if n != "uPlot.iife.min.js"
    }


def test_no_outside_resources_and_no_inline_script():
    """인터넷 없이 떠야 하고(CDN 금지), 내용 보안 정책상 인라인 스크립트를 쓰지 않는다."""
    for path in [STATIC / "index.html", STATIC / "style.css", *own_scripts()]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"""(src|href)=["']https?://""", text), path.name
        assert not re.search(r"url\(\s*['\"]?https?://", text), path.name
        assert "@import" not in text, path.name
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", INDEX)
    assert not re.search(r"\son[a-z]+=", INDEX), "index.html에 인라인 이벤트 처리기가 있다"


def test_text_and_touch_targets_are_large_enough_for_the_7_inch_panel():
    """800×480 화면에서는 0.625배로 줄어든다. 글자는 22px, 누르는 곳은 64px 아래로 두지 않는다."""
    sizes = [float(m) for m in re.findall(r"font(?:-size)?:\s*(?:\d+\s+)?(\d+(?:\.\d+)?)px", STYLE)]
    assert sizes and min(sizes) >= 22, sorted(set(sizes))[:3]
    for selector in (".btn", ".seg button", ".field", ".key", ".tab", ".pill", "#band"):
        block = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", STYLE)
        assert block, selector
        heights = [int(v) for v in re.findall(r"(?:min-)?height:\s*(\d+)px", block.group(1))]
        assert heights and max(heights) >= 64, (selector, heights)


def test_keyboard_label_does_not_lie_over_the_page_text():
    """글자판의 제목 줄은 바탕이 있어야 뒤 화면의 글과 겹쳐 보이지 않는다."""
    block = re.search(r"\.kb-top\s*\{([^}]*)\}", STYLE)
    assert block and "background: var(--panel)" in block.group(1)


def test_scripts_parse():
    """문법 오류가 있는 파일 하나가 화면 전체를 멈추게 한다."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node가 없다")
    for path in own_scripts():
        done = subprocess.run(
            [node, "--check", str(path)], capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr


def test_wifi_password_is_never_trimmed_and_all_ascii_can_be_typed():
    """와이파이 비밀번호: 앞뒤 공백을 지우지 않고, 찍을 수 있는 아스키 글자가 글자판에 모두 있다."""
    settings = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
    start = settings.index("password = await Keyboard.textInput(")
    call = settings[start : settings.index("\n", start)]
    assert "trim: false" in call and "password: true" in call
    keyboard = (STATIC / "js" / "keyboard.js").read_text(encoding="utf-8")
    quoted = set(
        "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', keyboard))
        .replace("\\\\", "\\")
        .replace('\\"', '"')
    )
    missing = [chr(c) for c in range(0x21, 0x7F) if chr(c) not in quoted]
    assert not missing, missing


def test_operator_screens_avoid_jargon():
    """작업자 화면에 기술 용어·낯선 말이 다시 들어오지 않게 한다."""
    banned = [
        "국번",
        "게인",
        "오프셋",
        "망 연결",
        "새 판",
        "외부 저장",
        "무응답",
        "커미셔닝",
        "Modbus",
        "전원을 껐다 켜세요",
    ]
    for path in own_scripts():
        # 주석이 아니라 화면에 나오는 글(따옴표 안)만 본다
        source = path.read_text(encoding="utf-8")
        text = " ".join(
            a or b for a, b in re.findall(r'"((?:[^"\\]|\\.)*)"|`((?:[^`\\]|\\.)*)`', source)
        )
        for word in banned:
            assert word not in text, (path.name, word)


def test_every_alarm_kind_has_guidance_for_the_alarm_window():
    """경보 창의 '조치' 줄은 서버가 주는 advice를 그대로 쓴다. 경보 종류마다 비어 있으면 안 된다."""
    codes = [
        "WIRE_BREAK_PT1",
        "OVER_RANGE_PT2",
        "COMM_FT1",
        "TEMP_COMM_TT1",
        "TEMP_HIGH",
        "FLOW_LOW",
        "DP_HIGH",
        "PIN_HIGH",
        "STORAGE_FAIL",
        "STORAGE_DAMAGED",
        "DISK_LOW",
    ]
    for code in codes:
        assert (alarm_advice(code) or "").strip(), code
