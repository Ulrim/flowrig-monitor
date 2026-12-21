#!/usr/bin/env python3
"""모듈 국번 변경 (JK-420MA-C01-CH1).

모듈을 하나만 통신선에 연결한 상태에서 현재 국번과 새 국번을 받아
레지스터 0x0032에 기록한다. 전원을 완전히 껐다 켜야 적용된다.

    python tools/set_address.py --port /dev/serial/by-id/usb-XXXX --new 2
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _common import add_serial_arguments, open_driver  # noqa: E402

from flowrig.convert import raw_to_ma  # noqa: E402
from flowrig.drivers.base import DriverError  # noqa: E402

ADDRESS_REGISTER = 0x0032

WARNING = """\
==================================================================
 주의: 모듈을 반드시 '하나만' 통신선에 연결하고 진행하세요.
 출고 시 국번은 모두 1입니다. 여러 개를 동시에 연결한 채로 바꾸면
 같은 국번의 모듈이 한꺼번에 바뀌어 구분할 수 없게 됩니다.
=================================================================="""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_serial_arguments(parser)
    parser.add_argument("--current", type=int, default=1, help="현재 국번 (기본 1, 출고값)")
    parser.add_argument("--new", type=int, required=True, help="새 국번 (1~247)")
    parser.add_argument("--yes", action="store_true", help="확인 질문 없이 진행")
    args = parser.parse_args(argv)

    if not 1 <= args.new <= 247 or not 1 <= args.current <= 247:
        print("국번은 1~247이어야 합니다.")
        return 2
    print(WARNING)
    if args.new == args.current:
        print("현재 국번과 새 국번이 같습니다. 바꿀 것이 없습니다.")
        return 2

    driver, serial, ai = open_driver(args)
    try:
        try:
            raw = driver.read_raw(args.current)
        except DriverError as exc:
            print(f"국번 {args.current} 모듈을 읽지 못했습니다: {exc}")
            print("전원, A/B 배선, 현재 국번(--current)을 확인하세요.")
            return 1
        print(f"\n포트 {serial.port}, {serial.baudrate} bps")
        print(f"국번 {args.current} 모듈 응답 확인: 원시값 {raw}, 전류 {raw_to_ma(raw, ai):.3f} mA")
        try:
            driver.read_raw(args.new)
        except DriverError:
            pass
        else:
            print(
                f"\n국번 {args.new}도 응답합니다. 모듈이 둘 이상 연결되어 있습니다.\n"
                "하나만 남기고 다시 하세요."
            )
            return 1
        if not args.yes:
            answer = (
                input(f"\n국번을 {args.current} → {args.new}(으)로 바꿀까요? [y/N] ")
                .strip()
                .lower()
            )
            if answer not in ("y", "yes"):
                print("취소했습니다.")
                return 1
        try:
            driver.write_register(args.current, ADDRESS_REGISTER, args.new)
        except DriverError as exc:
            print(f"기록 실패: {exc}")
            return 1
    finally:
        driver.close()
    print(f"\n국번 {args.new}을(를) 기록했습니다.")
    print("★ 모듈 전원을 '완전히 껐다가' 다시 켜야 새 국번이 적용됩니다.")
    print(f"  전원을 다시 넣은 뒤 확인:  python tools/probe_modbus.py --port {serial.port}")
    print(f"  모듈에 국번 {args.new} 표시(라벨)를 붙여 두세요.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
