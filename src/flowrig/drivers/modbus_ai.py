"""JK-420MA-C01-CH1 (4-20 mA → RS485 Modbus RTU) 드라이버."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pymodbus.client import ModbusSerialClient
from pymodbus.exceptions import ModbusException

from flowrig import serialports
from flowrig.config import ModbusAiConfig, SerialConfig
from flowrig.drivers.base import AnalogInputDriver, DriverError

log = logging.getLogger(__name__)

# 다른 모듈을 부르기 전에 통신선을 비워 두는 시간. 한 선에 여러 모듈이 있으면 모두가 서로의 말을
# 듣는데, 앞 모듈의 대답 바로 뒤에 부르면 두 말이 한 덩어리로 들려 대답하지 않는 모듈이 있다.
# 규격(Modbus RTU)은 3.5글자(9600 bps에서 약 4 ms)이고, USB 변환기의 지연을 생각해 넉넉히 둔다
UNIT_GAP_S = 0.02


def find_ports() -> list[str]:
    """센서용으로 쓸 수 있는 USB 직렬 장치. 펌프 차단기용 Zigbee 동글은 빼고 돌려준다."""
    return serialports.sensor_ports()


def resolve_port(port: str, finder: Callable[[], list[str]] = find_ports) -> str:
    """설정의 port가 auto(또는 예전 자리표시)이면 꽂힌 컨버터를 찾아 그 경로를 돌려준다."""
    if port != "auto" and "XXXX" not in port:
        # 직접 적은 경로가 우선이지만, 펌프 통신이 쓰는 동글이면 열지 않는다(둘 다 망가진다)
        if str(Path(port).resolve()) in serialports.zigbee_real_ports():
            raise DriverError(
                f"설정의 serial.port({port})는 펌프 차단기용 Zigbee 동글입니다. "
                "센서용 USB 통신 변환기의 경로로 고치거나 auto로 두세요"
            )
        return port
    found = finder()
    if not found:
        raise DriverError(
            "센서용 USB 장치가 없습니다. USB-RS485 컨버터를 찾지 못했습니다. "
            "USB에 꽂혀 있는지 확인하세요"
        )
    if len(found) > 1:
        raise DriverError(
            "USB 직렬 장치가 여러 개입니다. 설정의 serial.port에 하나를 적으세요: "
            + ", ".join(found)
        )
    return found[0]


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
        self._factory = client_factory
        self._client: Any = None
        self._read: Any = None
        self._unit_kw = "slave"
        self.port: str | None = None  # 지금 쓰는 포트 (아직 못 찾았으면 None)
        self._last_unit: int | None = None  # 마지막으로 부른 모듈과 그 통신이 끝난 시각
        self._last_end = 0.0

    def _ensure_connected(self) -> None:
        if self._client is not None and self._client.connected:
            return
        if self._client is None:
            # 컨버터를 나중에 꽂아도 되도록 읽을 때마다 다시 찾는다
            port = resolve_port(self._serial.port, find_ports)
            client = self._factory(self._serial.model_copy(update={"port": port}))
            fn = "read_input_registers" if self._ai.function == 4 else "read_holding_registers"
            self._read = getattr(client, fn)
            # pymodbus 판에 따라 국번 인자 이름이 다르다 (slave → device_id)
            params = inspect.signature(self._read).parameters
            self._unit_kw = "device_id" if "device_id" in params else "slave"
            self._client, self.port = client, port
            log.info("통신 포트: %s", port)
        try:
            ok = self._client.connect()
        except Exception as exc:
            self._drop()
            raise DriverError(f"통신 포트를 열지 못했습니다: {self.port} ({exc})") from exc
        if not ok:
            port = self.port
            self._drop()
            raise DriverError(f"통신 포트를 열지 못했습니다: {port}")

    def _drop(self) -> None:
        """포트를 닫고 다음 읽기에서 다시 찾게 한다(컨버터를 뺐다 꽂은 경우)."""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # 이미 사라진 장치를 닫다가 나는 오류는 무시한다
                log.debug("포트를 닫는 중 오류", exc_info=True)
        self._client = None

    def _wait_quiet(self, unit_id: int) -> None:
        """부르는 모듈이 바뀔 때만 통신선이 조용해지기를 기다린다."""
        if self._last_unit not in (None, unit_id):
            left = self._last_end + UNIT_GAP_S - time.monotonic()
            if left > 0:
                time.sleep(left)
        self._last_unit = unit_id

    def read_raw(self, unit_id: int) -> int:
        self._ensure_connected()
        self._wait_quiet(unit_id)
        try:
            rr = self._read(
                self._ai.register_address, count=self._ai.count, **{self._unit_kw: unit_id}
            )
        except ModbusException as exc:
            raise DriverError(f"국번 {unit_id} 모듈이 응답하지 않습니다: {exc}") from exc
        except OSError as exc:  # USB 컨버터가 빠진 경우 등: 다음 읽기에서 다시 연다
            self._drop()
            raise DriverError(f"통신 포트 오류: {exc}") from exc
        finally:
            self._last_end = time.monotonic()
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
            self._drop()
            raise DriverError(f"통신 포트 오류: {exc}") from exc
        if rr.isError():
            raise DriverError(f"국번 {unit_id} 모듈이 쓰기를 거부했습니다: {rr}")

    def close(self) -> None:
        self._drop()
