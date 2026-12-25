"""경보: 오류 재현 스위치로 모든 경보 코드의 발생·해제를 확인한다 (5단계 완료 기준)."""

import pytest

from flowrig.alarm import CLEAR_AFTER_S, FLOW_LOW_HOLD_S
from flowrig.runtime import Runtime
from flowrig.storage import Storage


class Rig:
    def __init__(self, cfg, clock) -> None:
        self.clock = clock
        self.storage = Storage(cfg.db_path)
        self.rt = Runtime(cfg, None, self.storage, clock=clock, env={})

    def run(self, seconds: int) -> list[str]:
        """seconds만큼 주기를 돌리고 활성 경보 코드를 돌려준다."""
        for _ in range(seconds):
            self.rt.poller.poll_once()
            self.rt.collector._publish(self.rt.collector.run_cycle())
            self.clock.now += 1
        return sorted(a.code for a in self.rt.alarms.active())

    def switch(self, **sim) -> None:
        for name, value in sim.items():
            setattr(self.rt.config.sim, name, value)


@pytest.fixture
def rig(cfg, clock):
    r = Rig(cfg, clock)
    yield r
    r.storage.close()


CASES = [
    ({"temp_spike": True}, ["TEMP_HIGH"], 60),
    ({"dp_high": True}, ["DP_HIGH"], 2),
    ({"p_in_high": True}, ["PIN_HIGH"], 2),
    *[({"wire_break": [k]}, [f"WIRE_BREAK_{k}"], 2) for k in ("PT1", "PT2", "FT1", "CT1")],
    *[({"over_range": [k]}, [f"OVER_RANGE_{k}"], 2) for k in ("PT1", "PT2", "FT1", "CT1")],
    *[({"no_response": [k]}, [f"COMM_{k}"], 7) for k in ("PT1", "PT2", "FT1", "CT1")],
    *[({"temp_no_response": [k]}, [f"TEMP_COMM_{k}"], 12) for k in ("TT1", "TT2")],
]


@pytest.mark.parametrize(("switch", "codes", "seconds"), CASES, ids=[c[1][0] for c in CASES])
def test_alarm_raises_and_clears(rig, switch, codes, seconds):
    assert rig.run(3) == []
    rig.switch(**switch)
    assert rig.run(seconds) == codes

    (row,) = rig.storage.list_alarms(active=True)
    assert row["code"] == codes[0] and row["cleared_at"] is None
    assert row["message"] and row["threshold"] is not None

    off = {k: ([] if isinstance(v, list) else False) for k, v in switch.items()}
    rig.switch(**off)
    assert rig.run(int(CLEAR_AFTER_S) - 1) == codes  # 5초가 되기 전에는 유지
    assert rig.run(3) == []
    assert rig.storage.list_alarms(active=True) == []
    (row,) = rig.storage.list_alarms()
    assert row["cleared_at"] is not None


def test_flow_low_only_during_test_after_10s(rig):
    rig.switch(flow_low=True)
    assert rig.run(20) == []  # 시험 중이 아니면 판정하지 않는다
    test = rig.rt.start_test("필터A", None, None)
    assert rig.run(int(FLOW_LOW_HOLD_S)) == []  # 10초가 되기 전
    assert rig.run(2) == ["FLOW_LOW"]
    (row,) = rig.storage.list_alarms(active=True)
    assert row["test_id"] == test.id and row["value"] == pytest.approx(0.3, abs=0.05)
    rig.switch(flow_low=False)
    assert rig.run(7) == []


def test_flow_dip_shorter_than_10s_is_ignored(rig):
    rig.rt.start_test("필터A", None, None)
    rig.switch(flow_low=True)
    rig.run(8)
    rig.switch(flow_low=False)
    rig.run(2)
    rig.switch(flow_low=True)
    assert rig.run(8) == []
    assert rig.storage.list_alarms() == []


def test_flow_low_clears_when_test_stops(rig):
    test = rig.rt.start_test("필터A", None, None)
    rig.switch(flow_low=True)
    assert rig.run(12) == ["FLOW_LOW"]
    rig.rt.stop_test(test.id)
    assert rig.run(7) == []


def test_condition_flapping_does_not_clear(rig):
    rig.switch(dp_high=True)
    assert rig.run(2) == ["DP_HIGH"]
    for _ in range(4):  # 3초 정상, 1초 이상을 되풀이: 5초 연속 정상이 아니므로 유지
        rig.switch(dp_high=False)
        assert rig.run(3) == ["DP_HIGH"]
        rig.switch(dp_high=True)
        assert rig.run(1) == ["DP_HIGH"]
    assert len(rig.storage.list_alarms()) == 1  # 한 건으로 이어진다


