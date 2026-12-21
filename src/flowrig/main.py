"""진입점: python -m flowrig

드라이버를 만들고 수집을 돌리며 값을 로그로 보여 준다.
값은 SQLite에 저장한다. 화면은 다음 단계에서 붙는다.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sqlite3
import threading

from flowrig import __version__
from flowrig.collector import Collector, Sample, TemperaturePoller
from flowrig.config import (
    CHANNEL_KEYS,
    Config,
    ConfigError,
    apply_sim_env,
    find_config_path,
    load_config,
)
from flowrig.convert import ChannelState
from flowrig.drivers.base import AnalogInputDriver, TemperatureDriver
from flowrig.recorder import Recorder
from flowrig.storage import Storage

log = logging.getLogger("flowrig")

SUMMARY_EVERY_S = 10.0
_STATE_TEXT = {
    ChannelState.WIRE_BREAK: "단선",
    ChannelState.OVER_RANGE: "범위초과",
    ChannelState.NO_RESPONSE: "무응답",
}


def create_drivers(config: Config) -> tuple[AnalogInputDriver, TemperatureDriver]:
    if config.mode == "sim":
        from flowrig.drivers.simulator import create_sim_drivers

        return create_sim_drivers(config)
    # 라즈베리파이 전용 코드는 실제 모드에서만 불러온다
    from flowrig.drivers.modbus_ai import ModbusAnalogInput
    from flowrig.drivers.w1_temp import W1Temperature

    return ModbusAnalogInput(config.serial, config.modbus_ai), W1Temperature()


def _num(value: float | None, digits: int) -> str:
    return "--" if value is None else f"{value:.{digits}f}"


def format_sample(sample: Sample, with_current: bool = False) -> str:
    """Sample을 로그 한 줄로 만든다. 빈 값은 --."""
    s = sample
    line = (
        f"전단 {_num(s.p_in_bar, 3)} 후단 {_num(s.p_out_bar, 3)} 차압 {_num(s.dp_bar, 3)} bar | "
        f"유량 {_num(s.flow_lpm, 2)} L/min 적산 {s.total_l:.2f} L | "
        f"수온 {_num(s.temp_in_c, 1)}/{_num(s.temp_tank_c, 1)} ℃ | "
        f"전도도 {_num(s.cond_us, 0)} µS/cm"
    )
    faults = [
        f"{key}={_STATE_TEXT[s.channels[key].state]}"
        for key in CHANNEL_KEYS
        if s.channels[key].state in _STATE_TEXT
    ]
    if faults:
        line += " | " + " ".join(faults)
    if with_current:
        line += " | mA " + " ".join(f"{key}={_num(s.channels[key].ma, 2)}" for key in CHANNEL_KEYS)
    return line


def run(config: Config, storage: Storage, duration_s: float | None, verbose: bool) -> None:
    ai, temp = create_drivers(config)
    poller = TemperaturePoller(config, temp)
    collector = Collector(config, ai, poller)
    Recorder(config, storage, collector)
    log.info("저장 위치: %s", config.db_path)
    every = 1 if verbose else max(1, round(SUMMARY_EVERY_S / config.sample_interval_s))
    count = 0

    def log_sample(sample: Sample) -> None:
        nonlocal count
        if count % every == 0:
            log.info("%s", format_sample(sample, with_current=verbose))
        count += 1

    collector.subscribe(log_sample)

    def request_stop(signum, frame) -> None:
        collector.request_stop()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, request_stop)

    poller.poll_once()  # 첫 주기부터 수온이 보이도록 한 번 읽고 시작한다
    poller.start()
    try:
        collector.run(duration_s)
    except KeyboardInterrupt:
        log.info("사용자 요청으로 종료합니다")
    finally:
        poller.stop()
        ai.close()
        temp.close()
        storage.close()
    t = collector.timing
    log.info(
        "수집 종료: %d주기, 주기 시작 오차 최대 %.1f ms, 한 주기 최대 %.0f ms, 주기 초과 %d회",
        t.cycles,
        t.max_start_error_s * 1000,
        t.max_cycle_s * 1000,
        t.overruns,
    )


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
    sim = config.sim
    if config.mode == "sim" and (sim.wire_break or sim.no_response or sim.temp_spike):
        log.warning(
            "오류 재현 스위치 켜짐: 단선=%s 무응답=%s 수온급상승=%s",
            sim.wire_break,
            sim.no_response,
            sim.temp_spike,
        )
    try:
        storage = Storage(config.db_path)
    except (OSError, sqlite3.Error) as exc:
        log.error(
            "데이터 파일을 열지 못했습니다: %s (%s)\n설정의 data_dir를 쓸 수 있는 폴더로 바꾸세요.",
            config.db_path,
            exc,
        )
        return 2
    run(config, storage, args.duration, args.verbose)
    return 0
