"""경보마다 작업자가 할 일을 쉬운 말 한 줄로 알려 준다."""

from __future__ import annotations

from flowrig.config import Config

_FIXED = {
    "TEMP_HIGH": "물 온도가 기준보다 높습니다. 펌프를 멈추고 식을 때까지 기다리세요.",
    "FLOW_LOW": "펌프가 돌고 있는지, 밸브가 열려 있는지, 필터가 막히지 않았는지 확인하세요.",
    "DP_HIGH": "필터가 막혔을 수 있습니다. 필터 상태를 확인하세요.",
    "PIN_HIGH": "밸브가 닫혀 있지 않은지 확인하고, 필요하면 펌프를 멈추세요.",
    "STORAGE_FAIL": (
        "설정 > 시스템에서 프로그램을 다시 시작해 보세요. 계속되면 관리자에게 알려 주세요."
    ),
    "STORAGE_DAMAGED": (
        "설정 > 시스템에서 프로그램을 다시 시작하세요. "
        "손상된 파일은 따로 보관되고 새 파일로 기록을 이어 갑니다."
    ),
    "PUMP_STOP_FAIL": (
        "차단기 손잡이를 직접 내리세요. 펌프가 멈춘 것을 눈으로 확인할 때까지 자리를 뜨지 마세요."
    ),
    "PUMP_UNREACHABLE": (
        "차단기에 전기가 들어오는지, Zigbee 동글이 USB에 꽂혀 있는지 확인하세요. "
        "그동안은 화면에서 펌프를 켤 수 없습니다."
    ),
    "PUMP_SUPERVISOR": (
        "펌프를 쓰지 말고 설정 > 시스템에서 프로그램을 다시 시작하세요. "
        "펌프가 돌고 있으면 차단기 손잡이를 직접 내리세요."
    ),
    "PUMP_AUTO_PRESSURE": (
        "밸브가 닫혔거나 필터가 막혔는지 확인하세요. 고친 뒤 '확인'을 누르고 다시 켜세요."
    ),
    "PUMP_AUTO_TEMPERATURE": "물이 식을 때까지 기다린 뒤 '확인'을 누르고 다시 켜세요.",
    "PUMP_AUTO_DP": "필터가 막혔을 수 있습니다. 필터를 확인한 뒤 '확인'을 누르세요.",
    "PUMP_AUTO_NO_FLOW": (
        "저수조에 물이 있는지, 밸브가 열려 있는지, 흡입 호스에 공기가 새지 않는지 확인하세요. "
        "물 없이 돌리면 펌프가 상합니다."
    ),
    "PUMP_AUTO_PRESSURE_SENSOR": (
        "전단 압력 센서의 배선과 전원을 확인하세요. 압력을 모르면 펌프를 켤 수 없습니다."
    ),
    "PUMP_AUTO_FLOW_SENSOR": "유량 센서의 배선과 전원을 확인하세요.",
    "PUMP_AUTO_TEMP_SENSOR": "수온 센서의 배선(3가닥)이 빠지지 않았는지 확인하세요.",
    "PUMP_AUTO_FLOW_UNCOUNTABLE": (
        "유량 센서가 잴 수 있는 범위를 넘었거나 값이 오지 않습니다. "
        "밸브로 유량을 줄이거나, 목표 유량 없이 시험하세요."
    ),
    "PUMP_AUTO_SAMPLES_STALE": (
        "센서 값이 들어오지 않아 펌프를 껐습니다. 본체에 꽂은 USB 통신 변환기를 확인하세요."
    ),
    "PUMP_AUTO_LINK_LOST": (
        "펌프가 멈췄는지 눈으로 확인하세요. Zigbee 동글이 빠지지 않았는지도 확인하세요."
    ),
    "PUMP_AUTO_UNREACHABLE": (
        "펌프가 멈췄는지 눈으로 확인하세요. 차단기에 전기가 들어오는지도 확인하세요."
    ),
    "PUMP_AUTO_BREAKER_POWER": (
        "차단기의 전기가 나갔다 들어왔습니다. 펌프가 멈췄는지 확인한 뒤 '확인'을 누르세요."
    ),
    "PUMP_AUTO_SUPERVISOR": ("펌프를 쓰지 말고 설정 > 시스템에서 프로그램을 다시 시작하세요."),
    "PUMP_AUTO_EVALUATE_ERROR": (
        "펌프를 쓰지 말고 설정 > 시스템에서 프로그램을 다시 시작하세요. "
        "계속되면 관리자에게 알려 주세요."
    ),
    "DISK_LOW": "지난 시험을 USB로 내보낸 뒤 기록 화면에서 지워 공간을 마련하세요.",
}


_REMOVE_HINT = "쓰지 않는 센서면 설정 > 설치·점검 > 센서에서 빼세요."


def alarm_advice(code: str, config: Config | None = None) -> str | None:
    """경보 코드에 맞는 조치 안내. 모르는 코드면 None."""
    if code in _FIXED:
        return _FIXED[code]
    if code.startswith("WIRE_BREAK_"):
        return "센서 배선과 커넥터가 빠지지 않았는지, 센서 전원이 들어와 있는지 확인하세요."
    if code.startswith("OVER_RANGE_"):
        return "센서가 잴 수 있는 범위를 넘었습니다. 실제 값이 높은지, 배선이 맞는지 확인하세요."
    if code.startswith("TEMP_COMM_"):
        sensor = config.temperature.get(code[len("TEMP_COMM_") :]) if config is not None else None
        if sensor is not None and sensor.module is not None:
            return (
                f"{sensor.module.unit_id}번 변환 모듈과 유량계의 출력 2(수온, 4~20 mA) 설정·배선을 "
                "확인하세요. 설정 > 설치·점검 > 통신 점검에서 볼 수 있습니다."
            )
        return "수온 센서의 배선(3가닥)이 빠지지 않았는지 확인하세요. " + _REMOVE_HINT
    if code.startswith("COMM_"):
        key = code[len("COMM_") :]
        ch = config.channels.get(key) if config is not None else None
        which = f"{ch.unit_id}번 변환 모듈" if ch is not None else "변환 모듈"
        return (
            f"{which}의 전원과 통신선, 본체에 꽂은 USB 통신 변환기가 빠지지 않았는지 확인하세요. "
            + _REMOVE_HINT
        )
    return None
