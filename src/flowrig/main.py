"""진입점: python -m flowrig

0단계에서는 모의 드라이버를 주기마다 읽어 로그로 보여 준다.
물리량 환산과 정밀한 수집 루프는 1단계에서 collector·convert로 옮긴다.
"""

from __future__ import annotations

import argparse
import logging
import time

from flowrig import __version__
from flowrig.config import Config, ConfigError, apply_sim_env, find_config_path, load_config
from flowrig.drivers.base import AnalogInputDriver, DriverError, TemperatureDriver
from flowrig.drivers.simulator import create_sim_drivers

log = logging.getLogger("flowrig")

SUMMARY_EVERY_S = 10.0


def read_once(config: Config, ai: AnalogInputDriver, temp: TemperatureDriver) -> str:
    """모든 채널을 한 번씩 읽어 한 줄로 만든다. 읽기 실패는 '무응답'으로 적는다."""
    parts = []
    for key, ch in config.channels.items():
        try:
            raw = ai.read_raw(ch.unit_id)
        except DriverError:
            parts.append(f"{key}=무응답")
            continue
        ma = (raw - config.modbus_ai.raw_offset) / config.modbus_ai.raw_per_mA
        parts.append(f"{key}={raw}({ma:.2f}mA)")
    for key, t in config.temperature.items():
        try:
            parts.append(f"{key}={temp.read_celsius(t.w1_id):.2f}℃")
        except DriverError:
            parts.append(f"{key}=무응답")
    return " ".join(parts)


def run(config: Config, duration_s: float | None, verbose: bool) -> None:
    ai, temp = create_sim_drivers(config)
    interval = config.sample_interval_s
    start = time.monotonic()
    next_tick = start
    next_summary = start
    try:
        while duration_s is None or next_tick - start < duration_s:
            try:
                line = read_once(config, ai, temp)
                if verbose or next_tick >= next_summary:
                    log.info("%s", line)
                    next_summary = next_tick + SUMMARY_EVERY_S
            except Exception:  # 수집은 예외로 멈추지 않는다
                log.exception("수집 중 오류, 다음 주기로 넘어갑니다")
            next_tick += interval
            time.sleep(max(0.0, next_tick - time.monotonic()))
    except KeyboardInterrupt:
        log.info("사용자 요청으로 종료합니다")
    finally:
        ai.close()
        temp.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flowrig", description="수류 시험장치 모니터링")
    parser.add_argument("--config", help="설정 파일 경로")
    parser.add_argument("--duration", type=float, help="지정한 초만큼 실행하고 끝낸다")
    parser.add_argument("--verbose", action="store_true", help="매 주기 값을 출력한다")
    parser.add_argument("--version", action="version", version=f"flowrig {__version__}")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        path = find_config_path(args.config)
        config = apply_sim_env(load_config(path))
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    log.info("flowrig %s 시작 (설정: %s, 모드: %s)", __version__, path, config.mode)
    if config.mode != "sim":
        log.error("real 모드는 아직 지원하지 않습니다(1단계에서 추가). mode: sim으로 실행하세요.")
        return 2
    sim = config.sim
    if sim.wire_break or sim.no_response or sim.temp_spike:
        log.warning(
            "오류 재현 스위치 켜짐: 단선=%s 무응답=%s 수온급상승=%s",
            sim.wire_break,
            sim.no_response,
            sim.temp_spike,
        )
    run(config, args.duration, args.verbose)
    return 0
