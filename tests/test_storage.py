import csv
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta

import pytest

from flowrig.collector import Sample
from flowrig.convert import NO_RESPONSE, ChannelReading, ChannelState
from flowrig.storage import (
    ABORTED,
    CSV_HEADER,
    DONE,
    INTERRUPTED,
    RUNNING,
    SCHEMA_VERSION,
    Storage,
    StorageError,
    csv_filename,
)

T0 = datetime(2026, 12, 21, 9, 30, 0).astimezone()
OK = ChannelReading(ChannelState.OK, 32000, 8.0, 8.03, 1.0)


def sample(seconds: float = 0, **over) -> Sample:
    values = dict(
        ts=T0 + timedelta(seconds=seconds),
        channels={"PT1": OK, "PT2": OK, "FT1": OK, "CT1": OK},
        p_in_bar=2.5,
        p_out_bar=2.3,
        dp_bar=0.2,
        flow_lpm=8.0,
        cond_us=250.0,
        temp_in_c=22.0,
        temp_tank_c=22.4,
        total_l=0.0,
        total_epoch=0,
        status=0,
    )
    values.update(over)
    return Sample(**values)


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "sub" / "flowrig.db")
    yield s
    s.close()


def test_schema_and_pragmas(store):
    db = sqlite3.connect(store.path)
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {
        "tests", "samples", "alarms", "events", "kv", "test_alarms", "sqlite_sequence",
    }  # fmt: skip
    cols = [r[1] for r in db.execute("PRAGMA table_info(samples)")]
    assert cols == [
        "ts", "test_id", "p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "total_l",
        "temp_in_c", "temp_tank_c", "cond_us", "ma_pt1", "ma_pt2", "ma_ft1", "ma_ct1", "status",
        "elapsed_s", "pump_on", "pump_power_w", "pump_current_a", "pump_voltage_v",
        "extra_json",
    ]  # fmt: skip
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 4
    indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_samples_ts", "idx_samples_test_row"} <= indexes
    assert "idx_samples_test" not in indexes
    db.close()
    assert store._db.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def test_sample_round_trip_with_nulls(store):
    channels = {"PT1": OK, "PT2": NO_RESPONSE, "FT1": OK, "CT1": OK}
    store.insert_sample(sample(p_out_bar=None, dp_bar=None, channels=channels, status=1 << 9), None)
    (row,) = store.iter_samples()
    assert row["ts"] == "2026-12-21T09:30:00.000" + T0.strftime("%z")[:3] + ":00"
    assert row["test_id"] is None
    assert row["p_out_bar"] is None and row["dp_bar"] is None and row["ma_pt2"] is None
    assert row["ma_pt1"] == 8.03 and row["status"] == 1 << 9


def test_test_flow_and_summary(store):
    with pytest.raises(StorageError, match="시편명"):
        store.start_test("  ")
    test = store.start_test(" 필터A ", "8 L/min", "첫 시험")
    assert (test.name, test.condition, test.note, test.status) == (
        "필터A", "8 L/min", "첫 시험", RUNNING,
    )  # fmt: skip
    assert test.ended_at is None and test.summary is None
    with pytest.raises(StorageError, match="진행 중"):  # 동시에 하나만
        store.start_test("필터B")

    store.insert_sample(sample(-1), None)  # 대기 데이터는 요약에 들지 않는다
    for i, (flow, dp) in enumerate([(8.0, 0.2), (9.0, 0.4), (None, None), (7.0, 0.3)]):
        store.insert_sample(sample(i, flow_lpm=flow, dp_bar=dp, total_l=i * 0.13), test.id)

    done = store.stop_test(test.id)
    assert done.status == DONE and done.ended_at is not None
    s = done.summary
    assert s["samples"] == 4
    assert s["total_l"] == pytest.approx(0.39)
    assert s["flow_lpm"] == {"avg": pytest.approx(8.0), "min": 7.0, "max": 9.0}
    assert s["dp_bar"] == {"avg": pytest.approx(0.3), "min": 0.2, "max": 0.4}
    assert s["p_in_bar"]["avg"] == pytest.approx(2.5)
    assert s["duration_s"] >= 0
    with pytest.raises(StorageError, match="이미 끝"):
        store.stop_test(test.id)
    with pytest.raises(StorageError, match="없습니다"):
        store.stop_test(999)
    assert store.start_test("필터B").id == test.id + 1  # 끝난 뒤에는 새 시험 가능
    kinds = [e["kind"] for e in store.list_events()]
    assert kinds == ["test_start", "test_stop", "test_start"]


