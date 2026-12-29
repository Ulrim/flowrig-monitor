"""외부 저장 올리기(장치 쪽). 저장소는 파이썬으로 흉내 낸다(진짜 SQL은 test_cloud_sql.py)."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from flowrig import cloud as cloud_module
from flowrig.cloud import (
    ERROR_TEXT,
    CloudError,
    CloudSync,
    classify_http_error,
    format_code,
    http_transport,
)
from flowrig.storage import Storage
from tests.test_storage import sample

URL = "https://example.supabase.co"


VIEWER = Path(__file__).resolve().parents[1] / "cloud" / "viewer"


class FakeCloud:
    """외부 저장소 흉내: 등록된 장치와 올라온 자료를 기억한다."""

    def __init__(self) -> None:
        self.devices: dict[str, str] = {}  # 비밀값 → 코드
        self.issued = 0
        self.samples: dict[str, dict] = {}
        self.tests: dict[int, dict] = {}
        self.alarms: dict[int, dict] = {}
        self.latest = None
        self.calls: list[tuple[str, dict]] = []
        self.urls: list[str] = []
        self.down = False
        self.fail: CloudError | None = None
        self.reply: dict = {}
        self.missing: set[str] = set()  # 옛 판 저장소에 없는 함수

    def _new_code(self) -> str:
        self.issued += 1
        return f"ABCD{2344 + self.issued}"

    def __call__(self, url, key, function, body):
        if self.down:
            raise CloudError("외부 저장소에 닿지 않습니다", kind="network")
        if self.fail is not None:
            raise self.fail
        assert key == "pk"
        body = json.loads(json.dumps(body))  # JSON으로 보낼 수 있는 값인지도 확인
        self.calls.append((function, body))
        self.urls.append(url)
        if function in self.missing:
            raise classify_http_error(404, '{"code":"PGRST202","message":"Could not find"}')
        secret = body["p_secret"]
        if function == "flowrig_register":
            if secret not in self.devices:
                self.devices[secret] = self._new_code()
            return self.devices[secret]
        if secret not in self.devices:
            raise CloudError(unknown_device=True)
        if function in ("flowrig_rotate_code", "flowrig_renew"):
            if function == "flowrig_renew":
                self.samples, self.tests, self.alarms = {}, {}, {}  # 새 자리
            self.devices[secret] = self._new_code()
            return self.devices[secret]
        assert function == "flowrig_push"
        payload = body["p_payload"]
        for s in payload["samples"]:
            self.samples.setdefault(s["ts"], s)
        for t in payload.get("tests", []):
            self.tests[t["id"]] = t
        for a in payload.get("alarms", []):
            self.alarms[a["id"]] = a
        self.latest = payload.get("latest", self.latest)
        return dict(self.reply)

    def pushes(self) -> list[dict]:
        return [body["p_payload"] for function, body in self.calls if function == "flowrig_push"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(cfg, tmp_path, cloud=None, enabled=True, clock=None):
    cfg.cloud.enabled = enabled
    cfg.cloud.url = URL
    cfg.cloud.key = "pk"
    store = Storage(cfg.db_path)
    cloud = cloud or FakeCloud()
    sync = CloudSync(
        cfg, store, lambda: {"values": {"flow_lpm": 8.0}}, transport=cloud, clock=clock or Clock()
    )
    return sync, store, cloud


def state_file(cfg) -> dict:
    return json.loads((cfg.data_dir / "cloud_device.json").read_text())


def test_registers_once_and_uploads_only_test_samples(cfg, tmp_path):
    """한 번만 등록하고, 시험 중 측정값만 올린다. 바뀐 시험·경보만 다시 올린다."""
    sync, store, cloud = make(cfg, tmp_path)
    store.insert_sample(sample(0), None)  # 대기 중 값은 올리지 않는다
    t = store.start_test("필터A", "8 L/min")
    for i in range(1, 4):
        store.insert_sample(sample(i), t.id)
    alarm_id = store.raise_alarm("DP_HIGH", "차압 높음", 1.2, 1.0, t.id)

    assert sync.sync_once() is True
    assert format_code(sync.code) == "ABCD-2345"
    assert len(cloud.samples) == 3 and all(s["test_id"] == t.id for s in cloud.samples.values())
    assert cloud.tests[t.id]["name"] == "필터A" and cloud.tests[t.id]["status"] == "running"
    assert cloud.alarms[alarm_id]["cleared_at"] is None
    assert cloud.latest == {"values": {"flow_lpm": 8.0}}
    assert cloud.pushes()[0]["interval_s"] == cfg.cloud.push_interval_s

    # 바뀐 것이 없으면 시험·경보·측정값을 다시 보내지 않는다 (현재값만)
    cloud.calls.clear()
    sync.sync_once()
    ((function, body),) = cloud.calls
    payload = body["p_payload"]
    assert function == "flowrig_push"
    assert payload["samples"] == [] and payload["tests"] == [] and payload["alarms"] == []

    # 시험 종료와 경보 해제는 다시 올라간다
    store.clear_alarm(alarm_id)
    store.stop_test(t.id)
    sync.sync_once()
    assert cloud.tests[t.id]["status"] == "done" and cloud.tests[t.id]["summary"]["samples"] == 3
    assert cloud.alarms[alarm_id]["cleared_at"] is not None
    store.close()


def test_outage_keeps_data_and_catches_up_in_batches(cfg, tmp_path, monkeypatch):
    """끊긴 동안의 값은 장치에 남고, 다시 이어지면 나눠서 따라잡는다."""
    monkeypatch.setattr("flowrig.cloud.SAMPLE_BATCH", 4)
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    assert sync.sync_once() is True

    cloud.down = True
    for i in range(1, 11):
        store.insert_sample(sample(i), t.id)
    assert sync.sync_once() is False
    status = sync.status()
    assert status["state"] == "error" and status["pending_samples"] == 10
    assert "닿지 않습니다" in status["last_error"] and status["error_kind"] == "network"

    cloud.down = False
    assert sync.sync_once() is True
    assert len(cloud.samples) == 11
    status = sync.status()
    assert status["pending_samples"] == 0 and status["state"] == "ok"
    assert status["last_error"] is None and status["error_kind"] is None
    store.close()


def test_progress_survives_restart(cfg, tmp_path):
    """다시 시작해도 같은 장치로 이어지고, 이미 올린 값은 다시 올리지 않는다."""
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    sync.sync_once()
    code = sync.code
    store.close()

    sync2, store2, _ = make(cfg, tmp_path, cloud)
    assert sync2.code == code  # 같은 장치로 이어진다
    store2.insert_sample(sample(1), t.id)
    cloud.calls.clear()
    sync2.sync_once()
    assert [f for f, _ in cloud.calls] == ["flowrig_push"]  # 다시 등록하지 않는다
    assert len(cloud.calls[0][1]["p_payload"]["samples"]) == 1  # 이미 올린 것은 빼고
    store2.close()


def test_reregisters_with_new_secret_when_cloud_forgot_the_device(cfg, tmp_path):
    """저장소가 이 장치를 모르면(비워졌거나 물렸으면) 새 비밀값으로 다시 등록해 처음부터 올린다."""
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    sync.sync_once()
    old_secret = state_file(cfg)["targets"][URL]["secret"]
    cloud.devices.clear()
    cloud.samples.clear()
    assert sync.sync_once() is True
    assert list(cloud.devices) != [old_secret] and len(cloud.devices) == 1
    assert sync.code == "ABCD2346"
    assert len(cloud.samples) == 1  # 새 자리에 처음부터 다시 올렸다
    store.close()


def test_off_or_unconfigured_does_nothing(cfg, tmp_path):
    """꺼져 있거나 키가 없으면 아무것도 보내지 않는다."""
    sync, store, cloud = make(cfg, tmp_path, enabled=False)
    assert sync.sync_once() is False and cloud.calls == []
    assert sync.status()["state"] == "off" and sync.status()["code"] is None
    cfg.cloud.enabled = True
    cfg.cloud.key = ""  # 내장 키는 내장 주소에만 쓴다
    assert sync.sync_once() is False and cloud.calls == []
    assert sync.status()["state"] == "unconfigured"
    store.close()


def test_empty_url_and_key_use_built_in_values(cfg, tmp_path, monkeypatch):
    """설정의 주소·키가 비어 있으면 프로그램에 들어 있는 값을 쓴다(키 교체가 갱신으로 전달된다)."""
    monkeypatch.setattr(cloud_module, "DEFAULT_URL", "https://built-in.supabase.co")
    monkeypatch.setattr(cloud_module, "DEFAULT_KEY", "pk")
    sync, store, cloud = make(cfg, tmp_path)
    cfg.cloud.url = ""
    cfg.cloud.key = ""
    assert sync.status()["configured"] is True
    assert sync.sync_once() is True
    assert set(cloud.urls) == {"https://built-in.supabase.co"}
    assert sync.status()["viewer_url"]
    store.close()


def test_secret_file_is_private_and_never_in_status(cfg, tmp_path):
    """비밀값 파일은 본인만 읽을 수 있고, 상태 응답에는 비밀값이 없다."""
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    path = cfg.data_dir / "cloud_device.json"
    secret = state_file(cfg)["targets"][URL]["secret"]
    assert len(secret) >= 32 and path.stat().st_mode & 0o077 == 0
    assert secret not in json.dumps(sync.status())
    store.close()


def test_secret_is_never_sent_to_another_url(cfg, tmp_path):
    """주소를 바꾸면 그 주소용 비밀값을 새로 만든다. 옛 주소의 비밀값은 새 주소로 가지 않는다."""
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    first = state_file(cfg)["targets"][URL]
    cfg.cloud.url = "https://other.supabase.co"
    assert sync.code is None
    cloud.calls.clear()
    cloud.urls.clear()
    assert sync.sync_once() is True
    assert set(cloud.urls) == {"https://other.supabase.co"}
    sent = {body["p_secret"] for _, body in cloud.calls}
    assert first["secret"] not in sent and len(sent) == 1

    # 원래 주소로 돌아오면 원래 비밀값과 코드를 그대로 쓴다(다시 등록하지 않는다)
    cfg.cloud.url = URL
    cloud.calls.clear()
    assert sync.code == first["code"]
    sync.sync_once()
    assert [f for f, _ in cloud.calls] == ["flowrig_push"]
    assert cloud.calls[0][1]["p_secret"] == first["secret"]
    store.close()


def test_secret_is_saved_before_it_is_sent(cfg, tmp_path):
    """등록 응답을 못 받아도 같은 비밀값으로 다시 시도한다(등록 자리를 잃지 않는다)."""
    sync, store, cloud = make(cfg, tmp_path)
    cloud.down = True
    assert sync.sync_once() is False
    secret = state_file(cfg)["targets"][URL]["secret"]
    cloud.down = False
    assert sync.sync_once() is True
    assert list(cloud.devices) == [secret]
    store.close()


def test_old_state_file_is_carried_over(cfg, tmp_path):
    """예전 모양의 파일(비밀값 하나 + 주소)과 올린 자리를 이어받는다. 다시 등록하지 않는다."""
    store = Storage(cfg.db_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    store.insert_sample(sample(1), t.id)
    store.kv_set(f"cloud_cursor:{URL}:ABCD2345", "1")  # 예전 판이 첫 줄까지 올렸다
    store.close()
    secret = "s" * 43
    path = cfg.data_dir / "cloud_device.json"
    path.write_text(json.dumps({"secret": secret, "code": "ABCD2345", "url": URL}))
    cloud = FakeCloud()
    cloud.devices[secret] = "ABCD2345"

    sync, store, _ = make(cfg, tmp_path, cloud)
    assert sync.code == "ABCD2345"
    assert sync.sync_once() is True
    assert [f for f, _ in cloud.calls] == ["flowrig_push"]
    assert len(cloud.samples) == 1  # 이미 올린 줄은 다시 올리지 않았다
    saved = state_file(cfg)["targets"][URL]
    assert saved["secret"] == secret and saved["code"] == "ABCD2345" and saved["db_id"]
    store.close()


def test_old_state_file_for_another_url_is_not_reused(cfg, tmp_path):
    """예전 파일의 비밀값은 그때 등록한 주소에만 쓴다."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "cloud_device.json").write_text(
        json.dumps({"secret": "s" * 43, "code": "ABCD2345", "url": "https://old.supabase.co"})
    )
    sync, store, cloud = make(cfg, tmp_path)
    assert sync.code is None
    sync.sync_once()
    assert "s" * 43 not in {body["p_secret"] for _, body in cloud.calls}
    store.close()


