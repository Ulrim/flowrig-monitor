#!/usr/bin/env python3
"""전류 보정 도우미.

기준 전류 4 mA와 20 mA를 넣었을 때의 측정값으로 채널의 cal_gain, cal_offset_mA를
계산해 설정 파일에 저장한다.

    # 모듈에서 직접 읽으며 진행 (flowrig 서비스를 멈춘 상태에서)
    python tools/calibrate.py --config /etc/flowrig/config.yaml --channel PT1

    # 이미 알고 있는 측정값을 넣어 계산만
    python tools/calibrate.py --config /etc/flowrig/config.yaml --channel PT1 --m4 4.05 --m20 19.90
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _common import add_serial_arguments, load_optional_config, open_driver  # noqa: E402

from flowrig.config import CHANNEL_KEYS, ConfigError, save_config  # noqa: E402
from flowrig.convert import raw_to_ma, two_point_calibration  # noqa: E402
from flowrig.drivers.base import DriverError  # noqa: E402


def measure(driver, unit_id: int, ai, seconds: float) -> float:
    """seconds 동안 읽어 보정 전 전류의 평균을 낸다."""
    values = []
    end = time.monotonic() + seconds
    while time.monotonic() < end or len(values) < 5:
        values.append(raw_to_ma(driver.read_raw(unit_id), ai))
        time.sleep(0.05)
    spread = max(values) - min(values)
    mean = statistics.fmean(values)
    print(f"  {len(values)}회 평균 {mean:.4f} mA (흔들림 {spread:.4f} mA)")
    if spread > 0.05:
        print("  ※ 값이 흔들립니다. 기준 전류가 안정된 뒤 다시 하는 것이 좋습니다.")
    return mean


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_serial_arguments(parser)
    parser.add_argument("--channel", required=True, choices=CHANNEL_KEYS, help="보정할 채널")
    parser.add_argument("--m4", type=float, help="기준 4 mA를 넣었을 때의 측정값(mA)")
    parser.add_argument("--m20", type=float, help="기준 20 mA를 넣었을 때의 측정값(mA)")
    parser.add_argument("--seconds", type=float, default=5.0, help="측정 시간(초, 기본 5)")
    parser.add_argument("--dry-run", action="store_true", help="계산만 하고 저장하지 않는다")
    parser.add_argument("--yes", action="store_true", help="확인 질문 없이 저장")
    args = parser.parse_args(argv)

    try:
        config, path = load_optional_config(args.config)
    except ConfigError as exc:
        print(exc)
        return 2
    if config is None:
        print("설정 파일을 찾지 못했습니다. --config로 지정하세요.")
        return 2
    if args.channel not in config.channels:
        print(f"{args.channel} 채널은 설정 파일에 없습니다.")
        return 2
    ch = config.channels[args.channel]
    print(f"설정 파일: {path}")
    print(f"채널 {args.channel} {ch.name} (국번 {ch.unit_id})")
    print(f"현재 보정: cal_gain {ch.cal_gain}, cal_offset_mA {ch.cal_offset_mA}")

    m4, m20 = args.m4, args.m20
    if (m4 is None) != (m20 is None):
        print("--m4와 --m20은 함께 주어야 합니다.")
        return 2
    if m4 is None:
        print("\n모듈에서 직접 읽습니다. flowrig 서비스가 돌고 있으면 먼저 멈추세요:")
        print("  sudo systemctl stop flowrig")
        driver, _, ai = open_driver(args)
        try:
            input("\n[1/2] 센서 대신 기준 전류 4 mA를 넣고 Enter를 누르세요 ")
            m4 = measure(driver, ch.unit_id, ai, args.seconds)
            input("[2/2] 기준 전류 20 mA를 넣고 Enter를 누르세요 ")
            m20 = measure(driver, ch.unit_id, ai, args.seconds)
        except DriverError as exc:
            print(f"읽기 실패: {exc}")
            return 1
        finally:
            driver.close()

    try:
        gain, offset = two_point_calibration(m4, m20)
    except ValueError as exc:
        print(f"계산할 수 없습니다: {exc}")
        return 1
    gain, offset = round(gain, 6), round(offset, 5)
    print(f"\n4 mA 측정 {m4:.4f} mA, 20 mA 측정 {m20:.4f} mA")
    print(f"→ cal_gain {gain}, cal_offset_mA {offset}")
    print(
        f"  확인: {m4:.4f} → {m4 * gain + offset:.4f} mA, {m20:.4f} → {m20 * gain + offset:.4f} mA"
    )
    if not 0.8 <= gain <= 1.25 or abs(offset) > 2.0:
        print("측정값이 4·20 mA에서 너무 멉니다. 기준 전류와 배선을 확인하세요. 저장하지 않습니다.")
        return 1
    if args.dry_run:
        print("--dry-run: 저장하지 않았습니다.")
        return 0
    if not args.yes and input("설정 파일에 저장할까요? [y/N] ").strip().lower() not in ("y", "yes"):
        print("저장하지 않았습니다.")
        return 1
    ch.cal_gain, ch.cal_offset_mA = gain, offset
    save_config(config, path)
    print(f"저장했습니다: {path}")
    print("flowrig 서비스를 다시 시작하면 적용됩니다:  sudo systemctl restart flowrig")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
