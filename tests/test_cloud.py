import json

from flowrig.cloud import CloudError, CloudSync, format_code
from flowrig.storage import Storage
from tests.test_storage import sample


class FakeCloud:
    """외부 저장소 흉내: 등록된 장치와 올라온 자료를 기억한다."""

    def __init__(self) -> None:
        self.devices: dict[str, str] = {}  # 비밀값 → 코드
        self.samples: dict[str, dict] = {}
        self.tests: dict[int, dict] = {}
        self.alarms: dict[int, dict] = {}
        self.latest = None
        self.calls: list[tuple[str, dict]] = []
        self.down = False

    def __call__(self, url, key, function, body):
        if self.down:
            raise CloudError("외부 저장소에 닿지 않습니다")
        assert url == "https://example.supabase.co" and key == "pk"
        body = json.loads(json.dumps(body))  # JSON으로 보낼 수 있는 값인지도 확인
        self.calls.append((function, body))
        if function == "flowrig_register":
            return self.devices.setdefault(body["p_secret"], f"ABCD{2345 + len(self.devices)}")
        assert function == "flowrig_push"
        if body["p_secret"] not in self.devices:
            raise CloudError("unknown device", unknown_device=True)
        payload = body["p_payload"]
        for s in payload["samples"]:
            self.samples.setdefault(s["ts"], s)
        for t in payload.get("tests", []):
            self.tests[t["id"]] = t
        for a in payload.get("alarms", []):
            self.alarms[a["id"]] = a
        self.latest = payload.get("latest", self.latest)
        return {}


def make(cfg, tmp_path, cloud=None, enabled=True):
    cfg.cloud.enabled = enabled
    cfg.cloud.url = "https://example.supabase.co"
    cfg.cloud.key = "pk"
    store = Storage(cfg.db_path)
    cloud = cloud or FakeCloud()
    return (
        CloudSync(cfg, store, lambda: {"values": {"flow_lpm": 8.0}}, transport=cloud),
        store,
        cloud,
    )


def test_registers_once_and_uploads_only_test_samples(cfg, tmp_path):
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
    assert "닿지 않습니다" in status["last_error"]

    cloud.down = False
    assert sync.sync_once() is True
    assert len(cloud.samples) == 11
    assert sync.status()["pending_samples"] == 0 and sync.status()["state"] == "ok"
    store.close()


def test_progress_survives_restart(cfg, tmp_path):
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


def test_reregisters_when_cloud_forgot_the_device(cfg, tmp_path):
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    cloud.devices.clear()
    assert sync.sync_once() is True
    assert len(cloud.devices) == 1
    store.close()


def test_off_or_unconfigured_does_nothing(cfg, tmp_path):
    sync, store, cloud = make(cfg, tmp_path, enabled=False)
    assert sync.sync_once() is False and cloud.calls == []
    assert sync.status()["state"] == "off" and sync.status()["code"] is None
    cfg.cloud.enabled = True
    cfg.cloud.key = ""
    assert sync.sync_once() is False and cloud.calls == []
    assert sync.status()["state"] == "unconfigured"
    store.close()


def test_secret_file_is_private_and_never_in_status(cfg, tmp_path):
    sync, store, cloud = make(cfg, tmp_path)
    sync.sync_once()
    path = cfg.data_dir / "cloud_device.json"
    secret = json.loads(path.read_text())["secret"]
    assert len(secret) >= 32 and path.stat().st_mode & 0o077 == 0
    assert secret not in json.dumps(sync.status())
    store.close()
