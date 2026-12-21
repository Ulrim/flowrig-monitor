"""모의 드라이버.

물리량을 먼저 만들고, 이를 JK 모듈의 원시값으로 되돌려 내보낸다.
그래서 환산·보정·단선 판정이 실제 장치와 같은 경로를 탄다.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable

from flowrig.config import Config
from flowrig.drivers.base import AnalogInputDriver, DriverError, TemperatureDriver

BAR_PER_KGF_CM2 = 0.980665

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
        self._key_by_unit = {ch.unit_id: key for key, ch in config.channels.items()}
        self._key_by_w1 = {t.w1_id: key for key, t in config.temperature.items()}

    def elapsed(self) -> float:
        return self._clock() - self._t0

    def _noise(self, sigma: float) -> float:
        return self._rng.gauss(0.0, sigma)

    def physical(self, key: str) -> float:
        """채널의 물리량. 압력은 bar, 유량은 L/min, 전도도는 µS/cm."""
        t = self.elapsed()
        if key == "PT1":
            return P_IN_BAR + self._noise(0.005)
        if key == "PT2":
            dp = min(DP_START_BAR + DP_RISE_BAR_PER_S * t, DP_MAX_BAR)
            return P_IN_BAR - dp + self._noise(0.005)
        if key == "FT1":
            return FLOW_LPM + self._noise(0.05)
        if key == "CT1":
            return COND_US + self._noise(1.0)
        # 요청서에 없는 채널을 설정에 더한 경우: 범위의 가운데 값
        ch = self._cfg.channels[key]
        return (ch.min + ch.max) / 2

    def current_ma(self, key: str) -> float:
        """센서가 내보내는 전류(mA)."""
        if key in self._cfg.sim.wire_break:
            return WIRE_BREAK_MA
        ch = self._cfg.channels[key]
        value = self.physical(key)
        if ch.unit == "kgf/cm2":
            value /= BAR_PER_KGF_CM2
        elif ch.unit == "kPa":
            value *= 100.0
        return 4.0 + (value - ch.min) / (ch.max - ch.min) * 16.0

    def read_raw(self, unit_id: int) -> int:
        key = self._key_by_unit.get(unit_id)
        if key is None or key in self._cfg.sim.no_response:
            raise DriverError(f"국번 {unit_id} 모듈이 응답하지 않습니다 (모의)")
        ai = self._cfg.modbus_ai
        raw = round(ai.raw_offset + self.current_ma(key) * ai.raw_per_mA)
        return max(0, min(0xFFFF, raw))

    def read_celsius(self, w1_id: str) -> float:
        key = self._key_by_w1.get(w1_id)
        if key is None:
            raise DriverError(f"수온 센서 {w1_id}가 없습니다 (모의)")
        t = self.elapsed()
        temp = TEMP_START_C + min(TEMP_RISE_C_PER_S * t, TEMP_RISE_MAX_C)
        if self._cfg.sim.temp_spike:
            temp += min(TEMP_SPIKE_C_PER_S * t, TEMP_SPIKE_MAX_C)
        if key != "TT1":
            temp += TEMP_TANK_DELTA_C
        return temp + self._noise(0.02)

    def list_sensors(self) -> list[str]:
        return sorted(self._key_by_w1)


class SimAnalogInput(AnalogInputDriver):
    def __init__(self, sim: Simulator) -> None:
        self._sim = sim

    def read_raw(self, unit_id: int) -> int:
        return self._sim.read_raw(unit_id)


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
