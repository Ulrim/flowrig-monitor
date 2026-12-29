"""모듈 번호 매기기 도구를 가짜 직렬 포트 건너편의 모의 모듈로 확인한다."""

import sys
from types import SimpleNamespace

import pytest

from tests.test_modbus_ai import FakeModules
from tests.test_tools import load_tool

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="pty가 필요하다")

RAW = 30993  # 압력이 없을 때 실제 장치에서 읽힌 값


class Bench:
    """사람이 하는 일(꽂기·뽑기)을 흉내 낸다. 새 번호는 뽑았다 꽂아야 적용된다."""

    def __init__(self, tool, monkeypatch, plugs, *, keeps_number=()):
        self.fake = FakeModules()
        self.numbers = {}  # 모듈 이름 → 지금 번호
        self.plugs = list(plugs)  # Enter를 누를 때마다 꽂혀 있는 모듈들
        self.on = []
        self.keeps_number = keeps_number
        monkeypatch.setattr(tool, "time", SimpleNamespace(sleep=self.sleep))
        monkeypatch.setattr("builtins.input", self.enter)

    def show(self):
        self.fake.values = {self.numbers[name]: RAW for name in self.on}

    def enter(self, prompt):
        step = self.plugs.pop(0)
        if isinstance(step, str):
            return step
        self.on = step
        self.show()
        return ""

    def sleep(self, seconds):
        if seconds == 0.2:  # 뽑히기를 기다리는 중이면 뽑고, 꽂히기를 기다리는 중이면 꽂는다
            if self.fake.values:
                self.fake.values = {}
            else:
                self.show()
        elif seconds == 5:  # 전원이 끊긴 동안 새 번호가 적용된다
            name = self.on[0]
            if name not in self.keeps_number:
                self.numbers[name] = int.from_bytes(self.fake.written[-1][2], "big")


@pytest.fixture
def tool():
    return load_tool("setup_modules")


def run(tool, bench):
    try:
        return tool.main(["--port", bench.fake.port, "--timeout", "0.15", "--no-service"])
    finally:
        bench.fake.close()


def test_numbers_every_module_then_checks_together(tool, monkeypatch, capsys):
    bench = Bench(tool, monkeypatch, [["앞"], ["뒤"], ["유량"], ["앞", "뒤", "유량"]])
    bench.numbers = {"앞": 2, "뒤": 2, "유량": 1}  # 여러 개가 한꺼번에 2번이 된 경우
    assert run(tool, bench) == 0
    assert bench.numbers == {"앞": 1, "뒤": 2, "유량": 3}
    assert [(u, a, int.from_bytes(v, "big")) for u, a, v in bench.fake.written] == [
        (2, 0x32, 1),
        (1, 0x32, 3),
    ]
    out = capsys.readouterr().out
    assert "지금 번호: 2번 (3.99 mA)" in out
    assert "모두 정상입니다" in out


def test_stops_when_module_forgets_new_number(tool, monkeypatch, capsys):
    bench = Bench(tool, monkeypatch, [["앞"], "s", "s"], keeps_number=("앞",))
    bench.numbers = {"앞": 2}
    assert run(tool, bench) == 1
    assert "전원을 껐다 켰는데도 2번으로 대답합니다" in capsys.readouterr().out


def test_asks_again_when_two_modules_are_plugged(tool, monkeypatch, capsys):
    bench = Bench(tool, monkeypatch, [["앞", "뒤"], ["앞"], "s", "s"])
    bench.numbers = {"앞": 1, "뒤": 2}
    assert run(tool, bench) == 0
    assert not bench.fake.written
    assert "모듈이 둘 이상" in capsys.readouterr().out


def test_together_shows_silent_and_broken_answers(tool, monkeypatch, capsys):
    bench = Bench(tool, monkeypatch, [["앞"], ["뒤"], "s", ["앞"], ["앞", "뒤"]])
    bench.numbers = {"앞": 1, "뒤": 2}
    assert run(tool, bench) == 0
    out = capsys.readouterr().out
    assert "✘ 2번 뒤 압력: 정상 0, 대답 없음 10, 깨짐 0" in out
    bus = tool.Bus(SimpleNamespace(), tool.ModbusAiConfig())
    bus.ask = lambda body, size: b"\x01\x04\x02\xff"
    assert not tool.check_together(bus, [1])
    assert "깨짐 10" in capsys.readouterr().out
