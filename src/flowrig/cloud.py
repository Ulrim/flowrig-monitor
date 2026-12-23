"""외부 저장소(Supabase)로 올리기.

장치 안의 저장(SQLite)이 원본이고, 여기서는 그 사본을 인터넷 너머 DB에 올린다.
인터넷이 끊기면 올리지 못한 측정값은 장치에 남아 있다가 다시 이어지면 이어서 올라간다.

연결은 코드 하나로 끝난다. 장치가 처음 연결될 때 스스로 등록해 연결 코드를 받고,
사람은 그 코드를 웹 화면에 넣어 이 장치의 값을 본다(읽기 전용).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from flowrig.config import Config
from flowrig.storage import Storage, now_iso

log = logging.getLogger(__name__)

SAMPLE_BATCH = 500  # 한 번에 올리는 측정값 수
MAX_BATCHES_PER_CYCLE = 10  # 밀린 것이 많을 때 한 주기에 올리는 최대 횟수
HTTP_TIMEOUT_S = 15.0
SAMPLE_FIELDS = (
    "ts",
    "test_id",
    "p_in_bar",
    "p_out_bar",
    "dp_bar",
    "flow_lpm",
    "total_l",
    "temp_in_c",
    "temp_tank_c",
    "cond_us",
    "status",
)

Transport = Callable[[str, str, str, dict[str, Any]], Any]


class CloudError(Exception):
    """올리지 못했다. unknown_device이면 외부 DB가 이 장치를 모른다(다시 등록해야 한다)."""

    def __init__(self, message: str, unknown_device: bool = False) -> None:
        super().__init__(message)
        self.unknown_device = unknown_device


def http_transport(url: str, key: str, function: str, body: dict[str, Any]) -> Any:
    """Supabase의 함수 호출(REST). 표준 라이브러리만 쓴다."""
    request = urllib.request.Request(
        f"{url.rstrip('/')}/rest/v1/rpc/{function}",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"apikey": key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
            return json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        if "registration closed" in detail:
            raise CloudError(
                "새 장치 등록이 닫혀 있습니다. 관리자가 등록 대수를 늘려야 합니다"
            ) from exc
        raise CloudError(
            f"외부 저장소가 거절했습니다 ({exc.code}): {detail}",
            unknown_device="unknown device" in detail,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CloudError(f"외부 저장소에 닿지 않습니다: {getattr(exc, 'reason', exc)}") from exc
    except ValueError as exc:
        raise CloudError("외부 저장소의 응답을 읽지 못했습니다") from exc


def format_code(code: str | None) -> str | None:
    """ABCD2345 → ABCD-2345 (읽기 쉽게)."""
    if not code:
        return None
    return f"{code[:4]}-{code[4:]}" if len(code) == 8 else code


class CloudSync:
    def __init__(
        self,
        config: Config,
        storage: Storage,
        get_status: Callable[[], dict[str, Any]],
        transport: Transport = http_transport,
    ) -> None:
        self._config = config
        self._storage = storage
        self._get_status = get_status
        self._transport = transport
        self._state_path = Path(config.data_dir) / "cloud_device.json"
        self._state = self._load_state()
        self._sent: dict[
            tuple[str, int], str
        ] = {}  # 이미 올린 시험·경보의 내용(바뀌면 다시 올린다)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_ok_at: str | None = None
        self.last_error: str | None = None

    # --- 장치 정보(비밀값·연결 코드) ---------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict) or not state.get("secret"):
            state = {"secret": secrets.token_urlsafe(32)}
        return state

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self._state, f)
        os.replace(tmp, self._state_path)

    @property
    def _target(self) -> str:
        return self._config.cloud.url.rstrip("/")

    @property
    def code(self) -> str | None:
        """지금 설정된 외부 저장소에서 받은 연결 코드."""
        if self._state.get("url") == self._target:
            return self._state.get("code")
        return None

    def _call(self, function: str, body: dict[str, Any]) -> Any:
        cloud = self._config.cloud
        return self._transport(cloud.url, cloud.key, function, body)

    def _register(self) -> None:
        code = self._call(
            "flowrig_register",
            {"p_secret": self._state["secret"], "p_name": self._config.cloud.device_name},
        )
        if not isinstance(code, str) or not code:
            raise CloudError("연결 코드를 받지 못했습니다")
        self._state.update(code=code, url=self._target)
        self._save_state()
        self._sent.clear()
        log.info("외부 저장소에 연결했습니다. 연결 코드: %s", format_code(code))

    # --- 올리기 ---------------------------------------------------------------

    def _cursor_key(self) -> str:
        return f"cloud_cursor:{self._target}:{self.code}"

    def _changed(self, kind: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for row in rows:
            digest = json.dumps(row, sort_keys=True, ensure_ascii=False)
            if self._sent.get((kind, row["id"])) != digest:
                out.append(row)
        return out

    def _remember(self, kind: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            self._sent[(kind, row["id"])] = json.dumps(row, sort_keys=True, ensure_ascii=False)

    def sync_once(self) -> bool:
        """한 번 올린다. 올렸으면 True. 꺼져 있거나 주소·키가 없으면 아무것도 하지 않는다."""
        cloud = self._config.cloud
        if not cloud.enabled or not cloud.url or not cloud.key:
            return False
        with self._lock:
            try:
                if self.code is None:
                    self._register()
                try:
                    self._push_all()
                except CloudError as exc:
                    if not exc.unknown_device:
                        raise
                    # 외부 DB가 비워졌거나 바뀌었다. 다시 등록하고 처음부터 올린다
                    self._state.pop("code", None)
                    self._register()
                    self._push_all()
            except CloudError as exc:
                if self.last_error != str(exc):
                    log.warning("외부 저장 실패: %s", exc)
                self.last_error = str(exc)
                return False
            if self.last_error is not None:
                log.info("외부 저장이 다시 이어졌습니다")
            self.last_error = None
            self.last_ok_at = now_iso()
            return True

    def _push_all(self) -> None:
        secret = self._state["secret"]
        cursor_key = self._cursor_key()
        cursor = int(self._storage.kv_get(cursor_key) or 0)
        for batch_no in range(MAX_BATCHES_PER_CYCLE):
            rows = self._storage.test_samples_after(cursor, SAMPLE_BATCH)
            payload: dict[str, Any] = {
                "samples": [{f: row[f] for f in SAMPLE_FIELDS} for row in rows]
            }
            tests: list[dict[str, Any]] = []
            alarms: list[dict[str, Any]] = []
            if batch_no == 0:
                tests = self._changed("test", self._storage.cloud_tests())
                alarms = self._changed("alarm", self._storage.list_alarms(limit=5000))
                payload.update(
                    name=self._config.cloud.device_name,
                    latest=self._get_status(),
                    tests=tests,
                    alarms=alarms,
                )
            self._call("flowrig_push", {"p_secret": secret, "p_payload": payload})
            self._remember("test", tests)
            self._remember("alarm", alarms)
            if rows:
                cursor = rows[-1]["rowid"]
                self._storage.kv_set(cursor_key, str(cursor))
            if len(rows) < SAMPLE_BATCH:
                break

    # --- 상태·스레드 -----------------------------------------------------------

    def status(self) -> dict[str, Any]:
        cloud = self._config.cloud
        configured = bool(cloud.url and cloud.key)
        if not cloud.enabled:
            state = "off"
        elif not configured:
            state = "unconfigured"
        elif self.last_error is not None:
            state = "error"
        elif self.last_ok_at is None:
            state = "connecting"
        else:
            state = "ok"
        pending = None
        if self.code is not None:
            cursor = int(self._storage.kv_get(self._cursor_key()) or 0)
            pending = self._storage.count_test_samples_after(cursor)
        return {
            "enabled": cloud.enabled,
            "configured": configured,
            "state": state,
            "code": format_code(self.code),
            "viewer_url": cloud.viewer_url or None,
            "device_name": cloud.device_name,
            "last_ok_at": self.last_ok_at,
            "last_error": self.last_error,
            "pending_samples": pending,
        }

    def poke(self) -> None:
        """설정이 바뀌었을 때 기다리지 않고 바로 한 번 올린다."""
        self._wake.set()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="cloud-sync", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=HTTP_TIMEOUT_S + 2)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.sync_once()
            except Exception:  # 올리기 오류로 스레드가 죽지 않게 한다
                log.exception("외부 저장 중 예상하지 못한 오류")
            interval = self._config.cloud.push_interval_s
            if self.last_error is not None:
                interval = max(interval, 30.0)  # 실패 중에는 천천히 다시 시도한다
            self._wake.wait(max(0.5, interval - (time.monotonic() - started)))
            self._wake.clear()