def test_new_database_file_gets_a_new_place(cfg, tmp_path):
    """저장 파일이 새로 만들어지면(시험 번호가 1번부터) 옛 기록과 섞지 않고 새 코드를 받는다."""
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("옛 시험")
    store.insert_sample(sample(0), t.id)
    sync.sync_once()
    old_code = sync.code
    store.close()
    for path in cfg.data_dir.glob("flowrig.db*"):
        path.unlink()

    sync2, store2, _ = make(cfg, tmp_path, cloud)
    t2 = store2.start_test("새 시험")
    assert t2.id == t.id  # 번호가 겹친다
    store2.insert_sample(sample(5), t2.id)
    cloud.calls.clear()
    assert sync2.sync_once() is True
    assert [f for f, _ in cloud.calls] == ["flowrig_renew", "flowrig_push"]
    assert sync2.code != old_code
    assert cloud.tests[t2.id]["name"] == "새 시험" and len(cloud.samples) == 1
    assert any("새로 연결" in (e["detail"] or "") for e in store2.list_events())

    cloud.calls.clear()
    sync2.sync_once()
    assert [f for f, _ in cloud.calls] == ["flowrig_push"]  # 한 번만 한다
    store2.close()


def test_new_database_waits_when_cloud_cannot_separate(cfg, tmp_path):
    """옛 판 저장소라 새 자리를 받을 수 없으면, 섞어 올리지 않고 관리자를 부르는 글을 보인다."""
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    store.close()
    for path in cfg.data_dir.glob("flowrig.db*"):
        path.unlink()
    sync2, store2, _ = make(cfg, tmp_path, cloud)
    cloud.missing.add("flowrig_renew")
    assert sync2.sync_once() is False
    assert sync2.status()["error_kind"] == "outdated" and cloud.pushes()[1:] == []
    assert "옛 판" in sync2.status()["last_error"]
    store2.close()