def test_summary_of_empty_test(store):
    test = store.start_test("빈 시험")
    s = store.stop_test(test.id, ABORTED).summary
    assert s["samples"] == 0 and s["total_l"] is None and s["flow_lpm"]["avg"] is None


def test_update_and_list_and_search(store):
    ids = []
    for name in ["필터A-1", "필터B", "필터A-2", "100%_시험"]:
        t = store.start_test(name)
        store.stop_test(t.id)
        ids.append(t.id)
    assert [t.name for t in store.list_tests()] == ["100%_시험", "필터A-2", "필터B", "필터A-1"]
    assert [t.name for t in store.list_tests(search="필터A")] == ["필터A-2", "필터A-1"]
    assert [t.name for t in store.list_tests(search="%")] == ["100%_시험"]  # 와일드카드 아님
    assert [t.name for t in store.list_tests(limit=2, offset=1)] == ["필터A-2", "필터B"]
    assert store.count_tests() == 4 and store.count_tests("필터A") == 2

    t = store.update_test(ids[0], name="필터A-수정", note="메모 추가")
    assert (t.name, t.note) == ("필터A-수정", "메모 추가")
    assert store.update_test(ids[0], note="").note is None
    assert store.update_test(ids[0]).name == "필터A-수정"
    with pytest.raises(StorageError):
        store.update_test(ids[0], name=" ")
    with pytest.raises(StorageError):
        store.update_test(999, note="x")


def test_csv_content(store):
    test = store.start_test("필터A")
    store._db.execute("UPDATE tests SET started_at = ? WHERE id = ?", (T0.isoformat(), test.id))
    store.insert_sample(sample(0), test.id)
    wire = {"PT1": ChannelReading(ChannelState.WIRE_BREAK, 30000, 0.0, 0.0), "PT2": OK,
            "FT1": OK, "CT1": OK}  # fmt: skip
    store.insert_sample(
        sample(61.2, p_in_bar=None, dp_bar=None, temp_tank_c=None, flow_lpm=8.126,
               total_l=8.2551, channels=wire, status=(1 << 0) | (1 << 13)),
        test.id,
    )  # fmt: skip
    store.insert_sample(sample(30), None)  # 다른(대기) 데이터는 들어가지 않는다

    data = store.csv_bytes(test.id)
    assert data.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert tuple(rows[0]) == tuple(t.format(p="bar") for t in CSV_HEADER)
    # 표시 단위를 주면 압력 열의 머리글과 값이 그 단위로 나온다
    kgf = list(csv.reader(io.StringIO(store.csv_text(test.id, "kgf/cm2"))))
    assert kgf[0][2:5] == ["전단 압력(kgf/cm²)", "후단 압력(kgf/cm²)", "차압(kgf/cm²)"]
    assert kgf[1][2:6] == ["2.549", "2.345", "0.204", "8.00"]  # 2.5 bar = 2.549 kgf/cm²
    assert kgf[2][2:5] == ["", "2.345", ""]
    assert rows[0][0] == "시각" and rows[0][7] == "수온-필터 입구(℃)" and rows[0][10] == "상태"
    assert rows[1] == ["2026-12-21 09:30:00", "0", "2.500", "2.300", "0.200", "8.00", "0.00",
                       "22.00", "22.40", "250.0", "정상"]  # fmt: skip
    assert rows[2] == ["2026-12-21 09:31:01", "61", "", "2.300", "", "8.13", "8.26",
                       "22.00", "", "250.0", "PT1 단선; TT2 무응답"]  # fmt: skip
    assert len(rows) == 3
    assert b"\r\n" in data


