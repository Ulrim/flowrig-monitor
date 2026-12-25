import pytest

from flowrig.convert import (
    BAR_PER_KGF_CM2,
    NO_RESPONSE,
    ChannelReading,
    ChannelState,
    calibrate_ma,
    convert_channel,
    differential,
    from_bar,
    ma_to_value,
    raw_to_ma,
    status_bits,
    to_bar,
    two_point_calibration,
)


def raw_for(ma: float) -> float:
    return 30000 + ma * 249


def test_raw_to_ma_matches_vendor_examples(cfg):
    # 요청서 3절의 판매자 문서 예
    assert raw_to_ma(0x7EEE, cfg.modbus_ai) == pytest.approx(10.01, abs=0.01)
    assert raw_to_ma(0x7BCE, cfg.modbus_ai) == pytest.approx(6.80, abs=0.01)
    assert raw_to_ma(30996, cfg.modbus_ai) == pytest.approx(4.0)
    assert raw_to_ma(34980, cfg.modbus_ai) == pytest.approx(20.0)


@pytest.mark.parametrize(
    ("key", "ma", "expected"),
    [
        ("PT1", 4.0, 0.0),
        ("PT1", 12.0, 5.0),
        ("PT1", 20.0, 10.0),
        ("FT1", 12.0, 12.5),
        ("CT1", 8.0, 250.0),
    ],
)
def test_ma_to_value_scales_range(cfg, key, ma, expected):
    assert ma_to_value(ma, cfg.channels[key]) == pytest.approx(expected)


def test_calibration_and_zero_are_applied(cfg):
    ch = cfg.channels["PT1"].model_copy(
        update={"cal_gain": 1.01, "cal_offset_mA": -0.05, "zero": 0.02}
    )
    assert calibrate_ma(12.0, ch) == pytest.approx(12.07)
    reading = convert_channel(raw_for(12.0), ch, cfg.modbus_ai, cfg.alarms)
    assert reading.ma_measured == pytest.approx(12.0)
    assert reading.ma == pytest.approx(12.07)
    assert reading.value == pytest.approx((12.07 - 4) / 16 * 10 + 0.02)


def test_min_offset_range(cfg):
    ch = cfg.channels["PT1"].model_copy(update={"min": -1.0, "max": 9.0})
    assert ma_to_value(4.0, ch) == pytest.approx(-1.0)
    assert ma_to_value(20.0, ch) == pytest.approx(9.0)


@pytest.mark.parametrize(
    ("ma", "state", "has_value"),
    [
        (0.0, ChannelState.WIRE_BREAK, False),
        (3.59, ChannelState.WIRE_BREAK, False),
        (3.61, ChannelState.OK, True),  # 4 mA 조금 아래는 정상(음수 값)
        (20.9, ChannelState.OK, True),
        (21.01, ChannelState.OVER_RANGE, False),
    ],
)
def test_wire_break_and_over_range(cfg, ma, state, has_value):
    reading = convert_channel(raw_for(ma), cfg.channels["FT1"], cfg.modbus_ai, cfg.alarms)
    assert reading.state is state
    assert (reading.value is not None) is has_value
    assert reading.ma == pytest.approx(ma)  # 전류는 이상일 때도 남긴다


def test_pressure_units():
    assert to_bar(1.0, "kgf/cm2") == pytest.approx(0.980665)
    assert to_bar(250.0, "kPa") == pytest.approx(2.5)
    assert to_bar(2.5, "bar") == 2.5
    assert from_bar(0.980665, "kgf/cm2") == pytest.approx(1.0)
    assert from_bar(1.0, "kPa") == pytest.approx(100.0)  # 1 kgf/cm² = 98.0665 kPa
    assert from_bar(BAR_PER_KGF_CM2, "kPa") == pytest.approx(98.0665)


def test_differential_is_empty_if_either_is_empty():
    assert differential(2.5, 2.3) == pytest.approx(0.2)
    assert differential(None, 2.3) is None
    assert differential(2.5, None) is None


def test_two_point_calibration(cfg):
    gain, offset = two_point_calibration(4.05, 19.90)
    ch = cfg.channels["PT1"].model_copy(update={"cal_gain": gain, "cal_offset_mA": offset})
    assert calibrate_ma(4.05, ch) == pytest.approx(4.0)
    assert calibrate_ma(19.90, ch) == pytest.approx(20.0)
    assert two_point_calibration(4.0, 20.0) == pytest.approx((1.0, 0.0))
    with pytest.raises(ValueError):
        two_point_calibration(12.0, 12.0)


def test_status_bits():
    ok = ChannelReading(ChannelState.OK, 32000, 8.0, 8.0, 1.0)
    channels = {"PT1": ok, "PT2": ok, "FT1": ok, "CT1": ok}
    assert status_bits(channels, {"TT1": 20.0, "TT2": 20.0}) == 0
    channels["PT1"] = ChannelReading(ChannelState.WIRE_BREAK, 30000, 0.0, 0.0)
    channels["PT2"] = ChannelReading(ChannelState.OVER_RANGE, 35500, 22.0, 22.0)
    channels["CT1"] = NO_RESPONSE
    bits = status_bits(channels, {"TT1": 20.0, "TT2": None})
    assert bits == (1 << 0) | (1 << 5) | (1 << 11) | (1 << 13)


def test_cut_low():
    """0 근처 처리: 기준 미만(음수 포함)은 0, 그 이상은 그대로."""
    from flowrig.convert import cut_low

    assert cut_low(-0.16) == 0.0
    assert cut_low(0.0) == 0.0
    assert cut_low(0.03) == 0.03  # 기준이 0이면 음수만 자른다
    assert cut_low(0.03, 0.05) == 0.0
    assert cut_low(-0.03, 0.05) == 0.0
    assert cut_low(0.05, 0.05) == 0.05
    assert cut_low(8.0, 0.05) == 8.0
