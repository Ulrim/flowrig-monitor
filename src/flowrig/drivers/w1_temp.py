"""DS18B20 (1-Wire) 수온 드라이버. 리눅스 w1 sysfs 파일을 읽는다."""

from __future__ import annotations

import re
from pathlib import Path

from flowrig.drivers.base import DriverError, TemperatureDriver

W1_DEVICES = Path("/sys/bus/w1/devices")
_T_PATTERN = re.compile(r"t=(-?\d+)")
POWER_ON_VALUE_MILLI_C = 85000  # 변환을 못 했을 때 센서가 내놓는 값


class W1Temperature(TemperatureDriver):
    def __init__(self, base_dir: Path = W1_DEVICES) -> None:
        self._base = Path(base_dir)

    def read_celsius(self, w1_id: str) -> float:
        device = self._base / w1_id
        try:
            milli = self._read_milli(device)
        except OSError as exc:
            raise DriverError(f"수온 센서 {w1_id}를 읽지 못했습니다: {exc}") from exc
        if milli == POWER_ON_VALUE_MILLI_C:
            raise DriverError(f"수온 센서 {w1_id}가 변환 전 값(85 ℃)을 돌려주었습니다")
        return milli / 1000.0

    def _read_milli(self, device: Path) -> int:
        # temperature 파일은 값이 깨졌을 때 비어 있거나 읽기 오류가 난다
        temperature = device / "temperature"
        if temperature.exists():
            text = temperature.read_text().strip()
            if not text:
                raise DriverError(f"수온 센서 {device.name}가 빈 값을 돌려주었습니다")
            return int(text)
        text = (device / "w1_slave").read_text()
        lines = text.strip().splitlines()
        match = _T_PATTERN.search(lines[-1]) if lines else None
        if len(lines) < 2 or not lines[0].rstrip().endswith("YES") or match is None:
            raise DriverError(f"수온 센서 {device.name}의 값이 깨졌습니다(CRC)")
        return int(match.group(1))

    def list_sensors(self) -> list[str]:
        if not self._base.is_dir():
            return []
        return sorted(p.name for p in self._base.glob("28-*"))