def test_csv_filename_and_export(store, tmp_path):
    test = store.start_test('A/B:필터 "1"?')
    store._db.execute("UPDATE tests SET started_at = ? WHERE id = ?", (T0.isoformat(), test.id))
    store.insert_sample(sample(0), test.id)
    name = csv_filename(store.get_test(test.id))
    assert name == "0001_A_B_필터_1_20261221_0930.csv"
    path = store.export_csv(test.id, tmp_path / "usb" / "flowrig")
    assert path.name == name
    assert path.read_bytes() == store.csv_bytes(test.id)
    store.update_test(test.id, name="???")
    assert csv_filename(store.get_test(test.id)) == "0001_시험_20261221_0930.csv"


def test_purge_keeps_test_data(store):
    test = store.start_test("필터A")
    now = T0 + timedelta(days=40)
    store.insert_sample(sample(0), None)  # 40일 전 대기 → 삭제
    store.insert_sample(sample(1), test.id)  # 40일 전 시험 → 유지
    store.insert_sample(sample(86400 * 20), None)  # 20일 전 대기 → 유지
    assert store.purge_idle(30, now=now) == 1
    rows = list(store.iter_samples())
    assert [r["test_id"] for r in rows] == [test.id, None]
    assert store.purge_idle(30, now=now) == 0


def test_iter_samples_range(store):
    for i in range(10):
        store.insert_sample(sample(i), None)
    start = (T0 + timedelta(seconds=3)).isoformat(timespec="milliseconds")
    end = (T0 + timedelta(seconds=6)).isoformat(timespec="milliseconds")
    assert len(list(store.iter_samples(start=start, end=end))) == 4


def test_interrupted_test_can_be_resumed_or_stopped(tmp_path):
    path = tmp_path / "flowrig.db"
    store = Storage(path)
    assert store.mark_interrupted() is None
    test = store.start_test("필터A")
    for i in range(5):
        store.insert_sample(sample(i, total_l=i * 0.5), test.id)
    store.close()  # 종료 처리 없이 꺼짐

    store = Storage(path)
    found = store.mark_interrupted()
    assert found.id == test.id and found.status == INTERRUPTED
    with pytest.raises(StorageError, match="중단"):  # 정리 전에는 새 시험을 못 연다
        store.start_test("필터B")
    resumed, total = store.resume_test(test.id)
    assert resumed.status == RUNNING and total == 2.0
    with pytest.raises(StorageError):
        store.resume_test(test.id)
    store.close()

    store = Storage(path)
    store.mark_interrupted()
    stopped = store.stop_test(test.id, ABORTED)
    assert stopped.status == ABORTED
    # 꺼져 있던 시간은 빼고 마지막 측정 시각까지만 시험 시간으로 본다
    assert stopped.ended_at == (T0 + timedelta(seconds=4)).isoformat(timespec="milliseconds")
    assert stopped.summary["samples"] == 5
    assert json.loads(json.dumps(stopped.summary)) == stopped.summary
    store.close()


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL이 필요하다")
def test_data_survives_kill(tmp_path):
    """2단계 완료 기준: 강제 종료 후 재시작 시 데이터 유지."""
    path = tmp_path / "flowrig.db"
    script = textwrap.dedent(
        """
        import sys
        from datetime import datetime
        from tests.test_storage import sample, T0
        from flowrig.storage import Storage

        store = Storage(sys.argv[1])
        test = store.start_test("강제 종료 시험")
        i = 0
        while True:
            store.insert_sample(sample(i, total_l=i * 0.1), test.id)
            i += 1
            print(i, flush=True)
        """
    )
    root = os.path.dirname(os.path.dirname(__file__))
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path)], stdout=subprocess.PIPE, cwd=root, text=True
    )
    confirmed = 0
    deadline = time.monotonic() + 20
    while confirmed < 200 and time.monotonic() < deadline:
        confirmed = int(proc.stdout.readline())
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    proc.stdout.close()
    assert confirmed >= 200

    store = Storage(path)
    test = store.mark_interrupted()
    assert test is not None and test.name == "강제 종료 시험"
    rows = list(store.iter_samples(test_id=test.id))
    assert len(rows) >= confirmed  # 저장했다고 알린 것은 모두 남아 있다
    assert [r["total_l"] for r in rows[:3]] == pytest.approx([0.0, 0.1, 0.2])
    assert store._db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert store.stop_test(test.id, ABORTED).summary["samples"] == len(rows)
    store.close()
