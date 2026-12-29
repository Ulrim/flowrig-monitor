"""필터 입구 수온을 유량계의 전류 출력과 변환 모듈로 읽을 때."""

import copy

import pytest
import yaml

from flowrig.advice import alarm_advice
from flowrig.collector import TEMP_FRESH_S, Collector, TemperaturePoller
from flowrig.config import (
    ConfigError,
    calibration_changes,
    config_file_data,
    load_config,
    parse_config,
    save_config,
)
from flowrig.convert import ChannelState
from flowrig.drivers.base import DriverError
from flowrig.drivers.simulator import create_sim_drivers
from flowrig.modscan import diagnose
from tests.test_api import app, local, wait_for  # noqa: F401
from tests.test_collector import FixedTemp, ScriptedAI

RAW_25C = 30000 + 12 * 249  # 0~50 ℃의 한가운데, 12 mA


def with_module(cfg, **module):
    data = cfg.model_dump(by_alias=True)
    data["temperature"]["TT1"]["module"] = {"unit_id": 4, "min": 0, "max": 50, **module}
    return parse_config(data)


@pytest.fixture
def rig(cfg3, clock):
    cfg = with_module(cfg3)
    ai, temp = ScriptedAI(clock), FixedTemp()
    ai.values[4] = RAW_25C
    poller = TemperaturePoller(cfg, temp, clock=clock)
    poller.poll_once()
    return Collector(cfg, ai, poller, clock=clock), ai, temp


def test_inlet_temperature_comes_from_module_and_tank_from_sensor(rig):
    collector, ai, _ = rig
    s = collector.run_cycle()
    assert s.temp_in_c == pytest.approx(25.0)
    assert s.temp_tank_c == 22.0
    assert ai.calls.count(4) == 1  # 천천히 변하는 값이라 한 번만 읽는다
    assert "TT1" not in s.channels


def test_range_and_offset_are_applied(cfg3, clock):
    data = with_module(cfg3, min=-10, max=90).model_dump(by_alias=True)
    data["temperature"]["TT1"]["offset"] = 0.5
    cfg = parse_config(data)
    ai = ScriptedAI(clock)
    ai.values[4] = RAW_25C
    collector = Collector(cfg, ai, TemperaturePoller(cfg, FixedTemp(), clock=clock), clock=clock)
    assert collector.run_cycle().temp_in_c == pytest.approx(40.5)


@pytest.mark.parametrize(
    ("value", "state"),
    [(0, ChannelState.WIRE_BREAK), (DriverError("무응답"), ChannelState.NO_RESPONSE)],
)
def test_no_current_or_no_answer_turns_blank_without_a_wrong_number(rig, clock, value, state):
    collector, ai, _ = rig
    collector.run_cycle()
    ai.values[4] = value
    clock.now += TEMP_FRESH_S + 1
    s = collector.run_cycle()
    assert s.temp_in_c is None
    assert collector.temp_readings["TT1"].state is state
    assert s.p_in_bar is not None and s.flow_lpm is not None  # 다른 값은 그대로 읽는다


def test_module_number_must_not_clash(cfg3):
    with pytest.raises(ConfigError, match="3로 같습니다"):
        with_module(cfg3, unit_id=3)
    with pytest.raises(ConfigError, match="max"):
        with_module(cfg3, min=50, max=0)


def test_config_file_round_trip(cfg3, tmp_path):
    path = tmp_path / "c.yaml"
    save_config(cfg3, path)
    assert "module" not in yaml.safe_load(path.read_text("utf-8"))["temperature"]["TT1"]
    changed = with_module(cfg3)
    save_config(changed, path)
    assert load_config(path).temperature["TT1"].module.max == 50
    assert "module" not in config_file_data(changed)["temperature"]["TT2"]
    assert calibration_changes(cfg3, changed) == ["TT1.module"]


def test_simulator_answers_for_the_module(cfg3):
    cfg = with_module(cfg3)
    ai, _ = create_sim_drivers(cfg)
    ma = (ai.read_raw(4) - 30000) / 249
    assert 10 < (ma - 4) / 16 * 50 < 45


def test_finder_expects_the_module_and_explains_the_flow_meter(cfg3):
    def answer(unit, ma):
        raw = round(30000 + ma * 249)
        return {"unit_id": unit, "good": 1, "tries": 1, "broken": [], "raw": raw, "ma": ma}

    three = [answer(1, 4.0), answer(2, 4.0), answer(3, 4.0)]
    assert any("4번" in f["title"] for f in diagnose(three, with_module(cfg3), 16))
    dead = diagnose([*three, answer(4, -120.48)], with_module(cfg3), 16)
    assert any("유량계" in step for f in dead for step in f["steps"])
    spare = diagnose([*three, answer(4, 12.0)], cfg3, 16)
    assert any("수온" in step for f in spare for step in f["steps"])


def test_alarm_advice_points_at_the_flow_meter(cfg3):
    assert "유량계" in alarm_advice("TEMP_COMM_TT1", with_module(cfg3))
    assert "3가닥" in alarm_advice("TEMP_COMM_TT2", with_module(cfg3))


def test_switching_on_screen_applies_without_restart(local, app):  # noqa: F811
    body = local.get("/api/config").json()
    new = copy.deepcopy(body)
    used = {c["unit_id"] for c in new["channels"].values()}
    unit = next(n for n in range(4, 20) if n not in used)
    new["temperature"]["TT1"]["module"] = {"unit_id": unit, "min": 0, "max": 50}
    r = local.put("/api/config", json=new)
    assert r.status_code == 200, r.text

    def row():
        d = local.get("/api/diagnostics").json()
        return next((m for m in d["modules"] if m["key"] == "TT1"), None)

    wait_for(lambda: (row() or {}).get("state") == "ok")
    assert row()["unit_id"] == unit and 10 < row()["temp_c"] < 50
    assert local.put("/api/config", json=body).status_code == 200
    wait_for(lambda: row() is None)
