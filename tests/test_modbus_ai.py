"""ModbusAnalogInput을 가짜 직렬 포트(pty) 건너편의 모의 JK 모듈과 실제로 통신시켜 확인한다."""

import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from pymodbus.exceptions import ModbusIOException

from flowrig.config import ModbusAiConfig, SerialConfig
from flowrig.drivers.base import DriverError
from flowrig.drivers.modbus_ai import UNIT_GAP_S, ModbusAnalogInput, find_answer, resolve_port

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="pty가 필요하다")


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


class FakeModules:
    """국번별 원시값을 가진 Modbus RTU 응답기. 받은 요청을 requests에 남긴다."""

    def __init__(self) -> None:
        self.values: dict[int, int] = {1: 0x7EEE, 2: 0x7BCE}
        self.requests: list[bytes] = []
        self.written: list[tuple[int, int, bytes]] = []
        self.corrupt_crc = False
        self.master_fd, slave_fd = os.openpty()
        self.port = os.ttyname(slave_fd)
        self._slave_fd = slave_fd
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        buf = b""
        while True:
            try:
                chunk = os.read(self.master_fd, 64)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 8:
                frame, buf = buf[:8], buf[8:]
                self.requests.append(frame)
                unit, function = frame[0], frame[1]
                if unit not in self.values:
                    continue  # 없는 국번은 대답하지 않는다
                if function == 6:  # 레지스터 쓰기: 받은 그대로 되돌려 준다
                    self.written.append((unit, int.from_bytes(frame[2:4], "big"), frame[4:6]))
                    os.write(self.master_fd, frame)
                    continue
                body = bytes([unit, function, 2]) + self.values[unit].to_bytes(2, "big")
                crc = b"\x00\x00" if self.corrupt_crc else crc16(body)
                os.write(self.master_fd, body + crc)

    def close(self) -> None:
        os.close(self.master_fd)
        os.close(self._slave_fd)


@pytest.fixture
def modules():
    m = FakeModules()
    yield m
    m.close()


@pytest.fixture
def driver(modules):
    d = ModbusAnalogInput(SerialConfig(port=modules.port, timeout_s=0.2), ModbusAiConfig())
    yield d
    d.close()


def test_request_frame_matches_vendor_document(modules, driver):
    assert driver.read_raw(1) == 0x7EEE
    # 요청서 3절: 01 04 00 00 00 01 31 CA
    assert modules.requests[0] == bytes.fromhex("01 04 00 00 00 01 31 CA")


def test_reads_each_unit(modules, driver):
    assert driver.read_raw(2) == 0x7BCE
    assert modules.requests[-1][:2] == b"\x02\x04"
    modules.values[1] = 34980
    assert driver.read_raw(1) == 34980


def test_silent_unit_raises_then_bus_recovers(modules, driver):
    with pytest.raises(DriverError):
        driver.read_raw(3)
    assert driver.read_raw(1) == 0x7EEE


def test_bad_crc_raises(modules, driver):
    modules.corrupt_crc = True
    with pytest.raises(DriverError):
        driver.read_raw(1)
    modules.corrupt_crc = False
    assert driver.read_raw(1) == 0x7EEE


def test_function_3_uses_holding_registers(modules):
    d = ModbusAnalogInput(
        SerialConfig(port=modules.port, timeout_s=0.2), ModbusAiConfig(function=3)
    )
    try:
        assert d.read_raw(1) == 0x7EEE
        assert modules.requests[-1][1] == 3
    finally:
        d.close()


def test_missing_port_raises_driver_error():
    d = ModbusAnalogInput(SerialConfig(port="/dev/does-not-exist"), ModbusAiConfig())
    with pytest.raises(DriverError, match="포트"):
        d.read_raw(1)
    with pytest.raises(DriverError):  # 다음 주기에도 예외 종류가 같다
        d.read_raw(1)


def test_write_register_frame_matches_vendor_document(modules, driver):
    driver.write_register(1, 0x0032, 2)
    # 요청서 3절: 01 06 00 32 00 02 A9 C4
    assert modules.requests[-1] == bytes.fromhex("01 06 00 32 00 02 A9 C4")
    with pytest.raises(DriverError):
        driver.write_register(9, 0x0032, 2)


