"""저장부 (요청서 9절): SQLite, 시험 기록, CSV, 보관 정리.

이 장치에는 시계 전지(RTC)가 없어 벽시계가 앞뒤로 뛸 수 있다. 그래서

- 측정값의 순서는 벽시계(ts)가 아니라 저장 순서(rowid)로 정한다.
- 시험 안에서의 경과 시간은 samples.elapsed_s(멈추지 않는 시계로 잰 누적 초)를 쓴다.
- ts는 화면·CSV에 보여 주는 용도로만 쓴다.

주의: 이 DB에는 절대 VACUUM을 돌리지 않는다. VACUUM은 samples의 rowid를 다시 매겨
저장 순서와 외부 저장(cloud)의 이어 올리기 위치를 깨뜨린다.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from flowrig.collector import Sample
from flowrig.convert import describe_status, from_bar

log = logging.getLogger(__name__)

SCHEMA_VERSION = 4  # PRAGMA user_version. 0은 판 번호를 적기 전의 첫 구조(또는 빈 파일)

_TESTS_TABLE = """
CREATE TABLE {name} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  condition TEXT,
  note TEXT,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  status TEXT NOT NULL,
  summary_json TEXT
)"""
_ALARMS_TABLE = """
CREATE TABLE {name} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  test_id INTEGER,
  code TEXT NOT NULL, message TEXT NOT NULL,
  value REAL, threshold REAL,
  raised_at TEXT NOT NULL, cleared_at TEXT
)"""
# 첫 구조(판 번호 0)의 samples. 새 파일도 이 모양으로 만든 뒤 아래 단계로 올린다
_SAMPLES_TABLE_V1 = """
CREATE TABLE samples (
  ts TEXT NOT NULL,
  test_id INTEGER,
  p_in_bar REAL, p_out_bar REAL, dp_bar REAL,
  flow_lpm REAL, total_l REAL,
  temp_in_c REAL, temp_tank_c REAL,
  cond_us REAL,
  ma_pt1 REAL, ma_pt2 REAL, ma_ft1 REAL, ma_ct1 REAL,
  status INTEGER NOT NULL DEFAULT 0
)"""
# 3판에서 더한 열: 펌프를 연결했을 때만 값이 있다(아니면 NULL)
_PUMP_COLUMNS = (
    ("pump_on", "INTEGER"),  # 1 켜짐 확인, 0 꺼짐 확인, NULL 모름·펌프 없음
    ("pump_power_w", "REAL"),
    ("pump_current_a", "REAL"),
    ("pump_voltage_v", "REAL"),
)
_COMMON_TABLES = (
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS events ("
    "id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT)",
    # 시험을 시작(또는 이어서 기록)할 때 이미 떠 있던 경보를 그 시험에 잇는다
    "CREATE TABLE IF NOT EXISTS test_alarms ("
    "test_id INTEGER NOT NULL, alarm_id INTEGER NOT NULL, "
    "PRIMARY KEY (test_id, alarm_id)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts)",
    # 시험별 조회는 저장 순서(rowid)로 읽는다. 대기 데이터는 색인에 넣지 않아 작게 유지한다
    "DROP INDEX IF EXISTS idx_samples_test",
    "CREATE INDEX IF NOT EXISTS idx_samples_test_row ON samples(test_id) WHERE test_id IS NOT NULL",
)
_SAMPLE_COLUMNS = (
    "ts", "test_id", "p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "total_l",
    "temp_in_c", "temp_tank_c", "cond_us", "ma_pt1", "ma_pt2", "ma_ft1", "ma_ct1",
    "status", "elapsed_s", *(name for name, _ in _PUMP_COLUMNS), "extra_json",
)  # fmt: skip
_INSERT_SAMPLE = (
    f"INSERT INTO samples ({', '.join(_SAMPLE_COLUMNS)}) "
    f"VALUES ({','.join('?' * len(_SAMPLE_COLUMNS))})"
)

# tests.status 값
RUNNING = "running"
DONE = "done"
ABORTED = "aborted"
INTERRUPTED = "interrupted"  # 진행 중에 프로그램이 꺼졌다. 이어서 기록하거나 종료해야 한다

SUMMARY_FIELDS = (
    "p_in_bar",
    "p_out_bar",
    "dp_bar",
    "flow_lpm",
    "temp_in_c",
    "temp_tank_c",
    "cond_us",
)
# 그래프용 열 (series()가 돌려주는 배열들)
SERIES = (
    "p_in_bar",
    "p_out_bar",
    "dp_bar",
    "flow_lpm",
    "total_l",
    "temp_in_c",
    "temp_tank_c",
    "cond_us",
)
# 펌프를 연결했을 때만 더해 주는 열. pump_on은 구간 평균이라 0과 1 사이 값이 될 수 있다
PUMP_SERIES = ("pump_on", "pump_power_w", "pump_current_a", "pump_voltage_v")
MAX_POINTS = 1500  # 그래프 한 장에 돌려주는 점의 상한

CSV_HEADER = (
    "시각",
    "경과(초)",
    "전단 압력({p})",
    "후단 압력({p})",
    "차압({p})",
    "유량(L/min)",
    "적산 유량(L)",
    "수온-필터 입구(℃)",
    "수온-저수조(℃)",
    "전도도(µS/cm)",
    "상태",
)
_PRESSURE_COLUMNS = ("p_in_bar", "p_out_bar", "dp_bar")
# CSV 열 순서와 소수 자릿수
_CSV_COLUMNS = (
    ("p_in_bar", 3),
    ("p_out_bar", 3),
    ("dp_bar", 3),
    ("flow_lpm", 2),
    ("total_l", 2),
    ("temp_in_c", 2),
    ("temp_tank_c", 2),
    ("cond_us", 1),
)
# 펌프 상태가 기록된 시험의 CSV에만 맨 뒤에 붙는 열
_CSV_PUMP = (
    ("펌프 전원", "pump_on", 0),
    ("펌프 전력(W)", "pump_power_w", 1),
    ("펌프 전류(A)", "pump_current_a", 2),
    ("펌프 전압(V)", "pump_voltage_v", 1),
)
_BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\s]+')

READ_CHUNK = 2000  # 한 번에 읽어 오는 줄 수. 긴 조회도 이만큼씩 끊어 읽는다
DELETE_CHUNK = 5000  # 한 번에 지우는 줄 수. 지우는 사이사이에 수집이 끼어들 수 있다
DELETE_PAUSE_S = 0.01
LOW_SPACE_BYTES = 500 * 1024 * 1024  # 남은 공간이 이보다 적으면 '저장 공간 부족'
FAILURE_THRESHOLD = 3  # 쓰기가 이만큼 잇달아 실패하면 '저장 실패'로 본다
DISK_CHECK_EVERY_S = 30.0
SYNC_CHECK_MAX_BYTES = 32 * 1024 * 1024  # 이보다 큰 파일은 시작을 늦추지 않게 뒤에서 점검한다
_SQLITE_CORRUPT, _SQLITE_NOTADB = 11, 26


class StorageError(Exception):
    """잘못된 요청(이미 진행 중인 시험 등)."""


class NotFoundError(StorageError):
    """없는 시험."""


class _Damaged(sqlite3.DatabaseError):
    """무결성 점검에서 손상이 확인되었다."""


@dataclass(frozen=True)
class Test:
    __test__ = False  # pytest가 시험 클래스로 오해하지 않게 한다

    id: int
    name: str
    condition: str | None
    note: str | None
    started_at: str
    ended_at: str | None
    status: str
    summary: dict[str, Any] | None
    pump: dict[str, Any] | None = None  # 펌프와 함께 한 시험의 목표·가동 시간(controller.TestRun)


def now_iso() -> str:
    return to_iso(datetime.now().astimezone())


def to_iso(ts: datetime) -> str:
    """ISO 8601, 현지 시각 + 오프셋, 밀리초까지."""
    return ts.isoformat(timespec="milliseconds")


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def _to_test(row: sqlite3.Row) -> Test:
    summary = json.loads(row["summary_json"]) if row["summary_json"] else None
    return Test(
        row["id"],
        row["name"],
        row["condition"],
        row["note"],
        row["started_at"],
        row["ended_at"],
        row["status"],
        summary,
        json.loads(row["pump_json"]) if row["pump_json"] else None,
    )


def csv_filename(test: Test) -> str:
    """시험번호_시편명_YYYYMMDD_HHMM.csv. 파일명에 쓸 수 없는 문자는 _로 바꾼다."""
    started = datetime.fromisoformat(test.started_at)
    name = _BAD_FILENAME_CHARS.sub("_", test.name).strip("._") or "시험"
    return f"{test.id:04d}_{name}_{started:%Y%m%d_%H%M}.csv"


def is_damage_error(exc: BaseException) -> bool:
    """파일 자체가 깨졌을 때의 오류인가. 잠김·공간 부족·권한 오류는 해당하지 않는다."""
    if isinstance(exc, _Damaged):
        return True
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (_SQLITE_CORRUPT, _SQLITE_NOTADB)
    text = str(exc)
    return "malformed" in text or "not a database" in text


def _pump_cell(row: sqlite3.Row, col: str, digits: int) -> str:
    value = row[col]
    if col == "pump_on":
        return "모름" if value is None else ("켜짐" if value else "꺼짐")
    return "" if value is None else f"{value:.{digits}f}"


def _like(search: str) -> str:
    escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class Storage:
    """SQLite 저장소.

    쓰기는 연결 하나(_db, _lock)로만 하고 매번 짧게 끝낸다. 오래 걸릴 수 있는 읽기
    (그래프, CSV, 요약, 외부 저장)는 읽기 전용 연결(_rdb, _rlock)로 조금씩 끊어 읽는다.
    WAL에서는 읽는 쪽이 쓰는 쪽을 막지 않으므로, 긴 조회 중에도 수집이 밀리지 않는다.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        sync_check_max_bytes: int = SYNC_CHECK_MAX_BYTES,
        disk_usage: Callable[[Any], Any] = shutil.disk_usage,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._rlock = threading.RLock()
        self._disk_usage = disk_usage
        self._clock = clock
        self._disk: tuple[float, int | None, int | None] | None = None
        self._failures = 0
        self._last_error: str | None = None
        self._last_error_at: str | None = None
        self._closed = False
        self._check_thread: threading.Thread | None = None
        self._check_db: sqlite3.Connection | None = None
        self.integrity = "unchecked"  # unchecked | checking | ok | bad
        self.clock_suspect = False  # 시작할 때 시계가 마지막 기록보다 과거였다
        self._db: sqlite3.Connection
        self._rdb: sqlite3.Connection

        moved: str | None = None
        if self._marker.exists():
            # 지난 실행에서 손상을 확인해 두었다
            moved = self._set_aside("지난 실행에서 저장 파일 손상이 확인됨")
        try:
            self._open(sync_check_max_bytes)
        except sqlite3.DatabaseError as exc:
            self._close_connections()
            if not is_damage_error(exc):
                raise
            moved = self._set_aside(str(exc))
            try:
                self._open(sync_check_max_bytes)
            except BaseException:
                self._close_connections()
                raise
        except BaseException:
            self._close_connections()
            raise
        if moved is not None:
            self.kv_set("recovered_from", moved)
            self.add_event(
                "db_recovered",
                f"저장 파일이 손상되어 새로 만들었습니다. 이전 파일: {moved}",
            )
        # 손상된 파일을 치우고 새로 만든 적이 있으면 그 파일 이름(안내를 확인할 때까지 남는다)
        self.recovered_from: str | None = self.kv_get("recovered_from")
        self._check_clock()
        if self.integrity == "unchecked":
            self._start_background_check()

    # --- 열기·구조 올리기 --------------------------------------------------------

    @property
    def _marker(self) -> Path:
        return self.path.with_name(self.path.name + ".needs-recovery")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    def _open(self, sync_check_max_bytes: int) -> None:
        self._db = self._connect()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        size = self.path.stat().st_size if self.path.exists() else 0
        if size <= sync_check_max_bytes:
            rows = self._db.execute("PRAGMA quick_check").fetchall()
            if [r[0] for r in rows] != ["ok"]:
                raise _Damaged("; ".join(str(r[0]) for r in rows[:3]))
            self.integrity = "ok"
        else:
            self.integrity = "unchecked"
        self._migrate()
        self._rdb = self._connect()
        self._rdb.execute("PRAGMA query_only=ON")

    def _close_connections(self) -> None:
        for name in ("_db", "_rdb"):
            db = self.__dict__.pop(name, None)
            if db is not None:
                db.close()

    def _migrate(self) -> None:
        """구조를 최신 판으로 올린다. 한 거래로 묶어, 도중에 꺼져도 옛 구조 그대로 남는다."""
        db = self._db
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            log.warning(
                "저장 파일이 이 프로그램보다 새 판(%d)에서 만들어졌습니다. 그대로 씁니다.", version
            )
            return
        if version == SCHEMA_VERSION:
            return
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.execute("BEGIN IMMEDIATE")
        try:
            if "samples" not in tables:
                db.execute(_SAMPLES_TABLE_V1)
            columns = {r[1] for r in db.execute("PRAGMA table_info(samples)")}
            if "elapsed_s" not in columns:
                # 열만 더한다(줄을 다시 쓰지 않아 큰 파일에서도 바로 끝난다). 옛 줄은 NULL
                db.execute("ALTER TABLE samples ADD COLUMN elapsed_s REAL")
            # 번호가 다시 쓰이지 않게(시험을 지운 뒤 같은 번호가 또 나오지 않게) AUTOINCREMENT로
            # 바꾼다. 두 표는 작아서 통째로 옮겨도 금방 끝난다
            for name, ddl in (("tests", _TESTS_TABLE), ("alarms", _ALARMS_TABLE)):
                if name not in tables:
                    db.execute(ddl.format(name=name))
                    continue
                sql = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
                ).fetchone()[0]
                if "AUTOINCREMENT" in sql.upper():
                    continue
                db.execute(ddl.format(name=f"{name}_new"))
                db.execute(f"INSERT INTO {name}_new SELECT * FROM {name}")
                db.execute(f"DROP TABLE {name}")
                db.execute(f"ALTER TABLE {name}_new RENAME TO {name}")
            # 3판: 펌프 상태와 전력, 시험의 펌프 기록
            for name, kind in _PUMP_COLUMNS:
                if name not in columns:
                    db.execute(f"ALTER TABLE samples ADD COLUMN {name} {kind}")
            if "pump_json" not in {r[1] for r in db.execute("PRAGMA table_info(tests)")}:
                db.execute("ALTER TABLE tests ADD COLUMN pump_json TEXT")
            # 4판: 직접 입력한 센서의 값 {"수위(cm)": 111.0}. 그런 센서가 없으면 NULL
            if "extra_json" not in columns:
                db.execute("ALTER TABLE samples ADD COLUMN extra_json TEXT")
            for statement in _COMMON_TABLES:
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        if tables:
            log.info("저장 파일 구조를 %d판으로 올렸습니다", SCHEMA_VERSION)

    def _set_aside(self, reason: str) -> str:
        """깨진 파일을 지우지 않고 이름만 바꿔 보관한다. 바꾼 이름을 돌려준다."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = f"{self.path.name}.corrupt-{stamp}"
        n = 1
        while self.path.with_name(base).exists():
            n += 1
            base = f"{self.path.name}.corrupt-{stamp}-{n}"
        for ext in ("", "-wal", "-shm"):
            src = self.path.with_name(self.path.name + ext)
            if src.exists():
                os.replace(src, self.path.with_name(base + ext))
        self._marker.unlink(missing_ok=True)
        log.error(
            "저장 파일이 손상되어 %s(으)로 옮겨 두고 새 파일로 시작합니다. (%s)", base, reason
        )
        return base

    def _mark_damaged(self, reason: str) -> None:
        """실행 중에 손상을 알았다. 다음에 시작할 때 파일을 치우고 새로 만들게 표시해 둔다."""
        if self.integrity == "bad":
            return
        self.integrity = "bad"
        log.error(
            "저장 파일이 손상되었습니다: %s. 프로그램을 다시 시작하면 이 파일을 보관하고 "
            "새 파일로 시작합니다.",
            reason,
        )
        try:
            self._marker.write_text(reason, encoding="utf-8")
        except OSError:
            log.exception("손상 표시를 남기지 못했습니다")

    def _start_background_check(self) -> None:
        """큰 파일의 무결성 점검. 화면이 늦게 뜨지 않게 따로 돈다(읽기라서 쓰기를 막지 않는다)."""
        self.integrity = "checking"
        self._check_db = self._connect()
        self._check_thread = threading.Thread(
            target=self._background_check, name="flowrig-dbcheck", daemon=True
        )
        self._check_thread.start()

    def _background_check(self) -> None:
        db = self._check_db
        try:
            rows = [r[0] for r in db.execute("PRAGMA quick_check").fetchall()]
        except sqlite3.Error as exc:
            if self._closed:
                self.integrity = "unchecked"
            elif is_damage_error(exc):
                self._mark_damaged(str(exc))
            else:
                log.warning("저장 파일 점검을 마치지 못했습니다: %s", exc)
                self.integrity = "unchecked"
            return
        if rows == ["ok"]:
            self.integrity = "ok"
        else:
            self._mark_damaged("; ".join(str(r) for r in rows[:3]))

    def _check_clock(self) -> None:
        """시계 전지가 없어, 전원이 나갔다 들어오면 시계가 과거로 돌아가 있을 수 있다."""
        try:
            row = self._rdb.execute("SELECT ts FROM samples ORDER BY rowid DESC LIMIT 1").fetchone()
            if row is None:
                return
            behind = _epoch(row["ts"]) - datetime.now().timestamp()
            if behind > 0:
                self.clock_suspect = True
                log.warning("시계가 마지막 기록보다 %.0f초 과거입니다", behind)
                self.add_event("clock_suspect", f"시계가 마지막 기록({row['ts']})보다 과거입니다")
        except (sqlite3.Error, ValueError):
            log.exception("시계 확인 실패")

    def close(self) -> None:
        self._closed = True
        if self._check_thread is not None:
            if self._check_db is not None:
                self._check_db.interrupt()
            self._check_thread.join(timeout=5)
            self._check_thread = None
        if self._check_db is not None:
            self._check_db.close()
            self._check_db = None
        with self._lock, self._rlock:
            self._close_connections()

    # --- 쓰기·읽기 공통 ----------------------------------------------------------

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """쓰기 거래 하나. 실패를 세어 두어 화면에 '저장 실패'를 알릴 수 있게 한다."""
        with self._lock:
            try:
                with self._db:
                    yield self._db
            except (sqlite3.Error, OSError) as exc:
                self._failures += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._last_error_at = now_iso()
                if is_damage_error(exc):
                    self._mark_damaged(str(exc))
                raise
            else:
                self._failures = 0

    def _read(self, sql: str, args: tuple | list = ()) -> list[sqlite3.Row]:
        with self._rlock:
            return self._rdb.execute(sql, args).fetchall()

    def _read_one(self, sql: str, args: tuple | list = ()) -> sqlite3.Row | None:
        with self._rlock:
            return self._rdb.execute(sql, args).fetchone()

    # --- 상태 -----------------------------------------------------------------

    def _disk_now(self) -> tuple[int | None, int | None]:
        now = self._clock()
        if self._disk is None or now - self._disk[0] >= DISK_CHECK_EVERY_S:
            try:
                usage = self._disk_usage(self.path.parent)
                self._disk = (now, int(usage.free), int(usage.total))
            except OSError:
                self._disk = (now, None, None)
        return self._disk[1], self._disk[2]

    def health(self) -> dict[str, Any]:
        """저장 상태. 값만 읽으므로 주기마다 불러도 된다(남은 공간은 30초마다 다시 잰다)."""
        free, total = self._disk_now()
        try:
            db_bytes = self.path.stat().st_size
        except OSError:
            db_bytes = None
        failing = self._failures >= FAILURE_THRESHOLD
        return {
            "ok": not failing and self.integrity != "bad",
            "failing": failing,
            "write_failures": self._failures,  # 잇달아 실패한 횟수. 한 번 성공하면 0
            "last_error": self._last_error,
            "last_error_at": self._last_error_at,
            "free_bytes": free,
            "total_bytes": total,
            "low_space": free is not None and free < LOW_SPACE_BYTES,
            "low_space_limit_bytes": LOW_SPACE_BYTES,
            "db_bytes": db_bytes,
            "integrity": self.integrity,
            "recovered_from": self.recovered_from,
            "clock_suspect": self.clock_suspect,
        }

    def ack_recovery(self) -> None:
        """'저장 파일을 새로 만들었습니다' 안내를 확인했다. 더는 알리지 않는다."""
        with self._write() as db:
            db.execute("DELETE FROM kv WHERE key = 'recovered_from'")
        self.recovered_from = None

    # --- 측정값 ---------------------------------------------------------------

    @staticmethod
    def _sample_row(sample: Sample, test_id: int | None, elapsed_s: float | None) -> tuple:
        ch = sample.channels
        pump = sample.pump

        def ma(key: str) -> float | None:
            return ch[key].ma if key in ch else None  # 추가하지 않은 센서는 빈 값

        return (
            to_iso(sample.ts),
            test_id,
            sample.p_in_bar,
            sample.p_out_bar,
            sample.dp_bar,
            sample.flow_lpm,
            sample.total_l,
            sample.temp_in_c,
            sample.temp_tank_c,
            sample.cond_us,
            ma("PT1"),
            ma("PT2"),
            ma("FT1"),
            ma("CT1"),
            sample.status,
            elapsed_s if test_id is not None else None,
            None if pump is None or pump.on is None else int(pump.on),
            None if pump is None else pump.power_w,
            None if pump is None else pump.current_a,
            None if pump is None else pump.voltage_v,
            json.dumps(sample.extras, ensure_ascii=False) if sample.extras else None,
        )

    def insert_sample(
        self, sample: Sample, test_id: int | None, elapsed_s: float | None = None
    ) -> None:
        """한 주기의 값을 저장하고 바로 커밋한다(전원 차단 시 잃는 양을 줄인다).

        elapsed_s는 시험 안에서의 경과 초(시험 중인 값에만 적는다).
        """
        with self._write() as db:
            db.execute(_INSERT_SAMPLE, self._sample_row(sample, test_id, elapsed_s))

    def insert_samples(self, items: list[tuple[Sample, int | None, float | None]]) -> None:
        """여러 주기의 값을 준 순서대로 한 번에 저장한다(밀린 값을 다시 넣을 때)."""
        with self._write() as db:
            db.executemany(_INSERT_SAMPLE, [self._sample_row(*item) for item in items])

    def _sample_where(
        self, test_id: int | None, start: str | None, end: str | None
    ) -> tuple[list[str], list[Any]]:
        where, args = [], []
        if test_id is not None:
            where.append("test_id = ?")
            args.append(test_id)
        if start is not None:
            where.append("ts >= ?")
            args.append(start)
        if end is not None:
            where.append("ts <= ?")
            args.append(end)
        return where, args

    def iter_samples(
        self,
        test_id: int | None = None,
        start: str | None = None,
        end: str | None = None,
        chunk: int = READ_CHUNK,
    ) -> Iterator[sqlite3.Row]:
        """조건에 맞는 측정값을 차례로 돌려준다. 각 줄의 seq는 저장 순서 번호(rowid)다.

        시험을 지정하면 저장 순서대로(시계가 뛰어도 뒤섞이지 않는다), 아니면 시각 순으로
        준다. chunk줄씩 끊어 읽으므로 아무리 길어도 메모리와 잠금을 오래 잡지 않는다.
        """
        where, args = self._sample_where(test_id, start, end)
        by_row = test_id is not None
        last_ts, last_row = "", 0
        while True:
            if by_row:
                key_where, key_args, order = ["rowid > ?"], [last_row], "rowid"
            else:
                key_where = ["ts >= ?", "(ts, rowid) > (?, ?)"]
                key_args, order = [last_ts, last_ts, last_row], "ts, rowid"
            rows = self._read(
                "SELECT rowid AS seq, * FROM samples WHERE "
                + " AND ".join(where + key_where)
                + f" ORDER BY {order} LIMIT ?",
                [*args, *key_args, chunk],
            )
            yield from rows
            if len(rows) < chunk:
                return
            last_ts, last_row = rows[-1]["ts"], rows[-1]["seq"]

    def series(
        self,
        test_id: int | None = None,
        start: str | None = None,
        end: str | None = None,
        step: float | None = None,
        max_points: int = MAX_POINTS,
        pump: bool = False,
    ) -> dict[str, Any]:
        """그래프용 열 단위 배열. 점이 max_points보다 많으면 step초 구간으로 추린다.

        구간 값은 평균, 적산(total_l)은 구간의 마지막 값, status는 구간 안 값들의 비트 OR.
        시험을 지정하면 가로축은 경과 시간이다: elapsed_s에 경과 초를, t에는
        (시험 시작 시각 + 경과 초)를 준다. 시계가 뛰어도 t가 뒤로 가지 않는다.
        시험을 지정하지 않으면 t는 기록된 시각(유닉스 초)이고 elapsed_s는 None이다.
        읽으면서 바로 접으므로 기간이 아무리 길어도 메모리는 일정하다.
        pump를 주면 펌프 열(PUMP_SERIES)도 함께 준다.
        """
        keys = (*SERIES, *PUMP_SERIES) if pump else SERIES
        out: dict[str, Any] = {
            "step": None,
            "t": [],
            "elapsed_s": None,
            "status": [],
            **{k: [] for k in keys},
        }
        where, args = self._sample_where(test_id, start, end)
        sql_where = (" WHERE " + " AND ".join(where)) if where else ""
        origin = 0.0
        if test_id is not None:
            origin = _epoch(self.get_test(test_id).started_at)
            out["elapsed_s"] = []

            def x_of(row: sqlite3.Row) -> float:
                if row["elapsed_s"] is not None:
                    return row["elapsed_s"]
                return max(0.0, _epoch(row["ts"]) - origin)  # 옛 기록: 시각으로 대신한다

            order = "rowid"
        else:

            def x_of(row: sqlite3.Row) -> float:
                return _epoch(row["ts"])

            order = "ts"
        count = self._read_one(f"SELECT COUNT(*) FROM samples{sql_where}", args)[0]
        if not count:
            return out
        first = self._read_one(
            f"SELECT ts, elapsed_s FROM samples{sql_where} ORDER BY {order} LIMIT 1", args
        )
        last = self._read_one(
            f"SELECT ts, elapsed_s FROM samples{sql_where} ORDER BY {order} DESC LIMIT 1", args
        )
        span = max(0.0, x_of(last) - x_of(first))
        if step is not None and step <= 0:
            step = None
        if step is None and count > max_points:
            step = math.ceil(span / max_points) or 1
        elif step is not None and span / step > max_points:
            step = math.ceil(span / max_points)  # 너무 촘촘한 요청은 상한에 맞춘다
        rows = self.iter_samples(test_id, start, end)
        prev_x = -math.inf

        def emit(x: float, status: int, values: dict[str, Any]) -> None:
            if test_id is not None:
                out["elapsed_s"].append(round(x, 3))
            out["t"].append(round(origin + x, 3))
            out["status"].append(status)
            for k in keys:
                out[k].append(values[k])

        if step is None:
            for row in rows:
                prev_x = x = max(x_of(row), prev_x)
                emit(x, row["status"], row)
            return out
        out["step"] = step
        bucket: int | None = None
        status = 0
        sums = dict.fromkeys(keys, 0.0)
        counts = dict.fromkeys(keys, 0)
        lasts: dict[str, Any] = dict.fromkeys(keys)

        def flush() -> None:
            values = {
                k: None if not counts[k] else lasts[k] if k == "total_l" else sums[k] / counts[k]
                for k in keys
            }
            emit(bucket * step, status, values)

        for row in rows:
            prev_x = x = max(x_of(row), prev_x)
            b = math.floor(x / step)
            if bucket is not None and b != bucket:
                flush()
                status = 0
                sums = dict.fromkeys(keys, 0.0)
                counts = dict.fromkeys(keys, 0)
            bucket = b
            status |= row["status"]
            for k in keys:
                value = row[k]
                if value is not None:
                    sums[k] += value
                    counts[k] += 1
                    lasts[k] = value
        if bucket is not None:
            flush()
        return out

    def _delete_rows(self, rowids: list[int], only_idle: bool) -> int:
        extra = " AND test_id IS NULL" if only_idle else ""
        with self._write() as db:
            cur = db.executemany(
                f"DELETE FROM samples WHERE rowid = ?{extra}", [(r,) for r in rowids]
            )
        return cur.rowcount

    def purge_idle(
        self,
        idle_days: int,
        now: datetime | None = None,
        chunk: int = DELETE_CHUNK,
        pause_s: float = DELETE_PAUSE_S,
    ) -> int:
        """보관 기간이 지난 대기 데이터(test_id가 NULL)를 지운다. 시험 데이터는 지우지 않는다.

        지울 줄은 읽기 연결로 찾고 chunk줄씩 나눠 지우므로, 많이 밀려 있어도 수집을 막지 않는다.
        """
        now = now or datetime.now().astimezone()
        cutoff = to_iso(now - timedelta(days=idle_days))
        removed, last_ts, last_row = 0, "", 0
        while True:
            rows = self._read(
                "SELECT rowid, ts FROM samples WHERE test_id IS NULL AND ts < ? "
                "AND ts >= ? AND (ts, rowid) > (?, ?) ORDER BY ts, rowid LIMIT ?",
                (cutoff, last_ts, last_ts, last_row, chunk),
            )
            if rows:
                removed += self._delete_rows([r["rowid"] for r in rows], only_idle=True)
                last_ts, last_row = rows[-1]["ts"], rows[-1]["rowid"]
            if len(rows) < chunk:
                return removed
            time.sleep(pause_s)

    # --- 시험 -----------------------------------------------------------------

    def get_test(self, test_id: int) -> Test:
        with self._lock:
            row = self._db.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"시험 {test_id}번이 없습니다")
        return _to_test(row)

    def list_tests(self, search: str | None = None, limit: int = 50, offset: int = 0) -> list[Test]:
        """시험 목록(최신순). search는 시편명의 일부."""
        sql, args = "SELECT * FROM tests", []
        if search:
            sql += " WHERE name LIKE ? ESCAPE '\\'"
            args.append(_like(search))
        rows = self._read(sql + " ORDER BY id DESC LIMIT ? OFFSET ?", [*args, limit, offset])
        return [_to_test(r) for r in rows]

    def count_tests(self, search: str | None = None) -> int:
        sql, args = "SELECT COUNT(*) FROM tests", []
        if search:
            sql += " WHERE name LIKE ? ESCAPE '\\'"
            args.append(_like(search))
        return self._read_one(sql, args)[0]

    def open_test(self) -> Test | None:
        """진행 중이거나 중단된(아직 정리되지 않은) 시험. 동시에 하나뿐이다."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM tests WHERE status IN (?, ?) ORDER BY id DESC LIMIT 1",
                (RUNNING, INTERRUPTED),
            ).fetchone()
        return _to_test(row) if row else None

    def _link_open_alarms(self, db: sqlite3.Connection, test_id: int) -> None:
        """지금 떠 있는 경보를 이 시험의 경보 내역에 잇는다."""
        db.execute(
            "INSERT OR IGNORE INTO test_alarms (test_id, alarm_id) "
            "SELECT ?, id FROM alarms WHERE cleared_at IS NULL "
            "AND (test_id IS NULL OR test_id != ?)",
            (test_id, test_id),
        )

    def start_test(self, name: str, condition: str | None = None, note: str | None = None) -> Test:
        name = (name or "").strip()
        if not name:
            raise StorageError("시편명을 입력해야 합니다")
        with self._write() as db:
            current = self.open_test()
            if current is not None:
                state = "진행 중" if current.status == RUNNING else "중단된 채 남아 있"
                raise StorageError(f"시험 {current.id}번({current.name})이 {state}습니다")
            cur = db.execute(
                "INSERT INTO tests (name, condition, note, started_at, status) VALUES (?,?,?,?,?)",
                (name, condition or None, note or None, now_iso(), RUNNING),
            )
            test_id = cur.lastrowid
            self._link_open_alarms(db, test_id)
            self._event("test_start", f"시험 {test_id}번 시작: {name}")
        return self.get_test(test_id)

    def update_test(self, test_id: int, name: str | None = None, note: str | None = None) -> Test:
        """시편명·메모 수정. None인 항목은 그대로 둔다."""
        self.get_test(test_id)
        with self._write() as db:
            if name is not None:
                if not name.strip():
                    raise StorageError("시편명을 비울 수 없습니다")
                db.execute("UPDATE tests SET name = ? WHERE id = ?", (name.strip(), test_id))
            if note is not None:
                db.execute("UPDATE tests SET note = ? WHERE id = ?", (note or None, test_id))
        return self.get_test(test_id)

    def _last_sample(self, test_id: int) -> sqlite3.Row | None:
        """시험의 마지막(가장 나중에 저장된) 측정값."""
        return self._read_one(
            "SELECT ts, total_l, elapsed_s FROM samples WHERE test_id = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (test_id,),
        )

    def test_elapsed_s(self, test_id: int) -> float:
        """시험에 지금까지 기록된 경과 초(마지막 측정값 기준). 기록이 없으면 0."""
        last = self._last_sample(test_id)
        if last is None:
            return 0.0
        if last["elapsed_s"] is not None:
            return last["elapsed_s"]
        # 경과 초를 적기 전의 옛 기록: 시각으로 대신한다
        started = _epoch(self.get_test(test_id).started_at)
        return max(0.0, _epoch(last["ts"]) - started)

    def summarize(self, test_id: int) -> dict[str, Any]:
        """시험 구간의 평균·최대·최소·적산·시험 시간."""
        aggregates = ", ".join(
            f"AVG({f}) AS {f}_avg, MIN({f}) AS {f}_min, MAX({f}) AS {f}_max" for f in SUMMARY_FIELDS
        )
        row = self._read_one(
            f"SELECT COUNT(*) AS n, {aggregates} FROM samples WHERE test_id = ?", (test_id,)
        )
        last = self._last_sample(test_id)
        summary: dict[str, Any] = {
            "samples": row["n"],
            "total_l": last["total_l"] if last else None,
            # 시험 시간은 벽시계가 아니라 기록된 경과 초다(시계가 뛰어도, 꺼져 있던 시간이
            # 있어도 실제로 기록한 시간만 센다)
            "duration_s": round(self.test_elapsed_s(test_id), 1),
        }
        for f in SUMMARY_FIELDS:
            summary[f] = {k: row[f"{f}_{k}"] for k in ("avg", "min", "max")}
        if extras := self._extra_stats(test_id):
            summary["extras"] = extras
        return summary

    def _extra_stats(self, test_id: int) -> list[dict[str, Any]]:
        """직접 입력한 센서마다 이름과 평균·최소·최대. 처음 기록된 차례로 준다."""
        rows = self._read(
            "SELECT j.key AS label, AVG(j.value) AS avg, MIN(j.value) AS min, MAX(j.value) AS max "
            "FROM samples AS s, json_each(s.extra_json) AS j "
            "WHERE s.test_id = ? AND s.extra_json IS NOT NULL "
            "GROUP BY j.key ORDER BY MIN(s.rowid), MIN(j.id)",
            (test_id,),
        )
        return [dict(r) for r in rows]

    def stop_test(
        self, test_id: int, status: str = DONE, extra: dict[str, Any] | None = None
    ) -> Test:
        """시험을 끝내고 요약을 계산해 저장한다. extra는 요약에 함께 적을 항목."""
        if status not in (DONE, ABORTED):
            raise ValueError(status)
        test = self.get_test(test_id)
        if test.status not in (RUNNING, INTERRUPTED):
            raise StorageError(f"시험 {test_id}번은 이미 끝났습니다")
        try:
            # 긴 시험의 요약은 시간이 걸린다. 읽기 연결로 계산해 그동안 수집을 막지 않는다
            summary = self.summarize(test_id)
            last = self._last_sample(test_id)
        except sqlite3.DatabaseError:
            # 파일이 깨져 요약을 못 내도 시험은 닫는다(안 닫히면 새 시험을 시작할 수 없다)
            log.exception("시험 %d번의 요약을 계산하지 못했습니다", test_id)
            summary, last = {"samples": None, "summary_failed": True}, None
        summary.update(extra or {})
        if test.status == INTERRUPTED:
            # 꺼져 있던 동안은 시험 시간이 아니다: 마지막 측정 시각을 종료 시각으로 한다
            ended_at = last["ts"] if last else test.started_at
        else:
            ended_at = now_iso()
        with self._write() as db:
            cur = db.execute(
                "UPDATE tests SET status = ?, ended_at = ?, summary_json = ? "
                "WHERE id = ? AND status IN (?, ?)",
                (
                    status,
                    ended_at,
                    json.dumps(summary, ensure_ascii=False),
                    test_id,
                    RUNNING,
                    INTERRUPTED,
                ),
            )
            if not cur.rowcount:
                raise StorageError(f"시험 {test_id}번은 이미 끝났습니다")
            # 화면의 「바뀐 내역」에 그대로 보이므로 상태 값(영문)을 쓰지 않는다
            how = " (직접 중단)" if status == ABORTED else ""
            self._event("test_stop", f"시험 {test_id}번 종료{how}")
        return self.get_test(test_id)

    def set_test_pump(self, test_id: int, data: dict[str, Any]) -> None:
        """시험의 펌프 기록(목표, 가동 시간, 쓴 전력량)을 저장한다. 다시 시작해도 이어진다.

        이미 끝난 시험이면 요약에 든 펌프 기록도 함께 고쳐 둘이 어긋나지 않게 한다.
        """
        text = json.dumps(data, ensure_ascii=False)
        with self._write() as db:
            db.execute("UPDATE tests SET pump_json = ? WHERE id = ?", (text, test_id))
            row = db.execute("SELECT summary_json FROM tests WHERE id = ?", (test_id,)).fetchone()
            if row is not None and row["summary_json"]:
                summary = {**json.loads(row["summary_json"]), "pump": data}
                db.execute(
                    "UPDATE tests SET summary_json = ? WHERE id = ?",
                    (json.dumps(summary, ensure_ascii=False), test_id),
                )

    def mark_interrupted(self) -> Test | None:
        """프로그램 시작 시 부른다. running으로 남은 시험을 '중단됨'으로 바꾸고 돌려준다."""
        with self._write() as db:
            cur = db.execute("UPDATE tests SET status = ? WHERE status = ?", (INTERRUPTED, RUNNING))
            if cur.rowcount:
                self._event("test_interrupted", "진행 중이던 시험이 중단된 채 발견됨")
        test = self.open_test()
        return test if test and test.status == INTERRUPTED else None

    def resume_test(self, test_id: int) -> tuple[Test, float]:
        """중단된 시험을 이어서 기록한다. (시험, 이어 갈 적산 유량)을 돌려준다.

        이어 갈 경과 초는 test_elapsed_s()로 얻는다.
        """
        last = self._last_sample(test_id)
        with self._write() as db:
            test = self.get_test(test_id)
            if test.status != INTERRUPTED:
                raise StorageError(f"시험 {test_id}번은 중단된 시험이 아닙니다")
            db.execute("UPDATE tests SET status = ? WHERE id = ?", (RUNNING, test_id))
            self._link_open_alarms(db, test_id)
            self._event("test_resume", f"시험 {test_id}번 이어서 기록")
        return self.get_test(test_id), (last["total_l"] if last and last["total_l"] else 0.0)

    def delete_test(
        self, test_id: int, chunk: int = DELETE_CHUNK, pause_s: float = DELETE_PAUSE_S
    ) -> Test:
        """끝난 시험을 측정값·경보 내역과 함께 지운다. 지운 시험을 돌려준다.

        진행 중이거나 중단된 채 남은 시험은 지울 수 없다(먼저 끝내야 한다).
        측정값은 나눠 지워 수집을 막지 않는다. 파일 크기는 줄지 않고 빈자리가 다시 쓰인다.
        """
        test = self.get_test(test_id)
        if test.status in (RUNNING, INTERRUPTED):
            raise StorageError(
                f"시험 {test_id}번은 아직 끝나지 않았습니다. 먼저 종료한 뒤 지울 수 있습니다"
            )
        # 표의 맨 끝 줄은 지우지 않는다: 끝 줄을 지우면 그 번호(rowid)가 다시 쓰여
        # 외부 저장의 이어 올리기 위치가 어긋난다. 남은 한 줄은 대기 데이터로 돌린다
        top = self._read_one("SELECT MAX(rowid) FROM samples")[0] or 0
        last_row = 0
        while True:
            rows = self._read(
                "SELECT rowid FROM samples WHERE test_id = ? AND rowid > ? AND rowid < ? "
                "ORDER BY rowid LIMIT ?",
                (test_id, last_row, top, chunk),
            )
            if rows:
                self._delete_rows([r["rowid"] for r in rows], only_idle=False)
                last_row = rows[-1]["rowid"]
            if len(rows) < chunk:
                break
            time.sleep(pause_s)
        with self._write() as db:
            db.execute("UPDATE samples SET test_id = NULL WHERE test_id = ?", (test_id,))
            db.execute("DELETE FROM test_alarms WHERE test_id = ?", (test_id,))
            # 다른 시험의 내역에도 이어져 있는 경보는 남긴다(어느 시험의 것도 아닌 경보가 된다)
            db.execute(
                "UPDATE alarms SET test_id = NULL WHERE test_id = ? "
                "AND id IN (SELECT alarm_id FROM test_alarms)",
                (test_id,),
            )
            db.execute("DELETE FROM alarms WHERE test_id = ?", (test_id,))
            db.execute("DELETE FROM tests WHERE id = ?", (test_id,))
            self._event("test_delete", f"시험 {test_id}번 삭제: {test.name}")
        return test

    # --- 기록(events) -----------------------------------------------------------

    def _event(self, kind: str, detail: str | None) -> None:
        self._db.execute(
            "INSERT INTO events (ts, kind, detail) VALUES (?,?,?)", (now_iso(), kind, detail)
        )

    def add_event(self, kind: str, detail: str | None = None) -> None:
        with self._write():
            self._event(kind, detail)

    def list_events(self, limit: int = 100) -> list[sqlite3.Row]:
        return self._read("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

    # --- CSV ------------------------------------------------------------------

    def iter_csv(self, test_id: int, pressure_unit: str = "bar") -> Iterator[str]:
        """시험 한 건의 CSV를 조각조각 돌려준다(BOM 제외). 첫 조각은 제목 줄이다.

        압력 열은 pressure_unit(표시 단위)로 적는다. 줄 순서는 저장 순서이고, 경과(초)는
        기록된 경과 초다. 긴 시험도 메모리에 통째로 올리지 않는다.
        """
        p_label = {"kgf/cm2": "kgf/cm²"}.get(pressure_unit, pressure_unit)
        p_digits = 1 if pressure_unit == "kPa" else 3
        test = self.get_test(test_id)
        started = datetime.fromisoformat(test.started_at)
        # 전도도를 재지 않은 시험이면 그 열을 통째로 뺀다
        has_cond = self._read_one(
            "SELECT 1 FROM samples WHERE test_id = ? AND cond_us IS NOT NULL LIMIT 1",
            (test_id,),
        )
        columns = [c for c in _CSV_COLUMNS if has_cond or c[0] != "cond_us"]
        # 펌프를 연결하지 않은 시험이면 펌프 열도 없다
        has_pump = self._read_one(
            "SELECT 1 FROM samples WHERE test_id = ? AND (pump_on IS NOT NULL "
            "OR pump_power_w IS NOT NULL) LIMIT 1",
            (test_id,),
        )
        pump_columns = _CSV_PUMP if has_pump else ()
        extras = [r["label"] for r in self._extra_stats(test_id)]  # 직접 입력한 센서는 맨 뒤에
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\r\n")

        def take() -> str:
            text = out.getvalue()
            out.seek(0)
            out.truncate()
            return text

        header = [t.format(p=p_label) for t in CSV_HEADER if has_cond or not t.startswith("전도도")]
        titles = ("'" + t if t.startswith(("=", "+", "-", "@")) else t for t in extras)
        writer.writerow([*header, *(title for title, _, _ in pump_columns), *titles])
        yield take()
        pending = 0
        for row in self.iter_samples(test_id=test_id):
            ts = datetime.fromisoformat(row["ts"])
            values = []
            for col, digits in columns:
                value = row[col]
                if value is None:
                    values.append("")
                elif col in _PRESSURE_COLUMNS:
                    values.append(f"{from_bar(value, pressure_unit):.{p_digits}f}")
                else:
                    values.append(f"{value:.{digits}f}")
            elapsed = row["elapsed_s"]
            if elapsed is None:  # 옛 기록
                elapsed = (ts - started).total_seconds()
            more = json.loads(row["extra_json"]) if extras and row["extra_json"] else {}
            writer.writerow(
                [
                    f"{ts:%Y-%m-%d %H:%M:%S}",
                    max(0, round(elapsed)),
                    *values,
                    describe_status(row["status"]),
                    *(_pump_cell(row, col, digits) for _, col, digits in pump_columns),
                    *("" if more.get(k) is None else f"{more[k]:.3f}" for k in extras),
                ]
            )
            pending += 1
            if pending >= READ_CHUNK:
                pending = 0
                yield take()
        if pending:
            yield take()

    def iter_csv_bytes(self, test_id: int, pressure_unit: str = "bar") -> Iterator[bytes]:
        """UTF-8 BOM으로 시작하는 CSV 조각들(내려받기를 흘려보낼 때 쓴다)."""
        first = True
        for text in self.iter_csv(test_id, pressure_unit):
            yield text.encode("utf-8-sig" if first else "utf-8")
            first = False

    def csv_text(self, test_id: int, pressure_unit: str = "bar") -> str:
        """시험 한 건의 CSV 내용(BOM 제외)."""
        return "".join(self.iter_csv(test_id, pressure_unit))

    def csv_bytes(self, test_id: int, pressure_unit: str = "bar") -> bytes:
        """UTF-8 BOM을 붙인 CSV (엑셀에서 한글이 깨지지 않는다)."""
        return b"".join(self.iter_csv_bytes(test_id, pressure_unit))

    def export_csv(self, test_id: int, directory: str | Path, pressure_unit: str = "bar") -> Path:
        """지정한 폴더(USB 등)에 CSV를 저장하고 경로를 돌려준다."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / csv_filename(self.get_test(test_id))
        partial = path.with_name(path.name + ".part")  # 다 쓴 뒤에 제 이름으로 바꾼다
        try:
            with open(partial, "wb") as f:
                for piece in self.iter_csv_bytes(test_id, pressure_unit):
                    f.write(piece)
                f.flush()
                os.fsync(f.fileno())  # 저장 직후 USB를 뽑아도 내용이 남게 한다
            os.replace(partial, path)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return path

    # --- 외부 저장용 ------------------------------------------------------------

    def kv_get(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def max_sample_rowid(self) -> int:
        """가장 마지막에 저장된 측정값의 rowid(없으면 0). 외부 저장이 대기 구간을 건너뛸 때 쓴다."""
        row = self._read_one("SELECT MAX(rowid) FROM samples")
        return int(row[0] or 0) if row else 0

    def test_samples_after(self, rowid: int, limit: int) -> list[dict[str, Any]]:
        """rowid보다 뒤에 저장된 시험 중 측정값(오래된 것부터)."""
        rows = self._read(
            "SELECT rowid, * FROM samples WHERE rowid > ? AND test_id IS NOT NULL "
            "ORDER BY rowid LIMIT ?",
            (rowid, limit),
        )
        return [dict(r) for r in rows]

    def count_test_samples_after(self, rowid: int) -> int:
        return self._read_one(
            "SELECT COUNT(*) FROM samples WHERE rowid > ? AND test_id IS NOT NULL", (rowid,)
        )[0]

    def cloud_tests(self) -> list[dict[str, Any]]:
        out = []
        for r in self._read("SELECT * FROM tests ORDER BY id"):
            item = dict(r)
            raw = item.pop("summary_json")
            item["summary"] = json.loads(raw) if raw else None
            out.append(item)
        return out

    # --- 경보 -----------------------------------------------------------------

    def raise_alarm(
        self,
        code: str,
        message: str,
        value: float | None,
        threshold: float | None,
        test_id: int | None,
    ) -> int:
        with self._write() as db:
            cur = db.execute(
                "INSERT INTO alarms (test_id, code, message, value, threshold, raised_at) "
                "VALUES (?,?,?,?,?,?)",
                (test_id, code, message, value, threshold, now_iso()),
            )
        return cur.lastrowid

    def clear_alarm(self, alarm_id: int) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE alarms SET cleared_at = ? WHERE id = ? AND cleared_at IS NULL",
                (now_iso(), alarm_id),
            )

    def close_open_alarms(self) -> int:
        """프로그램 시작 시 부른다. 지난 실행에서 해제 기록 없이 남은 경보를 닫는다."""
        with self._write() as db:
            cur = db.execute(
                "UPDATE alarms SET cleared_at = ? WHERE cleared_at IS NULL", (now_iso(),)
            )
        return cur.rowcount

    @staticmethod
    def _alarm_where(active: bool | None, test_id: int | None) -> tuple[str, list[Any]]:
        where, args = [], []
        if active is True:
            where.append("cleared_at IS NULL")
        elif active is False:
            where.append("cleared_at IS NOT NULL")
        if test_id is not None:
            where.append("test_id = ?")
            args.append(test_id)
        return (" WHERE " + " AND ".join(where)) if where else "", args

    def list_alarms(
        self,
        active: bool | None = None,
        test_id: int | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """전체 경보 이력(최신순). active=True이면 해제되지 않은 것만.

        test_id를 주면 그 시험 중에 '발생한' 경보만 준다. 시험 시작 전부터 떠 있던 것까지
        보려면 list_test_alarms()를 쓴다.
        """
        where, args = self._alarm_where(active, test_id)
        rows = self._read(
            f"SELECT * FROM alarms{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        )
        return [dict(r) for r in rows]

    def count_alarms(self, active: bool | None = None, test_id: int | None = None) -> int:
        where, args = self._alarm_where(active, test_id)
        return self._read_one(f"SELECT COUNT(*) FROM alarms{where}", args)[0]

    def list_test_alarms(self, test_id: int, limit: int = 200) -> list[dict[str, Any]]:
        """시험 한 건의 경보 내역(최신순).

        시험 중에 발생한 경보와, 시험을 시작(또는 이어서 기록)할 때 이미 떠 있던 경보를
        함께 준다. 뒤의 것은 active_at_start가 True다.
        """
        rows = self._read(
            "SELECT a.*, (l.alarm_id IS NOT NULL) AS active_at_start FROM alarms a "
            "LEFT JOIN test_alarms l ON l.alarm_id = a.id AND l.test_id = ? "
            "WHERE a.test_id = ? OR l.alarm_id IS NOT NULL ORDER BY a.id DESC LIMIT ?",
            (test_id, test_id, limit),
        )
        return [{**dict(r), "active_at_start": bool(r["active_at_start"])} for r in rows]
