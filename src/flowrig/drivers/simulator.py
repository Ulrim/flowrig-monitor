"""모의 드라이버.

물리량을 먼저 만들고, 이를 JK 모듈의 원시값으로 되돌려 내보낸다.
그래서 환산·보정·단선 판정이 실제 장치와 같은 경로를 탄다.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable

from flowrig.config import PRESSURE_KEYS, Config, TemperatureModule
from flowrig.convert import from_bar
from flowrig.drivers.base import AnalogInputDriver, DriverError, TemperatureDriver

FLOW_LPM = 8.0
P_IN_BAR = 2.5
DP_START_BAR = 0.20
DP_RISE_BAR_PER_S = 0.0002  # 필터 막힘: 1시간에 0.72 bar
DP_MAX_BAR = 1.5
TEMP_START_C = 22.0
TEMP_RISE_C_PER_S = 0.001  # 1시간에 3.6 ℃
TEMP_RISE_MAX_C = 12.0
TEMP_TANK_DELTA_C = 0.4
TEMP_SPIKE_C_PER_S = 0.5
TEMP_SPIKE_MAX_C = 30.0
COND_US = 250.0
WIRE_BREAK_MA = 0.0
OVER_RANGE_MA = 22.0
FLOW_LOW_LPM = 0.3
DP_HIGH_BAR = 1.3
P_IN_HIGH_BAR = 5.5
# 모의 장치에 달려 있는 수온 센서 (예시 설정의 고유번호와 같다)
SIM_SENSORS = {"28-000000000001": "TT1", "28-000000000002": "TT2"}


class Simulator:
    """시험장치의 그럴듯한 값을 만드는 모델."""

    def __init__(
        self,
        config: Config,
        clock: Callable[[], float] = time.monotonic,
        seed: int | None = None,
    ) -> None:
        self._cfg = config
        self._clock = clock
        self._t0 = clock()
        self._rng = random.Random(seed)
        # 펌프를 연결한 모의 모드에서 물이 도는 정도(0~1). None이면 늘 돈다고 본다
        self.pump_level: Callable[[], float] | None = None

    def elapsed(self) -> float:
        return self._clock() - self._t0

    def _noise(self, sigma: float) -> float:
        return self._rng.gauss(0.0, sigma)

    def physical(self, key: str) -> float:
        """채널의 물리량. 압력은 bar, 유량은 L/min, 전도도는 µS/cm."""
        t = self.elapsed()
        sim = self._cfg.sim
        p_in = P_IN_HIGH_BAR if sim.p_in_high else P_IN_BAR
        if self.pump_level is not None and key != "CT1":
            return self._pumped(key, p_in, max(0.0, self.pump_level()))
        if key == "PT1":
            return p_in + self._noise(0.005)
        if key == "PT2":
            dp = min(DP_START_BAR + DP_RISE_BAR_PER_S * t, DP_MAX_BAR)
            if sim.dp_high:
                dp = DP_HIGH_BAR
            return p_in - dp + self._noise(0.005)
        if key == "FT1":
            if sim.flow_low:
                return FLOW_LOW_LPM + self._noise(0.01)
            return FLOW_LPM + self._noise(0.05)
        return COND_US + self._noise(1.0)

    def _pumped(self, key: str, p_in: float, level: float) -> float:
        """펌프에 따라 물이 돌거나 멈춘 상태의 값. 압력은 유량의 제곱에 가깝게 따라온다."""
        push = level * level
        if key == "FT1":
            flow = FLOW_LOW_LPM if self._cfg.sim.flow_low else FLOW_LPM
            return flow * level + self._noise(0.05) * min(1.0, 5 * level)
        dp = min(DP_START_BAR + DP_RISE_BAR_PER_S * self.elapsed(), DP_MAX_BAR)
        if self._cfg.sim.dp_high:
            dp = DP_HIGH_BAR
        return (p_in if key == "PT1" else p_in - dp) * push + self._noise(0.003)

    def current_ma(self, key: str) -> float:
        """센서가 내보내는 전류(mA)."""
        if key in self._cfg.sim.wire_break:
            return WIRE_BREAK_MA
        if key in self._cfg.sim.over_range:
            return OVER_RANGE_MA
        ch = self._cfg.channels[key]
        value = self.physical(key)
        if key in PRESSURE_KEYS:
            value = from_bar(value, ch.unit)
        return 4.0 + (value - ch.min) / (ch.max - ch.min) * 16.0

    def read_raw(self, unit_id: int) -> int:
        for tag, module in self._cfg.temperature_modules.items():
            if module.unit_id == unit_id:
                return self._read_temp_module(tag, module)
        if any(e.unit_id == unit_id for e in self._cfg.extra_sensors):
            ai = self._cfg.modbus_ai
            return round(ai.raw_offset + 12.0 * ai.raw_per_mA)
        channels = self._cfg.channels
        key = next((k for k in self._cfg.channel_keys if channels[k].unit_id == unit_id), None)
        if key is None or key in self._cfg.sim.no_response:
            raise DriverError(f"국번 {unit_id} 모듈이 응답하지 않습니다 (모의)")
        if self._cfg.sim.read_delay_ms:
            time.sleep(self._cfg.sim.read_delay_ms / 1000.0)
        ai = self._cfg.modbus_ai
        raw = round(ai.raw_offset + self.current_ma(key) * ai.raw_per_mA)
        return max(0, min(0xFFFF, raw))

    def _read_temp_module(self, key: str, module: TemperatureModule) -> int:
        if key in self._cfg.sim.temp_no_response:
            raise DriverError(f"국번 {module.unit_id} 모듈이 응답하지 않습니다 (모의)")
        ratio = (self._celsius(key) - module.min) / (module.max - module.min)
        ai = self._cfg.modbus_ai
        return max(0, min(0xFFFF, round(ai.raw_offset + (4.0 + 16.0 * ratio) * ai.raw_per_mA)))

    def read_celsius(self, w1_id: str) -> float:
        key = SIM_SENSORS.get(w1_id)
        if key is None or key in self._cfg.sim.temp_no_response:
            raise DriverError(f"수온 센서 {w1_id}가 응답하지 않습니다 (모의)")
        return self._celsius(key)

    def _celsius(self, key: str) -> float:
        t = self.elapsed()
        temp = TEMP_START_C + min(TEMP_RISE_C_PER_S * t, TEMP_RISE_MAX_C)
        if self._cfg.sim.temp_spike:
            temp += min(TEMP_SPIKE_C_PER_S * t, TEMP_SPIKE_MAX_C)
        if key != "TT1":
            temp += TEMP_TANK_DELTA_C
        return temp + self._noise(0.02)

    def list_sensors(self) -> list[str]:
        return sorted(SIM_SENSORS)


class SimAnalogInput(AnalogInputDriver):
    def __init__(self, sim: Simulator) -> None:
        self._sim = sim

    def read_raw(self, unit_id: int) -> int:
        return self._sim.read_raw(unit_id)

    def follow_pump(self, level: Callable[[], float] | None) -> None:
        self._sim.pump_level = level


class SimTemperature(TemperatureDriver):
    def __init__(self, sim: Simulator) -> None:
        self._sim = sim

    def read_celsius(self, w1_id: str) -> float:
        return self._sim.read_celsius(w1_id)

    def list_sensors(self) -> list[str]:
        return self._sim.list_sensors()


def create_sim_drivers(
    config: Config,
    clock: Callable[[], float] = time.monotonic,
    seed: int | None = None,
) -> tuple[SimAnalogInput, SimTemperature]:
    sim = Simulator(config, clock=clock, seed=seed)
    return SimAnalogInput(sim), SimTemperature(sim)