def test_wire_break_and_comm_are_separate(rig):
    rig.switch(wire_break=["PT1"], no_response=["FT1"])
    assert rig.run(7) == ["COMM_FT1", "WIRE_BREAK_PT1"]
    status = rig.rt.status()
    assert {a["code"] for a in status["alarms"]} == {"COMM_FT1", "WIRE_BREAK_PT1"}
    assert status["values"]["p_in_bar"] is None and status["values"]["dp_bar"] is None
    assert status["channels"]["FT1"]["state"] == "no_response"


def test_alarms_left_open_by_crash_are_closed_on_start(cfg, clock):
    rig = Rig(cfg, clock)
    rig.switch(dp_high=True)
    assert rig.run(2) == ["DP_HIGH"]
    rig.storage.close()  # 해제 기록 없이 꺼짐

    rig = Rig(cfg, clock)
    assert rig.storage.list_alarms(active=True) == []
    assert rig.run(2) == []
    assert len(rig.storage.list_alarms()) == 1
    rig.storage.close()


def test_alarm_storage_failure_does_not_stop_collection(rig, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("디스크 오류")

    monkeypatch.setattr(rig.storage, "raise_alarm", broken)
    rig.switch(dp_high=True)
    assert rig.run(2) == ["DP_HIGH"]  # 기록은 못 해도 화면에는 뜬다
    rig.switch(dp_high=False)
    assert rig.run(7) == []


def test_alarm_of_removed_condition_is_cleared(cfg, clock):
    """설정에서 뺀 채널의 경보는 더 판정할 수 없으므로 바로 해제한다(영원히 남지 않는다)."""
    from flowrig.alarm import AlarmEngine, Condition

    storage = Storage(cfg.db_path)
    engine = AlarmEngine(storage, clock=clock)
    wire = Condition("WIRE_BREAK_CT1", True, "전도도 센서 단선", 0.0, 3.6)
    temp = Condition("TEMP_HIGH", True, "수온이 높습니다", 45.0, 40.0)
    assert [a.code for a in engine.update([wire, temp], None)] == ["WIRE_BREAK_CT1", "TEMP_HIGH"]
    clock.now += 1
    assert [a.code for a in engine.update([temp], None)] == ["TEMP_HIGH"]
    rows = {r["code"]: r for r in storage.list_alarms()}
    assert rows["WIRE_BREAK_CT1"]["cleared_at"] is not None
    assert rows["TEMP_HIGH"]["cleared_at"] is None
    # 다시 조건에 들어오면 새 경보로 뜬다
    assert len(engine.update([wire, temp], None)) == 2
    assert storage.count_alarms() == 3
    storage.close()


def test_storage_conditions(cfg, clock):
    from flowrig.alarm import build_conditions
    from flowrig.collector import Collector, TemperaturePoller
    from tests.test_collector import FixedTemp, ScriptedAI

    poller = TemperaturePoller(cfg, FixedTemp(), clock=clock)
    poller.poll_once()
    sample = Collector(cfg, ScriptedAI(clock), poller, clock=clock).run_cycle()
    silent = {"TT1": 0.0, "TT2": 0.0}

    def active(storage):
        conditions = build_conditions(cfg, sample, False, {}, silent, storage=storage)
        return {c.code: c for c in conditions if c.active}

    codes = {c.code for c in build_conditions(cfg, sample, False, {}, silent)}
    assert not {"STORAGE_FAIL", "STORAGE_DAMAGED", "DISK_LOW"} & codes  # 상태를 안 주면 판정 안 함
    ok = {"failing": False, "integrity": "ok", "low_space": False, "free_bytes": 10 * 1024**3,
          "low_space_limit_bytes": 500 * 1024**2, "write_failures": 0}  # fmt: skip
    assert active(ok) == {}
    assert set(active({**ok, "failing": True, "write_failures": 7})) == {"STORAGE_FAIL"}
    assert set(active({**ok, "integrity": "bad"})) == {"STORAGE_DAMAGED"}
    low = active({**ok, "low_space": True, "free_bytes": 100 * 1024**2})["DISK_LOW"]
    assert (low.value, low.threshold) == (100, 500)
    assert active({**ok, "integrity": "checking", "free_bytes": None}) == {}