def test_rotate_code_keeps_upload_position(cfg, tmp_path):
    """연결 코드를 새로 받아도 같은 장치·같은 기록이다. 올린 것을 다시 올리지 않는다."""
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    sync.sync_once()
    old = sync.code
    new = sync.rotate_code()
    assert new == format_code(sync.code) and sync.code != old
    assert sync.status()["code"] == new
    assert state_file(cfg)["targets"][URL]["code"] == sync.code

    store.insert_sample(sample(1), t.id)
    cloud.calls.clear()
    sync.sync_once()
    assert [f for f, _ in cloud.calls] == ["flowrig_push"]
    assert len(cloud.pushes()[0]["samples"]) == 1 and cloud.pushes()[0]["tests"] == []
    assert any("연결 코드" in (e["detail"] or "") for e in store.list_events())
    store.close()


def test_rotate_code_failures_are_readable(cfg, tmp_path):
    """코드를 못 바꾸면 이유를 한국어로 알려 주고, 옛 코드는 그대로 둔다."""
    sync, store, cloud = make(cfg, tmp_path)
    with pytest.raises(CloudError, match="연결된 뒤"):
        sync.rotate_code()
    sync.sync_once()
    old = sync.code
    cloud.missing.add("flowrig_rotate_code")
    with pytest.raises(CloudError, match="아직 이 기능을 지원하지"):
        sync.rotate_code()
    cloud.missing.clear()
    cloud.down = True
    with pytest.raises(CloudError, match="닿지 않습니다"):
        sync.rotate_code()
    assert sync.code == old
    store.close()


