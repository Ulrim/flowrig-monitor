"""진입점: python -m flowrig

수집·저장·경보를 돌리고 화면(웹 서버)을 연다.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import threading

import uvicorn

from flowrig import __version__
from flowrig.api import create_app, lan_addresses
from flowrig.collector import Sample
from flowrig.config import (
    ConfigError,
    apply_sim_env,
    find_config_path,
    load_config,
)
from flowrig.convert import ChannelState
from flowrig.runtime import Runtime
from flowrig.storage import Storage

log = logging.getLogger("flowrig")

SUMMARY_EVERY_S = 60.0
_STATE_TEXT = {
    ChannelState.WIRE_BREAK: "단선",
    ChannelState.OVER_RANGE: "범위초과",
    ChannelState.NO_RESPONSE: "무응답",
}


def _num(value: float | None, digits: int) -> str:
    return "--" if value is None else f"{value:.{digits}f}"


def format_sample(sample: Sample, with_current: bool = False) -> str:
    """Sample을 로그 한 줄로 만든다. 빈 값은 --."""
    s = sample
    line = (
        f"전단 {_num(s.p_in_bar, 3)} 후단 {_num(s.p_out_bar, 3)} 차압 {_num(s.dp_bar, 3)} bar | "
        f"유량 {_num(s.flow_lpm, 2)} L/min 적산 {s.total_l:.2f} L | "
        f"수온 {_num(s.temp_in_c, 1)}/{_num(s.temp_tank_c, 1)} ℃"
    )
    if "CT1" in s.channels:
        line += f" | 전도도 {_num(s.cond_us, 0)} µS/cm"
    faults = [
        f"{key}={_STATE_TEXT[s.channels[key].state]}"
        for key in s.channels
        if s.channels[key].state in _STATE_TEXT
    ]
    if faults:
        line += " | " + " ".join(faults)
    if with_current:
        line += " | mA " + " ".join(f"{key}={_num(s.channels[key].ma, 2)}" for key in s.channels)
    return line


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
        file_config = load_config(path)
        config = apply_sim_env(file_config)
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
    log.info("저장 위치: %s", config.db_path)

    rt = Runtime(file_config, path, storage)
    every = 1 if args.verbose else max(1, round(SUMMARY_EVERY_S / config.sample_interval_s))
    count = 0

    def log_sample(sample: Sample) -> None:
        nonlocal count
        if count % every == 0:
            log.info("%s", format_sample(sample, with_current=args.verbose))
        count += 1

    rt.collector.subscribe(log_sample)

    app = create_app(rt)
    restart_requested = threading.Event()

    def request_restart() -> None:
        restart_requested.set()
        server.should_exit = True

    app.state.request_restart = request_restart
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.server.host,
            port=config.server.port,
            log_level="warning",
            access_log=False,
        )
    )
    if args.duration is not None:
        timer = threading.Timer(args.duration, lambda: setattr(server, "should_exit", True))
        timer.daemon = True
        timer.start()
    log.info("화면 주소: http://%s:%d/", "127.0.0.1", config.server.port)
    if config.server.lan_access:
        for ip in lan_addresses():
            log.info("다른 기기에서 접속: http://%s:%d/", ip, config.server.port)
    try:
        server.run()  # Ctrl+C·SIGTERM이면 수집을 멈추고 끝낸다
    finally:
        storage.add_event("stop", "프로그램 종료")
        storage.close()
    t = rt.collector.timing
    log.info(
        "수집 종료: %d주기, 주기 시작 오차 최대 %.1f ms, 한 주기 최대 %.0f ms, 주기 초과 %d회",
        t.cycles,
        t.max_start_error_s * 1000,
        t.max_cycle_s * 1000,
        t.overruns,
    )
    if restart_requested.is_set():
        # 화면에서 '지금 다시 시작'을 눌렀다. 같은 인자로 새로 실행한다
        log.info("프로그램을 다시 시작합니다")
        os.execv(sys.executable, [sys.executable, "-m", "flowrig", *sys.argv[1:]])
    return 0
