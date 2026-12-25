import pytest

from flowrig.collector import Collector, TemperaturePoller
from flowrig.recorder import PURGE_EVERY_S, Recorder
from flowrig.storage import ABORTED, DONE, RUNNING, Storage, StorageError
from tests.test_collector import FixedTemp, ScriptedAI

FLOW = ((32992 - 30000) / 249 - 4) / 16 * 25


@pytest.fixture
def rig(cfg, clock):
    poller = TemperaturePoller(cfg, FixedTemp(), clock=clock)
    poller.poll_once()
    collector = Collector(cfg, ScriptedAI(clock), poller, clock=clock)
    storage = Storage(cfg.db_path)
    recorder = Recorder(cfg, storage, collector, clock=clock)

    def cycles(n: int) -> None:
        for _ in range(n):
            collector._publish(collector.run_cycle())
            clock.now += 1

    yield recorder, storage, collector, cycles
    storage.close()


def test_idle_then_test_then_idle(rig):
    recorder, storage, _, cycles = rig
    cycles(3)
    test = recorder.start_test("필터A", "8 L/min")
    assert recorder.current_test_id == test.id
    cycles(61)
    done = recorder.stop_test(test.id)
    cycles(2)
    assert recorder.current_test_id is None

    rows = list(storage.iter_samples())
    assert [r["test_id"] for r in rows] == [None] * 3 + [test.id] * 61 + [None] * 2
    in_test = [r for r in rows if r["test_id"] == test.id]
    assert in_test[0]["total_l"] == 0.0  # 시험 시작 시 0부터
    assert in_test[-1]["total_l"] == pytest.approx(FLOW)  # 60주기 = 1분
    assert done.status == DONE
    assert done.summary["samples"] == 61
    assert done.summary["total_l"] == pytest.approx(FLOW)
    assert done.summary["flow_lpm"]["avg"] == pytest.approx(FLOW)
    assert rows[0]["ma_ft1"] == pytest.approx((32992 - 30000) / 249)


def test_sample_read_before_start_is_not_attributed(rig, clock):
    recorder, storage, collector, _ = rig
    collector.run_cycle()
    clock.now += 1
    in_flight = collector.run_cycle()  # 시작 버튼 직전에 읽은 값(적산이 0이 아님)
    test = recorder.start_test("필터A")
    collector._publish(in_flight)
    clock.now += 1
    collector._publish(collector.run_cycle())
    rows = list(storage.iter_samples())
    assert [(r["test_id"], r["total_l"] == 0.0) for r in rows] == [(None, False), (test.id, True)]


def test_only_one_test_at_a_time(rig):
    recorder, _, _, _ = rig
    test = recorder.start_test("필터A")
    with pytest.raises(StorageError):
        recorder.start_test("필터B")
    assert recorder.current_test_id == test.id
    assert recorder.stop_test(test.id, aborted=True).status == ABORTED


def test_interrupted_test_resume_continues_total(cfg, clock):
    def build():
        poller = TemperaturePoller(cfg, FixedTemp(), clock=clock)
        poller.poll_once()
        collector = Collector(cfg, ScriptedAI(clock), poller, clock=clock)
        storage = Storage(cfg.db_path)
        return Recorder(cfg, storage, collector, clock=clock), storage, collector

    def cycle(collector):
        collector._publish(collector.run_cycle())
        clock.now += 1

    recorder, storage, collector = build()
    test = recorder.start_test("필터A")
    for _ in range(31):
        cycle(collector)
    storage.close()  # 전원 차단
    clock.now += 7200  # 두 시간 꺼져 있었다

    recorder, storage, collector = build()
    assert recorder.interrupted.id == test.id
    assert recorder.current_test_id is None
    cycle(collector)  # 결정 전에는 대기 데이터로 쌓인다
    assert recorder.resume_test(test.id).status == RUNNING
    assert recorder.interrupted is None
    assert recorder.elapsed_s() == pytest.approx(30.0)  # 마지막으로 기록된 경과에서 이어 간다
    for _ in range(30):
        cycle(collector)
    done = recorder.stop_test(test.id)
    assert done.summary["samples"] == 61
    # 꺼져 있던 시간은 시험 시간에 넣지 않는다: 30초 + 이어서 30초
    assert done.summary["duration_s"] == pytest.approx(60.0)
    elapsed = [r["elapsed_s"] for r in storage.iter_samples(test_id=test.id)]
    assert elapsed == [float(i) for i in range(31)] + [float(i) for i in range(30, 60)]
    # 30주기분 + 이어 붙인 첫 값 뒤의 29주기분
    assert done.summary["total_l"] == pytest.approx(FLOW * 59 / 60, rel=1e-6)
    storage.close()

    recorder, storage, _ = build()
    assert recorder.interrupted is None
    storage.close()


def break_inserts(storage) -> None:
    """측정값 저장만 실패하게 한다(디스크 가득 참 흉내). 다른 표는 그대로 쓸 수 있다."""
    with storage._lock, storage._db:
        storage._db.execute(
            "CREATE TRIGGER full BEFORE INSERT ON samples "
            "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
        )


def mend_inserts(storage) -> None:
    with storage._lock, storage._db:
        storage._db.execute("DROP TRIGGER full")


