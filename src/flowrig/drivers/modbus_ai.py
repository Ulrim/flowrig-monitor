"""JK-420MA-C01-CH1 (4-20 mA → RS485 Modbus RTU) 드라이버."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

from pymodbus.client import ModbusSerialClient
from pymodbus.exceptions import ModbusException

from flowrig.config import ModbusAiConfig, SerialConfig
from flowrig.drivers.base import AnalogInputDriver, DriverError

log = logging.getLogger(__name__)


def _make_client(serial: SerialConfig) -> ModbusSerialClient:
    return ModbusSerialClient(
        port=serial.port,
        baudrate=serial.baudrate,
        bytesize=8,
        parity=serial.parity,
        stopbits=serial.stopbits,
        timeout=serial.timeout_s,
        retries=0,  # 재시도는 수집부가 주기 안에서 관리한다
    )


class ModbusAnalogInput(AnalogInputDriver):
    def __init__(
        self,
        serial: SerialConfig,
        ai: ModbusAiConfig,
        client_factory: Callable[[SerialConfig], Any] = _make_client,
    ) -> None:
        self._serial = serial
        self._ai = ai
        self._client = client_factory(serial)
        name = "read_input_registers" if ai.function == 4 else "read_holding_registers"
        self._read = getattr(self._client, name)
        # pymodbus 판에 따라 국번 인자 이름이 다르다 (slave → device_id)
        params = inspect.signature(self._read).parameters
        self._unit_kw = "device_id" if "device_id" in params else "slave"

    def _ensure_connected(self) -> None:
        if self._client.connected:
            return
        try:
            ok = self._client.connect()
        except Exception as exc:
            raise DriverError(f"통신 포트를 열지 못했습니다: {self._serial.port} ({exc})") from exc
        if not ok:
            raise DriverError(f"통신 포트를 열지 못했습니다: {self._serial.port}")

    def read_raw(self, unit_id: int) -> int:
        self._ensure_connected()
        try:
            rr = self._read(
                self._ai.register_address, count=self._ai.count, **{self._unit_kw: unit_id}
            )
        except ModbusException as exc:
            raise DriverError(f"국번 {unit_id} 모듈이 응답하지 않습니다: {exc}") from exc
        except OSError as exc:  # USB 컨버터가 빠진 경우 등: 다음 읽기에서 다시 연다
            self._client.close()
            raise DriverError(f"통신 포트 오류: {exc}") from exc
        if rr.isError():
            raise DriverError(f"국번 {unit_id} 모듈이 오류를 돌려주었습니다: {rr}")
        if not rr.registers:
            raise DriverError(f"국번 {unit_id} 모듈의 응답에 값이 없습니다")
        return int(rr.registers[0])

    def write_register(self, unit_id: int, address: int, value: int) -> None:
        """레지스터 하나에 값을 쓴다(기능 코드 0x06). 국번·통신 속도 변경 도구에서 쓴다."""
        self._ensure_connected()
        try:
            rr = self._client.write_register(address, value, **{self._unit_kw: unit_id})
        except ModbusException as exc:
            raise DriverError(f"국번 {unit_id} 모듈이 응답하지 않습니다: {exc}") from exc
        except OSError as exc:
            self._client.close()
            raise DriverError(f"통신 포트 오류: {exc}") from exc
        if rr.isError():
            raise DriverError(f"국번 {unit_id} 모듈이 쓰기를 거부했습니다: {rr}")

    def close(self) -> None:
        self._client.close()