def test_rotate_code_api_is_for_the_device_screen_only(cfg, tmp_path):
    """연결 코드 새로 받기는 본체 화면에서만 된다. 실패하면 이유를 한국어로 돌려준다."""
    from fastapi.testclient import TestClient

    from flowrig.api import create_app
    from flowrig.runtime import Runtime

    sync, store, cloud = make(cfg, tmp_path)
    rt = Runtime(cfg, tmp_path / "config.yaml", store, env={})
    rt.cloud = sync
    with TestClient(create_app(rt)) as remote:  # 다른 기기에서 온 요청
        assert remote.post("/api/cloud/rotate-code").status_code == 403
    with TestClient(create_app(rt), client=("127.0.0.1", 50000)) as local:
        sync.sync_once()
        old = sync.status()["code"]
        cloud.down = True
        failed = local.post("/api/cloud/rotate-code")
        assert failed.status_code == 503 and "닿지 않습니다" in failed.json()["detail"]
        assert local.get("/api/cloud").json()["code"] == old
        cloud.down = False
        out = local.post("/api/cloud/rotate-code")
        assert out.status_code == 200 and out.json()["code"] not in (None, old)
        assert local.get("/api/cloud").json()["code"] == out.json()["code"]
    store.close()


def test_idle_rows_after_a_test_are_skipped(cfg, tmp_path, monkeypatch):
    """시험 뒤에 쌓인 대기 측정값을 매번 훑지 않는다: 올린 자리를 마지막 줄까지 옮긴다."""
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    store.stop_test(t.id)
    for i in range(1, 30):
        store.insert_sample(sample(i), None)
    sync.sync_once()
    assert int(store.kv_get(f"cloud_cursor:{URL}")) == store.max_sample_rowid() == 30

    asked = []
    original = store.test_samples_after
    monkeypatch.setattr(
        store,
        "test_samples_after",
        lambda rowid, limit: asked.append(rowid) or original(rowid, limit),
    )
    t2 = store.start_test("필터B")
    store.insert_sample(sample(40), t2.id)
    sync.sync_once()
    assert (
        asked == [30] and len(cloud.samples) == 2
    )  # 대기 구간 뒤의 새 시험 값은 빠짐없이 올라간다
    assert sync.status()["pending_samples"] == 0
    store.close()


