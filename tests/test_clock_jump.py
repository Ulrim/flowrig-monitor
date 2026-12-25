"""시계 전지가 없는 장치: 벽시계가 앞뒤로 뛰어도 시험 기록이 틀어지지 않는다.

또 저장 상태·경보 내역이 화면용 자료(Runtime)에 실리는지 확인한다.
"""

import csv
import io

import pytest

from flowrig.runtime import Runtime
from flowrig.storage import Storage, StorageError
from tests.test_recorder import break_inserts, mend_inserts


class Rig:
    def __init__(self, cfg, clock, wall) -> None:
        self.cfg, self.clock, self.wall = cfg, clock, wall
        self.boot()

    def boot(self) -> None:
        self.storage = Storage(self.cfg.db_path)
        self.rt = Runtime(self.cfg, None, self.storage, clock=self.clock, env={})

    def power_cut(self) -> None:
        self.storage.close()

    def run(self, seconds: int) -> None:
        for _ in range(seconds):
            self.rt.poller.poll_once()
            self.rt.collector._publish(self.rt.collector.run_cycle())
            self.clock.now += 1
            self.wall.jump(1)

    def csv_rows(self, test_id: int) -> list[list[str]]:
        return list(csv.reader(io.StringIO(self.storage.csv_text(test_id))))[1:]


@pytest.fixture
def rig(cfg, clock, wall):
    r = Rig(cfg, clock, wall)
    yield r
    r.storage.close()


def test_clock_set_forward_during_test(rig):
    """시험 도중 인터넷 시각 맞춤으로 시계가 5일 앞으로 뛴다: 시험 시간은 실제 지난 120초."""
    rig.run(3)
    test = rig.rt.start_test("필터A", None, None)
    rig.run(60)
    rig.wall.jump(5 * 86400)
    rig.run(1)
    assert rig.rt.status()["test"]["elapsed_s"] == pytest.approx(61.0, abs=1.0)  # 튀지 않는다
    rig.run(59)
    done = rig.rt.stop_test(test.id)
    assert done.summary["samples"] == 120
    assert done.summary["duration_s"] == pytest.approx(120.0)
    rows = rig.csv_rows(test.id)
    assert [int(r[1]) for r in rows] == list(range(120))  # 경과(초)는 1초씩
    assert rows[59][0][:10] == "2026-12-21" and rows[60][0][:10] == "2026-12-26"  # 시각은 그대로
    total = [float(r[6]) for r in rows]
    assert total == sorted(total) and total[-1] == pytest.approx(8.0 * 119 / 60, rel=0.05)
    events = [e["detail"] for e in rig.storage.list_events() if e["kind"] == "clock_jump"]
    assert events == ["시계가 432000초 앞으로 바뀜"]


def test_recent_values_survive_a_clock_jump(rig):
    """시계가 뛴 직후에도 영점 맞춤·전류 측정이 '값이 부족합니다'로 거절되지 않는다."""
    rig.run(12)
    rig.wall.jump(3 * 3600)
    rig.run(1)
    assert rig.rt.measure_current("PT1")["samples"] >= 3
    assert "zero_after" in rig.rt.zero(force=True)
    rig.wall.jump(-6 * 3600)
    rig.run(1)
    assert rig.rt.measure_current("PT1")["samples"] >= 3


def test_power_cut_then_clock_back_then_resume(rig):
    """30분 기록 → 전원 차단 → 시계가 20분 전으로 돌아간 채 '이어서 기록' → 10분 더."""
    test = rig.rt.start_test("필터A", None, None)
    rig.run(1800)
    rig.power_cut()
    rig.clock.now += 5  # 멈추지 않는 시계는 재부팅하면 아무 값에서나 다시 시작한다
    rig.wall.jump(-1200)
    rig.boot()
    assert rig.rt.status()["storage"]["clock_suspect"] is True
    assert rig.rt.status()["interrupted"]["id"] == test.id
    rig.run(2)
    rig.rt.resume_test(test.id)
    assert rig.rt.status()["test"]["elapsed_s"] == pytest.approx(1799.0, abs=0.5)
    rig.run(600)
    done = rig.rt.stop_test(test.id)

    rows = rig.csv_rows(test.id)
    assert done.summary["samples"] == len(rows) == 2400
    totals = [float(r[6]) for r in rows]
    elapsed = [int(r[1]) for r in rows]
    assert totals == sorted(totals)  # 적산이 줄어드는 지점이 없다
    assert elapsed == sorted(elapsed) and elapsed[-1] == 2398
    assert done.summary["total_l"] == pytest.approx(totals[-1], abs=0.01)  # 요약은 마지막 값
    assert done.summary["total_l"] == pytest.approx(8.0 * 2398 / 60, rel=0.05)
    assert done.summary["duration_s"] == pytest.approx(2399.0)
    assert rows[1800][0] < rows[1799][0]  # 기록된 시각은 실제로 되돌아가 있다
    series = rig.storage.series(test_id=test.id)
    assert series["t"] == sorted(series["t"]) and len(set(series["t"])) == len(series["t"])
    kinds = [e["kind"] for e in rig.storage.list_events()]
    assert "clock_suspect" in kinds


