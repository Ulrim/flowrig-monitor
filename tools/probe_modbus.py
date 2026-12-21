#!/usr/bin/env python3
"""통신선의 모듈 찾기·현재 전류 읽기.

지정한 포트·속도에서 국번 1~16을 훑어 응답하는 모듈을 찾고,
각 모듈의 원시값과 환산 전류(mA)를 1초마다 표로 출력한다.

    python tools/probe_modbus.py --port /dev/serial/by-id/usb-XXXX
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _common import add_serial_arguments, open_driver  # noqa: E402

from flowrig.convert import raw_to_ma  # noqa: E402
from flowrig.drivers.base import DriverError  # noqa: E402


def scan(driver, first: int, last: int) -> list[int]:
    found = []
    for unit in range(first, last + 1):
        try:
            driver.read_raw(unit)
        except DriverError:
            print(f"  국번 {unit:2d}: 응답 없음")
        else:
            print(f"  국번 {unit:2d}: 응답")
            found.append(unit)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_serial_arguments(parser)
    parser.add_argument("--first", type=int, default=1, help="훑기 시작 국번 (기본 1)")
    parser.add_argument("--last", type=int, default=16, help="훑기 끝 국번 (기본 16)")
    parser.add_argument(
        "--count", type=int, help="표를 이 횟수만 출력하고 끝낸다 (기본: Ctrl+C까지)"
    )
    parser.add_argument("--interval", type=float, default=1.0, help="출력 간격(초)")
    args = parser.parse_args(argv)

    driver, serial, ai = open_driver(args)
    print(f"포트 {serial.port}, {serial.baudrate} bps, 8-{serial.parity}-{serial.stopbits}")
    print(f"국번 {args.first}~{args.last}을 훑습니다...")
    try:
        try:
            found = scan(driver, args.first, args.last)
        except DriverError as exc:
            print(f"오류: {exc}")
            return 1
        if not found:
            print("응답하는 모듈이 없습니다. 전원, A/B 배선, 통신 속도를 확인하세요.")
            return 1
        print(f"\n찾은 모듈: 국번 {', '.join(map(str, found))}  (Ctrl+C로 종료)\n")
        print("시각      " + "".join(f"| 국번 {u:<3d} 원시값   전류(mA) " for u in found))
        n = 0
        while args.count is None or n < args.count:
            cells = []
            for unit in found:
                try:
                    raw = driver.read_raw(unit)
                    cells.append(f"|          {raw:6d}   {raw_to_ma(raw, ai):8.3f} ")
                except DriverError:
                    cells.append("|          응답 없음          ")
            print(time.strftime("%H:%M:%S  ") + "".join(cells), flush=True)
            n += 1
            if args.count is None or n < args.count:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print()
    finally:
        driver.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
