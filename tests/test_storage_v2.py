"""저장부: 구조 올리기, 저장 순서, 끊어 읽기, 삭제, 저장 상태, 손상 복구."""

import csv
import io
import re
import sqlite3
import threading
import time
from collections import namedtuple
from datetime import timedelta
from pathlib import Path

import pytest

import flowrig.storage as storage_module
from flowrig.storage import (
    ABORTED,
    DONE,
    FAILURE_THRESHOLD,
    LOW_SPACE_BYTES,
    SCHEMA_VERSION,
    Storage,
    StorageError,
    is_damage_error,
)
from tests.test_storage import T0, sample

# 판 번호를 적기 전(첫 출하 전 개발판)의 구조. 이 구조로 만든 파일이 그대로 올라가야 한다
OLD_SCHEMA = """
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


def iso(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "flowrig.db")
    yield s
    s.close()


def fill(store, test_id, n, start=0, **over):
    store.insert_samples(
        [
            (sample(start + i, total_l=(start + i) * 0.1, **over), test_id, float(start + i))
            for i in range(n)
        ]
    )


# --- 구조 올리기 ---------------------------------------------------------------


def make_old_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(OLD_SCHEMA)
    db.execute(
        "INSERT INTO tests VALUES (1, '끝난 시험', '8 L/min', '메모', ?, ?, 'done', ?)",
        (iso(0), iso(9), '{"samples": 10, "total_l": 0.9, "duration_s": 9.0}'),
    )
    db.execute(
        "INSERT INTO tests VALUES (2, '진행 중이던 시험', NULL, NULL, ?, NULL, 'running', NULL)",
        (iso(100),),
    )
    row = "?, ?, 2.5, 2.3, 0.2, 8.0, ?, 22.0, 22.4, NULL, 8.0, 7.9, 9.1, NULL, 0"
    for i in range(10):
        db.execute(f"INSERT INTO samples VALUES ({row})", (iso(i), 1, i * 0.1))
    db.execute(f"INSERT INTO samples VALUES ({row})", (iso(50), None, 0.9))
    for i in range(5):
        db.execute(f"INSERT INTO samples VALUES ({row})", (iso(100.4 + i), 2, i * 0.2))
    db.execute(
        "INSERT INTO alarms VALUES (7, 1, 'DP_HIGH', '차압이 높습니다', 1.2, 1.0, ?, ?)",
        (iso(3), iso(8)),
    )
    db.execute("INSERT INTO kv VALUES ('cloud_cursor:x:y', '11')")
    db.execute("INSERT INTO events (ts, kind, detail) VALUES (?, 'start', '시작')", (iso(0),))
    db.commit()
    db.close()


def test_upgrade_from_first_schema_keeps_everything(tmp_path):
    """이미 쓰던 flowrig.db를 그대로 열면 구조가 올라가고 자료는 하나도 바뀌지 않는다."""
    path = tmp_path / "flowrig.db"
    make_old_db(path)
    store = Storage(path)
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    for table in ("tests", "alarms"):
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        assert "AUTOINCREMENT" in sql
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    assert "idx_samples_test_row" in names and "idx_samples_test" not in names
    assert not {"tests_new", "alarms_new"} & names
    db.close()

    done = store.get_test(1)
    assert (done.name, done.condition, done.note, done.status) == (
        "끝난 시험", "8 L/min", "메모", DONE,
    )  # fmt: skip
    assert done.summary == {"samples": 10, "total_l": 0.9, "duration_s": 9.0}
    assert store.count_tests() == 2
    rows = list(store.iter_samples(test_id=1))
    assert [r["total_l"] for r in rows] == pytest.approx([i * 0.1 for i in range(10)])
    assert all(r["elapsed_s"] is None for r in rows)  # 옛 줄은 비어 있다
    assert len(list(store.iter_samples())) == 16
    (alarm,) = store.list_alarms()
    assert (alarm["id"], alarm["code"], alarm["test_id"]) == (7, "DP_HIGH", 1)
    assert store.kv_get("cloud_cursor:x:y") == "11"
    assert [r["rowid"] for r in store.test_samples_after(11, 100)] == [12, 13, 14, 15, 16]
    assert store.list_events()[-1]["kind"] == "start"

    # 옛 기록은 경과 초가 없으므로 시각으로 대신한다
    lines = list(csv.reader(io.StringIO(store.csv_text(1))))
    assert [line[1] for line in lines[1:]] == [str(i) for i in range(10)]
    assert store.series(test_id=1)["elapsed_s"] == pytest.approx(list(range(10)))

    # 진행 중이던 옛 시험: 이어서 기록하면 마지막 시각 기준 경과에서 이어 간다
    assert store.mark_interrupted().id == 2
    assert store.test_elapsed_s(2) == pytest.approx(4.4)
    _, total = store.resume_test(2)
    assert total == pytest.approx(0.8)
    store.insert_sample(sample(500, total_l=1.0), 2, 5.4)
    stopped = store.stop_test(2)
    assert stopped.summary["samples"] == 6 and stopped.summary["duration_s"] == 5.4

    # 새 번호는 이어서 매겨진다
    assert store.start_test("새 시험").id == 3
    assert store.raise_alarm("X", "m", None, None, None) == 8
    store.close()

    again = Storage(path)  # 다시 열어도 그대로다(두 번 올리지 않는다)
    assert again.count_tests() == 3 and len(list(again.iter_samples())) == 17
    again.close()


def test_upgrade_is_all_or_nothing(tmp_path, monkeypatch):
    """구조를 올리다 실패하면(전원 차단 등) 옛 구조 그대로 남아 다음에 다시 올린다."""
    path = tmp_path / "flowrig.db"
    make_old_db(path)
    monkeypatch.setattr(storage_module, "_COMMON_TABLES", ("CREATE TABLE 잘못된 문장 (",))
    with pytest.raises(sqlite3.OperationalError):
        Storage(path)
    monkeypatch.undo()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 0
    assert "elapsed_s" not in [r[1] for r in db.execute("PRAGMA table_info(samples)")]
    assert db.execute("SELECT COUNT(*) FROM tests").fetchone()[0] == 2
    db.close()
    store = Storage(path)
    assert store.count_tests() == 2 and len(list(store.iter_samples())) == 16
    store.close()


def test_newer_schema_is_opened_as_is(tmp_path, caplog):
    path = tmp_path / "flowrig.db"
    Storage(path).close()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE samples ADD COLUMN future_column REAL")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    db.commit()
    db.close()
    store = Storage(path)
    assert "새 판" in caplog.text
    store.insert_sample(sample(0), None)  # 모르는 열이 있어도 기록한다
    assert len(list(store.iter_samples())) == 1
    store.close()


# --- 저장 순서 (시계가 뒤로 가도 뒤섞이지 않는다) ------------------------------------


def test_clock_going_back_does_not_scramble_a_resumed_test(tmp_path):
    """30분 기록 → 전원 차단 → 시계가 20분 전으로 돌아간 채 이어서 10분 더 기록."""
    path = tmp_path / "flowrig.db"
    store = Storage(path)
    test = store.start_test("필터A")
    store.insert_samples([(sample(i, total_l=i / 6), test.id, float(i)) for i in range(1800)])
    store.close()

    store = Storage(path)
    store.mark_interrupted()
    assert store.test_elapsed_s(test.id) == 1799.0
    _, total = store.resume_test(test.id)
    assert total == pytest.approx(1799 / 6)  # 시각이 가장 늦은 줄이 아니라 마지막에 저장한 줄
    store.insert_samples(
        [(sample(600 + i, total_l=total + i / 6), test.id, 1799.0 + i) for i in range(1, 601)]
    )
    done = store.stop_test(test.id)
    assert done.summary["samples"] == 2400
    assert done.summary["total_l"] == pytest.approx((1799 + 600) / 6)
    assert done.summary["duration_s"] == 2399.0

    rows = list(csv.reader(io.StringIO(store.csv_text(test.id))))[1:]
    totals = [float(r[5]) for r in rows]
    elapsed = [int(r[1]) for r in rows]
    assert totals == sorted(totals)  # 적산이 줄어드는 지점이 없다
    assert elapsed == list(range(1800)) + list(range(1800, 2400))
    assert rows[1800][0] == "2026-12-21 09:40:01"  # 시각 열은 기록된 그대로(되돌아간 시계)

    series = store.series(test_id=test.id)
    assert series["step"] == 2 and len(series["t"]) <= 1500
    assert series["t"] == sorted(series["t"]) and len(set(series["t"])) == len(series["t"])
    assert series["total_l"] == sorted(series["total_l"])
    assert series["elapsed_s"][-1] == 2398
    store.close()


def test_iter_samples_reads_in_chunks(store):
    test = store.start_test("필터A")
    fill(store, test.id, 10)
    store.insert_samples([(sample(3, total_l=99.0), None, None)] * 3)  # 시각이 같은 대기 값들
    by_test = list(store.iter_samples(test_id=test.id, chunk=3))
    assert [r["elapsed_s"] for r in by_test] == [float(i) for i in range(10)]
    assert [r["seq"] for r in by_test] == list(range(1, 11))
    everything = list(store.iter_samples(chunk=4))
    assert len(everything) == 13 and len({r["seq"] for r in everything}) == 13
    assert [r["ts"] for r in everything] == sorted(r["ts"] for r in everything)
    ranged = list(store.iter_samples(start=iso(3), end=iso(6), chunk=2))
    assert len(ranged) == 7
    assert list(store.iter_samples(test_id=test.id, start=iso(8), chunk=1))[0]["elapsed_s"] == 8.0
    assert list(store.iter_samples(test_id=999)) == []


def test_series_buckets(store):
    for m in range(3):
        for s in range(60):
            store.insert_sample(
                sample(m * 60 + s, flow_lpm=float(m), total_l=m * 60.0 + s,
                       status=(1 << m) if s == 0 else 0, dp_bar=None if m == 1 else 0.2),
                None,
            )  # fmt: skip
    raw = store.series(start=iso(0), end=iso(9))
    assert raw["step"] is None and len(raw["t"]) == 10 and raw["elapsed_s"] is None
    assert raw["t"][0] == pytest.approx(T0.timestamp())
    out = store.series(step=60)
    base = T0.timestamp() // 60 * 60
    assert out["step"] == 60 and out["t"] == [base, base + 60, base + 120]
    assert out["flow_lpm"] == [0.0, 1.0, 2.0]
    assert out["total_l"] == [59.0, 119.0, 179.0]  # 적산은 구간의 마지막 값
    assert out["status"] == [1, 2, 4]  # 구간 안 상태의 OR
    assert out["dp_bar"] == [pytest.approx(0.2), None, pytest.approx(0.2)]
    auto = store.series(max_points=20)  # 점이 많으면 스스로 추린다
    assert auto["step"] == 9 and len(auto["t"]) <= 21
    capped = store.series(step=1, max_points=20)  # 너무 촘촘한 요청도 상한에 맞춘다
    assert capped["step"] == 9
    assert store.series(start=iso(9999))["t"] == []


def test_series_of_a_test_uses_elapsed_time(store):
    test = store.start_test("필터A")
    store._db.execute("UPDATE tests SET started_at = ? WHERE id = ?", (iso(0), test.id))
    store._db.commit()
    # 기록 도중 벽시계가 5일 앞으로 뛰었다
    store.insert_samples(
        [
            (sample(i if i < 5 else i + 432000, total_l=float(i)), test.id, float(i))
            for i in range(10)
        ]
    )
    out = store.series(test_id=test.id)
    assert out["elapsed_s"] == [float(i) for i in range(10)]
    assert out["t"] == pytest.approx([T0.timestamp() + i for i in range(10)])
    out = store.series(test_id=test.id, step=5)
    assert out["elapsed_s"] == [0, 5] and out["total_l"] == [4.0, 9.0]
    with pytest.raises(StorageError):
        store.series(test_id=999)


# --- 긴 읽기가 수집(쓰기)을 막지 않는다 ---------------------------------------------


def test_reads_do_not_hold_the_write_lock(store):
    """읽기 연결이 다른 스레드에 잡혀 있어도, 읽는 도중이어도 측정값 저장은 바로 된다."""
    test = store.start_test("필터A")
    fill(store, test.id, 50)
    holding, release = threading.Event(), threading.Event()

    def long_read():
        with store._rlock:
            holding.set()
            release.wait(10)

    reader = threading.Thread(target=long_read)
    reader.start()
    assert holding.wait(5)
    try:
        began = time.monotonic()
        store.insert_sample(sample(100), test.id, 50.0)
        store.raise_alarm("X", "m", None, None, None)
        assert time.monotonic() - began < 1.0
    finally:
        release.set()
        reader.join()

    rows = store.iter_samples(test_id=test.id, chunk=10)
    first = [next(rows) for _ in range(15)]  # 읽다 만 조회가 열려 있어도
    store.insert_sample(sample(101), test.id, 51.0)  # 쓰기는 기다리지 않는다
    rest = list(rows)
    assert len(first) + len(rest) == 52  # 읽는 사이 들어온 값까지 이어서 나온다


def test_collector_writes_stay_fast_during_big_reads(store):
    """긴 시험(20만 줄)의 CSV·그래프·요약을 읽는 동안 1초 주기 저장이 밀리지 않는다."""
    test = store.start_test("긴 시험")
    for start in range(0, 200_000, 50_000):
        fill(store, test.id, 50_000, start=start)
    done = threading.Event()
    result = {}

    def reader():
        try:
            result["csv"] = sum(len(piece) for piece in store.iter_csv_bytes(test.id))
            result["points"] = len(store.series(test_id=test.id)["t"])
            result["samples"] = store.summarize(test.id)["samples"]
        finally:
            done.set()

    thread = threading.Thread(target=reader)
    thread.start()
    worst, writes = 0.0, 0
    while not done.is_set():
        began = time.monotonic()
        store.insert_sample(sample(999_999), None)
        worst = max(worst, time.monotonic() - began)
        writes += 1
        time.sleep(0.002)
    thread.join()
    assert result["csv"] > 10_000_000 and result["points"] <= 1500
    assert result["samples"] == 200_000
    assert writes > 20
    assert worst < 0.5, f"읽는 동안 저장이 {worst:.2f}초 걸렸습니다"


def test_purge_in_chunks_keeps_test_data(store):
    test = store.start_test("필터A")
    now = T0 + timedelta(days=40)
    for i in range(7):
        store.insert_sample(sample(i), None)  # 40일 전 대기 → 삭제
        store.insert_sample(sample(i), test.id, float(i))  # 40일 전 시험 → 유지
    store.insert_sample(sample(86400 * 20), None)  # 20일 전 대기 → 유지
    assert store.purge_idle(30, now=now, chunk=2, pause_s=0) == 7
    rows = list(store.iter_samples())
    assert [r["test_id"] for r in rows] == [test.id] * 7 + [None]
    assert store.purge_idle(30, now=now, chunk=2, pause_s=0) == 0


def test_no_vacuum_anywhere():
    """VACUUM은 rowid를 다시 매겨 저장 순서와 외부 저장 위치를 깨뜨린다. 쓰지 않는다."""
    src = Path(storage_module.__file__).parent
    pattern = re.compile(r"execute\w*\(\s*f?[\"'][^\"']*VACUUM", re.IGNORECASE)
    for path in src.rglob("*.py"):
        assert not pattern.search(path.read_text(encoding="utf-8")), path


# --- 시험 삭제 -----------------------------------------------------------------


def test_delete_test_removes_samples_and_alarms(store):
    keep = store.start_test("남길 시험")
    fill(store, keep.id, 5)
    store.raise_alarm("DP_HIGH", "차압이 높습니다", 1.2, 1.0, keep.id)
    store.stop_test(keep.id)
    store.insert_sample(sample(50), None)
    gone = store.start_test("지울 시험")
    fill(store, gone.id, 12, start=100)
    own = store.raise_alarm("FLOW_LOW", "시험 중 유량이 낮습니다", 0.3, 1.0, gone.id)
    with pytest.raises(StorageError, match="끝나지"):
        store.delete_test(gone.id)  # 진행 중인 시험은 지울 수 없다
    store.stop_test(gone.id, ABORTED)
    store.insert_sample(sample(200), None)

    assert store.delete_test(gone.id, chunk=5, pause_s=0).name == "지울 시험"
    with pytest.raises(StorageError):
        store.get_test(gone.id)
    assert [t.id for t in store.list_tests()] == [keep.id]
    assert len(list(store.iter_samples(test_id=keep.id))) == 5
    assert len(list(store.iter_samples())) == 7
    assert [a["code"] for a in store.list_alarms()] == ["DP_HIGH"]
    assert store.list_events()[0]["kind"] == "test_delete"
    with pytest.raises(StorageError):
        store.delete_test(gone.id)
    # 지운 번호는 다시 쓰이지 않는다(외부 저장·CSV 파일 이름과 겹치지 않게)
    assert store.start_test("다음 시험").id == gone.id + 1
    assert store.raise_alarm("X", "m", None, None, None) == own + 1


def test_delete_refuses_interrupted_test(tmp_path):
    path = tmp_path / "flowrig.db"
    store = Storage(path)
    test = store.start_test("필터A")
    store.close()
    store = Storage(path)
    store.mark_interrupted()
    with pytest.raises(StorageError, match="끝나지"):
        store.delete_test(test.id)
    store.close()


def test_delete_never_reuses_sample_rowids(store):
    """표의 맨 끝 줄을 지우면 그 번호가 다시 쓰여 외부 저장 위치가 어긋난다."""
    test = store.start_test("필터A")
    fill(store, test.id, 6)
    store.stop_test(test.id)  # 뒤따르는 대기 값이 아직 없다
    top = store.test_samples_after(0, 100)[-1]["rowid"]
    store.delete_test(test.id)
    store.insert_sample(sample(10), None)
    assert max(r["seq"] for r in store.iter_samples()) == top + 1
    assert store.count_test_samples_after(0) == 0  # 남긴 한 줄은 대기 데이터가 되었다


# --- 경보 내역 -----------------------------------------------------------------


def test_alarms_active_at_test_start_belong_to_its_history(store):
    before = store.raise_alarm("COMM_PT1", "전단 압력 모듈 무응답", 12.0, 5.0, None)
    old = store.raise_alarm("TEMP_HIGH", "수온이 높습니다", 41.0, 40.0, None)
    store.clear_alarm(old)  # 시작 전에 풀린 것은 해당 없다
    test = store.start_test("필터A")
    during = store.raise_alarm("FLOW_LOW", "시험 중 유량이 낮습니다", 0.3, 1.0, test.id)

    history = store.list_test_alarms(test.id)
    assert [(a["id"], a["active_at_start"]) for a in history] == [(during, False), (before, True)]
    assert history[1]["test_id"] is None and history[1]["code"] == "COMM_PT1"
    # 기존 조회의 뜻은 그대로다: 그 시험 중에 '발생한' 것만
    assert [a["id"] for a in store.list_alarms(test_id=test.id)] == [during]
    store.clear_alarm(before)
    assert store.list_test_alarms(test.id)[1]["cleared_at"] is not None  # 해제 시각도 보인다
    store.clear_alarm(during)
    store.stop_test(test.id)

    other = store.start_test("필터B")  # 다 풀린 뒤에 시작한 시험에는 이어지지 않는다
    assert store.list_test_alarms(other.id) == []
    assert store.list_test_alarms(999) == []


def test_resume_links_alarms_active_at_that_moment(tmp_path):
    path = tmp_path / "flowrig.db"
    store = Storage(path)
    test = store.start_test("필터A")
    store.close()
    store = Storage(path)
    store.mark_interrupted()
    store.close_open_alarms()
    alarm = store.raise_alarm("WIRE_BREAK_PT1", "전단 압력 센서 단선", 0.0, 3.6, None)
    store.resume_test(test.id)
    assert [(a["id"], a["active_at_start"]) for a in store.list_test_alarms(test.id)] == [
        (alarm, True)
    ]
    store.close()


def test_alarm_history_paging(store):
    ids = [store.raise_alarm(f"C{i}", "m", None, None, None) for i in range(5)]
    store.clear_alarm(ids[0])
    assert store.count_alarms() == 5 and store.count_alarms(active=True) == 4
    assert [a["id"] for a in store.list_alarms(limit=2)] == ids[:2:-1][:2]
    assert [a["id"] for a in store.list_alarms(limit=2, offset=2)] == [ids[2], ids[1]]
    assert [a["id"] for a in store.list_alarms(active=False)] == [ids[0]]


def test_deleting_a_test_keeps_alarms_shown_in_other_tests(store):
    a = store.start_test("필터A")
    shared = store.raise_alarm("COMM_PT1", "전단 압력 모듈 무응답", 9.0, 5.0, a.id)
    store.stop_test(a.id)
    b = store.start_test("필터B")  # 아직 안 풀린 경보를 안고 시작
    store.stop_test(b.id)
    store.delete_test(a.id)
    (kept,) = store.list_test_alarms(b.id)
    assert kept["id"] == shared and kept["test_id"] is None and kept["active_at_start"]


# --- 저장 상태 -----------------------------------------------------------------


def test_health_counts_consecutive_write_failures(store):
    h = store.health()
    assert h["ok"] and not h["failing"] and h["write_failures"] == 0 and h["last_error"] is None
    assert h["integrity"] == "ok" and h["db_bytes"] > 0 and h["free_bytes"] > 0
    assert h["recovered_from"] is None and h["clock_suspect"] is False
    store._db.execute(
        "CREATE TRIGGER full BEFORE INSERT ON samples "
        "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
    )
    for n in range(1, FAILURE_THRESHOLD + 1):
        with pytest.raises(sqlite3.Error):
            store.insert_sample(sample(n), None)
        h = store.health()
        assert h["write_failures"] == n and h["failing"] == (n >= FAILURE_THRESHOLD)
    assert not h["ok"] and "disk is full" in h["last_error"] and h["last_error_at"]
    assert h["integrity"] == "ok"  # 공간 부족은 파일 손상이 아니다
    store.add_event("x")  # 한 번이라도 쓰기에 성공하면 회복으로 본다
    h = store.health()
    assert h["ok"] and h["write_failures"] == 0 and h["last_error"]  # 마지막 오류는 남겨 둔다


def test_invalid_requests_are_not_write_failures(store):
    store.start_test("필터A")
    with pytest.raises(StorageError):
        store.start_test("필터B")
    assert store.health()["write_failures"] == 0


def test_health_reports_free_space(tmp_path, clock):
    usage = namedtuple("usage", "total used free")
    free = [LOW_SPACE_BYTES + 1]
    calls = []

    def disk_usage(path):
        calls.append(path)
        return usage(32 * 1024**3, 0, free[0])

    store = Storage(tmp_path / "data" / "flowrig.db", disk_usage=disk_usage, clock=clock)
    h = store.health()
    assert h["free_bytes"] == LOW_SPACE_BYTES + 1 and h["total_bytes"] == 32 * 1024**3
    assert not h["low_space"] and h["low_space_limit_bytes"] == LOW_SPACE_BYTES
    free[0] = LOW_SPACE_BYTES - 1
    for _ in range(100):
        assert not store.health()["low_space"]  # 주기마다 불러도 디스크는 30초에 한 번만 본다
    assert len(calls) == 1 and calls[0] == tmp_path / "data"
    clock.now += 31
    h = store.health()
    assert h["low_space"] and h["ok"]  # 공간 부족은 저장 실패와 따로 알린다

    def broken(path):
        raise OSError("없는 장치")

    store._disk_usage = broken
    clock.now += 31
    h = store.health()
    assert h["free_bytes"] is None and not h["low_space"]
    store.close()


# --- 손상된 파일 ---------------------------------------------------------------


def test_garbage_file_is_set_aside_and_a_fresh_one_started(tmp_path, caplog):
    path = tmp_path / "flowrig.db"
    path.write_bytes(b"this is not a database " * 400)
    store = Storage(path)  # 죽지 않고 시작한다
    kept = [p for p in tmp_path.iterdir() if ".corrupt-" in p.name]
    assert len(kept) == 1 and kept[0].read_bytes().startswith(b"this is not a database")
    assert "손상" in caplog.text
    h = store.health()
    assert h["recovered_from"] == kept[0].name and h["ok"] and h["integrity"] == "ok"
    assert [e["kind"] for e in store.list_events()] == ["db_recovered"]
    test = store.start_test("새 파일에서의 시험")  # 바로 쓸 수 있다
    store.insert_sample(sample(0), test.id, 0.0)
    store.close()

    store = Storage(path)  # 안내는 확인할 때까지 남는다
    assert store.health()["recovered_from"] == kept[0].name
    store.ack_recovery()
    assert store.health()["recovered_from"] is None
    store.close()
    store = Storage(path)
    assert store.health()["recovered_from"] is None and store.count_tests() == 1
    assert len([p for p in tmp_path.iterdir() if ".corrupt-" in p.name]) == 1
    store.close()


def damage_middle(path: Path) -> None:
    """머리 쪽은 두고 가운데 쪽들을 덮어쓴다(열리기는 하지만 읽다 보면 깨져 있다)."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    page = db.execute("PRAGMA page_size").fetchone()[0]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    db.close()
    assert pages > 60
    with open(path, "r+b") as f:
        f.seek(page * 20)
        f.write(b"\xa5" * page * 30)


