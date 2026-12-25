"""요청 걸러내기: Host·Origin 확인, 본문 크기·형식, 응답 머리말, 설치 수준 설정, 설정 잠금."""

# ruff: noqa: F811  (test_api의 app·local 픽스처를 가져다 쓴다)

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flowrig.api import create_app
from flowrig.config import load_config
from flowrig.drivers.simulator import create_sim_drivers
from flowrig.lock import TOKEN_TTL_S, SettingsLock, hash_pin, verify_pin
from flowrig.runtime import Runtime
from flowrig.security import SecurityMiddleware, split_host
from flowrig.storage import Storage
from tests.test_api import app, local, make_client, wait_for  # noqa: F401

# --- Host ---------------------------------------------------------------------------


def test_host_header_must_be_an_address_or_the_device_name(app):
    """남의 이름으로 접속하면(DNS 리바인딩) 읽기 요청도 받지 않는다."""
    r = app.get("/api/status", headers={"Host": "evil.example.com"})
    assert r.status_code == 400 and "주소" in r.json()["detail"]
    assert app.get("/", headers={"Host": "evil.example.com:8080"}).status_code == 400
    for host in ("127.0.0.1:8080", "192.168.0.21:8080", "localhost:8080", "[::1]:8080", "10.0.0.5"):
        assert app.get("/api/status", headers={"Host": host}).status_code == 200, host


def test_host_names_from_config_are_allowed(cfg, tmp_path):
    cfg.server.allowed_hosts = ["Rig.Factory.lan"]
    client, storage = make_client(cfg, tmp_path)
    with client:
        ok = client.get("/api/status", headers={"Host": "rig.factory.lan:8080"})
        assert ok.status_code == 200
        assert client.get("/api/status", headers={"Host": "other.factory.lan"}).status_code == 400
    storage.close()


def test_split_host_and_device_names():
    assert split_host("Flowrig.local:8080") == "flowrig.local"
    assert split_host("[fe80::1]:8080") == "fe80::1"
    assert split_host("192.168.0.2") == "192.168.0.2"
    mw = SecurityMiddleware(None)
    assert mw.host_allowed("localhost") and mw.host_allowed("192.168.0.7:8080")
    assert not mw.host_allowed(None) and not mw.host_allowed("192.168.0.7.evil.com")


# --- Origin -------------------------------------------------------------------------


def test_cross_origin_requests_cannot_change_anything(app):
    """다른 웹 페이지가 브라우저를 시켜 보낸 요청(CSRF)은 값을 바꾸지 못한다."""
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    evil = {"Origin": "http://evil.example.com"}
    r = app.post(f"/api/tests/{test['id']}/stop", headers=evil)
    assert r.status_code == 403 and "다른 웹 페이지" in r.json()["detail"]
    assert app.post("/api/system/restart", headers=evil).status_code == 403
    assert app.post("/api/calibration/zero", headers={"Origin": "null"}).status_code == 403
    assert app.get("/api/status").json()["test"]["id"] == test["id"]  # 시험은 그대로 진행 중
    # 읽기는 Origin과 무관하다(다른 출처의 페이지는 어차피 응답을 읽지 못한다)
    assert app.get("/api/status", headers=evil).status_code == 200
    # 같은 출처(화면 자신)와 Origin이 없는 요청(curl)은 통과
    same = {"Origin": "http://testserver"}
    assert app.post(f"/api/tests/{test['id']}/stop", headers=same).status_code == 200


def test_websocket_refuses_other_origins(app):
    with pytest.raises(WebSocketDisconnect) as exc:
        with app.websocket_connect("/ws/live", headers={"Origin": "http://evil.example.com"}):
            pass
    assert exc.value.code == 1008
    with pytest.raises(WebSocketDisconnect):
        with app.websocket_connect("/ws/live", headers={"Host": "evil.example.com"}):
            pass
    with app.websocket_connect("/ws/live", headers={"Origin": "http://testserver"}) as ws:
        assert "values" in ws.receive_json()


# --- 본문 ---------------------------------------------------------------------------


