"""환산·보정 (요청서 7절). 장치나 시각에 의존하지 않는 순수 계산만 둔다."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from flowrig.config import (
    CHANNEL_KEYS,
    TEMPERATURE_KEYS,
    AlarmConfig,
    ChannelConfig,
    ModbusAiConfig,
)

BAR_PER_KGF_CM2 = 0.980665
_BAR_PER_UNIT = {"bar": 1.0, "kgf/cm2": BAR_PER_KGF_CM2, "kPa": 0.01}


class ChannelState(Enum):
    OK = "ok"
    WIRE_BREAK = "wire_break"  # 단선
    OVER_RANGE = "over_range"  # 범위 초과
    NO_RESPONSE = "no_response"  # 모듈 무응답


@dataclass(frozen=True)
class ChannelReading:
    state: ChannelState
    raw: float | None = None  # 한 주기 평균 원시값
    ma_measured: float | None = None  # 보정 전 전류
    ma: float | None = None  # 보정 후 전류
    value: float | None = None  # 채널 단위의 물리량. 단선·범위 초과·무응답이면 None


NO_RESPONSE = ChannelReading(ChannelState.NO_RESPONSE)


def raw_to_ma(raw: float, ai: ModbusAiConfig) -> float:
    return (raw - ai.raw_offset) / ai.raw_per_mA


def calibrate_ma(ma: float, ch: ChannelConfig) -> float:
    return ma * ch.cal_gain + ch.cal_offset_mA


def ma_to_value(ma_cal: float, ch: ChannelConfig) -> float:
    return (ma_cal - 4.0) / 16.0 * (ch.max - ch.min) + ch.min + ch.zero


def classify(ma_cal: float, alarms: AlarmConfig) -> ChannelState:
    if ma_cal < alarms.wire_break_mA:
        return ChannelState.WIRE_BREAK
    if ma_cal > alarms.over_range_mA:
        return ChannelState.OVER_RANGE
    return ChannelState.OK


def convert_channel(
    raw: float, ch: ChannelConfig, ai: ModbusAiConfig, alarms: AlarmConfig
) -> ChannelReading:
    """평균 원시값 하나를 전류·물리량·상태로 바꾼다."""
    measured = raw_to_ma(raw, ai)
    ma = calibrate_ma(measured, ch)
    state = classify(ma, alarms)
    value = ma_to_value(ma, ch) if state is ChannelState.OK else None
    return ChannelReading(state, raw, measured, ma, value)


def cut_low(value: float, low_cut: float = 0.0) -> float:
    """음수가 있을 수 없는 값(유량, 전도도)의 0 근처 처리: low_cut 미만은 0으로 본다.

    4 mA보다 조금 낮은 전류는 음수 값으로 환산된다. 음수만 0으로 자르면 0 근처 잡음의
    양수 쪽만 남아 적산이 조금씩 늘어나므로, 작은 양수도 함께 0으로 본다.
    전류(mA) 값은 건드리지 않는다.
    """
    return 0.0 if value < low_cut else value


def to_bar(value: float, unit: str) -> float:
    return value * _BAR_PER_UNIT[unit]


def from_bar(bar: float, unit: str) -> float:
    return bar / _BAR_PER_UNIT[unit]


def differential(p_in: float | None, p_out: float | None) -> float | None:
    """차압. 둘 중 하나라도 빈 값이면 빈 값."""
    if p_in is None or p_out is None:
        return None
    return p_in - p_out


def two_point_calibration(measured_at_4: float, measured_at_20: float) -> tuple[float, float]:
    """기준 전류 4·20 mA를 넣었을 때의 (보정 전) 측정값으로 (cal_gain, cal_offset_mA)를 구한다."""
    span = measured_at_20 - measured_at_4
    if span <= 0:
        raise ValueError("20 mA 측정값이 4 mA 측정값보다 커야 합니다")
    gain = 16.0 / span
    return gain, 4.0 - measured_at_4 * gain


# samples.status 비트 배치: 채널 순서 i(PT1, PT2, FT1, CT1)에 대해
#   비트 i     단선
#   비트 4+i   범위 초과
#   비트 8+i   모듈 무응답
# 수온 순서 j(TT1, TT2)에 대해 비트 12+j 무응답
_STATE_SHIFT = {
    ChannelState.WIRE_BREAK: 0,
    ChannelState.OVER_RANGE: 4,
    ChannelState.NO_RESPONSE: 8,
}
_TEMP_SHIFT = 12


_STATE_TEXT = {
    ChannelState.WIRE_BREAK: "단선",
    ChannelState.OVER_RANGE: "범위 초과",
    ChannelState.NO_RESPONSE: "무응답",
}


def describe_status(bits: int) -> str:
    """상태 비트를 사람이 읽는 글로 바꾼다. 이상이 없으면 '정상'."""
    parts = []
    for i, key in enumerate(CHANNEL_KEYS):
        for state, shift in _STATE_SHIFT.items():
            if bits & (1 << (shift + i)):
                parts.append(f"{key} {_STATE_TEXT[state]}")
    for j, key in enumerate(TEMPERATURE_KEYS):
        if bits & (1 << (_TEMP_SHIFT + j)):
            parts.append(f"{key} 무응답")
    return "; ".join(parts) if parts else "정상"


def status_bits(channels: dict[str, ChannelReading], temps: dict[str, float | None]) -> int:
    bits = 0
    for i, key in enumerate(CHANNEL_KEYS):
        if key not in channels:
            continue
        shift = _STATE_SHIFT.get(channels[key].state)
        if shift is not None:
            bits |= 1 << (shift + i)
    for j, key in enumerate(TEMPERATURE_KEYS):
        if key in temps and temps[key] is None:
            bits |= 1 << (_TEMP_SHIFT + j)
    return bits
