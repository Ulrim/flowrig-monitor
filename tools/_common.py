"""도구 공통: 설정 파일에서 통신 조건을 가져오고 드라이버를 만든다."""

from __future__ import annotations

import argparse

from flowrig.config import (
    Config,
    ConfigError,
    ModbusAiConfig,
    SerialConfig,
    find_config_path,
    load_config,
)
from flowrig.drivers.base import DriverError
from flowrig.drivers.modbus_ai import ModbusAnalogInput, resolve_port


def add_serial_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="설정 파일 경로 (통신 조건의 기본값을 여기서 가져온다)")
    parser.add_argument("--port", help="통신 포트. 예: /dev/serial/by-id/usb-...")
    parser.add_argument("--baudrate", type=int, help="통신 속도 (기본: 설정 파일 값 또는 9600)")
    parser.add_argument("--timeout", type=float, help="응답 대기 시간(초)")


def load_optional_config(path: str | None) -> tuple[Config | None, str | None]:
    """설정 파일이 있으면 읽는다. --config를 직접 줬는데 못 읽으면 오류."""
    try:
        found = find_config_path(path)
        return load_config(found), str(found)
    except ConfigError:
        if path:
            raise
        return None, None


def open_driver(args: argparse.Namespace) -> tuple[ModbusAnalogInput, SerialConfig, ModbusAiConfig]:
    config, _ = load_optional_config(args.config)
    serial = (config.serial if config else SerialConfig()).model_copy()
    ai = config.modbus_ai if config else ModbusAiConfig()
    if args.port:
        serial.port = args.port
    if args.baudrate:
        serial.baudrate = args.baudrate
    if args.timeout:
        serial.timeout_s = args.timeout
    try:
        serial.port = resolve_port(serial.port)
    except DriverError as exc:
        raise SystemExit(
            f"{exc}\n포트를 직접 정하려면 --port /dev/serial/by-id/... 로 지정합니다."
        ) from exc
    return ModbusAnalogInput(serial, ai), serial, ai
