"""외부 저장소(Supabase)로 올리기.

장치 안의 저장(SQLite)이 원본이고, 여기서는 그 사본을 인터넷 너머 DB에 올린다.
인터넷이 끊기면 올리지 못한 측정값은 장치에 남아 있다가 다시 이어지면 이어서 올라간다.
외부 저장소가 오래된 기록을 줄이거나 지워도(보존 정책) 장치 안의 원본은 건드리지 않는다.

연결은 코드 하나로 끝난다. 장치가 처음 연결될 때 스스로 등록해 연결 코드를 받고,
사람은 그 코드를 웹 화면에 넣어 이 장치의 값을 본다(읽기 전용).

지키는 것:
- 비밀값은 등록한 주소에만 보낸다. 설정의 주소가 바뀌면 그 주소용 비밀값을 새로 만든다.
- 장치의 저장 파일이 새로 만들어지면(시험 번호가 1번부터 다시 시작) 옛 기록과 섞지 않는다.
- 화면에 보이는 실패 사유는 작업자가 읽을 수 있는 한국어 문장이다. 원문은 로그에만 남긴다.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from flowrig.config import Config
from flowrig.storage import Storage, now_iso

log = logging.getLogger(__name__)

# 설정 파일의 cloud.url / cloud.key 가 비어 있을 때 쓰는 값(공개되어도 되는 값).
# 프로그램 안에 두어, 주소나 공개용 키가 바뀌면 프로그램 갱신만으로 모든 장치에 전달된다.
# 웹 화면의 cloud/viewer/config.js 와 같은 값이어야 한다.
DEFAULT_URL = "https://ddnrfitylzysqlyvrorw.supabase.co"
DEFAULT_KEY = "sb_publishable_Ga3lIIQ4yOUo_2LE-Vo_wQ_KBgfBV0Y"
DEFAULT_VIEWER_URL = "https://flowrig-monitor-viewer.vercel.app/"
# 모의 모드는 실제 저장소에 올리지 않는다: 가짜 장치가 진짜 장치의 자리를 차지하고 기록이 섞인다.
# 시험 삼아 띄운 프로그램에서 인터넷 저장이 켜져도 여기서 막힌다. 꼭 필요하면 환경 변수로 푼다
ENV_SIM_CLOUD = "FLOWRIG_SIM_CLOUD"
_REAL_PROJECT = str(urllib.parse.urlsplit(DEFAULT_URL).hostname).split(".")[0]

SAMPLE_BATCH = 500  # 한 번에 올리는 측정값 수
MAX_BATCHES_PER_CYCLE = 10  # 밀린 것이 많을 때 한 주기에 올리는 최대 횟수
TEST_BATCH = 200  # 한 번에 올리는 시험 정보 수
ALARM_BATCH = 1000  # 한 번에 올리는 경보 수
FULL_CHECK_EVERY_S = 300.0  # 시험·경보 전체를 다시 견주는 간격. 그 사이에는 최근 것만 본다
RECENT_TESTS = 5
RECENT_ALARMS = 50
HTTP_TIMEOUT_S = 15.0
RETRY_S = 30.0  # 실패 중 다시 시도하는 간격
RETRY_ADMIN_S = 120.0  # 관리자가 손봐야 풀리는 실패일 때
USAGE_WARN_PCT = 90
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
SAMPLE_OPTIONAL_FIELDS = ("elapsed_s",)  # 저장 구조에 있으면 함께 올린다
TEST_FIELDS = ("id", "name", "condition", "note", "started_at", "ended_at", "status", "summary")
ALARM_FIELDS = (
    "id",
    "test_id",
    "code",
    "message",
    "value",
    "threshold",
    "raised_at",
    "cleared_at",
)

Transport = Callable[[str, str, str, dict[str, Any]], Any]

# 실패 종류 → 화면에 보이는 글. 무엇이 문제이고 작업자가 무엇을 하면 되는지를 적는다
_KEPT = "기록은 장치에 그대로 있습니다."
ERROR_TEXT = {
    "network": (
        f"인터넷에 연결되지 않았습니다. 다시 이어지면 못 올린 값부터 스스로 올립니다. {_KEPT}"
    ),
    "timeout": f"인터넷 저장소의 응답이 늦습니다. 잠시 뒤 스스로 다시 시도합니다. {_KEPT}",
    "auth": f"인터넷 저장소의 열쇠가 맞지 않습니다. 관리자에게 알려 주세요. {_KEPT}",
    "closed": f"인터넷 저장소에 새 장치를 등록할 자리가 없습니다. 관리자에게 알려 주세요. {_KEPT}",
    "full": f"인터넷 저장소가 가득 찼습니다. 관리자에게 알려 주세요. {_KEPT}",
    "paused": (
        "인터넷 저장소가 쉬고 있거나 점검 중입니다. 잠시 뒤 스스로 다시 시도합니다. "
        f"오래 계속되면 관리자에게 알려 주세요. {_KEPT}"
    ),
    "outdated": f"인터넷 저장소가 이 프로그램보다 옛 판입니다. 관리자에게 알려 주세요. {_KEPT}",
    "unknown_device": "인터넷 저장소가 이 장치를 모릅니다. 스스로 다시 등록합니다.",
    "rejected": f"인터넷 저장소가 올린 값을 받지 않았습니다. 관리자에게 알려 주세요. {_KEPT}",
    "bad_response": (
        f"인터넷 저장소의 응답을 읽지 못했습니다. 잠시 뒤 스스로 다시 시도합니다. {_KEPT}"
    ),
    "sim": (
        "모의 모드에서는 실제 인터넷 저장소에 올리지 않습니다. "
        "가짜 측정값이 진짜 기록과 섞이지 않게 막아 둔 것이며, 고장이 아닙니다."
    ),
    "busy": "지금 값을 올리는 중입니다. 잠시 뒤 다시 눌러 주세요.",
    "not_connected": "인터넷 저장소에 연결된 뒤에 할 수 있습니다.",
}
# 기다려도 풀리지 않고 관리자가 손봐야 하는 실패
ADMIN_KINDS = frozenset({"auth", "closed", "full", "outdated", "rejected"})


class CloudError(Exception):
    """올리지 못했다.

    kind는 실패 종류(ERROR_TEXT의 키), 글(str)은 화면에 보여도 되는 한국어 문장,
    detail은 로그에만 남기는 원문이다. unknown_device이면 외부 DB가 이 장치를 모른다.
    """

    def __init__(
        self,
        message: str | None = None,
        unknown_device: bool = False,
        kind: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.kind = kind or ("unknown_device" if unknown_device else "rejected")
        super().__init__(message or ERROR_TEXT.get(self.kind, ERROR_TEXT["rejected"]))
        self.unknown_device = unknown_device or self.kind == "unknown_device"
        self.detail = detail


def classify_http_error(status: int, body: str) -> CloudError:
    """Supabase(PostgREST)의 오류 응답을 실패 종류로 나눈다."""
    detail = f"HTTP {status}: {body[:300]}"
    low = body.lower()
    if "registration closed" in low:
        return CloudError(kind="closed", detail=detail)
    if "unknown device" in low:
        return CloudError(kind="unknown_device", detail=detail)
    if "read-only" in low or "disk full" in low or "no space" in low or '"53100"' in low:
        return CloudError(kind="full", detail=detail)
    if status == 404 or "pgrst202" in low:
        return CloudError(kind="outdated", detail=detail)
    if status in (401, 403):
        return CloudError(kind="auth", detail=detail)
    if status in (408, 504) or "57014" in low:
        return CloudError(kind="timeout", detail=detail)
    if status == 429 or status >= 500:
        return CloudError(kind="paused", detail=detail)
    return CloudError(
        f"{ERROR_TEXT['rejected']} (오류 번호 {status})", kind="rejected", detail=detail
    )


def _finite(value: Any) -> Any:
    """JSON에 담을 수 없는 수(NaN, 무한대)를 빈 값으로 바꾼다."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(v) for v in value]
    return value


