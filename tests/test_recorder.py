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


def test_sample_read_before_start_is_not_attributed(rig):
    recorder, storage, collector, _ = rig
    collector.run_cycle()
    in_flight = collector.run_cycle()  # 시작 버튼 직전에 읽은 값(적산이 0이 아님)
    test = recorder.start_test("필터A")
    collector._publish(in_flight)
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

    recorder, storage, collector = build()
    test = recorder.start_test("필터A")
    for _ in range(31):
        collector._publish(collector.run_cycle())
    storage.close()  # 전원 차단

    recorder, storage, collector = build()
    assert recorder.interrupted.id == test.id
    assert recorder.current_test_id is None
    collector._publish(collector.run_cycle())  # 결정 전에는 대기 데이터로 쌓인다
    assert recorder.resume_test(test.id).status == RUNNING
    assert recorder.interrupted is None
    for _ in range(30):
        collector._publish(collector.run_cycle())
    done = recorder.stop_test(test.id)
    assert done.summary["samples"] == 61
    # 30주기분 + 이어 붙인 첫 값 뒤의 29주기분
    assert done.summary["total_l"] == pytest.approx(FLOW * 59 / 60, rel=1e-6)
    storage.close()

    recorder, storage, _ = build()
    assert recorder.interrupted is None
    storage.close()


def test_storage_failure_does_not_raise(rig, monkeypatch, caplog):
    recorder, storage, collector, cycles = rig
    calls = 0

    def broken(sample, test_id):
        nonlocal calls
        calls += 1
        raise OSError("디스크 가득 참")

    caplog.set_level("INFO")
    monkeypatch.setattr(storage, "insert_sample", broken)
    cycles(5)
    assert calls == 5
    assert caplog.text.count("측정값 저장 실패") == 1  # 주기마다 찍지 않는다
    monkeypatch.undo()
    cycles(1)
    assert len(list(storage.iter_samples())) == 1
    assert "저장이 다시 됩니다" in caplog.text


def test_daily_purge(rig, clock, monkeypatch):
    recorder, storage, _, cycles = rig
    calls = []
    monkeypatch.setattr(storage, "purge_idle", lambda days: calls.append(days) or 0)
    cycles(3)
    assert calls == [30]  # 시작 직후 한 번
    clock.now += PURGE_EVERY_S
    cycles(2)
    assert calls == [30, 30]
