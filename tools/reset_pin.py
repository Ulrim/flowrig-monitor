#!/usr/bin/env python3
"""설정 잠금 번호를 잊었을 때: 잠금을 끈다.

sudo -u <서비스 사용자> /opt/flowrig/.venv/bin/python tools/reset_pin.py \\
    --config /etc/flowrig/config.yaml
그다음 프로그램을 다시 시작한다:  sudo systemctl restart flowrig
"""

from __future__ import annotations

import argparse

from flowrig.config import ConfigError, find_config_path, load_config, save_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="설정 잠금 번호 지우기")
    parser.add_argument("--config", help="설정 파일 경로 (기본: /etc/flowrig/config.yaml)")
    args = parser.parse_args(argv)
    try:
        path = find_config_path(args.config)
        config = load_config(path)
    except ConfigError as exc:
        print(exc)
        return 2
    if not config.security.pin_hash:
        print(f"설정 잠금이 켜져 있지 않습니다: {path}")
        return 0
    config.security.pin_hash = ""
    try:
        save_config(config, path)
    except OSError as exc:
        print(f"설정 파일을 고치지 못했습니다: {exc}")
        return 1
    print(f"설정 잠금을 껐습니다: {path}")
    print("프로그램을 다시 시작해야 적용됩니다:  sudo systemctl restart flowrig")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