def http_transport(url: str, key: str, function: str, body: dict[str, Any]) -> Any:
    """Supabase의 함수 호출(REST). 표준 라이브러리만 쓴다."""
    try:
        data = json.dumps(body, ensure_ascii=False, allow_nan=False)
    except ValueError:
        data = json.dumps(_finite(body), ensure_ascii=False, allow_nan=False)
    request = urllib.request.Request(
        f"{url.rstrip('/')}/rest/v1/rpc/{function}",
        data=data.encode("utf-8"),
        headers={"apikey": key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
            return json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        with exc:
            text = exc.read().decode("utf-8", "replace")
        raise classify_http_error(exc.code, text) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        timed_out = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
        raise CloudError(kind="timeout" if timed_out else "network", detail=str(reason)) from exc
    except ValueError as exc:
        raise CloudError(kind="bad_response", detail=str(exc)) from exc


def format_code(code: str | None) -> str | None:
    """ABCD2345 → ABCD-2345 (읽기 쉽게)."""
    if not code:
        return None
    return f"{code[:4]}-{code[4:]}" if len(code) == 8 else code


def _pick(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {f: row.get(f) for f in fields}


class CloudSync:
    def __init__(
        self,
        config: Config,
        storage: Storage,
        get_status: Callable[[], dict[str, Any]],
        transport: Transport = http_transport,
        clock: Callable[[], float] = time.monotonic,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._sim_allowed = (os.environ if env is None else env).get(ENV_SIM_CLOUD) == "1"
        self._config = config
        self._storage = storage
        self._get_status = get_status
        self._transport = transport
        self._clock = clock
        self._state_path = Path(config.data_dir) / "cloud_device.json"
        self._targets = self._load_state()
        # 이미 올린 시험·경보의 내용(바뀌면 다시 올린다)
        self._sent: dict[tuple[str, int], int] = {}
        self._full_at: float | None = None  # 시험·경보 전체를 마지막으로 견준 때
        self._pending: int | None = None  # 아직 못 올린 측정값 수(올릴 때마다 다시 센다)
        self._usage: dict[str, Any] | None = None  # 외부 저장소가 알려 준 사용량
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_ok_at: str | None = None
        self.last_error: str | None = None
        self.last_error_kind: str | None = None
        self._last_detail: str | None = None

    # --- 장치 정보(비밀값·연결 코드) ---------------------------------------------
    #
    # cloud_device.json: {"targets": {"<주소>": {"secret": …, "code": …, "db_id": …}}}
    # 비밀값은 주소마다 따로 둔다. 주소가 바뀌어도 옛 주소의 비밀값을 새 주소로 보내지 않는다.

    def _load_state(self) -> dict[str, dict[str, Any]]:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(state, dict):
            return {}
        targets = state.get("targets")
        if isinstance(targets, dict):
            return {
                str(url): dict(entry)
                for url, entry in targets.items()
                if isinstance(entry, dict) and entry.get("secret")
            }
        # 예전 모양 {"secret", "code", "url"}: 등록했던 주소의 것으로 옮긴다.
        # 주소가 없으면 아직 어디에도 보낸 적 없는 비밀값이므로 버린다
        if state.get("secret") and state.get("url"):
            entry = {"secret": state["secret"]}
            if state.get("code"):
                entry["code"] = state["code"]
            return {str(state["url"]): entry}
        return {}

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"targets": self._targets}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._state_path)

    @property
    def _url(self) -> str:
        return self._config.cloud.url or DEFAULT_URL

    @property
    def _key(self) -> str:
        cloud = self._config.cloud
        if cloud.key:
            return cloud.key
        # 내장 키는 내장 주소에만 쓴다
        return DEFAULT_KEY if self._url.rstrip("/") == DEFAULT_URL.rstrip("/") else ""

    @property
    def _target(self) -> str:
        return self._url.rstrip("/")

    @property
    def _entry(self) -> dict[str, Any] | None:
        return self._targets.get(self._target)

    @property
    def code(self) -> str | None:
        """지금 설정된 외부 저장소에서 받은 연결 코드."""
        entry = self._entry
        return entry.get("code") if entry else None

    def _secret(self, fresh: bool = False) -> str:
        """지금 주소용 비밀값. 없으면 만들고, 보내기 전에 먼저 파일에 적어 둔다."""
        entry = self._entry
        if entry is None or fresh:
            entry = {"secret": secrets.token_urlsafe(32)}
            self._targets[self._target] = entry
            self._save_state()
        return entry["secret"]

    @property
    def blocked(self) -> bool:
        """모의 모드에서 실제 저장소로 가려는가. 주소를 어떻게 적었든 그 저장소면 막는다."""
        url = urllib.parse.unquote(self._url).lower()
        return self._config.mode == "sim" and not self._sim_allowed and _REAL_PROJECT in url

    def _call(self, function: str, body: dict[str, Any]) -> Any:
        if self.blocked:  # 어느 길로 왔든 나가는 문은 여기 하나다
            raise CloudError(kind="sim")
        return self._transport(self._url, self._key, function, body)

    def _db_id(self) -> str:
        """이 저장 파일의 표지. 파일이 새로 만들어지면 값이 달라진다."""
        value = self._storage.kv_get("cloud_db_id")
        if not value:
            value = secrets.token_hex(8)
            self._storage.kv_set("cloud_db_id", value)
        return value

    def _cursor_key(self) -> str:
        return f"cloud_cursor:{self._target}"

    def _set_code(self, code: Any, reset_cursor: bool) -> None:
        if not isinstance(code, str) or not code:
            raise CloudError(kind="bad_response", detail="연결 코드가 오지 않았다")
        entry = self._targets[self._target]
        entry.update(code=code, db_id=self._db_id())
        self._save_state()
        if reset_cursor:
            # 외부 저장소의 새 자리다. 처음부터 다시 올린다
            self._storage.kv_set(self._cursor_key(), "0")
            self._sent.clear()
            self._full_at = None

    def _register(self, fresh_secret: bool = False) -> None:
        old = self.code
        code = self._call(
            "flowrig_register",
            {"p_secret": self._secret(fresh_secret), "p_name": self._config.cloud.device_name},
        )
        self._set_code(code, reset_cursor=code != old)
        log.info("외부 저장소에 연결했습니다. 연결 코드: %s", format_code(code))

    def _check_same_database(self) -> None:
        """저장 파일이 새로 만들어졌으면 외부 저장소에서도 새 자리를 받는다.

        새 파일에서는 시험 번호가 1번부터 다시 시작하므로, 그대로 올리면 옛 시험과 섞인다.
        """
        entry = self._entry
        if entry is None or not entry.get("code"):
            return
        db_id = self._storage.kv_get("cloud_db_id")
        if db_id and entry.get("db_id") == db_id:
            return
        if entry.get("db_id") is None:
            # 표지를 쓰기 전의 판에서 등록한 장치: 올린 자리 기록이 남아 있으면 같은 파일이다
            old_key = f"cloud_cursor:{self._target}:{entry['code']}"
            old = self._storage.kv_get(old_key)
            if old is not None or self._storage.kv_get(self._cursor_key()) is not None:
                if old is not None and self._storage.kv_get(self._cursor_key()) is None:
                    self._storage.kv_set(self._cursor_key(), old)
                entry["db_id"] = self._db_id()
                self._save_state()
                return
        code = self._call(
            "flowrig_renew",
            {"p_secret": entry["secret"], "p_name": self._config.cloud.device_name},
        )
        self._set_code(code, reset_cursor=True)
        text = (
            "저장 파일이 새로 만들어져 인터넷 저장소에 새로 연결했습니다. "
            f"새 연결 코드: {format_code(code)}"
        )
        log.warning(text)
        self._storage.add_event("cloud", text)

    def rotate_code(self) -> str:
        """연결 코드를 새로 받는다(옛 코드로는 더 볼 수 없다). 새 코드를 돌려준다.

        실패하면 CloudError(글은 화면에 보여도 되는 한국어).
        """
        cloud = self._config.cloud
        if self.blocked:
            raise CloudError(kind="sim")
        if not cloud.enabled or not self._key or self.code is None:
            raise CloudError(kind="not_connected")
        if not self._lock.acquire(timeout=HTTP_TIMEOUT_S + 5):
            raise CloudError(kind="busy")
        try:
            try:
                code = self._call("flowrig_rotate_code", {"p_secret": self._secret()})
            except CloudError as exc:
                log.warning("연결 코드를 바꾸지 못했습니다: %s (%s)", exc, exc.detail)
                if exc.kind == "outdated":
                    raise CloudError(
                        "인터넷 저장소가 아직 이 기능을 지원하지 않습니다. 관리자에게 알려 주세요.",
                        kind="outdated",
                        detail=exc.detail,
                    ) from exc
                raise
            self._set_code(code, reset_cursor=False)
        finally:
            self._lock.release()
        self._storage.add_event("cloud", "연결 코드를 새로 받았습니다")
        log.info("연결 코드를 새로 받았습니다: %s", format_code(code))
        return format_code(code) or code

    # --- 올리기 ---------------------------------------------------------------

    def _changed(self, kind: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for row in rows:
            if self._sent.get((kind, row["id"])) != self._digest(row):
                out.append(row)
        return out

    @staticmethod
    def _digest(row: dict[str, Any]) -> int:
        return hash(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str))

    def _remember(self, kind: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            self._sent[(kind, row["id"])] = self._digest(row)

    def _tests(self, full: bool) -> list[dict[str, Any]]:
        """올릴 후보 시험. 평소에는 최근 것과 진행 중인 것만 보고, 가끔 전체를 견준다."""
        if full:
            rows = self._storage.cloud_tests()
        else:
            recent = self._storage.list_tests(limit=RECENT_TESTS)
            current = self._storage.open_test()
            if current is not None and all(t.id != current.id for t in recent):
                recent.append(current)
            rows = [dataclasses.asdict(t) for t in recent]
        return sorted((_pick(r, TEST_FIELDS) for r in rows), key=lambda r: r["id"])

    def _alarms(self, full: bool) -> list[dict[str, Any]]:
        if full:
            rows = self._storage.list_alarms(limit=5000)
        else:
            rows = self._storage.list_alarms(limit=RECENT_ALARMS)
            seen = {r["id"] for r in rows}
            rows += [r for r in self._storage.list_alarms(active=True) if r["id"] not in seen]
        return sorted((_pick(r, ALARM_FIELDS) for r in rows), key=lambda r: r["id"])

    def sync_once(self) -> bool:
        """한 번 올린다. 올렸으면 True. 꺼져 있거나 올릴 곳이 없으면 아무것도 하지 않는다."""
        cloud = self._config.cloud
        if not cloud.enabled or not self._url or not self._key or self.blocked:
            return False
        with self._lock:
            try:
                if self.code is None:
                    self._register()
                try:
                    self._check_same_database()
                    self._push_all()
                except CloudError as exc:
                    if not exc.unknown_device:
                        raise
                    # 외부 DB가 비워졌거나 관리자가 이 장치를 물렸다.
                    # 비밀값을 새로 만들어 다시 등록하고 처음부터 올린다
                    self._targets[self._target].pop("code", None)
                    self._register(fresh_secret=True)
                    self._push_all()
            except CloudError as exc:
                detail = exc.detail or str(exc)
                if self._last_detail != detail:
                    log.warning("외부 저장 실패: %s (%s)", exc, detail)
                self._last_detail = detail
                self.last_error = str(exc)
                self.last_error_kind = exc.kind
                self._count_pending()
                return False
            if self.last_error is not None:
                log.info("외부 저장이 다시 이어졌습니다")
            self.last_error = self.last_error_kind = self._last_detail = None
            self.last_ok_at = now_iso()
            return True

    def _count_pending(self) -> None:
        if self.code is None:
            self._pending = None
            return
        cursor = int(self._storage.kv_get(self._cursor_key()) or 0)
        self._pending = self._storage.count_test_samples_after(cursor)

    def _push_all(self) -> None:
        secret = self._secret()
        cursor_key = self._cursor_key()
        cursor = int(self._storage.kv_get(cursor_key) or 0)
        # 조회하기 '전'의 마지막 줄 번호. 올릴 것을 다 올린 뒤에는 여기까지 건너뛴다
        # (시험 뒤에 쌓인 대기 측정값을 매번 훑지 않는다)
        top = self._storage.max_sample_rowid()
        if cursor > top:
            cursor = top  # 저장 파일이 줄었다(줄 번호가 다시 쓰일 수 있다)
            self._storage.kv_set(cursor_key, str(cursor))
        now = self._clock()
        full = self._full_at is None or now - self._full_at >= FULL_CHECK_EVERY_S
        for batch_no in range(MAX_BATCHES_PER_CYCLE):
            rows = self._storage.test_samples_after(cursor, SAMPLE_BATCH)
            optional = [f for f in SAMPLE_OPTIONAL_FIELDS if rows and f in rows[0]]
            payload: dict[str, Any] = {
                "samples": [_pick(row, (*SAMPLE_FIELDS, *optional)) for row in rows]
            }
            tests: list[dict[str, Any]] = []
            alarms: list[dict[str, Any]] = []
            if batch_no == 0:
                tests = self._changed("test", self._tests(full))[:TEST_BATCH]
                alarms = self._changed("alarm", self._alarms(full))[:ALARM_BATCH]
                payload.update(
                    name=self._config.cloud.device_name,
                    interval_s=self._config.cloud.push_interval_s,
                    latest=self._get_status(),
                    tests=tests,
                    alarms=alarms,
                )
            result = self._call("flowrig_push", {"p_secret": secret, "p_payload": payload})
            self._remember("test", tests)
            self._remember("alarm", alarms)
            if batch_no == 0:
                self._note_result(result)
                if full and len(tests) < TEST_BATCH and len(alarms) < ALARM_BATCH:
                    self._full_at = now  # 전체를 다 견줬다. 남았으면 다음 주기에 이어서 한다
            done = len(rows) < SAMPLE_BATCH
            new_cursor = max(rows[-1]["rowid"] if rows else cursor, top if done else 0, cursor)
            if new_cursor != cursor:
                cursor = new_cursor
                self._storage.kv_set(cursor_key, str(cursor))
            if done:
                self._pending = 0
                return
        self._pending = self._storage.count_test_samples_after(cursor)

    def _note_result(self, result: Any) -> None:
        """올리기 응답에 실려 오는 사용량과 연결 코드(옛 판 저장소는 주지 않는다)."""
        if not isinstance(result, dict):
            return
        usage = result.get("usage")
        self._usage = usage if isinstance(usage, dict) else None
        code = result.get("code")
        if isinstance(code, str) and code and code != self.code:
            # 관리자가 저장소에서 코드를 바꿨다. 화면에 새 코드를 보여 준다
            self._targets[self._target]["code"] = code
            self._save_state()
            log.info("연결 코드가 바뀌었습니다: %s", format_code(code))

    # --- 상태·스레드 -----------------------------------------------------------

    def status(self) -> dict[str, Any]:
        cloud = self._config.cloud
        configured = bool(self._url and self._key)
        if not cloud.enabled:
            state = "off"
        elif not configured:
            state = "unconfigured"
        elif self.blocked:
            state = "sim"
        elif self.last_error is not None:
            state = "error"
        elif self.last_ok_at is None:
            state = "connecting"
        else:
            state = "ok"
        usage = None
        notice = ERROR_TEXT["sim"] if state == "sim" else None
        if self._usage and isinstance(self._usage.get("pct"), int | float):
            usage = {k: self._usage.get(k) for k in ("pct", "db_mb", "quota_mb")}
            if usage["pct"] >= USAGE_WARN_PCT:
                notice = (
                    f"인터넷 저장소가 거의 찼습니다 ({usage['pct']:.0f}%). "
                    f"관리자에게 알려 주세요. {_KEPT}"
                )
        return {
            "enabled": cloud.enabled,
            "configured": configured,
            "state": state,
            "code": format_code(self.code),
            "viewer_url": cloud.viewer_url or DEFAULT_VIEWER_URL or None,
            "device_name": cloud.device_name,
            "last_ok_at": self.last_ok_at,
            "last_error": self.last_error,
            "error_kind": self.last_error_kind,
            "pending_samples": self._pending if self.code is not None else None,
            "usage": usage,
            "notice": notice,
        }

    def poke(self) -> None:
        """설정이 바뀌었을 때 기다리지 않고 바로 한 번 올린다."""
        self._full_at = None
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
                # 실패 중에는 천천히 다시 시도한다
                slow = RETRY_ADMIN_S if self.last_error_kind in ADMIN_KINDS else RETRY_S
                interval = max(interval, slow)
            self._wake.wait(max(0.5, interval - (time.monotonic() - started)))
            self._wake.clear()
