"""모듈 찾기와 문제 진단."""

import os
import sys
import time

import pytest

from flowrig.config import ModbusAiConfig, SerialConfig
from flowrig.drivers.base import DriverError
from flowrig.drivers.modbus_ai import ModbusAnalogInput
from flowrig.modscan import ModuleScanner, diagnose
from tests.test_api import app, local, wait_for  # noqa: F401
from tests.test_modbus_ai import FakeModules

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="pty가 필요하다")

RAW_4MA = 30994  # 압력이 없을 때 실제 장치에서 읽힌 값


class SharedNumber(FakeModules):
    """clash 번호를 부르면 두 모듈이 겹쳐 대답한 것처럼 깨진 바이트를 돌려준다."""

    clash = None

    def _serve(self):
        while True:
            try:
                frame = os.read(self.master_fd, 8)
                if len(frame) == 8 and frame[0] == self.clash:
                    os.write(self.master_fd, b"\x01\x04\xfe\x02\x79\xff\x12\x80\x33")
                elif len(frame) == 8 and frame[0] in self.values:
                    self.reply(frame)
            except OSError:  # 찾는 도중에 시험이 끝나 통신선을 닫았다(대답하기 직전일 수도 있다)
                return

    def reply(self, frame):
        from tests.test_modbus_ai import crc16

        if frame[1] == 6:
            self.written.append((frame[0], int.from_bytes(frame[2:4], "big"), frame[4:6]))
            os.write(self.master_fd, frame)
            return
        body = frame[:2] + b"\x02" + self.values[frame[0]].to_bytes(2, "big")
        os.write(self.master_fd, body + crc16(body))


@pytest.fixture
def bench(cfg3):
    fake = SharedNumber()
    driver = ModbusAnalogInput(SerialConfig(port=fake.port, timeout_s=0.2), ModbusAiConfig())
    yield fake, ModuleScanner(driver, lambda: cfg3), cfg3
    driver.close()
    fake.close()


def titles(fake, scanner, cfg, values):
    fake.values = values
    return [f["title"] for f in diagnose(scanner.scan(16), cfg, 16)]


def test_all_modules_fine(bench):
    assert titles(*bench, {1: RAW_4MA, 2: RAW_4MA, 3: 31500}) == [
        "모든 모듈이 제 번호로 대답하고, 센서 전류도 정상입니다"
    ]


def test_missing_number_and_no_current(bench):
    """2번은 정상, 3번은 원시값 0, 1번은 없음: 실제 장치에서 본 상태."""
    fake, scanner, cfg = bench
    fake.values = {2: RAW_4MA, 3: 0}
    modules = scanner.scan(16)
    assert [(m["unit_id"], m["good"]) for m in modules] == [(1, 0), (2, 3), (3, 3)]
    assert modules[1]["ma"] == pytest.approx(3.992, abs=0.001)
    found = diagnose(modules, cfg, 16)
    assert found[0]["title"].startswith("1번(") and "없습니다" in found[0]["title"]
    assert "2개보다 많으면" in found[0]["steps"][0] and "2번, 3번" in found[0]["steps"][0]
    assert "전류가 오지 않습니다" in found[1]["title"] and "3번" in found[1]["title"]
    assert any("전류 출력" in s for s in found[1]["steps"])


def test_module_with_other_number_is_pointed_out(bench):
    got = titles(*bench, {2: RAW_4MA, 3: RAW_4MA, 7: RAW_4MA})
    assert len(got) == 1 and "대신 7번 모듈이 있습니다" in got[0]


def test_same_number_shows_broken_answer(bench):
    fake, scanner, cfg = bench
    fake.clash = 1
    fake.values = {2: RAW_4MA, 3: RAW_4MA}
    modules = scanner.scan(16)
    assert modules[0]["broken"] and not modules[0]["good"]
    got = diagnose(modules, cfg, 16)
    assert len(got) == 1 and "같은 번호의 모듈이 둘 이상" in got[0]["title"]


def test_nothing_answers(bench):
    assert "하나도 없습니다" in titles(*bench, {})[0]


def test_change_number_only_when_alone(bench):
    fake, scanner, _ = bench
    fake.values = {2: RAW_4MA, 3: RAW_4MA}
    with pytest.raises(DriverError, match="둘 이상"):
        scanner.change_number(2, 1)
    assert not fake.written
    fake.values = {2: RAW_4MA}
    scanner.start(247)  # 찾는 중이어도 그만두고 번호를 바꾼다
    scanner.change_number(2, 1)
    assert scanner.status()["result"] is None
    assert fake.written == [(2, 0x32, b"\x00\x01")]
    assert not scanner.status()["running"]


def test_missing_converter_is_reported(cfg3):
    driver = ModbusAnalogInput(SerialConfig(port="/dev/does-not-exist"), ModbusAiConfig())
    scanner = ModuleScanner(driver, lambda: cfg3)
    scanner.start()
    result = wait_for(lambda: scanner.status()["result"])
    assert "포트" in result["error"] and result["findings"][0]["level"] == "bad"


def test_wider_search_replaces_quick_one(bench):
    _, scanner, _ = bench
    scanner.start()
    scanner.start(40)
    assert scanner.status()["last"] == 40
    scanner.start()  # 넓게 찾는 중에 온 짧은 찾기는 무시한다
    assert scanner.status()["last"] == 40 and scanner.status()["running"]
    scanner._cancel.set()


def test_api_scan_and_rules(app, local):  # noqa: F811
    assert app.post("/api/modules/scan", json={}).json()["running"]
    result = wait_for(lambda: app.get("/api/modules/scan").json()["result"])
    assert [m["unit_id"] for m in result["modules"] if m["good"]][:3] == [1, 2, 3]
    assert app.post("/api/modules/number", json={"current": 2, "new": 1}).status_code == 403
    wait_for(lambda: not local.get("/api/modules/scan").json()["running"])
    r = local.post("/api/modules/number", json={"current": 2, "new": 1})
    assert r.status_code == 409 and "둘 이상" in r.text


def test_api_refuses_during_test(local):  # noqa: F811
    wait_for(lambda: local.get("/api/status").json()["values"])
    r = local.post("/api/tests", json={"name": "점검", "force": True})
    assert r.status_code < 300, r.text
    assert local.post("/api/modules/scan", json={}).status_code == 409


def test_collection_goes_on_during_scan(bench):
    """모듈을 찾는 동안에도 수집이 값을 읽는다(통신선을 번갈아 쓴다)."""
    fake, scanner, _ = bench
    fake.values = {2: RAW_4MA}
    scanner.start()
    began, reads = time.monotonic(), 0
    while scanner.status()["running"]:
        assert scanner._ai.read_raw(2) == RAW_4MA
        reads += 1
    assert reads >= 5 and time.monotonic() - began < 10