def test_storage_failure_is_buffered_and_reported(rig, caplog):
    """저장이 실패해도 수집은 계속되고, 값은 들고 있다가 저장이 되면 순서대로 넣는다."""
    recorder, storage, collector, cycles = rig
    caplog.set_level("INFO")
    test = recorder.start_test("필터A")
    cycles(3)
    assert recorder.status()["ok"] and recorder.status()["backlog"] == 0

    break_inserts(storage)
    cycles(2)
    st = recorder.status()
    assert st["ok"] and st["write_failures"] == 2 and st["backlog"] == 2  # 아직은 잠깐의 실패
    cycles(3)
    st = recorder.status()
    assert not st["ok"] and st["failing"] and st["write_failures"] == 5 and st["backlog"] == 5
    assert "full" in st["last_error"] and st["last_error_at"]
    assert caplog.text.count("측정값 저장 실패") == 1  # 주기마다 찍지 않는다
    assert len(list(storage.iter_samples())) == 3

    mend_inserts(storage)
    cycles(1)
    st = recorder.status()
    assert st["ok"] and st["write_failures"] == 0 and st["backlog"] == 0 and st["lost_samples"] == 0
    assert "저장이 다시 됩니다" in caplog.text
    rows = list(storage.iter_samples(test_id=test.id))
    assert len(rows) == 9  # 밀린 5주기까지 빠짐없이
    assert [r["elapsed_s"] for r in rows] == [float(i) for i in range(9)]  # 원래 순서대로
    assert [r["seq"] for r in rows] == sorted(r["seq"] for r in rows)
    done = recorder.stop_test(test.id)
    assert done.summary["samples"] == 9 and "lost_samples" not in done.summary


def test_long_storage_failure_counts_lost_samples(rig, monkeypatch):
    """들고 있을 수 있는 양을 넘기면 오래된 것부터 버리고, 그 수를 요약에 남긴다."""
    import flowrig.recorder

    monkeypatch.setattr(flowrig.recorder, "BACKLOG_MAX", 4)
    recorder, storage, collector, cycles = rig
    test = recorder.start_test("필터A")
    cycles(2)
    break_inserts(storage)
    cycles(7)
    st = recorder.status()
    assert st["backlog"] == 4 and st["lost_samples"] == 3
    mend_inserts(storage)
    cycles(1)
    done = recorder.stop_test(test.id)
    assert done.summary["samples"] == 2 + 4 + 1
    assert done.summary["lost_samples"] == 3
    assert done.summary["duration_s"] == pytest.approx(10.0)  # 시험 시간은 빠진 구간과 무관하다


def test_start_is_refused_when_storage_cannot_record(rig):
    recorder, storage, collector, cycles = rig
    break_inserts(storage)
    cycles(3)
    with pytest.raises(StorageError, match="저장하지 못하고"):
        recorder.start_test("필터A")
    assert recorder.current_test_id is None and storage.open_test() is None
    mend_inserts(storage)
    cycles(1)
    assert recorder.start_test("필터A").status == RUNNING


def test_start_is_refused_when_disk_is_nearly_full(cfg, clock):
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    free = [10 * 1024**3]
    storage = Storage(
        cfg.db_path, disk_usage=lambda _: usage(32 * 1024**3, 0, free[0]), clock=clock
    )
    poller = TemperaturePoller(cfg, FixedTemp(), clock=clock)
    collector = Collector(cfg, ScriptedAI(clock), poller, clock=clock)
    recorder = Recorder(cfg, storage, collector, clock=clock)
    test = recorder.start_test("필터A")
    free[0] = 100 * 1024**2
    clock.now += 60  # 남은 공간은 30초마다 다시 잰다
    st = recorder.status()
    assert st["low_space"] and st["free_bytes"] == 100 * 1024**2 and st["ok"]
    collector._publish(collector.run_cycle())  # 진행 중인 시험은 끊지 않는다
    assert recorder.stop_test(test.id).summary["samples"] == 1
    with pytest.raises(StorageError, match=r"저장 공간이 부족.*100 MB"):
        recorder.start_test("필터B")
    storage.close()


def test_stop_failure_keeps_recording(rig, monkeypatch):
    """종료 처리가 실패하면 시험은 계속 기록된다(기록이 끊긴 채 '진행 중'으로 남지 않는다)."""
    recorder, storage, collector, cycles = rig
    test = recorder.start_test("필터A")
    cycles(2)

    def fail(*args, **kwargs):
        raise OSError("쓰기 실패")

    monkeypatch.setattr(storage, "stop_test", fail)
    with pytest.raises(OSError):
        recorder.stop_test(test.id)
    assert recorder.current_test_id == test.id
    monkeypatch.undo()
    cycles(2)
    assert recorder.stop_test(test.id).summary["samples"] == 4


def test_delete_test(rig):
    recorder, storage, collector, cycles = rig
    test = recorder.start_test("필터A")
    cycles(3)
    with pytest.raises(StorageError, match="진행 중|끝나지"):
        recorder.delete_test(test.id)
    recorder.stop_test(test.id)
    cycles(2)
    assert recorder.delete_test(test.id).name == "필터A"
    assert storage.count_tests() == 0
    assert all(r["test_id"] is None for r in storage.iter_samples())


def test_daily_purge_runs_off_the_collector_thread(rig, clock, monkeypatch):
    import threading

    recorder, storage, _, cycles = rig
    calls = []

    def purge(days):
        calls.append((days, threading.current_thread().name))
        return 0

    monkeypatch.setattr(storage, "purge_idle", purge)
    cycles(3)
    recorder.wait_idle()
    assert calls == [(30, "flowrig-purge")]  # 시작 직후 한 번, 수집 스레드 밖에서
    clock.now += PURGE_EVERY_S
    cycles(2)
    recorder.wait_idle()
    assert [c[0] for c in calls] == [30, 30]