def test_upload_position_beyond_the_table_is_pulled_back(cfg, tmp_path):
    """올린 자리가 마지막 줄보다 뒤에 있으면(줄이 줄었으면) 당겨 온다. 새 줄을 건너뛰지 않는다."""
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    store.kv_set(f"cloud_cursor:{URL}", "999")
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    store.insert_sample(sample(1), t.id)
    sync.sync_once()  # 자리를 당겨 온다
    store.insert_sample(sample(2), t.id)
    sync.sync_once()
    assert sample(2).ts.isoformat(timespec="milliseconds") in cloud.samples
    store.close()


def test_between_full_checks_only_recent_rows_are_read(cfg, tmp_path, monkeypatch):
    """평소에는 최근 시험·경보만 보고, 5분에 한 번만 전체를 견준다. 그래도 바뀐 것은 올라간다."""
    clock = Clock()
    sync, store, cloud = make(cfg, tmp_path, clock=clock)
    old = store.start_test("옛 시험")
    store.stop_test(old.id)
    for i in range(8):
        store.stop_test(store.start_test(f"시험{i}").id)
    sync.sync_once()
    assert len(cloud.tests) == 9

    full_reads = []
    original = store.cloud_tests
    monkeypatch.setattr(store, "cloud_tests", lambda: full_reads.append(1) or original())
    t = store.start_test("새 시험")
    alarm_id = store.raise_alarm("DP_HIGH", "차압 높음", 1.2, 1.0, t.id)
    sync.sync_once()
    assert cloud.tests[t.id]["status"] == "running" and alarm_id in cloud.alarms
    store.clear_alarm(alarm_id)
    store.stop_test(t.id)
    store.update_test(old.id, name="이름 고침")  # 오래된 시험의 이름을 고쳤다
    sync.sync_once()
    assert cloud.tests[t.id]["status"] == "done" and cloud.alarms[alarm_id]["cleared_at"]
    assert full_reads == [] and cloud.tests[old.id]["name"] == "옛 시험"

    clock.now += cloud_module.FULL_CHECK_EVERY_S + 1
    sync.sync_once()
    assert full_reads == [1] and cloud.tests[old.id]["name"] == "이름 고침"

    # 설정을 바꾸면(poke) 기다리지 않고 전체를 견준다
    store.update_test(old.id, name="또 고침")
    sync.poke()
    sync.sync_once()
    assert cloud.tests[old.id]["name"] == "또 고침"
    store.close()


