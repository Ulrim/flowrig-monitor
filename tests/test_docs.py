# ruff: noqa: E501  (한글 이름 목록과 정규식이 길다)
"""문서가 프로그램과 어긋나지 않는지 본다.

문서는 손으로 쓰지만, 틀리기 쉬운 것(API 목록, 설정 항목, 메뉴 이름, 경보 문구, 그림 파일, 명령에 나오는 파일)은
코드에서 뽑아 맞춰 본다. 화면이나 API를 고치고 문서를 잊으면 여기서 걸린다.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from flowrig import __version__, advice, config
from flowrig.cloud import DEFAULT_VIEWER_URL
from tests.test_api import app  # noqa: F401  (pytest 픽스처)

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
STATIC = REPO / "src" / "flowrig" / "static"
README = (REPO / "README.md").read_text(encoding="utf-8")
MANUAL = (DOCS / "사용설명서.md").read_text(encoding="utf-8")
QUICK = (DOCS / "빠른안내.md").read_text(encoding="utf-8")
OPS = (DOCS / "운영.md").read_text(encoding="utf-8")
DIFF = (DOCS / "요청서_대비_변경.md").read_text(encoding="utf-8")
ALL_DOCS = {
    "README.md": README,
    "docs/사용설명서.md": MANUAL,
    "docs/빠른안내.md": QUICK,
    "docs/운영.md": OPS,
    "docs/요청서_대비_변경.md": DIFF,
    "CHANGELOG.md": (REPO / "CHANGELOG.md").read_text(encoding="utf-8"),
    "THIRD_PARTY_NOTICES.md": (REPO / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"),
}
UI_TEXT = "\n".join(
    p.read_text(encoding="utf-8")
    for p in [STATIC / "index.html", *sorted((STATIC / "js").glob("*.js"))]
)


# ---------------------------------------------------------------- API 표


def api_routes(application) -> set[tuple[str, str]]:
    found = set()
    for route in application.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        for method in getattr(route, "methods", None) or ():
            if method not in ("HEAD", "OPTIONS"):
                found.add((method, path))
    return found


def readme_api_entries() -> set[tuple[str, str]]:
    """README의 API 표에서 (방식, 경로)를 뽑는다. `GET /a`, `PATCH`, `DELETE`처럼 줄여 쓴 것은 앞 경로를 잇는다."""
    section = README.split("## API", 1)[1].split("\n## ", 1)[0]
    entries = set()
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        cell = line.split("|")[1]
        path = None
        for token in re.findall(r"`([^`]+)`", cell):
            parts = token.split()
            if len(parts) == 2:
                method, path = parts
            else:
                method = parts[0]
            assert path, f"경로 없이 방식만 적혔다: {line}"
            entries.add((method, path.replace("{id}", "{test_id}")))
    return entries


def test_readme_api_table_matches_the_program(app):  # noqa: F811
    """README의 API 표가 프로그램의 API와 정확히 같다(빠진 것도, 없는 것도 없다)."""
    application = app.app
    documented = {e for e in readme_api_entries() if e[0] != "WS"}
    actual = api_routes(application)
    assert documented - actual == set(), "README에만 있는 API"
    assert actual - documented == set(), "README에 없는 API"
    assert ("WS", "/ws/live") in readme_api_entries()


def test_screen_calls_only_existing_api(app):  # noqa: F811
    """화면 스크립트가 부르는 /api/ 경로가 모두 프로그램에 있다."""
    application = app.app
    actual = {re.sub(r"\{[^}]+\}", "1", path) for _method, path in api_routes(application)}
    called = set(re.findall(r"[\"'`](/api/[A-Za-z0-9_\-/.${}]+)", UI_TEXT))
    assert len(called) > 30
    for raw in sorted(called):
        # `${번호}`처럼 끼워 넣는 자리는 아무 글자나 맞는 것으로 본다
        pattern = re.compile(re.sub(r"\\\$\\\{[^}]*\\\}", "[^/]+", re.escape(raw.rstrip("/"))))
        if raw.rstrip("/") in ("/api", "/api/tests"):  # 뒤에 번호를 이어 붙이는 앞부분
            continue
        assert any(pattern.fullmatch(p) for p in actual), f"화면이 없는 API를 부른다: {raw}"


# ---------------------------------------------------------------- 설정 표


def model_keys(model, prefix="") -> set[str]:
    keys = set()
    for name, field in model.model_fields.items():
        name = field.alias or name
        sub = field.annotation
        if isinstance(sub, type) and hasattr(sub, "model_fields"):
            keys |= model_keys(sub, f"{prefix}{name}.")
        else:
            keys.add(f"{prefix}{name}")
    return keys


def readme_config_section() -> str:
    return README.split("## 설정 항목", 1)[1].split("\n## ", 1)[0]


def test_readme_config_table_lists_every_key():
    """설정의 모든 항목이 README의 설정 표에 나온다(`a.b` / `c`처럼 줄여 쓴 것도 인정)."""
    section = readme_config_section()
    words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", section))
    for key in sorted(model_keys(config.Config)):
        top, _, leaf = key.rpartition(".")
        if key.startswith("sim."):
            assert "sim.*" in section
            continue
        if key in ("channels", "temperature"):
            assert f"`{key}.<태그>`" in section
            continue
        assert leaf in words, f"README 설정 표에 없는 항목: {key}"
        if top:
            assert top.split(".")[0] in words
    for model, tag in (
        (config.ChannelConfig, "channels"),
        (config.TemperatureConfig, "temperature"),
    ):
        for name, field in model.model_fields.items():
            name = field.alias or name
            assert name in words, f"README 설정 표에 없는 항목: {tag}.<태그>.{name}"


def test_readme_defaults_match_the_code():
    """README에 적은 기본값이 코드의 기본값과 같다."""
    c = config.Config.model_validate({"channels": _channels(), "temperature": _temps()})
    section = readme_config_section()

    def row(key: str) -> str:
        for line in section.splitlines():
            if line.startswith(f"| `{key}`"):
                return line
        raise AssertionError(f"표에 줄이 없다: {key}")

    assert f"| {c.alarms.temp_high_c} |" in row("alarms.temp_high_c")
    assert f"| {c.alarms.flow_low_lpm} |" in row("alarms.flow_low_lpm")
    assert f"| {c.alarms.dp_high_bar} |" in row("alarms.dp_high_bar")
    assert f"| {c.alarms.p_in_high_bar} |" in row("alarms.p_in_high_bar")
    assert f"`{c.display.pressure_unit}`" in row("display.pressure_unit").split("|")[2]
    assert f"| {c.retention.idle_days} |" in row("retention.idle_days")
    assert f"| {c.server.port} |" in row("server.port")
    assert c.server.lan_access is False and "`false`" in row("server.lan_access")
    assert c.cloud.enabled is False and "`false`" in row("cloud.enabled")
    assert c.update.auto is True and "`true`" in row("update.auto")
    assert f"`{c.serial.port}`" in row("serial.port")
    assert f"| `{c.mode}` |" in row("mode")
    assert f"`{c.data_dir}`" in row("data_dir")


def test_install_level_keys_are_marked_in_readme():
    """화면에서 못 바꾸는 설치 항목은 README 표에 ★가 붙어 있고, 운영 문서에도 적혀 있다."""
    section = readme_config_section()
    probes = {
        "mode": "real",
        "data_dir": "/x",
        "server.port": 1,
        "server.allowed_hosts": ["a"],
        "cloud.url": "https://x",
        "cloud.key": "k",
        "cloud.viewer_url": "https://v",
    }
    for key in probes:
        leaf = key.rpartition(".")[2]
        line = next(
            ln
            for ln in section.splitlines()
            if ln.startswith("| `") and f"{leaf}`" in ln.split("|")[1]
        )
        assert "★" in line.split("|")[1], f"설치 항목 표시가 없다: {key}"
        assert f"`{key}`" in OPS, f"운영 문서의 설치 항목 목록에 없다: {key}"
    line = next(ln for ln in section.splitlines() if ln.startswith("| `server.lan_access`"))
    assert "★" not in line.split("|")[1]


def _channels() -> dict:
    return {
        "PT1": {"name": "전단 압력", "unit_id": 1, "min": 0, "max": 10, "unit": "kgf/cm2"},
        "PT2": {"name": "후단 압력", "unit_id": 2, "min": 0, "max": 10, "unit": "kgf/cm2"},
        "FT1": {"name": "유량", "unit_id": 3, "min": 0, "max": 25, "unit": "L/min"},
    }


def _temps() -> dict:
    return {
        "TT1": {"name": "수온(필터 입구)", "w1_id": "28-000000000001"},
        "TT2": {"name": "수온(저수조)", "w1_id": "28-000000000002"},
    }


def test_put_config_refuses_install_level_keys_as_documented(app):  # noqa: F811
    """문서에 '설정 파일에서만 바꿀 수 있다'고 적은 항목은 실제로 API가 거부한다."""
    body = app.get("/api/config").json()
    body["cloud"]["url"] = "https://example.invalid"
    r = app.put("/api/config", json=body)
    assert r.status_code == 422 and r.json()["code"] == "install_level"


# ---------------------------------------------------------------- 사용설명서


def test_every_image_in_docs_exists_and_is_a_real_screenshot():
    """문서가 가리키는 그림이 모두 있고, 800×480의 두 배 크기(1600×960) PNG다."""
    refs = set()
    for name, text in ALL_DOCS.items():
        base = REPO if "/" not in name else DOCS
        for alt, target in re.findall(r"!\[([^\]]*)\]\(([^)]+)\)", text):
            assert alt.strip(), f"{name}: 그림에 설명 글이 없다 ({target})"
            path = base / target
            assert path.is_file(), f"{name}: 그림이 없다 {target}"
            refs.add(path)
    assert len(refs) >= 20
    for path in refs:
        head = path.read_bytes()[:24]
        assert head[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        assert (width, height) == (1600, 960), f"{path.name}: {width}x{height}"


def test_manual_uses_the_names_on_screen():
    """사용설명서·빠른 안내·운영 문서에 굵게 또는 「」로 적은 화면 이름이 실제 화면에 있다."""
    names = [
        "모니터링", "시험", "기록", "설정", "측정 정상", "시편명", "시험 조건", "메모", "시작 전 점검", "시험 시작",
        "시험 종료", "계속 진행", "그래도 시작", "시작 안 함", "새 시험", "기록에서 보기", "시편명 검색",
        "모두 내보내기", "내보내기", "USB로 옮기기", "나중에", "최근 7일", "최근 30일", "전체", "그만두기",
        "지우기", "이름 고치기", "메모 고치기", "조치 보기", "지난 경보", "닫기", "이어서 기록",
        "경보 기준", "화면", "연결", "날짜·시각", "시스템", "설치·점검", "되돌리기", "저장", "계속 고치기", "버리기",
        "압력 표시 단위", "화면 밝기", "만지지 않으면 어둡게", "와이파이·랜선", "와이파이 찾기",
        "인터넷 저장 (원격 보기)", "연결 코드", "연결 코드 새로 받기", "다른 기기에서 보기",
        "이 시각으로 맞추기", "장치 정보", "바뀐 내역 보기", "끄기·다시 시작", "장치 끄기", "다시 켜기", "다시 시작",
        "백업·내보내기", "USB로 백업", "모두 백업", "설정만", "설정 되살리기", "백업 고르기",
        "프로그램 업데이트", "자동 업데이트", "지금 업데이트", "설정 잠금", "도움말",
        "처음 설정", "센서 범위", "영점 맞춤", "영점 지우기", "수온 센서 지정", "필터 입구로", "저수조로",
        "통신 점검", "전류 보정", "고장 판정 기준", "나중에 하기", "모두 지움", "확인", "취소",
        "수온 높음", "유량 낮음", "차압 높음", "전단 압력 높음",
    ]  # fmt: skip
    for name in names:
        assert name in UI_TEXT, f"화면에 없는 이름: {name}"
        assert name in MANUAL + QUICK + OPS, f"문서에서 쓰지 않는 이름(목록을 정리하세요): {name}"


def test_settings_paths_in_docs_exist_on_screen():
    """문서의 '설정 > 묶음 > 칸' 길이 실제 메뉴와 같다."""
    groups = {
        "경보 기준": [],
        "화면": [],
        "연결": ["와이파이·랜선", "인터넷 저장 (원격 보기)", "인터넷 저장", "다른 기기에서 보기"],
        "날짜·시각": [],
        "시스템": [
            "장치 정보",
            "끄기·다시 시작",
            "백업·내보내기",
            "프로그램 업데이트",
            "설정 잠금",
            "도움말",
        ],
        "설치·점검": [
            "처음 설정",
            "센서 범위",
            "영점 맞춤",
            "수온 센서 지정",
            "통신 점검",
            "전류 보정",
            "고장 판정 기준",
        ],
    }
    for panes in groups.values():
        for pane in panes:
            assert pane in UI_TEXT, pane
    seen = 0
    for name, text in ALL_DOCS.items():
        for match in re.finditer(r"설정 > ", text):
            rest = text[match.end() : match.end() + 60].replace("**", "")
            group = next((g for g in groups if rest.startswith(g)), None)
            assert group, f"{name}: 없는 설정 묶음 '설정 > {rest[:20]}'"
            seen += 1
            rest = rest[len(group) :]
            if rest.startswith(" > "):
                rest = rest[3:]
                assert any(rest.startswith(p) for p in groups[group]), (
                    f"{name}: 화면에 없는 칸 '설정 > {group} > {rest[:20]}'"
                )
    assert seen >= 20


def test_old_menu_names_are_gone_from_operator_docs():
    """예전 화면 이름이 작업자 문서에 남아 있지 않다."""
    for old in (
        "망 연결",
        "외부 저장",
        "프로그램 갱신",
        "채널·단위",
        "통신 정상",
        "통신 이상",
        "다른 기기 접속",
    ):
        assert old not in MANUAL, old
        assert old not in QUICK, old


def test_manual_alarm_table_has_every_alarm_and_the_same_advice(app):  # noqa: F811
    """사용설명서의 경보 표에 모든 경보 문구가 있고, 할 일은 화면의 조치 안내와 같은 말이다."""
    rt = app.rt
    table = MANUAL.split("## 5. 경보가 떴을 때", 1)[1].split("\n## ", 1)[0]
    fixed = {
        "TEMP_HIGH": "수온이 높습니다",
        "FLOW_LOW": "시험 중 유량이 낮습니다",
        "DP_HIGH": "차압이 높습니다",
        "PIN_HIGH": "전단 압력이 높습니다",
        "STORAGE_FAIL": "측정값을 저장하지 못하고 있습니다",
        "STORAGE_DAMAGED": "저장 파일이 손상되었습니다. 프로그램을 다시 시작하세요",
        "DISK_LOW": "저장 공간이 부족합니다",
    }
    for code, message in fixed.items():
        assert message in table, message
        assert message in README
        assert advice.alarm_advice(code, rt.config) in table, f"조치 안내가 화면과 다르다: {code}"
    for suffix in ("센서 단선", "센서 범위 초과", "모듈 무응답", "센서 무응답"):
        assert suffix in table
    for code in ("WIRE_BREAK_PT1", "OVER_RANGE_PT1", "TEMP_COMM_TT1"):
        assert advice.alarm_advice(code, rt.config) in table, code
    # 모듈 무응답의 안내는 모듈 번호가 앞에 붙는다. 뒤쪽 글이 같은지 본다
    comm = advice.alarm_advice("COMM_PT1", rt.config)
    assert comm.split("변환 모듈", 1)[1] in table


def test_alarm_messages_in_docs_are_the_ones_the_program_raises():
    """사용설명서에 적은 경보 문구가 경보 판정 코드에 그대로 있다."""
    source = (REPO / "src" / "flowrig" / "alarm.py").read_text(encoding="utf-8")
    for message in (
        "수온이 높습니다",
        "시험 중 유량이 낮습니다",
        "차압이 높습니다",
        "전단 압력이 높습니다",
        "측정값을 저장하지 못하고 있습니다",
        "저장 공간이 부족합니다",
        "센서 단선",
        "센서 범위 초과",
        "모듈 무응답",
        "센서 무응답",
    ):
        assert message in source, message
        assert message in MANUAL, message


def test_docs_state_the_defaults_an_installer_must_know():
    """설치하면 인터넷 저장과 자동 업데이트가 켜진다는 것, 끄는 방법, 웹 화면 주소가 문서에 있다."""
    for text in (README, OPS):
        assert "--cloud=off" in text
        assert "자동 업데이트" in text
    assert "인터넷 저장은 기본으로 켜진다" in OPS
    assert DEFAULT_VIEWER_URL in OPS and DEFAULT_VIEWER_URL in MANUAL
    assert "소리는 나지 않습니다" in MANUAL
    assert "전원을 그냥 뽑지" in QUICK
    assert "출시된 판이 없습니다" in OPS
    assert "## 13. 출하 전 장치 점검표" in OPS
    # 설치 스크립트의 경고가 가리키는 절이 운영 문서에 있다
    install = (REPO / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "docs/운영.md의 운영체제 고르기" in install
    assert "운영체제 넣기" in OPS and "Bookworm" in OPS


def test_stale_statements_are_gone():
    """고쳐진 옛 설명이 문서에 다시 들어오지 않게 한다."""
    assert "cloud_device.json을 지우" not in OPS
    assert "/opt/flowrig.prev" not in OPS
    assert "--dsn" not in README
    assert "모듈 네 개" not in OPS
    assert "(7단계)" not in OPS and "(8단계)" not in OPS
    assert "1280×720 기준" not in README


# ---------------------------------------------------------------- 명령과 파일


def test_files_named_in_docs_exist():
    """문서의 명령과 링크에 나오는 스크립트·도구·문서가 저장소에 있다."""
    pattern = re.compile(
        r"(?<![\w/.-])((?:deploy|tools|tests|cloud|config|docs|src/flowrig|\.github)/[\w./\-가-힣]+\.(?:sh|py|js|md|sql|yaml|yml|txt|html|service|timer))"
    )
    seen = 0
    for name, text in ALL_DOCS.items():
        for target in set(pattern.findall(text)):
            if "…" in target or "<" in target:
                continue
            if target == "config/config.yaml":  # 예시를 복사해 만드는 파일이라 저장소에는 없다
                continue
            assert (REPO / target).exists(), f"{name}: 없는 파일 {target}"
            seen += 1
        for _label, link in re.findall(r"(?<!!)\[([^\]]+)\]\(([^)#]+)(?:#[^)]*)?\)", text):
            if "://" in link:
                continue
            base = REPO if "/" not in name else DOCS
            assert (base / link).exists(), f"{name}: 끊긴 링크 {link}"
            seen += 1
    assert seen > 40


def test_tool_options_in_docs_exist():
    """운영 문서의 도구 인자가 실제 도구에 있다."""
    checks = {
        "tools/set_address.py": ["--current", "--new", "--config"],
        "tools/probe_modbus.py": ["--config"],
        "tools/calibrate.py": ["--channel", "--dry-run", "--config"],
        "tools/check_loss.py": ["--test-id"],
        "tools/reset_pin.py": ["--config"],
        "tools/restore.py": ["--with-config", "--config"],
        "deploy/update.sh": ["--force", "--rollback"],
        "deploy/uninstall.sh": ["--purge"],
        "deploy/install.sh": ["--cloud", "--force", "FLOWRIG_USER", "FLOWRIG_KOREAN", "FLOWRIG_APT", "FLOWRIG_WHEELS"],
        "tools/run_e2e.sh": ["--fault", "--all", "--shots", "FLOWRIG_E2E_SHOTS", "ONLY"],
    }  # fmt: skip
    common = (REPO / "tools" / "_common.py").read_text(encoding="utf-8")
    for path, options in checks.items():
        source = (REPO / path).read_text(encoding="utf-8")
        if path.endswith(".py"):
            source += common
        for option in options:
            assert option in source, f"{path}에 없는 인자: {option}"
            assert option in OPS + README, f"문서에 없는 인자: {path} {option}"


def test_anchors_inside_docs_resolve():
    """문서 안의 #이동 표시가 실제 제목을 가리킨다(GitHub의 제목 주소 규칙)."""

    def slug(title: str) -> str:
        title = re.sub(r"[`*]", "", title.strip().lower())
        title = re.sub(r"[^\w\- 가-힣]", "", title)
        return title.replace(" ", "-")

    files = {**ALL_DOCS}
    for name, text in files.items():
        own = {slug(h) for h in re.findall(r"^#{1,6} (.+)$", text, flags=re.M)}
        for link, anchor in re.findall(r"\]\(([^)#]*)#([^)]+)\)", text):
            if "://" in link:
                continue
            if link:
                base = REPO if "/" not in name else DOCS
                target = (base / link).read_text(encoding="utf-8")
                anchors = {slug(h) for h in re.findall(r"^#{1,6} (.+)$", target, flags=re.M)}
            else:
                anchors = own
            assert anchor in anchors, f"{name}: 없는 제목으로 가는 링크 #{anchor}"


