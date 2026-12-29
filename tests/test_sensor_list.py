"""센서 추가하기와 빼기: 추가하지 않은 센서는 읽지 않고, 경보도 내지 않는다."""

import pytest

from flowrig.alarm import build_conditions
from flowrig.collector import Collector, TemperaturePoller
from flowrig.config import (
    ConfigError,
    assign_module,
    config_file_data,
    parse_config,
    remove_sensor,
)
from flowrig.convert import describe_status
from flowrig.modscan import diagnose
from flowrig.pump.interlocks import Interlocks
from tests.test_api import app, local, wait_for  # noqa: F401
from tests.test_collector import FixedTemp, ScriptedAI
from tests.test_storage import store  # noqa: F401

LEVEL = {"name": "수위", "unit": "cm", "min": 0, "max": 200}


def only(cfg, *keep):
    for key in ("PT1", "PT2", "FT1", "TT1", "TT2"):
        if key not in keep:
            cfg = remove_sensor(cfg, key)
    return cfg


def collector(cfg, clock):
    ai = ScriptedAI()
    return ai, Collector(cfg, ai, TemperaturePoller(cfg, FixedTemp(), clock=clock), clock=clock)


def test_removed_sensors_are_not_read_or_reported(cfg3, clock, store):  # noqa: F811
    cfg = only(cfg3, "PT1")
    ai, c = collector(cfg, clock)
    s = c.run_cycle()
    assert set(ai.calls) == {1}
    assert s.p_in_bar is not None and s.p_out_bar is None and s.flow_lpm is None
    assert describe_status(s.status) == "정상" and s.total_l == 0
    codes = {x.code for x in build_conditions(cfg, s, True, {"PT1": None}, {}) if x.active}
    assert not codes
    assert not any(
        "TT" in x.code or "PT2" in x.code for x in build_conditions(cfg, s, True, {}, {})
    )
    store.insert_sample(s, None)
    (row,) = store.iter_samples()
    assert row["ma_pt1"] is not None and row["ma_pt2"] is None


def test_a_rig_with_no_sensor_at_all_still_runs(cfg3, clock):
    s = collector(only(cfg3), clock)[1].run_cycle()
    assert s.channels == {} and s.status == 0


def test_range_and_calibration_come_back_when_added_again(cfg3):
    data = cfg3.model_dump(by_alias=True)
    data["channels"]["FT1"].update(max=40, cal_gain=1.01)
    gone = remove_sensor(parse_config(data), "FT1")
    back = assign_module(gone, 6, "FT1")
    ft = back.channels["FT1"]
    assert (ft.unit_id, ft.max, ft.cal_gain, back.unused_sensors) == (6, 40, 1.01, [])
    assert assign_module(gone, 6, "FT1", limits=(0, 30)).channels["FT1"].max == 30


def test_number_of_a_removed_sensor_is_free(cfg3):
    cfg = assign_module(remove_sensor(cfg3, "PT2"), 2, extra=LEVEL)
    assert cfg.extra_sensors[0].unit_id == 2
    back = assign_module(cfg, 5, "PT2")
    assert back.channels["PT2"].unit_id == 5 and back.extra_sensors[0].unit_id == 2


def test_own_sensor_changes_places(cfg3):
    cfg = assign_module(cfg3, 5, extra=LEVEL)
    moved = assign_module(cfg, 7, extra=LEVEL, moved_from=5)
    assert [e.unit_id for e in moved.extra_sensors] == [7]
    swapped = assign_module(cfg, 1, extra=LEVEL, moved_from=5)
    assert swapped.extra_sensors[0].unit_id == 1 and swapped.channels["PT1"].unit_id == 5
    two = assign_module(cfg, 6, extra={**LEVEL, "name": "pH"})
    both = assign_module(two, 6, extra=LEVEL, moved_from=5)
    assert {e.name: e.unit_id for e in both.extra_sensors} == {"수위": 6, "pH": 5}


def test_temperature_without_a_module(cfg3):
    cfg = assign_module(assign_module(cfg3, 4, "TT1"), None, "TT1")
    assert cfg.temperature["TT1"].module is None and cfg.unused_sensors == []


def test_file_stays_readable_by_older_versions_when_nothing_is_removed(cfg3):
    assert "unused_sensors" not in config_file_data(cfg3)
    assert config_file_data(remove_sensor(cfg3, "TT2"))["unused_sensors"] == ["TT2"]
    with pytest.raises(ConfigError):
        remove_sensor(cfg3, "CT1")


def test_scan_does_not_miss_a_removed_sensor(cfg3):
    good = [
        {"unit_id": u, "good": 1, "tries": 1, "broken": [], "raw": 32000, "ma": 8.0} for u in (1, 3)
    ]
    text = str(diagnose(good, remove_sensor(cfg3, "PT2"), 10))
    assert "2번" not in text


def test_pump_needs_its_sensors(cfg3, clock):
    data = remove_sensor(cfg3, "FT1").model_dump(by_alias=True)
    data["pump"].update(enabled=True, ieee_address="0x00124b0012345678")
    with pytest.raises(ConfigError, match="펌프를 쓰는 동안"):
        parse_config(data)
    # 그래도 값이 없는 채로 판단하게 되면 켜지 못하게 한다
    cfg = only(cfg3, "TT1")
    s = collector(cfg, clock)[1].run_cycle()
    codes = {t.cause for t in Interlocks.blockers(s, cfg, False)}
    assert {"pressure_sensor", "flow_sensor"} <= codes


def test_adding_and_removing_on_screen(local):  # noqa: F811
    for key in ("TT2", "PT2"):
        assert local.post("/api/modules/remove", json={"key": key}).status_code == 200
    r = local.post("/api/modules/assign", json={"unit_id": 9, "extra": LEVEL})
    assert r.status_code == 200

    def live():
        return local.get("/api/status").json()

    wait_for(lambda: live()["extras"] and live()["extras"][0]["value"] is not None)
    s = live()
    assert sorted(s["unused_sensors"]) == ["PT2", "TT2"] and "PT2" not in s["channels"]
    assert (s["extras"][0]["name"], s["extras"][0]["unit"]) == ("수위", "cm")
    assert local.post("/api/calibration/zero", json={}).status_code in (400, 409, 422)
    assert local.post("/api/modules/remove", json={"unit_id": 9}).status_code == 200
    assert local.get("/api/config").json()["extra_sensors"] == []
    r = local.post("/api/modules/assign", json={"unit_id": 9, "key": "PT2", "min": 0, "max": 16})
    assert r.json()["config"]["channels"]["PT2"]["max"] == 16
    assert (
        local.post("/api/modules/assign", json={"key": "TT2"}).json()["config"]["unused_sensors"]
        == []
    )
    assert local.post("/api/modules/remove", json={}).status_code == 422


def test_removing_is_refused_during_a_test(local):  # noqa: F811
    assert local.post("/api/tests", json={"name": "필터A"}).status_code == 201
    assert local.post("/api/modules/remove", json={"key": "PT2"}).status_code == 409
