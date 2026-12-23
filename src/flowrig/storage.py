"""저장부 (요청서 9절): SQLite, 시험 기록, CSV, 보관 정리."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from flowrig.collector import Sample
from flowrig.convert import describe_status, from_bar

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tests (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  condition TEXT,
  note TEXT,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  status TEXT NOT NULL,
  summary_json TEXT
);
CREATE TABLE IF NOT EXISTS samples (
  ts TEXT NOT NULL,
  test_id INTEGER,
  p_in_bar REAL, p_out_bar REAL, dp_bar REAL,
  flow_lpm REAL, total_l REAL,
  temp_in_c REAL, temp_tank_c REAL,
  cond_us REAL,
  ma_pt1 REAL, ma_pt2 REAL, ma_ft1 REAL, ma_ct1 REAL,
  status INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS idx_samples_test ON samples(test_id, ts);
CREATE TABLE IF NOT EXISTS alarms (
  id INTEGER PRIMARY KEY,
  test_id INTEGER,
  code TEXT NOT NULL, message TEXT NOT NULL,
  value REAL, threshold REAL,
  raised_at TEXT NOT NULL, cleared_at TEXT
);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT
);
"""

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
_BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\s]+')


class StorageError(Exception):
    """잘못된 요청(이미 진행 중인 시험 등)."""


class NotFoundError(StorageError):
    """없는 시험."""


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


def now_iso() -> str:
    return to_iso(datetime.now().astimezone())


def to_iso(ts: datetime) -> str:
    """ISO 8601, 현지 시각 + 오프셋, 밀리초까지."""
    return ts.isoformat(timespec="milliseconds")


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
    )


def csv_filename(test: Test) -> str:
    """시험번호_시편명_YYYYMMDD_HHMM.csv. 파일명에 쓸 수 없는 문자는 _로 바꾼다."""
    started = datetime.fromisoformat(test.started_at)
    name = _BAD_FILENAME_CHARS.sub("_", test.name).strip("._") or "시험"
    return f"{test.id:04d}_{name}_{started:%Y%m%d_%H%M}.csv"