def make_damaged(path: Path) -> int:
    store = Storage(path)
    test = store.start_test("깨질 시험")
    fill(store, test.id, 5000)
    store.close()
    damage_middle(path)
    return test.id


def test_damaged_pages_are_found_at_startup(tmp_path):
    path = tmp_path / "flowrig.db"
    make_damaged(path)
    store = Storage(path)
    kept = [p for p in tmp_path.iterdir() if ".corrupt-" in p.name and not p.name.endswith("shm")]
    assert kept and store.health()["recovered_from"] in {p.name for p in kept}
    assert store.count_tests() == 0 and store.open_test() is None
    assert store.start_test("새 시험").id == 1
    store.close()


def test_big_file_is_checked_in_the_background(tmp_path):
    """큰 파일은 화면이 늦게 뜨지 않게 뒤에서 점검하고, 손상이면 다음 시작 때 치운다."""
    path = tmp_path / "flowrig.db"
    make_damaged(path)
    store = Storage(path, sync_check_max_bytes=0)
    deadline = time.monotonic() + 10
    while store.integrity == "checking" and time.monotonic() < deadline:
        time.sleep(0.01)
    h = store.health()
    assert h["integrity"] == "bad" and not h["ok"]
    assert not [p for p in tmp_path.iterdir() if ".corrupt-" in p.name]  # 실행 중에는 그대로 둔다
    store.close()

    store = Storage(path, sync_check_max_bytes=0)  # 다시 시작하면 보관하고 새로 만든다
    assert store.health()["recovered_from"] and store.count_tests() == 0
    assert len([p for p in tmp_path.iterdir() if re.search(r"\.corrupt-[\d-]+$", p.name)]) == 1
    store.close()