# ---------------------------------------------------------------- 버전과 고지


def test_version_is_the_same_everywhere():
    """프로그램 버전, 바뀐 내용, 사용설명서 표지의 버전이 같다."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == __version__
    assert f"## {__version__}" in ALL_DOCS["CHANGELOG.md"]
    assert f"| 프로그램 버전 | {__version__} " in MANUAL
    assert f"버전 {__version__}" in README
    assert f"--branch v{__version__} " in OPS and f"--branch v{__version__} " in README


def test_third_party_notice_covers_every_pinned_package():
    """장치에 설치되는 꾸러미(constraints.txt)와 들어 있는 uPlot이 모두 고지 문서에 있다."""
    notices = ALL_DOCS["THIRD_PARTY_NOTICES.md"]
    pinned = [
        line.split("==")[0].strip()
        for line in (REPO / "deploy" / "constraints.txt").read_text(encoding="utf-8").splitlines()
        if "==" in line and not line.lstrip().startswith("#")
    ]
    assert len(pinned) >= 15
    for name in pinned:
        assert f"| {name} |" in notices, f"고지 문서에 없는 꾸러미: {name}"
    assert "uPlot" in notices and "Leon Sorokin" in notices
    for folder in (STATIC / "vendor", REPO / "cloud" / "viewer" / "vendor"):
        assert (folder / "uPlot.LICENSE").is_file()
    assert (REPO / "NOTICE").is_file()


@pytest.mark.parametrize(
    ("package", "expected"),
    [
        ("fastapi", "MIT"), ("starlette", "BSD-3-Clause"), ("uvicorn", "BSD-3-Clause"), ("pydantic", "MIT"),
        ("PyYAML", "MIT"), ("pymodbus", "BSD-3-Clause"), ("pyserial", "BSD"), ("websockets", "BSD-3-Clause"),
    ],
)  # fmt: skip
def test_license_in_notice_matches_installed_metadata(package, expected):
    """고지 문서에 적은 라이선스가 설치된 꾸러미의 메타데이터와 같다."""
    from importlib import metadata

    meta = metadata.metadata(package)
    stated = meta.get("License-Expression") or meta.get("License") or ""
    assert stated.strip().startswith(expected), f"{package}: {stated[:40]!r}"
    row = next(
        ln
        for ln in ALL_DOCS["THIRD_PARTY_NOTICES.md"].splitlines()
        if ln.startswith(f"| {package} |")
    )
    assert expected in row


def test_ci_runs_what_the_docs_promise():
    """CI가 ruff, 두 파이썬 판의 pytest, shellcheck, 화면 흐름을 돌린다."""
    import yaml

    ci = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = "\n".join(
        str(step.get("run", ""))
        for job in ci["jobs"].values()
        for step in job["steps"]
        if isinstance(step, dict)
    )
    for needed in (
        "ruff check .",
        "ruff format --check .",
        "pytest -q -W error",
        "shellcheck",
        "tools/run_e2e.sh --all",
    ):
        assert needed in steps, needed
    assert ci["jobs"]["test"]["strategy"]["matrix"]["python"] == ["3.11", "3.13"]
    assert "playwright install" in steps