def test_many_tests_and_alarms_go_up_in_pieces(cfg, tmp_path, monkeypatch):
    """시험·경보가 많으면 한 번에 다 보내지 않고 주기마다 나눠 보낸다."""
    monkeypatch.setattr("flowrig.cloud.TEST_BATCH", 2)
    monkeypatch.setattr("flowrig.cloud.ALARM_BATCH", 3)
    sync, store, cloud = make(cfg, tmp_path)
    for i in range(5):
        store.stop_test(store.start_test(f"시험{i}").id)
    for i in range(7):
        store.raise_alarm("DP_HIGH", f"경보{i}", 1.2, 1.0, None)
    for _ in range(3):
        sync.sync_once()
    assert all(len(p["tests"]) <= 2 and len(p["alarms"]) <= 3 for p in cloud.pushes())
    assert len(cloud.tests) == 5 and len(cloud.alarms) == 7
    store.close()


def test_only_known_fields_are_sent(cfg, tmp_path):
    """저장 구조에 열이 늘어도 약속한 항목만 올린다. 경과 시간(elapsed_s)은 있으면 함께 올린다."""
    sync, store, cloud = make(cfg, tmp_path)
    t = store.start_test("필터A")
    store.insert_sample(sample(0), t.id)
    store.raise_alarm("DP_HIGH", "차압 높음", 1.2, 1.0, t.id)
    sync.sync_once()
    payload = cloud.pushes()[0]
    assert set(payload["tests"][0]) == set(cloud_module.TEST_FIELDS)
    assert set(payload["alarms"][0]) == set(cloud_module.ALARM_FIELDS)
    keys = set(payload["samples"][0])
    assert set(cloud_module.SAMPLE_FIELDS) <= keys
    assert keys <= set(cloud_module.SAMPLE_FIELDS) | set(cloud_module.SAMPLE_OPTIONAL_FIELDS)
    assert "rowid" not in keys and "ma_pt1" not in keys
    store.close()


def test_usage_and_code_from_push_reply(cfg, tmp_path):
    """저장소가 알려 주는 사용량을 상태에 싣고, 거의 차면 알림 글을 만든다. 바뀐 코드도 따라간다."""
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    assert sync.status()["usage"] is None and sync.status()["notice"] is None  # 옛 판 저장소

    cloud.reply = {"usage": {"pct": 42, "db_mb": 210, "quota_mb": 500}, "code": "WXYZ2345"}
    sync.sync_once()
    status = sync.status()
    assert status["usage"] == {"pct": 42, "db_mb": 210, "quota_mb": 500}
    assert status["notice"] is None
    assert status["code"] == "WXYZ-2345"  # 관리자가 저장소에서 코드를 바꿨다
    assert state_file(cfg)["targets"][URL]["code"] == "WXYZ2345"

    cloud.reply = {"usage": {"pct": 93, "db_mb": 465, "quota_mb": 500}}
    sync.sync_once()
    notice = sync.status()["notice"]
    assert "93%" in notice and "관리자" in notice and "장치에 그대로" in notice
    store.close()