def test_healthy_big_file_passes_background_check(tmp_path):
    path = tmp_path / "flowrig.db"
    store = Storage(path)
    fill(store, None, 100)
    store.close()
    store = Storage(path, sync_check_max_bytes=0)
    store.close()  # 점검 도중에 닫아도 문제없다
    store = Storage(path, sync_check_max_bytes=0)
    deadline = time.monotonic() + 10
    while store.integrity == "checking" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store.integrity == "ok" and store.health()["ok"]
    assert len(list(store.iter_samples())) == 100
    store.close()
    assert not [p for p in tmp_path.iterdir() if ".corrupt-" in p.name or "recovery" in p.name]


def test_other_open_errors_do_not_set_the_file_aside(tmp_path):
    """잠김·권한·경로 오류는 손상이 아니다. 멀쩡한 파일을 치워 버리지 않는다."""
    path = tmp_path / "flowrig.db"
    path.mkdir()
    with pytest.raises(sqlite3.OperationalError):
        Storage(path)
    assert [p.name for p in tmp_path.iterdir()] == ["flowrig.db"]
    assert not is_damage_error(sqlite3.OperationalError("database is locked"))
    assert not is_damage_error(OSError("읽기 전용"))
    assert is_damage_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert is_damage_error(sqlite3.DatabaseError("file is not a database"))


