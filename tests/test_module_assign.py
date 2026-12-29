"""모듈 번호마다 어떤 센서인지 화면에서 정하기."""

import pytest

from flowrig.collector import Collector, TemperaturePoller
from flowrig.config import (
    ConfigError,
    ModuleInUseError,
    assign_module,
    config_file_data,
    parse_config,
    remove_sensor,
)
from flowrig.convert import ChannelState
from flowrig.drivers.base import DriverError
from flowrig.modscan import diagnose
from tests.test_api import app, local, wait_for  # noqa: F401
from tests.test_collector import FixedTemp, ScriptedAI

LEVEL = {"name": "수위", "unit": "cm", "min": 0, "max": 200}


def units(cfg):
    out = {k: c.unit_id for k, c in cfg.channels.items()}
    out |= {k: m.unit_id for k, m in cfg.temperature_modules.items()}
    return out | {e.name: e.unit_id for e in cfg.extra_sensors}


def test_sensor_moves_to_an_empty_number(cfg3):
    assert units(assign_module(cfg3, 7, "FT1")) == {"PT1": 1, "PT2": 2, "FT1": 7}


def test_sensors_swap_when_the_number_is_taken(cfg3):
    assert units(assign_module(cfg3, 1, "FT1")) == {"PT1": 3, "PT2": 2, "FT1": 1}


def test_used_number_is_refused_instead_of_moving_the_old_sensor_somewhere(cfg3):
    """다른 번호를 지어내면 그 모듈의 값이 엉뚱한 센서로 기록된다."""
    for change in ({"key": "TT1"}, {"extra": LEVEL}):
        with pytest.raises(ModuleInUseError, match="3번은 지금 유량"):
            assign_module(cfg3, 3, **change)
        cfg = assign_module(cfg3, 3, **change, replace=True)
        assert cfg.unused_sensors == ["FT1"]
        assert set(units(cfg).values()) == {1, 2, 3}


def test_removed_sensor_takes_no_number_from_the_others(cfg3):
    cfg = assign_module(remove_sensor(cfg3, "PT2"), 3, "PT2", replace=True)
    assert cfg.unused_sensors == ["FT1"]
    assert cfg.channels["PT1"].unit_id == 1 and cfg.channels["PT2"].unit_id == 3
    with pytest.raises(ModuleInUseError, match="수위"):
        assign_module(assign_module(cfg3, 5, extra=LEVEL), 5, "TT1")


def test_temperature_range_survives_a_move(cfg3):
    data = assign_module(cfg3, 4, "TT1").model_dump(by_alias=True)
    data["temperature"]["TT1"]["module"].update(min=-10, max=70)
    cfg = assign_module(parse_config(data), 6, "TT1")
    assert (cfg.temperature["TT1"].module.min, cfg.temperature["TT1"].module.max) == (-10, 70)


def test_own_sensor_is_added_changed_and_removed(cfg3):
    cfg = assign_module(cfg3, 5, extra=LEVEL)
    assert units(cfg)["수위"] == 5
    cfg = assign_module(cfg, 5, extra={**LEVEL, "max": 300})
    assert [e.max for e in cfg.extra_sensors] == [300]
    assert "extra_sensors" in config_file_data(cfg)
    gone = assign_module(cfg, 5)
    assert gone == cfg3
    assert "extra_sensors" not in config_file_data(gone)


def test_bad_choices_are_refused(cfg3):
    with pytest.raises(ConfigError, match="모듈 번호"):
        assign_module(cfg3, None, "PT1")
    with pytest.raises(ConfigError, match="max"):
        assign_module(cfg3, 5, extra={**LEVEL, "max": 0})
    with pytest.raises(ConfigError, match="모르는"):
        assign_module(cfg3, 5, "ZZ9")


def test_own_sensors_are_read_without_holding_up_the_others(cfg3, clock):
    cfg = cfg3
    for unit in (5, 6, 7):
        cfg = assign_module(cfg, unit, extra={**LEVEL, "name": f"수위{unit}"})
    ai = ScriptedAI(clock, read_s=0.001)
    ai.values |= {5: 30000 + 12 * 249, 6: DriverError("무응답"), 7: 30000 + 20 * 249}
    collector = Collector(cfg, ai, TemperaturePoller(cfg, FixedTemp(), clock=clock), clock=clock)
    for _ in range(4):
        before = ai.calls.count(6)
        s = collector.run_cycle()
        assert ai.calls.count(6) - before <= 2  # 대답 없는 것은 한 주기에 하나만 기다린다
        assert s.p_in_bar is not None and s.flow_lpm is not None
    got = collector.extra_readings
    assert got[5].value == pytest.approx(100) and got[7].value == pytest.approx(200)
    assert got[6].state is ChannelState.NO_RESPONSE


def test_module_that_went_quiet_is_reported_first(cfg3):
    good = {"unit_id": 1, "good": 1, "tries": 1, "broken": [], "raw": 30996, "ma": 4.0}
    top = diagnose([good], cfg3, 10, lost=[2, 3])[0]
    assert "2번, 3번" in top["title"] and "끊겼습니다" in top["title"]


def test_assigning_on_screen_applies_at_once(local):  # noqa: F811
    r = local.post("/api/modules/assign", json={"unit_id": 8, "extra": LEVEL})
    assert r.status_code == 200, r.text

    def row():
        d = local.get("/api/diagnostics").json()
        return next((m for m in d["modules"] if m["unit_id"] == 8), {})

    wait_for(lambda: row().get("state") == "ok")
    assert row()["name"] == "수위" and row()["value"] == pytest.approx(100, abs=1)
    r = local.post("/api/modules/assign", json={"unit_id": 8, "key": "PT1"})
    assert r.json()["config"]["channels"]["PT1"]["unit_id"] == 8
    gone = local.post("/api/modules/assign", json={"unit_id": 8})
    assert gone.json()["config"]["unused_sensors"] == ["PT1"]
    both = local.post("/api/modules/assign", json={"unit_id": 9, "key": "PT1", "extra": LEVEL})
    assert both.status_code == 422


def test_used_number_needs_a_second_press(local):  # noqa: F811
    body = {"unit_id": 3, "extra": LEVEL}
    r = local.post("/api/modules/assign", json=body)
    assert r.status_code == 409 and r.json()["code"] == "module_in_use"
    assert local.get("/api/config").json()["channels"]["FT1"]["unit_id"] == 3
    done = local.post("/api/modules/assign", json={**body, "replace": True}).json()["config"]
    assert done["unused_sensors"] == ["FT1"]


def test_assigning_is_refused_during_a_test(local):  # noqa: F811
    assert local.post("/api/tests", json={"name": "필터A"}).status_code == 201
    r = local.post("/api/modules/assign", json={"unit_id": 8, "key": "PT1"})
    assert r.status_code == 409