def test_body_must_be_json_and_small(app):
    r = app.post("/api/tests", content="name=x", headers={"Content-Type": "text/plain"})
    assert r.status_code == 415 and "JSON" in r.json()["detail"]
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    assert app.post("/api/tests", content="name=x", headers=form).status_code == 415
    big = {"name": "필터", "note": "가" * 300_000}
    r = app.post("/api/tests", json=big)
    assert r.status_code == 413 and "큽니다" in r.json()["detail"]

    def chunks():  # 길이를 알리지 않고 흘려보내도 상한에서 끊는다
        for _ in range(40):
            yield b"x" * 10_000

    r = app.post("/api/tests", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert app.get("/api/tests").json()["total"] == 0


def test_text_fields_have_length_limits(app):
    r = app.post("/api/tests", json={"name": "가" * 81})
    assert r.status_code == 422 and r.json()["detail"] == ["name: 80자 이하여야 합니다"]
    test = app.post("/api/tests", json={"name": "가" * 80, "condition": "나" * 200}).json()
    r = app.patch(f"/api/tests/{test['id']}", json={"note": "다" * 2001})
    assert r.status_code == 422 and "2000자" in r.json()["detail"][0]
    assert app.patch(f"/api/tests/{test['id']}", json={"note": "다" * 2000}).status_code == 200
    r = app.post("/api/tests", json={})
    assert r.status_code == 422 and r.json()["detail"] == ["name: 필수 항목이 없습니다"]


def test_bad_query_values_get_korean_400_not_500(app):
    for bad in ("1e18", "1e400", "-1e18", "nan"):
        r = app.get(f"/api/samples?from={bad}")
        assert r.status_code == 400 and "시각 형식" in r.json()["detail"], bad
    assert app.get("/api/samples?step=0").status_code == 422
    assert app.get("/api/samples?step=1e9").status_code == 422
    assert app.get("/api/tests?limit=100000").status_code == 422
    assert app.get("/api/alarms?limit=100000").status_code == 422


def test_idle_range_is_clamped_to_one_day(app):
    wait_for(lambda: len(app.get("/api/samples").json()["t"]) >= 3)
    assert app.get("/api/samples").json()["clamped"] is False
    wide = app.get("/api/samples?from=2000-01-01T00:00:00Z").json()
    assert wide["clamped"] is True and len(wide["t"]) >= 3


# --- 응답 머리말 ---------------------------------------------------------------------


def test_security_and_cache_headers(app):
    page = app.get("/")
    assert page.headers["cache-control"] == "no-store"  # 첫 문서는 늘 새로 받는다
    csp = page.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "script-src 'self'" in csp and "unsafe-eval" not in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["x-frame-options"] == "DENY"

    script = app.get("/js/app.js")
    # 화면 파일은 매번 서버에 물어본다. 바뀌지 않았으면 304라 부담이 없다
    assert script.headers["cache-control"] == "no-cache" and script.headers["etag"]
    again = app.get("/js/app.js", headers={"If-None-Match": script.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"
    assert app.get("/style.css").headers["cache-control"] == "no-cache"

    status = app.get("/api/status")
    assert status.headers["cache-control"] == "no-store"
    assert status.headers["x-content-type-options"] == "nosniff"


def test_api_docs_are_closed_on_a_real_device(cfg, tmp_path):
    """문서 화면은 외부 CDN을 쓴다. 실제 장치(mode: real)에서는 열지 않는다."""
    cfg.sample_interval_s = 0.05
    cfg.mode = "real"
    storage = Storage(cfg.db_path)
    rt = Runtime(cfg, None, storage, drivers=create_sim_drivers(cfg), env={})
    with TestClient(create_app(rt)) as client:
        assert client.get("/api/status").status_code == 200
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404, path
    storage.close()


# --- 설치 수준 설정 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("section", "key", "value", "name"),
    [
        (None, "mode", "real", "mode"),
        (None, "data_dir", "/tmp/elsewhere", "data_dir"),
        ("serial", "baudrate", 19200, "serial"),
        ("server", "port", 9999, "server.port"),
        ("server", "allowed_hosts", ["evil.example.com"], "server.allowed_hosts"),
        ("cloud", "url", "https://attacker.invalid", "cloud.url"),
        ("cloud", "key", "other", "cloud.key"),
        ("cloud", "viewer_url", "https://attacker.invalid/", "cloud.viewer_url"),
        ("sim", "flow_low", True, "sim"),
    ],
)
def test_install_level_settings_cannot_be_changed_over_the_api(local, section, key, value, name):
    """데이터 위치·실기/모의·통신 포트·외부 저장소 주소 등은 본체 화면에서도 못 바꾼다."""
    body = local.get("/api/config").json()
    (body[section] if section else body)[key] = value
    r = local.put("/api/config", json=body)
    assert r.status_code == 422 and r.json()["code"] == "install_level"
    assert r.json()["detail"] == [f"{name}: 이 항목은 장치의 설정 파일에서만 바꿀 수 있습니다"]
    assert not local.config_path.exists()  # 저장하지 않았다
    assert local.rt.cloud._url != "https://attacker.invalid"


def test_operator_settings_still_save_and_roundtrip(app):
    body = app.get("/api/config").json()
    assert "security" not in body  # 잠금 번호는 암호화된 값이라도 내보내지 않는다
    body["alarms"]["temp_high_c"] = 45.0
    body["cloud"]["enabled"] = True
    body["cloud"]["device_name"] = "2호기"
    body["retention"]["idle_days"] = 10
    r = app.put("/api/config", json=body)
    assert r.status_code == 200 and r.json()["config"]["alarms"]["temp_high_c"] == 45.0
    saved = load_config(app.config_path)
    assert saved.cloud.enabled is True and saved.cloud.device_name == "2호기"
    body["cloud"]["enabled"] = False
    assert app.put("/api/config", json=body).status_code == 200


def test_lan_access_can_only_be_changed_on_the_device_screen(app):
    body = app.get("/api/config").json()
    body["server"]["lan_access"] = True
    r = app.put("/api/config", json=body)
    assert r.status_code == 403 and r.json()["code"] == "local_only"


def test_calibration_cannot_change_during_a_test(app):
    """시험 중에는 범위·보정·영점을 설정 저장으로도 바꾸지 못한다. 경보 기준은 바꿀 수 있다."""
    test = app.post("/api/tests", json={"name": "필터A"}).json()
    body = app.get("/api/config").json()
    body["alarms"]["temp_high_c"] = 50.0
    assert app.put("/api/config", json=body).status_code == 200
    body["channels"]["PT1"]["zero"] = 0.3
    r = app.put("/api/config", json=body)
    assert r.status_code == 409 and r.json()["code"] == "test_running"
    assert "PT1.zero" in r.json()["detail"]
    app.post(f"/api/tests/{test['id']}/stop")
    assert app.put("/api/config", json=body).status_code == 200


# --- 설정 잠금 -----------------------------------------------------------------------


def test_pin_hash_and_lock_unit(clock):
    stored = hash_pin("1234")
    assert "1234" not in stored and stored.startswith("pbkdf2_sha256$")
    assert verify_pin("1234", stored) and not verify_pin("1235", stored)
    assert not verify_pin("1234", "깨진 값") and not verify_pin("1234", "")

    state = {"hash": ""}
    lock = SettingsLock(lambda: state["hash"], clock=clock)
    assert lock.enabled is False and lock.is_unlocked(None)  # 기본은 잠금 없음
    state["hash"] = stored
    assert lock.enabled and not lock.is_unlocked(None) and not lock.is_unlocked("아무 값")
    token, ttl = lock.unlock("1234")
    assert ttl == TOKEN_TTL_S and lock.is_unlocked(token)
    clock.now += TOKEN_TTL_S + 1
    assert not lock.is_unlocked(token)  # 5분 뒤 다시 잠긴다
    token, _ = lock.unlock("1234")
    lock.lock_now()
    assert not lock.is_unlocked(token)


def test_settings_lock_flow(local):
    client = local
    assert client.get("/api/system/lock").json() == {"enabled": False, "unlocked": True}
    assert client.get("/api/status").json()["lock"] == {"enabled": False}
    for bad in ("12", "1234567", "12ab"):
        r = client.post("/api/system/lock", json={"pin": bad})
        assert r.status_code == 400 and "4~6자리" in r.json()["detail"]
    assert client.post("/api/system/lock", json={"pin": "2468"}).json()["enabled"] is True
    saved = load_config(client.config_path).security.pin_hash
    # 번호 자체는 파일에 남지 않는다. 해시(16진수)에 같은 숫자열이 우연히 들어갈 수는 있으므로
    # 글자 찾기가 아니라 꼴(방식$반복$salt$hash)과 해시 밖의 줄을 본다.
    scheme, _iterations, salt, digest = saved.split("$")
    assert scheme == "pbkdf2_sha256" and len(salt) == 32 and len(digest) == 64
    rest = client.config_path.read_text(encoding="utf-8").replace(saved, "")
    assert "2468" not in rest
    wait_for(lambda: client.get("/api/status").json()["lock"] == {"enabled": True})

    # 잠겨 있으면 설정을 바꾸는 요청은 423
    body = client.get("/api/config").json()  # 읽기는 된다
    body["alarms"]["temp_high_c"] = 41.0
    locked = client.put("/api/config", json=body)
    assert locked.status_code == 423 and locked.json()["code"] == "locked"
    assert client.post("/api/calibration/zero").status_code == 423
    cal = {"channel": "FT1", "measured_at_4": 4.0, "measured_at_20": 20.0}
    assert client.post("/api/calibration/current", json=cal).status_code == 423
    assert client.post("/api/system/time", json={"time": "2026-12-25 10:00:00"}).status_code == 423
    assert client.delete("/api/tests/1?confirm=true").status_code == 423
    assert client.delete("/api/system/lock").status_code == 423
    assert client.post("/api/system/lock", json={"pin": "1111"}).status_code == 423
    # 시험 시작·종료 같은 평소 작업은 잠기지 않는다
    test = client.post("/api/tests", json={"name": "필터A"}).json()
    assert client.post(f"/api/tests/{test['id']}/stop").status_code == 200

    wrong = client.post("/api/system/lock/unlock", json={"pin": "0000"})
    assert wrong.status_code == 403 and wrong.json()["code"] == "wrong_pin"
    out = client.post("/api/system/lock/unlock", json={"pin": "2468"}).json()
    assert out["expires_in_s"] == TOKEN_TTL_S and out["header"] == "X-Flowrig-Unlock"
    key = {"X-Flowrig-Unlock": out["token"]}
    assert client.get("/api/system/lock", headers=key).json()["unlocked"] is True
    assert client.put("/api/config", json=body, headers=key).status_code == 200
    saved = load_config(client.config_path)
    assert saved.alarms.temp_high_c == 41.0 and saved.security.pin_hash  # 잠금은 그대로

    # 번호를 바꾸면 내준 열쇠는 못 쓴다
    assert client.post("/api/system/lock", json={"pin": "135790"}, headers=key).status_code == 200
    assert client.put("/api/config", json=body, headers=key).status_code == 423
    token = client.post("/api/system/lock/unlock", json={"pin": "135790"}).json()["token"]
    key = {"X-Flowrig-Unlock": token}
    assert client.delete("/api/system/lock", headers=key).json() == {
        "enabled": False,
        "unlocked": True,
    }
    assert load_config(client.config_path).security.pin_hash == ""
    assert client.put("/api/config", json=body).status_code == 200


def test_lock_blocks_guessing_and_is_set_only_on_the_device(app, local):
    r = app.post("/api/system/lock", json={"pin": "1234"})  # 다른 기기에서는 잠글 수 없다
    assert r.status_code == 403 and r.json()["code"] == "local_only"
    local.post("/api/system/lock", json={"pin": "1234"})
    for _ in range(5):
        assert local.post("/api/system/lock/unlock", json={"pin": "9999"}).status_code == 403
    blocked = local.post("/api/system/lock/unlock", json={"pin": "1234"})  # 맞는 번호도 잠시 거부
    assert blocked.status_code == 429 and blocked.json()["retry_after_s"] > 0
    assert "초 뒤" in blocked.json()["detail"]


def test_forgotten_pin_is_recovered_by_clearing_it_in_the_config_file(cfg, tmp_path):
    """번호를 잊었으면 설정 파일의 security.pin_hash를 비우고 다시 시작한다."""
    cfg.security.pin_hash = hash_pin("1234")
    client, storage = make_client(cfg, tmp_path)
    with client:
        assert client.get("/api/system/lock").json()["enabled"] is True
    storage.close()
    cfg.security.pin_hash = ""
    client, storage = make_client(cfg, tmp_path)
    with client:
        assert client.get("/api/system/lock").json() == {"enabled": False, "unlocked": True}
    storage.close()