class Storage:
    """SQLite 저장소. 수집 스레드와 API 스레드가 함께 쓰므로 잠금으로 보호한다."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- 측정값 ---------------------------------------------------------------

    def insert_sample(self, sample: Sample, test_id: int | None) -> None:
        """한 주기의 값을 저장하고 바로 커밋한다(전원 차단 시 잃는 양을 줄인다)."""
        ch = sample.channels
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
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
                    ch["PT1"].ma,
                    ch["PT2"].ma,
                    ch["FT1"].ma,
                    ch["CT1"].ma if "CT1" in ch else None,
                    sample.status,
                ),
            )

    def iter_samples(
        self,
        test_id: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> Iterator[sqlite3.Row]:
        """조건에 맞는 측정값을 시각 순으로 돌려준다."""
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
        sql = "SELECT * FROM samples"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY ts", args).fetchall()
        return iter(rows)

    def purge_idle(self, idle_days: int, now: datetime | None = None) -> int:
        """보관 기간이 지난 대기 데이터(test_id가 NULL)를 지운다. 시험 데이터는 지우지 않는다."""
        now = now or datetime.now().astimezone()
        cutoff = to_iso(now - timedelta(days=idle_days))
        with self._lock, self._db:
            cur = self._db.execute(
                "DELETE FROM samples WHERE test_id IS NULL AND ts < ?", (cutoff,)
            )
        return cur.rowcount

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
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " WHERE name LIKE ? ESCAPE '\\'"
            args.append(f"%{escaped}%")
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        with self._lock:
            rows = self._db.execute(sql, [*args, limit, offset]).fetchall()
        return [_to_test(r) for r in rows]

    def count_tests(self, search: str | None = None) -> int:
        sql, args = "SELECT COUNT(*) FROM tests", []
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " WHERE name LIKE ? ESCAPE '\\'"
            args.append(f"%{escaped}%")
        with self._lock:
            return self._db.execute(sql, args).fetchone()[0]

    def open_test(self) -> Test | None:
        """진행 중이거나 중단된(아직 정리되지 않은) 시험. 동시에 하나뿐이다."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM tests WHERE status IN (?, ?) ORDER BY id DESC LIMIT 1",
                (RUNNING, INTERRUPTED),
            ).fetchone()
        return _to_test(row) if row else None

    def start_test(self, name: str, condition: str | None = None, note: str | None = None) -> Test:
        name = (name or "").strip()
        if not name:
            raise StorageError("시편명을 입력해야 합니다")
        with self._lock, self._db:
            current = self.open_test()
            if current is not None:
                state = "진행 중" if current.status == RUNNING else "중단된 채 남아 있"
                raise StorageError(f"시험 {current.id}번({current.name})이 {state}습니다")
            cur = self._db.execute(
                "INSERT INTO tests (name, condition, note, started_at, status) VALUES (?,?,?,?,?)",
                (name, condition or None, note or None, now_iso(), RUNNING),
            )
            test_id = cur.lastrowid
            self._event("test_start", f"시험 {test_id}번 시작: {name}")
        return self.get_test(test_id)

    def update_test(self, test_id: int, name: str | None = None, note: str | None = None) -> Test:
        """시편명·메모 수정. None인 항목은 그대로 둔다."""
        self.get_test(test_id)
        with self._lock, self._db:
            if name is not None:
                if not name.strip():
                    raise StorageError("시편명을 비울 수 없습니다")
                self._db.execute("UPDATE tests SET name = ? WHERE id = ?", (name.strip(), test_id))
            if note is not None:
                self._db.execute("UPDATE tests SET note = ? WHERE id = ?", (note or None, test_id))
        return self.get_test(test_id)

    def summarize(self, test_id: int) -> dict[str, Any]:
        """시험 구간의 평균·최대·최소·적산."""
        aggregates = ", ".join(
            f"AVG({f}) AS {f}_avg, MIN({f}) AS {f}_min, MAX({f}) AS {f}_max" for f in SUMMARY_FIELDS
        )
        with self._lock:
            row = self._db.execute(
                f"SELECT COUNT(*) AS n, MIN(ts) AS first_ts, MAX(ts) AS last_ts, {aggregates} "
                "FROM samples WHERE test_id = ?",
                (test_id,),
            ).fetchone()
            last = self._db.execute(
                "SELECT total_l FROM samples WHERE test_id = ? ORDER BY ts DESC LIMIT 1",
                (test_id,),
            ).fetchone()
        summary: dict[str, Any] = {
            "samples": row["n"],
            "total_l": last["total_l"] if last else None,
        }
        for f in SUMMARY_FIELDS:
            summary[f] = {k: row[f"{f}_{k}"] for k in ("avg", "min", "max")}
        return summary

    def stop_test(self, test_id: int, status: str = DONE) -> Test:
        """시험을 끝내고 요약을 계산해 저장한다."""
        if status not in (DONE, ABORTED):
            raise ValueError(status)
        with self._lock, self._db:
            test = self.get_test(test_id)
            if test.status not in (RUNNING, INTERRUPTED):
                raise StorageError(f"시험 {test_id}번은 이미 끝났습니다")
            summary = self.summarize(test_id)
            if test.status == INTERRUPTED:
                # 꺼져 있던 동안은 시험 시간이 아니다: 마지막 측정 시각을 종료 시각으로 한다
                last = self._db.execute(
                    "SELECT MAX(ts) FROM samples WHERE test_id = ?", (test_id,)
                ).fetchone()[0]
                ended_at = last or test.started_at
            else:
                ended_at = now_iso()
            started = datetime.fromisoformat(test.started_at)
            summary["duration_s"] = round(
                (datetime.fromisoformat(ended_at) - started).total_seconds(), 1
            )
            self._db.execute(
                "UPDATE tests SET status = ?, ended_at = ?, summary_json = ? WHERE id = ?",
                (status, ended_at, json.dumps(summary, ensure_ascii=False), test_id),
            )
            self._event("test_stop", f"시험 {test_id}번 종료({status})")
        return self.get_test(test_id)

    def mark_interrupted(self) -> Test | None:
        """프로그램 시작 시 부른다. running으로 남은 시험을 '중단됨'으로 바꾸고 돌려준다."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE tests SET status = ? WHERE status = ?", (INTERRUPTED, RUNNING)
            )
            if cur.rowcount:
                self._event("test_interrupted", "진행 중이던 시험이 중단된 채 발견됨")
        test = self.open_test()
        return test if test and test.status == INTERRUPTED else None

    def resume_test(self, test_id: int) -> tuple[Test, float]:
        """중단된 시험을 이어서 기록한다. (시험, 이어 갈 적산 유량)을 돌려준다."""
        with self._lock, self._db:
            test = self.get_test(test_id)
            if test.status != INTERRUPTED:
                raise StorageError(f"시험 {test_id}번은 중단된 시험이 아닙니다")
            row = self._db.execute(
                "SELECT total_l FROM samples WHERE test_id = ? ORDER BY ts DESC LIMIT 1",
                (test_id,),
            ).fetchone()
            self._db.execute("UPDATE tests SET status = ? WHERE id = ?", (RUNNING, test_id))
            self._event("test_resume", f"시험 {test_id}번 이어서 기록")
        return self.get_test(test_id), (row["total_l"] if row and row["total_l"] else 0.0)

    # --- 기록(events) -----------------------------------------------------------

    def _event(self, kind: str, detail: str | None) -> None:
        self._db.execute(
            "INSERT INTO events (ts, kind, detail) VALUES (?,?,?)", (now_iso(), kind, detail)
        )

    def add_event(self, kind: str, detail: str | None = None) -> None:
        with self._lock, self._db:
            self._event(kind, detail)

    def list_events(self, limit: int = 100) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    # --- CSV ------------------------------------------------------------------

    def csv_text(self, test_id: int, pressure_unit: str = "bar") -> str:
        """시험 한 건의 CSV 내용(BOM 제외). 압력 열은 pressure_unit(표시 단위)로 적는다."""
        p_label = {"kgf/cm2": "kgf/cm²"}.get(pressure_unit, pressure_unit)
        p_digits = 1 if pressure_unit == "kPa" else 3
        test = self.get_test(test_id)
        started = datetime.fromisoformat(test.started_at)
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\r\n")
        # 전도도를 재지 않은 시험이면 그 열을 통째로 뺀다
        with self._lock:
            has_cond = self._db.execute(
                "SELECT 1 FROM samples WHERE test_id = ? AND cond_us IS NOT NULL LIMIT 1",
                (test_id,),
            ).fetchone()
        columns = [c for c in _CSV_COLUMNS if has_cond or c[0] != "cond_us"]
        writer.writerow(
            [t.format(p=p_label) for t in CSV_HEADER if has_cond or not t.startswith("전도도")]
        )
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
            writer.writerow(
                [
                    f"{ts:%Y-%m-%d %H:%M:%S}",
                    max(0, round((ts - started).total_seconds())),
                    *values,
                    describe_status(row["status"]),
                ]
            )
        return out.getvalue()

    def csv_bytes(self, test_id: int, pressure_unit: str = "bar") -> bytes:
        """UTF-8 BOM을 붙인 CSV (엑셀에서 한글이 깨지지 않는다)."""
        return self.csv_text(test_id, pressure_unit).encode("utf-8-sig")

    def export_csv(self, test_id: int, directory: str | Path, pressure_unit: str = "bar") -> Path:
        """지정한 폴더(USB 등)에 CSV를 저장하고 경로를 돌려준다."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / csv_filename(self.get_test(test_id))
        with open(path, "wb") as f:
            f.write(self.csv_bytes(test_id, pressure_unit))
            f.flush()
            os.fsync(f.fileno())  # 저장 직후 USB를 뽑아도 내용이 남게 한다
        return path

    # --- 경보 -----------------------------------------------------------------

    # --- 외부 저장용 ------------------------------------------------------------

    def kv_get(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def test_samples_after(self, rowid: int, limit: int) -> list[dict[str, Any]]:
        """rowid보다 뒤에 저장된 시험 중 측정값(오래된 것부터)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT rowid, * FROM samples WHERE rowid > ? AND test_id IS NOT NULL "
                "ORDER BY rowid LIMIT ?",
                (rowid, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_test_samples_after(self, rowid: int) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM samples WHERE rowid > ? AND test_id IS NOT NULL", (rowid,)
            ).fetchone()[0]

    def cloud_tests(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM tests ORDER BY id").fetchall()
        out = []
        for r in rows:
            item = dict(r)
            raw = item.pop("summary_json")
            item["summary"] = json.loads(raw) if raw else None
            out.append(item)
        return out

    def raise_alarm(
        self,
        code: str,
        message: str,
        value: float | None,
        threshold: float | None,
        test_id: int | None,
    ) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO alarms (test_id, code, message, value, threshold, raised_at) "
                "VALUES (?,?,?,?,?,?)",
                (test_id, code, message, value, threshold, now_iso()),
            )
        return cur.lastrowid

    def clear_alarm(self, alarm_id: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE alarms SET cleared_at = ? WHERE id = ? AND cleared_at IS NULL",
                (now_iso(), alarm_id),
            )

    def close_open_alarms(self) -> int:
        """프로그램 시작 시 부른다. 지난 실행에서 해제 기록 없이 남은 경보를 닫는다."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE alarms SET cleared_at = ? WHERE cleared_at IS NULL", (now_iso(),)
            )
        return cur.rowcount

    def list_alarms(
        self, active: bool | None = None, test_id: int | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """경보 목록(최신순). active=True이면 해제되지 않은 것만."""
        where, args = [], []
        if active is True:
            where.append("cleared_at IS NULL")
        elif active is False:
            where.append("cleared_at IS NOT NULL")
        if test_id is not None:
            where.append("test_id = ?")
            args.append(test_id)
        sql = "SELECT * FROM alarms"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY id DESC LIMIT ?", [*args, limit]).fetchall()
        return [dict(r) for r in rows]