def test_auto_port_picks_the_only_converter():
    assert resolve_port("auto", lambda: ["/dev/serial/by-id/usb-A"]) == "/dev/serial/by-id/usb-A"
    assert resolve_port("/dev/ttyUSB3", lambda: []) == "/dev/ttyUSB3"  # 직접 적은 경로는 그대로
    with pytest.raises(DriverError, match="찾지 못했습니다"):
        resolve_port("auto", lambda: [])
    with pytest.raises(DriverError, match="여러 개"):
        resolve_port("auto", lambda: ["/dev/a", "/dev/b"])


def test_auto_port_finds_converter_plugged_in_later(modules, monkeypatch):
    found: list[str] = []
    monkeypatch.setattr("flowrig.drivers.modbus_ai.find_ports", lambda: found)
    d = ModbusAnalogInput(SerialConfig(port="auto", timeout_s=0.2), ModbusAiConfig())
    try:
        with pytest.raises(DriverError, match="찾지 못했습니다"):
            d.read_raw(1)
        found.append(modules.port)  # 컨버터를 꽂았다
        assert d.read_raw(1) == 0x7EEE and d.port == modules.port
    finally:
        d.close()


def test_line_is_quiet_before_calling_another_module():
    """한 선에 모듈이 여럿이면 다른 모듈을 부르기 전에 사이를 띄운다(대답이 없던 뒤에도)."""
    calls = []  # (모듈 번호, 부른 시각, 끝난 시각)

    class Client:
        connected = False

        def connect(self):
            self.connected = True
            return True

        def read_input_registers(self, address, *, count=1, device_id=1):
            start = time.monotonic()
            time.sleep(0.002)
            calls.append((device_id, start, time.monotonic()))
            if device_id == 2:
                raise ModbusIOException("대답 없음")
            return SimpleNamespace(isError=lambda: False, registers=[31000])

    config = SerialConfig(port="/dev/ttyUSB9")
    driver = ModbusAnalogInput(config, ModbusAiConfig(), lambda serial: Client())
    driver.read_raw(1)
    driver.read_raw(1)
    with pytest.raises(DriverError):
        driver.read_raw(2)
    driver.read_raw(3)
    gaps = [b[1] - a[2] for a, b in zip(calls, calls[1:], strict=False)]
    assert gaps[0] < UNIT_GAP_S / 2  # 같은 모듈을 이어 읽을 때는 늦추지 않는다
    assert gaps[1] >= UNIT_GAP_S * 0.95 and gaps[2] >= UNIT_GAP_S * 0.95


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"\x00", b""),
        (b"\xff", b""),
        (b"\x00\x00\xff", b""),
        (b"", b"\x00"),
        (b"\x01\x04", b"\xff\xff"),
    ],
)
def test_stray_bytes_around_the_answer_are_ignored(before, after):
    """모듈을 여럿 달면 대답 앞뒤에 엉뚱한 바이트가 섞일 수 있다."""
    m = FakeModules()
    driver = ModbusAnalogInput(SerialConfig(port=m.port, timeout_s=0.2), ModbusAiConfig())
    whole = os.write

    def noisy(fd, data):
        return whole(fd, before + data + after if fd == m.master_fd else data)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "write", noisy)
        for unit in (1, 2, 1, 2):
            assert driver.read_raw(unit) == m.values[unit]
            assert driver.probe(unit)[0] == m.values[unit]
        driver.write_register(1, 0x32, 7)
    assert m.written
    driver.close()


def test_echoed_request_is_not_taken_for_an_answer():
    """보낸 것을 되돌려 주는 변환기에서도 대답만 골라 읽고, 대답이 없으면 없다고 한다."""
    request = bytes.fromhex("01 04 00 00 00 01 31 ca")
    assert find_answer(request, b"\x01\x04\x02", 7) == b""
    body = b"\x01\x04\x02\x79\x12"
    assert find_answer(request + body + crc16(body), b"\x01\x04\x02", 7)[3:5] == b"\x79\x12"
    assert find_answer(body + b"\x00\x00", b"\x01\x04\x02", 7) == b""
