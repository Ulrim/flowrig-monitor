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
from collections.abc import Callable

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from flowrig import __version__
from flowrig.api import create_app
from flowrig.collector import Sample
from flowrig.config import (
    ConfigError,
    apply_sim_env,
    find_config_path,
    load_config,
)
from flowrig.convert import ChannelState
from flowrig.logs import flush_logs, setup_logging
from flowrig.network import lan_addresses
from flowrig.pump_off import OffLoop, uses_mqtt
from flowrig.runtime import Runtime
from flowrig.storage import Storage

log = logging.getLogger("flowrig")

SUMMARY_EVERY_S = 60.0
STORAGE_RETRY_S = 15.0  # 저장 파일을 열지 못했을 때 다시 열어 보는 간격
# 끝낼 때 열린 요청을 기다리는 시간. 받다 만 다른 기기 하나 때문에 끝내지도, 다시 시작하지도 못하면
# 안 된다. 그때 받고 있던 CSV는 끊길 수 있다
GRACE_S = 10
EXIT_STORAGE = 2  # 저장 파일을 열지 못함
EXIT_RECOVERED = 3  # 저장 파일이 다시 열려서, 정상 실행으로 넘어가려고 끝냄(서비스가 다시 띄운다)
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


_ERROR_PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><title>수류 시험장치</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="20">
<style>body{{font-family:sans-serif;background:#1b1f24;color:#f2f2f2;margin:0;padding:6vh 6vw}}
h1{{font-size:2rem;color:#ffb74d}}p{{font-size:1.3rem;line-height:1.6}}
code{{display:block;margin-top:2vh;font-size:1rem;color:#b0bec5;word-break:break-all}}</style></head>
<body><h1>측정값을 저장할 수 없어 기록을 시작하지 못했습니다</h1>
<p>장치를 껐다 켜 보세요. 그래도 이 화면이 나오면 관리자에게 아래 내용을 알려 주세요.<br>
저장할 수 있게 되면 이 화면은 저절로 원래 화면으로 바뀝니다.</p>
<code>{detail}</code></body></html>"""


def create_error_app(detail: str) -> FastAPI:
    """저장 파일을 열지 못했을 때 띄우는 안내 전용 화면. 측정·기록은 하지 않는다."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    safe = detail.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    message = "측정값을 저장할 수 없어 기록을 시작하지 못했습니다"

    @app.get("/api/status")
    def status() -> JSONResponse:
        # 503이라 갱신 스크립트의 정상 확인(curl -f)도 실패로 본다
        return JSONResponse(
            {"detail": message, "code": "storage_unavailable", "fatal": True, "reason": detail},
            status_code=503,
        )

    @app.get("/{path:path}")
    def page(path: str) -> HTMLResponse:
        return HTMLResponse(
            _ERROR_PAGE.format(detail=safe), status_code=503, headers={"Cache-Control": "no-store"}
        )

    return app


class Server(uvicorn.Server):
    """끝내라는 신호를 받는 순간 펌프부터 끄고 켜기를 막는다.

    uvicorn은 신호를 받은 뒤 열린 연결이 끝나기를 먼저 기다리므로, 종료 절차에만 맡기면
    그만큼 늦어진다.
    """

    on_exit: Callable[[], None] | None = None

    def handle_exit(self, sig, frame) -> None:
        if self.on_exit is not None:
            # 신호 처리기 안에서 잠금을 기다리면 멈출 수 있어 따로 돌린다
            threading.Thread(target=self.on_exit, name="flowrig-pump-exit", daemon=True).start()
        super().handle_exit(sig, frame)


def serve_storage_error(config, detail: str, duration: float | None) -> int:
    """안내 화면을 띄우고, 저장 파일이 열리게 되면 끝낸다(서비스가 정상으로 다시 띄운다).

    그냥 끝내면 서비스가 3초마다 다시 시작하기만 하고 화면에는 아무것도 나오지 않는다.
    """
    server = uvicorn.Server(
        uvicorn.Config(
            create_error_app(detail),
            host=config.server.host,
            port=config.server.port,
            log_level="warning",
            log_config=None,  # uvicorn의 로그도 우리 쪽으로 받는다(따로 쓰면 막힐 수 있다)
            access_log=False,
            timeout_graceful_shutdown=GRACE_S,
        )
    )
    pump_off = None
    if config.pump.enabled and uses_mqtt(config.mode):
        # 측정이 없으면 펌프를 감시할 수 없다. 꺼짐이 확인될 때까지 끄기를 되풀이한다
        pump_off = OffLoop(config.pump.mqtt).start()
    recovered = threading.Event()
    stop = threading.Event()

    def retry() -> None:
        while not stop.wait(STORAGE_RETRY_S):
            try:
                Storage(config.db_path).close()
            except (OSError, sqlite3.Error):
                continue
            log.info("저장 파일이 다시 열립니다. 정상 실행으로 넘어갑니다")
            recovered.set()
            server.should_exit = True
            return

    threading.Thread(target=retry, name="flowrig-storage-retry", daemon=True).start()
    if duration is not None:
        timer = threading.Timer(duration, lambda: setattr(server, "should_exit", True))
        timer.daemon = True
        timer.start()
    try:
        server.run()
    except (OSError, SystemExit) as exc:  # 포트를 열지 못한 경우 등
        log.error("안내 화면을 띄우지 못했습니다: %s", exc)
    finally:
        stop.set()
        if pump_off is not None:
            pump_off.stop()
    return EXIT_RECOVERED if recovered.is_set() else EXIT_STORAGE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flowrig", description="수류 시험장치 모니터링")
    parser.add_argument("--config", help="설정 파일 경로")
    parser.add_argument("--duration", type=float, help="지정한 초만큼 실행하고 끝낸다")
    parser.add_argument("--verbose", action="store_true", help="매 주기 값을 출력한다")
    parser.add_argument("--version", action="version", version=f"flowrig {__version__}")
    args = parser.parse_args(argv)

    setup_logging()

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
        # 그냥 끝내면 화면에 아무것도 나오지 않는다. 안내 화면을 띄우고 열릴 때까지 기다린다
        return serve_storage_error(config, f"{config.db_path}: {exc}", args.duration)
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
    cleaned = threading.Event()

    def cleanup() -> None:
        """종료 기록을 남기고 저장 파일을 닫는다. 수집이 멈춘 뒤 한 번만 실행된다.

        서버의 종료 절차 안에서 불린다. SIGTERM(서비스 중지·갱신·장치 끄기)으로 끝날 때는
        서버가 멈춘 뒤 프로세스가 곧바로 끝나므로, main의 뒷부분에 두면 실행되지 않는다.
        """
        if cleaned.is_set():
            return
        cleaned.set()
        t = rt.collector.timing
        log.info(
            "수집 종료: %d주기, 주기 시작 오차 최대 %.1f ms, 한 주기 최대 %.0f ms, 주기 초과 %d회",
            t.cycles,
            t.max_start_error_s * 1000,
            t.max_cycle_s * 1000,
            t.overruns,
        )
        try:
            storage.add_event("stop", "프로그램 종료")
        except Exception:
            log.exception("종료 기록을 남기지 못했습니다")
        storage.close()
        flush_logs()  # 신호로 끝날 때는 이 뒤로 기회가 없다

    app = create_app(rt, on_shutdown=cleanup)
    restart_requested = threading.Event()

    def request_restart() -> None:
        rt.prepare_stop()
        restart_requested.set()
        server.should_exit = True

    app.state.request_restart = request_restart
    server = Server(
        uvicorn.Config(
            app,
            host=config.server.host,
            port=config.server.port,
            log_level="warning",
            log_config=None,  # uvicorn의 로그도 우리 쪽으로 받는다(따로 쓰면 막힐 수 있다)
            access_log=False,
            timeout_graceful_shutdown=GRACE_S,
        )
    )
    server.on_exit = rt.prepare_stop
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
        cleanup()  # 서버가 뜨기도 전에 실패한 경우
    if restart_requested.is_set():
        # 화면에서 '지금 다시 시작'을 눌렀다. 같은 인자로 새로 실행한다
        log.info("프로그램을 다시 시작합니다")
        flush_logs()
        os.execv(sys.executable, [sys.executable, "-m", "flowrig", *sys.argv[1:]])
    return 0
