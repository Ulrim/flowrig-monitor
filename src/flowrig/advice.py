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
    "DISK_LOW": "지난 시험을 USB로 내보낸 뒤 기록 화면에서 지워 공간을 마련하세요.",
}


def alarm_advice(code: str, config: Config | None = None) -> str | None:
    """경보 코드에 맞는 조치 안내. 모르는 코드면 None."""
    if code in _FIXED:
        return _FIXED[code]
    if code.startswith("WIRE_BREAK_"):
        return "센서 배선과 커넥터가 빠지지 않았는지, 센서 전원이 들어와 있는지 확인하세요."
    if code.startswith("OVER_RANGE_"):
        return "센서가 잴 수 있는 범위를 넘었습니다. 실제 값이 높은지, 배선이 맞는지 확인하세요."
    if code.startswith("TEMP_COMM_"):
        return "수온 센서의 배선(3가닥)이 빠지지 않았는지 확인하세요."
    if code.startswith("COMM_"):
        key = code[len("COMM_") :]
        ch = config.channels.get(key) if config is not None else None
        which = f"{ch.unit_id}번 변환 모듈" if ch is not None else "변환 모듈"
        return f"{which}의 전원과 통신선, 본체에 꽂은 USB 통신 변환기가 빠지지 않았는지 확인하세요."
    return None
