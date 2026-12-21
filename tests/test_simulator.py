from pathlib import Path
from statistics import mean

import pytest

from flowrig.config import Config, apply_sim_env, load_config
from flowrig.drivers.base import DriverError
from flowrig.drivers.simulator import BAR_PER_KGF_CM2, create_sim_drivers
from flowrig.main import main

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def cfg() -> Config:
    return load_config(EXAMPLE)


def make(cfg: Config, **env):
    clock = FakeClock()
    ai, temp = create_sim_drivers(apply_sim_env(cfg, env), clock=clock, seed=1)
    return ai, temp, clock


def value(cfg: Config, ai, key: str, n: int = 50) -> float:
    """원시값을 요청서 7절 식으로 물리량까지 환산한 평균."""
    ch = cfg.channels[key]
    raws = [ai.read_raw(ch.unit_id) for _ in range(n)]
    ma = (mean(raws) - cfg.modbus_ai.raw_offset) / cfg.modbus_ai.raw_per_mA
    return (ma - 4) / 16 * (ch.max - ch.min) + ch.min


def test_values_are_plausible(cfg):
    ai, temp, _ = make(cfg)
    assert value(cfg, ai, "FT1") == pytest.approx(8.0, abs=0.1)
    assert value(cfg, ai, "PT1") * BAR_PER_KGF_CM2 == pytest.approx(2.5, abs=0.02)
    assert value(cfg, ai, "PT2") * BAR_PER_KGF_CM2 == pytest.approx(2.3, abs=0.02)
    assert value(cfg, ai, "CT1") == pytest.approx(250, abs=5)
    assert temp.read_celsius("28-000000000001") == pytest.approx(22.0, abs=0.2)
    assert temp.read_celsius("28-000000000002") == pytest.approx(22.4, abs=0.2)
    assert temp.list_sensors() == ["28-000000000001", "28-000000000002"]


def test_raw_is_in_module_range_with_noise(cfg):
    ai, _, _ = make(cfg)
    raws = {ai.read_raw(3) for _ in range(100)}
    assert all(30996 <= r <= 34980 for r in raws)  # 4~20 mA
    assert len(raws) > 1


def test_dp_and_temperature_rise_slowly(cfg):
    ai, temp, clock = make(cfg)

    def dp() -> float:
        return (value(cfg, ai, "PT1") - value(cfg, ai, "PT2")) * BAR_PER_KGF_CM2

    dp0, t0 = dp(), temp.read_celsius("28-000000000001")
    clock.now += 1800
    dp1, t1 = dp(), temp.read_celsius("28-000000000001")
    assert 0.2 < dp1 - dp0 < 0.5
    assert 1.0 < t1 - t0 < 3.0
    clock.now += 100 * 3600  # 아주 오래 지나도 범위를 벗어나지 않는다
    assert dp() == pytest.approx(1.5, abs=0.02)
    assert temp.read_celsius("28-000000000001") < 40


def test_wire_break_switch(cfg):
    ai, _, _ = make(cfg, FLOWRIG_SIM_WIRE_BREAK="PT1")
    ma = (ai.read_raw(1) - cfg.modbus_ai.raw_offset) / cfg.modbus_ai.raw_per_mA
    assert ma < cfg.alarms.wire_break_mA
    assert value(cfg, ai, "FT1") == pytest.approx(8.0, abs=0.1)  # 다른 채널은 정상


def test_no_response_switch(cfg):
    ai, _, _ = make(cfg, FLOWRIG_SIM_NO_RESPONSE="FT1")
    with pytest.raises(DriverError):
        ai.read_raw(3)
    assert ai.read_raw(1) > 30996
    with pytest.raises(DriverError):
        ai.read_raw(9)  # 설정에 없는 국번


def test_temp_spike_switch(cfg):
    _, temp, clock = make(cfg, FLOWRIG_SIM_TEMP_SPIKE="1")
    clock.now += 60
    assert temp.read_celsius("28-000000000001") > cfg.alarms.temp_high_c
    with pytest.raises(DriverError):
        temp.read_celsius("28-ffffffffffff")


def test_main_logs_sim_values(caplog, monkeypatch):
    monkeypatch.delenv("FLOWRIG_SIM_WIRE_BREAK", raising=False)
    monkeypatch.setenv("FLOWRIG_SIM_NO_RESPONSE", "CT1")
    with caplog.at_level("INFO", logger="flowrig"):
        assert main(["--config", str(EXAMPLE), "--duration", "0.1"]) == 0
    assert "PT1=" in caplog.text and "mA" in caplog.text and "TT1=" in caplog.text
    assert "CT1=무응답" in caplog.text


def test_main_reports_missing_config(tmp_path, caplog):
    assert main(["--config", str(tmp_path / "none.yaml")]) == 2
    assert "설정 파일이 없습니다" in caplog.text