def test_error_is_logged_once_with_detail(cfg, tmp_path, caplog):
    """같은 실패는 로그에 한 번만 남긴다. 원문은 로그에만 있고 화면 글에는 없다."""
    sync, store, cloud = make(cfg, tmp_path)
    cloud.fail = classify_http_error(
        400, '{"message":"cannot execute UPDATE in a read-only transaction"}'
    )
    with caplog.at_level("WARNING", logger="flowrig.cloud"):
        sync.sync_once()
        sync.sync_once()
    records = [r for r in caplog.records if "외부 저장 실패" in r.getMessage()]
    assert len(records) == 1 and "read-only" in records[0].getMessage()
    status = sync.status()
    assert status["error_kind"] == "full" and "read-only" not in status["last_error"]
    assert "가득 찼습니다" in status["last_error"]
    store.close()


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (401, '{"message":"Invalid API key"}', "auth"),
        (403, '{"message":"permission denied"}', "auth"),
        (401, '{"code":"42501","message":"registration closed"}', "closed"),
        (403, '{"code":"28000","message":"unknown device"}', "unknown_device"),
        (400, '{"message":"cannot execute INSERT in a read-only transaction"}', "full"),
        (503, '{"code":"53100","message":"could not extend file"}', "full"),
        (404, '{"code":"PGRST202","message":"Could not find the function"}', "outdated"),
        (
            500,
            '{"code":"57014","message":"canceling statement due to statement timeout"}',
            "timeout",
        ),
        (504, "", "timeout"),
        (540, '{"message":"project paused"}', "paused"),
        (503, "<html>Service Unavailable</html>", "paused"),
        (429, "", "paused"),
        (400, '{"message":"invalid input syntax for type json"}', "rejected"),
    ],
)
def test_every_http_failure_has_a_korean_message(status, body, kind):
    """저장소의 오류 응답마다 종류를 가르고, 화면 글에는 영문 원문을 넣지 않는다."""
    err = classify_http_error(status, body)
    assert err.kind == kind
    assert err.unknown_device is (kind == "unknown_device")
    text = str(err)
    assert text.startswith(ERROR_TEXT[kind].split(" (")[0][:10])
    assert not any(word in text for word in ("message", "transaction", "PGRST", "html", "{"))
    assert body[:20] in (err.detail or "")  # 원문은 로그용으로 남긴다


class _Server:
    """정해 둔 응답만 돌려주는 작은 웹 서버(http_transport 확인용)."""

    def __init__(self, status: int, body: bytes) -> None:
        self.received: list[tuple[str, str | None, dict]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.received.append((self.path, self.headers.get("apikey"), json.loads(raw)))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def test_http_transport_calls_the_function_and_cleans_bad_numbers():
    """함수 주소로 키와 함께 보내고, JSON에 담을 수 없는 수(NaN)는 빈 값으로 바꿔 보낸다."""
    server = _Server(200, b'{"ok": true}')
    try:
        body = {
            "p_secret": "s",
            "p_payload": {"latest": {"a": float("nan"), "b": [float("inf"), 1.5]}},
        }
        assert http_transport(server.url + "/", "pk", "flowrig_push", body) == {"ok": True}
    finally:
        server.close()
    ((path, apikey, received),) = server.received
    assert path == "/rest/v1/rpc/flowrig_push" and apikey == "pk"
    assert received["p_payload"]["latest"] == {"a": None, "b": [None, 1.5]}


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (401, b'{"message":"Invalid API key"}', "auth"),
        (403, b'{"code":"28000","message":"unknown device"}', "unknown_device"),
        (500, b"oops", "paused"),
        (200, b"not json", "bad_response"),
    ],
)
def test_http_transport_turns_failures_into_cloud_errors(status, body, kind):
    """실제 HTTP 응답에서도 실패 종류가 갈린다."""
    server = _Server(status, body)
    try:
        with pytest.raises(CloudError) as caught:
            http_transport(server.url, "pk", "flowrig_push", {})
    finally:
        server.close()
    assert caught.value.kind == kind


def test_http_transport_reports_no_connection_in_korean():
    """닿지 않을 때는 '[Errno 111]' 같은 원문 대신 무엇을 하면 되는지 알려 준다."""
    server = _Server(200, b"{}")
    url = server.url
    server.close()  # 이제 아무도 듣지 않는 주소
    with pytest.raises(CloudError) as caught:
        http_transport(url, "pk", "flowrig_push", {})
    assert caught.value.kind == "network"
    assert "Errno" not in str(caught.value) and "인터넷" in str(caught.value)
    assert caught.value.detail


# --- 웹 화면 파일(브라우저 없이 볼 수 있는 것) ------------------------------------


def test_viewer_uses_the_same_storage_as_the_device():
    """웹 화면의 저장소 주소·키는 장치에 들어 있는 값과 같아야 한다(한쪽만 바꾸면 서로 못 본다)."""
    text = (VIEWER / "config.js").read_text(encoding="utf-8")
    assert f'url: "{cloud_module.DEFAULT_URL}"' in text
    assert f'key: "{cloud_module.DEFAULT_KEY}"' in text