def test_write_error_from_damage_marks_the_file(store, monkeypatch):
    class Broken:
        def __enter__(self):
            raise sqlite3.DatabaseError("database disk image is malformed")

        def __exit__(self, *exc):
            return False

    good = store._db
    monkeypatch.setattr(store, "_db", Broken())
    with pytest.raises(sqlite3.DatabaseError):
        store.add_event("x")
    monkeypatch.setattr(store, "_db", good)
    assert store.health()["integrity"] == "bad" and not store.health()["ok"]
    assert store._marker.exists()


def test_test_can_be_closed_even_if_summary_cannot_be_read(store, monkeypatch):
    """파일이 깨져 요약을 못 내도 시험은 닫힌다(안 닫히면 새 시험을 시작할 수 없다)."""
    test = store.start_test("필터A")
    fill(store, test.id, 3)

    def broken(test_id):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(store, "summarize", broken)
    done = store.stop_test(test.id, ABORTED)
    assert done.status == ABORTED and done.summary == {"samples": None, "summary_failed": True}
    assert store.start_test("필터B").id == test.id + 1


# --- 시계 ---------------------------------------------------------------------


def test_clock_behind_last_record_is_noticed_at_startup(tmp_path, wall):
    path = tmp_path / "flowrig.db"
    store = Storage(path)
    store.insert_sample(sample(0), None)  # T0 = wall.now
    store.close()
    wall.jump(-1200)  # 전원이 나갔다 들어오니 시계가 20분 전이다
    store = Storage(path)
    assert store.health()["clock_suspect"] is True
    assert [e["kind"] for e in store.list_events()] == ["clock_suspect"]
    store.close()
    wall.jump(3600)
    store = Storage(path)
    assert store.health()["clock_suspect"] is False
    store.close()


