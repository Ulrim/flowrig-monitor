#!/usr/bin/env python3
"""변환 모듈(JK-420MA-C01-CH1) 번호를 차례로 매기고, 함께 연결했을 때까지 확인한다.

모듈을 하나씩 꽂으라고 안내하고, 지금 번호를 찾아 알맞은 번호로 바꾼 뒤, 전원이 실제로
꺼졌다 켜졌는지와 새 번호로 대답하는지를 확인한다. 마지막에 모두 꽂고 다시 확인한다.

    /opt/flowrig/.venv/bin/python tools/setup_modules.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

import serial as pyserial

sys.path.insert(0, str(Path(__file__).parent))

from _common import add_serial_arguments, load_optional_config  # noqa: E402

from flowrig.config import ModbusAiConfig, SerialConfig  # noqa: E402
from flowrig.convert import raw_to_ma  # noqa: E402
from flowrig.drivers.base import DriverError  # noqa: E402
from flowrig.drivers.modbus_ai import resolve_port  # noqa: E402

TARGETS = [(1, "앞 압력"), (2, "뒤 압력"), (3, "유량")]
ADDRESS_REGISTER = 0x0032
QUIET_S = 0.05  # 모듈을 부르기 전에 통신선을 비워 두는 시간
ROUNDS = 10  # 모두 꽂고 확인할 때 부르는 횟수


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


class Bus:
    """요청 하나에 돌아온 바이트를 그대로 보여 준다(조용한 것과 깨진 것을 구분하려고)."""

    def __init__(self, port: pyserial.Serial, ai: ModbusAiConfig) -> None:
        self._port = port
        self._ai = ai

    def ma(self, raw: int) -> str:
        return f"{raw_to_ma(raw, self._ai):.2f} mA"

    def ask(self, body: bytes, size: int) -> bytes:
        time.sleep(QUIET_S)
        self._port.reset_input_buffer()
        self._port.write(body + crc16(body))
        self._port.flush()
        answer = self._port.read(size)
        if answer:  # 여러 모듈이 겹쳐 대답하면 정해진 길이보다 더 온다
            time.sleep(0.02)
            answer += self._port.read(self._port.in_waiting)
        return answer

    def read(self, unit: int) -> tuple[int | None, bytes]:
        """(원시값, 받은 바이트). 제대로 된 대답이 아니면 원시값은 None."""
        answer = self.ask(bytes([unit, 4, 0, 0, 0, 1]), 7)
        good = len(answer) == 7 and answer[:3] == bytes([unit, 4, 2])
        if good and crc16(answer[:5]) == answer[5:]:
            return int.from_bytes(answer[3:5], "big"), answer
        return None, answer

    def alive(self, unit: int) -> bool:
        return any(self.read(unit)[0] is not None for _ in range(2))

    def set_address(self, unit: int, new: int) -> bool:
        body = bytes([unit, 6, 0, ADDRESS_REGISTER, 0, new])
        return self.ask(body, 8) == body + crc16(body)

    def scan(self, last: int) -> tuple[list[int], list[str]]:
        found, broken = [], []
        for unit in range(1, last + 1):
            value, answer = self.read(unit)
            if value is None and answer:  # 한 번 더 불러 보고도 깨지면 기록한다
                value, answer = self.read(unit)
            if value is not None:
                found.append(unit)
            elif answer:
                broken.append(f"{unit}번: {answer.hex(' ')}")
        return found, broken


def wait_power_cycle(bus: Bus, old: int, new: int) -> int:
    """플러그가 뽑혔다(대답 없음) 다시 꽂힐 때까지 기다렸다가 대답하는 번호를 돌려준다."""
    print("  ▶ 지금 이 모듈의 초록 플러그를 뽑으세요. (전원까지 끊겨야 새 번호가 적용됩니다)")
    while bus.alive(old) or bus.alive(new):
        time.sleep(0.2)
    print("    뽑힌 것을 확인했습니다. 5초 기다립니다...")
    time.sleep(5)
    print("  ▶ 다시 꽂으세요.")
    while True:
        for unit in (new, old):
            if bus.alive(unit):
                return unit
        time.sleep(0.2)


def setup_one(bus: Bus, target: int, name: str) -> bool:
    print(f"\n[{target}/3] {name} 모듈")
    while True:
        text = f"  ▶ {name} 모듈의 초록 플러그만 꽂고 나머지는 모두 뽑은 뒤 Enter (건너뛰기: s) "
        if input(text).strip().lower() == "s":
            print("  건너뛰었습니다.")
            return False
        print("  찾는 중...")
        found, broken = bus.scan(16)
        if not found and not broken:
            print("  1~16번에 없습니다. 247번까지 찾습니다(1분 반쯤)...")
            found, broken = bus.scan(247)
        for line in broken:
            print(f"  깨진 대답  {line}")
        if len(found) > 1:
            print(f"  {found}번이 함께 대답합니다. 모듈이 둘 이상 꽂혀 있습니다. 하나만 남기세요.")
            continue
        if not found:
            print("  대답이 없습니다. 이 플러그의 +/−(전원)와 A/B 선을 확인하고 다시 하세요.")
            continue
        now = found[0]
        raw = bus.read(now)[0]
        print(f"  지금 번호: {now}번" + (f" ({bus.ma(raw)})" if raw is not None else ""))
        if now == target:
            print(f"  ✔ {name} = {target}번. 바꿀 것이 없습니다.")
            return True
        if not bus.set_address(now, target):
            print("  번호를 쓰지 못했습니다. 다시 하세요.")
            continue
        print(f"  {now}번 → {target}번으로 썼습니다.")
        got = wait_power_cycle(bus, now, target)
        if got == target:
            print(f"  ✔ {name} = {target}번으로 바뀐 것을 확인했습니다.")
            return True
        print(f"  ✘ 전원을 껐다 켰는데도 {got}번으로 대답합니다. 이 화면을 사진으로 보내 주세요.")
        return False


def check_together(bus: Bus, units: list[int]) -> bool:
    print(f"\n[함께 확인] {', '.join(map(str, units))}번 모듈을 {ROUNDS}번씩 부릅니다.")
    all_good = True
    for unit in units:
        name = dict(TARGETS)[unit]
        good, silent, broken, raw = 0, 0, [], None
        for _ in range(ROUNDS):
            value, answer = bus.read(unit)
            if value is not None:
                good, raw = good + 1, value
            elif answer:
                broken.append(answer.hex(" "))
            else:
                silent += 1
        value_text = f", {bus.ma(raw)}" if raw is not None else ""
        mark = "✔" if good == ROUNDS else "✘"
        print(
            f"  {mark} {unit}번 {name}: 정상 {good}, 대답 없음 {silent}, 깨짐 {len(broken)}"
            + value_text
        )
        for text in sorted(set(broken))[:3]:
            print(f"      받은 것: {text}")
        all_good = all_good and good == ROUNDS
    return all_good


def run(bus: Bus) -> int:
    done = [target for target, name in TARGETS if setup_one(bus, target, name)]
    if len(done) < 2:
        print("\n확인된 모듈이 둘보다 적어 함께 확인하지 않습니다.")
        return 0 if done else 1
    names = ", ".join(dict(TARGETS)[u] for u in done)
    while True:
        text = f"\n  ▶ {names} 모듈을 모두 꽂고 Enter (넷째 모듈은 뽑아 둡니다. 끝내기: q) "
        if input(text).strip().lower() == "q":
            return 1
        if check_together(bus, done):
            print("\n모두 정상입니다.")
            return 0
        print(
            "\n따로는 되는데 함께 꽂으면 안 되는 모듈이 있습니다. 이 화면을 사진으로 보내 주세요.\n"
            "안 되는 모듈을 하나 뽑고 Enter를 누르면 나머지를 다시 확인합니다."
        )


def service(action: str) -> bool:
    return subprocess.run(["sudo", "systemctl", action, "flowrig"], check=False).returncode == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_serial_arguments(parser)
    parser.add_argument(
        "--no-service", action="store_true", help="모니터링 프로그램을 멈추고 켜는 일을 하지 않는다"
    )
    args = parser.parse_args(argv)
    config, _ = load_optional_config(args.config)
    cfg = config.serial if config else SerialConfig()
    if not args.no_service and not service("stop"):
        print("모니터링 프로그램을 멈추지 못했습니다.")
        return 1
    try:
        path = resolve_port(args.port or cfg.port)
        print(f"통신 포트: {path}")
        with pyserial.Serial(
            path,
            args.baudrate or cfg.baudrate,
            parity=cfg.parity,
            stopbits=cfg.stopbits,
            timeout=args.timeout or cfg.timeout_s,
        ) as port:
            return run(Bus(port, config.modbus_ai if config else ModbusAiConfig()))
    except (DriverError, OSError) as exc:
        print(f"통신 포트 오류: {exc}")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n그만두었습니다.")
        return 1
    finally:
        if not args.no_service:
            service("start")
            print("모니터링 프로그램을 다시 켰습니다.")


if __name__ == "__main__":
    raise SystemExit(main())