def test_viewer_makes_no_outside_requests_and_has_no_inline_code():
    """웹 화면은 저장소 말고는 밖으로 요청하지 않고, 보안 머리말(CSP)에 걸리는 코드가 없다."""
    html = (VIEWER / "index.html").read_text(encoding="utf-8")
    assert "<noscript>" in html and 'lang="ko"' in html
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)  # 글로 박아 넣은 스크립트
    assert not re.search(r"<style|\sstyle=|\son[a-z]+=", html)
    for src in re.findall(r'(?:src|href)="([^"]+)"', html):
        assert not src.startswith(("http:", "https:", "//")), src
        assert (VIEWER / src).is_file(), src
    for name in ("viewer.js", "viewer.css"):
        text = (VIEWER / name).read_text(encoding="utf-8")
        assert not re.search(r"https?://(?!127\.0\.0\.1)", text), name

    rules = json.loads((VIEWER / "vercel.json").read_text(encoding="utf-8"))
    headers = {h["key"]: h["value"] for h in rules["headers"][0]["headers"]}
    csp = headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe" not in csp
    host = cloud_module.DEFAULT_URL.split("//")[1]
    allowed = csp.split("connect-src ")[1].split(";")[0].split()
    assert any(a == f"https://{host}" or host.endswith(a.split("*")[-1]) for a in allowed)


@pytest.mark.parametrize(
    "url",
    [
        "",
        cloud_module.DEFAULT_URL,
        cloud_module.DEFAULT_URL.upper().replace("HTTPS", "https") + "/",
    ],
)
def test_simulation_never_goes_to_the_real_cloud(cfg, tmp_path, url):
    """모의 모드에서 인터넷 저장이 켜져도 실제 저장소로는 아무것도 나가지 않는다."""
    _, store, cloud = make(cfg, tmp_path)
    cfg.cloud.url = url
    assert cfg.mode == "sim"
    sync = CloudSync(cfg, store, dict, transport=cloud, clock=Clock(), env={})
    assert sync.sync_once() is False
    with pytest.raises(CloudError) as err:
        sync.rotate_code()
    assert err.value.kind == "sim"
    with pytest.raises(CloudError):
        sync._call("flowrig_register", {})
    assert cloud.calls == [] and not (cfg.data_dir / "cloud_device.json").exists()
    status = sync.status()
    assert status["state"] == "sim" and status["last_error"] is None
    assert "모의 모드" in status["notice"] and "고장이 아닙니다" in status["notice"]
    cfg.cloud.enabled = False
    assert sync.status()["state"] == "off" and sync.status()["notice"] is None
    cfg.cloud.enabled = True
    # 다른 주소(시험용 저장소)와, 일부러 푼 경우와, 실제 모드는 막지 않는다
    cfg.cloud.url = URL
    assert sync.sync_once() is True
    cfg.cloud.url, cfg.cloud.key = url, "pk"
    allowed = {cloud_module.ENV_SIM_CLOUD: "1"}
    assert CloudSync(cfg, store, dict, transport=cloud, env=allowed).sync_once() is True
    cfg.mode = "real"
    assert CloudSync(cfg, store, dict, transport=cloud, env={}).sync_once() is True
    store.close()


def test_simulators_for_checks_use_a_dead_cloud_address():
    """점검용으로 띄우는 모의 프로그램은 설정을 어떻게 눌러도 바깥으로 나가지 않는다."""
    repo = Path(__file__).parent.parent
    example = (repo / "config/config.example.yaml").read_text(encoding="utf-8")
    assert len(re.findall(r'^  url: ""', example, re.M)) == 1  # 아래 둘이 이 줄을 바꿔 끼운다
    for name in (
        "tools/run_e2e.sh",
        "tests/e2e/manual_shots.js",
        "tests/e2e/pump_sim.py",
        "tests/pump_app.py",
        "tests/test_pump_mqtt.py",
    ):
        assert "http://127.0.0.1:9" in (repo / name).read_text(encoding="utf-8"), name