# --- CSV ----------------------------------------------------------------------


def test_csv_is_streamed_in_pieces(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "READ_CHUNK", 4)
    test = store.start_test("필터A")
    fill(store, test.id, 10)
    pieces = list(store.iter_csv(test.id))
    assert len(pieces) == 1 + 3 and pieces[0].startswith("시각,경과(초)")
    assert "".join(pieces) == store.csv_text(test.id)
    data = b"".join(store.iter_csv_bytes(test.id))
    assert data == store.csv_bytes(test.id) and data.count(b"\xef\xbb\xbf") == 1
    assert len(data.decode("utf-8-sig").splitlines()) == 11
    path = store.export_csv(test.id, tmp_path / "usb")
    assert path.read_bytes() == data
    assert [p.name for p in (tmp_path / "usb").iterdir()] == [path.name]  # 쓰다 만 파일이 없다


def test_failed_export_leaves_no_partial_file(store, tmp_path, monkeypatch):
    test = store.start_test("필터A")
    fill(store, test.id, 3)

    def broken(test_id, unit="bar"):
        yield b"abc"
        raise OSError("USB가 뽑혔습니다")

    monkeypatch.setattr(store, "iter_csv_bytes", broken)
    with pytest.raises(OSError):
        store.export_csv(test.id, tmp_path / "usb")
    assert list((tmp_path / "usb").iterdir()) == []
