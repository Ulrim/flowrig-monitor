"""전도도(CT1)를 설정에서 뺀 경우: 읽지 않고, 경보·통신 점검·CSV에 나오지 않는다."""

from flowrig.alarm import build_conditions
from flowrig.collector import Collector, TemperaturePoller
from flowrig.config import parse_config
from flowrig.drivers.simulator import create_sim_drivers
from flowrig.runtime import Runtime
from flowrig.storage import Storage


def make_collector(cfg, clock):
    ai, temp = create_sim_drivers(cfg)
    poller = TemperaturePoller(cfg, temp, clock=clock)
    poller.poll_once()
    return Collector(cfg, ai, poller, clock=clock)


def test_cycle_reads_three_channels(cfg3, clock):
    collector = make_collector(cfg3, clock)
    s = collector.run_cycle()
    assert list(s.channels) == ["PT1", "PT2", "FT1"]
    assert s.cond_us is None and s.status == 0
    assert s.p_in_bar is not None and s.flow_lpm is not None


def test_no_conductivity_alarms(cfg3, clock):
    collector = make_collector(cfg3, clock)
    s = collector.run_cycle()
    conds = build_conditions(cfg3, s, False, {}, {"TT1": 0.0, "TT2": 0.0})
    assert not [c.code for c in conds if "CT1" in c.code]
    assert not [c.code for c in conds if c.active]


def test_csv_has_no_conductivity_column(cfg3, clock):
    collector = make_collector(cfg3, clock)
    storage = Storage(cfg3.db_path)
    try:
        test = storage.start_test("필터A")
        storage.insert_sample(collector.run_cycle(), test.id)
        header, row = storage.csv_text(test.id).splitlines()[:2]
        assert "전도도" not in header
        assert len(header.split(",")) == len(row.split(",")) == 10
    finally:
        storage.close()


def test_diagnostics_lists_three_modules(cfg3):
    rt = Runtime(cfg3, None, Storage(cfg3.db_path))
    try:
        assert [m["key"] for m in rt.diagnostics()["modules"]] == ["PT1", "PT2", "FT1"]
    finally:
        rt.storage.close()


def test_conductivity_can_be_added_back(cfg3):
    data = cfg3.model_dump(mode="json", by_alias=True)
    data["channels"]["CT1"] = {
        "name": "전도도",
        "unit_id": 4,
        "min": 0,
        "max": 1000,
        "unit": "uS/cm",
    }
    assert parse_config(data).channel_keys == ("PT1", "PT2", "FT1", "CT1")
