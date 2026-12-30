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
PUMP = (DOCS / "펌프_제어.md").read_text(encoding="utf-8")
ALL_DOCS = {
    "README.md": README,
    "docs/사용설명서.md": MANUAL,
    "docs/빠른안내.md": QUICK,
    "docs/운영.md": OPS,
    "docs/요청서_대비_변경.md": DIFF,
    "docs/펌프_제어.md": PUMP,
    "CHANGELOG.md": (REPO / "CHANGELOG.md").read_text(encoding="utf-8"),
    "THIRD_PARTY_NOTICES.md": (REPO / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"),
}
UI_TEXT = "\n".join(
    p.read_text(encoding="utf-8")
    for p in [STATIC / "index.html", *sorted((STATIC / "js").glob("*.js"))]
)
# 펌프 상태의 이름(label)과 연결 화면의 안내는 프로그램이 만들어 화면에 넘긴다
PUMP_LABELS = "\n".join(
    (REPO / "src" / "flowrig" / "pump" / name).read_text(encoding="utf-8")
    for name in ("core.py", "controller.py", "setup.py")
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
        "처음 설정", "+ 센서 추가", "이 센서 빼기", "다른 센서", "센서 범위", "영점 맞춤", "영점 지우기", "수온 센서 지정", "필터 입구로", "저수조로",
        "통신 점검", "전류 보정", "고장 판정 기준", "나중에 하기", "모두 지움", "확인", "취소",
        "수온 높음", "유량 낮음", "차압 높음", "전단 압력 높음",
        "펌프 정지", "펌프 꺼짐", "펌프 켜기", "까닭 확인", "확인했습니다", "펌프도 함께 켜기", "목표 시간", "목표 유량",
        "펌프 켜고 시작", "펌프 다시 켜기", "화면 보기", "펌프 연결", "동글 고르기", "차단기 연결하기", "연결 끊기",
        "켜고 끄기 확인", "정전 뒤의 동작", "차단기 자체 타이머", "읽었습니다", "확인 시작", "사용 못 함", "사용 중",
        "운전 중", "대기 (전원 켜짐)", "자동 정지됨", "꺼지지 않음", "확인 안 됨", "차단기 손잡이를 직접 내리세요",
        "압력이 높은 채 이어지는 시간", "켠 뒤 물을 기다리는 시간", "물이 끊긴 뒤 기다리는 시간",
        "물이 없다고 보는 유량", "운전 중으로 보는 전력", "다시 켤 때까지 쉬는 시간", "센서 이상", "물이 흐르지 않음",
    ]  # fmt: skip
    labels = UI_TEXT + PUMP_LABELS
    for name in names:
        assert name in labels, f"화면에 없는 이름: {name}"
        assert name in MANUAL + QUICK + OPS + PUMP, (
            f"문서에서 쓰지 않는 이름(목록을 정리하세요): {name}"
        )


def test_settings_paths_in_docs_exist_on_screen():
    """문서의 '설정 > 묶음 > 칸' 길이 실제 메뉴와 같다."""
    groups = {
        "경보 기준": [],
        "펌프": [],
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
            "센서",
            "영점 맞춤",
            "수온 센서 지정",
            "통신 점검",
            "전류 보정",
            "고장 판정 기준",
            "펌프 연결",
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


# ---------------------------------------------------------------- 펌프


def test_pump_guide_explains_every_automatic_stop():
    """자동으로 멈추는 까닭이 모두 펌프 문서 4절의 표에 화면과 같은 말로 있다."""
    from flowrig.pump.core import AUTO_STOP_CAUSES, CAUSE_TEXT

    table = PUMP.split("## 4. 자동으로 멈췄을 때", 1)[1].split("\n## ", 1)[0]
    first = "\n".join(ln.split("|")[1] for ln in table.splitlines() if ln.startswith("| "))
    for cause in AUTO_STOP_CAUSES:
        text = CAUSE_TEXT[cause].split("(")[0]
        assert text in first, f"표에 없는 까닭: {cause} ({text})"


def test_pump_guide_defaults_match_the_code():
    """펌프 문서와 README에 적은 처음 값이 코드의 기본값과 같다."""
    p = config.PumpConfig()
    assert p.enabled is False
    assert round(p.stop_pressure_bar / 0.980665, 3) == 3.5
    table = PUMP.split("## 10. 자동 정지 기준 맞추기", 1)[1].split("\n## ", 1)[0]

    def first_value(name: str) -> str:
        row = next(ln for ln in table.splitlines() if ln.startswith(f"| {name}"))
        return row.split("|")[2].strip()

    assert first_value("전단 압력 높음") == "3.5 kgf/cm²"
    assert first_value("압력이 높은 채") == f"{p.stop_pressure_delay_s:g}초"
    assert first_value("켠 뒤 물을") == f"{p.start_grace_s:g}초"
    assert first_value("물이 끊긴 뒤") == f"{p.no_flow_delay_s:g}초"
    assert first_value("물이 흐르지 않음").endswith(f"/ {p.no_flow_lpm:g} L/min")
    assert first_value("운전 중으로 보는") == f"{p.running_w:g} W"
    assert first_value("다시 켤 때까지") == f"{p.min_off_s:g}초"
    assert p.stop_on_dp is False and first_value("차압 높음") == "끔"
    section = readme_config_section()
    for keys, values in (
        ("`pump.stop_pressure_bar` / `stop_pressure_delay_s`", (p.stop_pressure_bar, p.stop_pressure_delay_s)),
        ("`pump.start_grace_s` / `no_flow_delay_s`", (p.start_grace_s, p.no_flow_delay_s)),
        ("`pump.running_w`", (p.running_w,)),
        ("`pump.min_off_s`", (p.min_off_s,)),
        ("`pump.volume_unknown_delay_s`", (p.volume_unknown_delay_s,)),
    ):  # fmt: skip
        assert f"| {keys} | {' / '.join(f'{v:.7g}' for v in values)} |" in section, keys
    for key in ("pump.enabled", "pump.mqtt.host", "pump.sim.*"):
        row = next(ln for ln in section.splitlines() if ln.startswith(f"| `{key}`"))
        assert "★" in row.split("|")[1], key


def test_pump_docs_state_the_limits_plainly():
    """정지 단추가 비상 정지가 아니라는 것과, 프로그램이 못 막는 일, 필요한 하드웨어를 문서와 화면이 말한다."""
    for text in (PUMP, MANUAL, QUICK, README, DIFF):
        assert re.search(r"비상 정지가 (\*\*)?아니|비상 정지가 아닙|비상 정지가 아니", text)
    for phrase in (
        "차단기 손잡이를 직접 내리",
        "본체의 전기만 나간다",
        "동글을 뽑거나",
        "기계식 압력 스위치",
        "누전 차단기",
        "USB 연장선",
        "금속 함",
        "전기 기술자",
        "같은 누전 차단기 아래",
        "63 A는",
        "아직 실물로 확인하지 못했습니다",
        "장치에서 확인 필요",
        "눈으로",
    ):
        assert phrase in PUMP, phrase
    assert "비상 정지" in UI_TEXT
    # 확인하지 않은 것을 확인했다고, 정지 단추를 비상 정지라고 적지 않는다
    for name, text in ALL_DOCS.items():
        assert not re.search(r"비상 정지(입니다|이다|로 씁|로 쓸 수 있)", text), name
        for line in text.splitlines():
            if "타이머" in line:
                assert "확인했다" not in line and "검증" not in line, f"{name}: {line}"


def test_checklist_covers_every_pump_item_to_check_on_site():
    """펌프를 실물로 확인할 항목이 점검표에 다 있고, 번호가 끊기거나 겹치지 않는다."""
    checklist = OPS.split("## 13. 출하 전 장치 점검표", 1)[1]
    pump = checklist.split("### 펌프", 1)[1]
    for phrase in (
        "ls -l /dev/serial/by-id/", "flowrig.serialports", "Zigbee2MQTT started!", "EZSP", "1883",
        "free -m", "RuntimeWatchdogUSec", "network_key", "손잡이를 내린 상태에서 화면으로 켜지는지", "자체 타이머",
        "정전 뒤의 동작", "pump.running_w", "pump.start_grace_s", "가장 높은 전단 압력", "허용 수온", "pump.min_off_s",
        "도는 중에 동글 뽑기", "도는 중에 본체 전기만 끊기", "kill -s KILL flowrig", "journalctl -b -1",
        "장갑", "펌프 단추는 없다", "압력 스위치",
    ):  # fmt: skip
        assert phrase in pump, phrase
    numbers = [int(n) for n in re.findall(r"^\| (\d+) \|", checklist, flags=re.M)]
    assert numbers == list(range(1, len(numbers) + 1))


def test_rollback_section_names_every_entry_an_older_version_does_not_know():
    """옛 판은 모르는 항목이 있으면 뜨지 않는다. 되돌리는 절에 지울 항목이 모두 있어야 한다."""
    section = OPS[OPS.index("옛 판으로 되돌리면") : OPS.index("## 7. 출시 절차")]
    for name in ("pump", "unused_sensors", "extra_sensors", "module"):
        assert f"`{name}" in section, name


def test_docs_no_longer_say_the_program_only_reads():
    """펌프를 켜고 끌 수 있으므로 '읽기 전용이며 제어하지 않는다'는 옛 설명이 남아 있지 않다."""
    for name, text in ALL_DOCS.items():
        assert "**읽기 전용**이며" not in text, name
        assert "펌프와 밸브는 제어하지 않는다" not in text, name
        assert "펌프·밸브 제어, 잔류염소" not in text, name
        assert "값을 **보고 기록만** 합니다" not in text, name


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
        "deploy/uninstall.sh": ["--purge", "--pump"],
        "deploy/install-pump.sh": ["--force"],
        "deploy/zigbee/start.py": ["--check"],
        "deploy/install.sh": ["--cloud", "--force", "--pump", "FLOWRIG_PUMP", "FLOWRIG_USER", "FLOWRIG_KOREAN", "FLOWRIG_APT", "FLOWRIG_WHEELS"],
        "tools/run_e2e.sh": ["--fault", "--pump", "--all", "--shots", "FLOWRIG_E2E_SHOTS", "ONLY"],
    }  # fmt: skip
    common = (REPO / "tools" / "_common.py").read_text(encoding="utf-8")
    for path, options in checks.items():
        source = (REPO / path).read_text(encoding="utf-8")
        if path.startswith("tools/") and path.endswith(".py"):
            source += common
        for option in options:
            assert option in source, f"{path}에 없는 인자: {option}"
            assert option in OPS + README, f"문서에 없는 인자: {path} {option}"


def test_offline_download_command_names_every_dependency():
    """인터넷 없이 설치하는 명령이 프로그램이 쓰는 꾸러미를 빠짐없이 받는다."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    line = next(ln for ln in OPS.splitlines() if ln.startswith("pip download "))
    for dependency in project["dependencies"]:
        name = re.match(r"[A-Za-z0-9_-]+", dependency).group()
        assert re.search(rf"[ \"]{re.escape(name)}(\[|\"| |$)", line, flags=re.I), name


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
    assert f"--branch v{__version__} " in OPS
    # 출시 태그를 붙이기 전에도 그대로 따라 할 수 있는 받는 명령
    clone = "\ngit clone https://github.com/ulrim/flowrig-monitor.git\n"
    assert clone in OPS and clone in README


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
    # 없으면 펌프 통신 시험이 조용히 건너뛰어진다
    test_steps = "\n".join(str(s.get("run", "")) for s in ci["jobs"]["test"]["steps"])
    assert test_steps.index("mosquitto") < test_steps.index("pytest -q -W error")