def test_clock_set_back_while_running(rig):
    test = rig.rt.start_test("필터A", None, None)
    rig.run(30)
    rig.wall.jump(-3600)
    rig.run(30)
    done = rig.rt.stop_test(test.id)
    assert done.summary["duration_s"] == pytest.approx(60.0)
    rows = list(rig.storage.iter_samples(test_id=test.id))
    assert [r["elapsed_s"] for r in rows] == [float(i) for i in range(60)]
    assert [r["total_l"] for r in rows] == sorted(r["total_l"] for r in rows)
    assert done.ended_at < done.started_at  # 벽시계 기준으로는 끝이 시작보다 앞이지만 요약은 맞다


def test_status_carries_storage_state_and_storage_alarms(rig):
    rig.run(2)
    st = rig.rt.status()["storage"]
    assert st["ok"] and st["backlog"] == 0 and st["lost_samples"] == 0 and not st["low_space"]
    assert st["integrity"] == "ok" and st["free_bytes"] > 0
    assert rig.rt.status()["alarms"] == []

    break_inserts(rig.storage)
    # 저장소 전체가 못 쓰는 상황: 경보 기록도 실패하지만 화면에는 떠야 한다
    with rig.storage._lock, rig.storage._db:
        rig.storage._db.execute(
            "CREATE TRIGGER full2 BEFORE INSERT ON alarms "
            "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
        )
    rig.run(4)
    status = rig.rt.status()
    assert not status["storage"]["ok"] and status["storage"]["backlog"] == 4
    (alarm,) = status["alarms"]
    assert alarm["code"] == "STORAGE_FAIL" and "저장하지 못하고" in alarm["message"]
    with pytest.raises(StorageError, match="저장하지 못하고"):
        rig.rt.start_test("필터A", None, None)

    mend_inserts(rig.storage)
    rig.run(7)  # 회복 뒤 5초 이상 정상이면 해제
    status = rig.rt.status()
    assert status["storage"]["ok"] and status["alarms"] == []
    assert len(list(rig.storage.iter_samples())) == 2 + 4 + 7  # 밀린 값도 다 들어갔다


def test_disk_low_alarm(cfg, clock, wall):
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    storage = Storage(cfg.db_path, disk_usage=lambda _: usage(32 * 1024**3, 0, 200 * 1024**2))
    rt = Runtime(cfg, None, storage, clock=clock, env={})
    rt.poller.poll_once()
    rt.collector._publish(rt.collector.run_cycle())
    (alarm,) = rt.status()["alarms"]
    assert (alarm["code"], alarm["value"], alarm["threshold"]) == ("DISK_LOW", 200, 500)
    assert alarm["message"] == "저장 공간이 부족합니다"
    assert rt.status()["storage"]["ok"]  # 기록은 되고 있다
    storage.close()


def test_alarm_already_active_when_test_starts_is_in_its_history(rig):
    """센서가 죽은 채 시작한 시험이 '경보 없음'으로 남지 않는다."""
    rig.rt.config.sim.no_response = ["PT1"]
    rig.run(8)
    assert [a["code"] for a in rig.rt.status()["alarms"]] == ["COMM_PT1"]
    test = rig.rt.start_test("필터A", None, None)
    rig.run(5)
    rig.rt.stop_test(test.id)
    history = rig.storage.list_test_alarms(test.id)
    assert [(a["code"], a["active_at_start"]) for a in history] == [("COMM_PT1", True)]
    assert rig.storage.list_alarms(test_id=test.id) == []  # 시험 중에 '발생한' 것은 없다
    assert [a["code"] for a in rig.storage.list_alarms()] == ["COMM_PT1"]  # 전체 이력


def test_runtime_delete_test(rig):
    test = rig.rt.start_test("필터A", None, None)
    rig.run(3)
    with pytest.raises(StorageError):
        rig.rt.delete_test(test.id)
    rig.rt.stop_test(test.id)
    rig.run(1)
    rig.rt.delete_test(test.id)
    assert rig.storage.count_tests() == 0
