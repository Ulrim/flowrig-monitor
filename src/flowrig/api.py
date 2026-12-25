"""REST·WebSocket (요청서 10절)과 화면 파일 제공."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from flowrig import __version__
from flowrig.config import CHANNEL_KEYS, Config, ConfigError, parse_config
from flowrig.network import NetworkError
from flowrig.runtime import RequestError, Runtime, test_dict
from flowrig.storage import NotFoundError, StorageError, csv_filename, to_iso
from flowrig.update import UpdateError, read_status, read_version, start_update

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
MAX_POINTS = 1500  # 이보다 점이 많으면 서버에서 간격을 추린다
DEFAULT_RANGE_S = 600
SERIES = (
    "p_in_bar",
    "p_out_bar",
    "dp_bar",
    "flow_lpm",
    "total_l",
    "temp_in_c",
    "temp_tank_c",
    "cond_us",
)


class TestCreate(BaseModel):
    __test__ = False
    name: str = Field(description="시편명 (필수)")
    condition: str | None = Field(None, description="시험 조건")
    note: str | None = Field(None, description="메모")


class TestStop(BaseModel):
    __test__ = False
    aborted: bool = Field(False, description="true이면 '중단'으로 기록")


class TestPatch(BaseModel):
    __test__ = False
    name: str | None = None
    note: str | None = None


class ExportRequest(BaseModel):
    path: str | None = Field(None, description="저장할 폴더. 비우면 USB(있으면) 또는 내보내기 폴더")


class ZeroRequest(BaseModel):
    force: bool = Field(False, description="유량이 0이 아니어도 진행")


class CurrentCalibration(BaseModel):
    channel: str = Field(description="PT1 | PT2 | FT1 | CT1")
    measured_at_4: float = Field(description="기준 4 mA를 넣었을 때의 보정 전 측정값(mA)")
    measured_at_20: float = Field(description="기준 20 mA를 넣었을 때의 보정 전 측정값(mA)")


def _parse_time(text: str | None) -> datetime | None:
    """ISO 8601 문자열이나 유닉스 초를 현지 시각으로 바꾼다."""
    if text is None or text == "":
        return None
    try:
        ts = datetime.fromtimestamp(float(text)).astimezone()
    except ValueError:
        try:
            ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(400, f"시각 형식이 잘못되었습니다: {text}") from exc
    return ts.astimezone()


def thin(rows: list[Any], step: float | None) -> dict[str, Any]:
    """측정값을 열 단위 배열로 바꾼다. 점이 많으면 step초 구간 평균으로 추린다."""
    out: dict[str, Any] = {"step": None, "t": [], "status": [], **{k: [] for k in SERIES}}
    if not rows:
        return out
    times = [datetime.fromisoformat(r["ts"]).timestamp() for r in rows]
    if step is None and len(rows) > MAX_POINTS:
        step = math.ceil((times[-1] - times[0]) / MAX_POINTS) or 1
    if not step or step <= 0:
        out["t"] = [round(t, 3) for t in times]
        out["status"] = [r["status"] for r in rows]
        for k in SERIES:
            out[k] = [r[k] for r in rows]
        return out
    out["step"] = step
    bucket, group = None, []

    def flush() -> None:
        out["t"].append(bucket * step)
        status = 0
        for r in group:
            status |= r["status"]
        out["status"].append(status)
        for k in SERIES:
            values = [r[k] for r in group if r[k] is not None]
            if not values:
                out[k].append(None)
            elif k == "total_l":
                out[k].append(values[-1])  # 적산값은 평균이 아니라 구간의 마지막 값
            else:
                out[k].append(sum(values) / len(values))

    for t, row in zip(times, rows, strict=True):
        b = math.floor(t / step)
        if b != bucket and group:
            flush()
            group = []
        bucket = b
        group.append(row)
    flush()
    return out


class LiveHub:
    """수집 스레드의 주기 자료를 WebSocket 구독자들에게 나눠 준다."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queues: set[asyncio.Queue] = set()

    def publish_threadsafe(self, payload: dict[str, Any]) -> None:
        if self.loop is not None and self.queues:
            with contextlib.suppress(RuntimeError):  # 종료 중이면 버린다
                self.loop.call_soon_threadsafe(self._publish, payload)

    def _publish(self, payload: dict[str, Any]) -> None:
        for q in self.queues:
            if q.full():  # 느린 구독자는 오래된 것을 버리고 최신만 받는다
                q.get_nowait()
            q.put_nowait(payload)


def create_app(rt: Runtime, manage_runtime: bool = True) -> FastAPI:
    hub = LiveHub()
    rt.add_listener(hub.publish_threadsafe)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        hub.loop = asyncio.get_running_loop()
        if manage_runtime:
            rt.start()
        yield
        if manage_runtime:
            await asyncio.to_thread(rt.stop)

    app = FastAPI(
        title="수류 시험장치 모니터링",
        version=__version__,
        description="샤워필터 시험용 순환 수류 시험장치 모니터링 API",
        lifespan=lifespan,
    )
    app.state.runtime = rt

    @app.exception_handler(NotFoundError)
    async def _not_found(request: Request, exc: NotFoundError):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(StorageError)
    async def _conflict(request: Request, exc: StorageError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(RequestError)
    async def _cannot(request: Request, exc: RequestError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    # --- 현재값 ---------------------------------------------------------------

    @app.get("/api/status", summary="현재값, 통신 상태, 진행 중 시험, 활성 경보", tags=["현재값"])
    def get_status() -> dict[str, Any]:
        return rt.status()

    @app.websocket("/ws/live")
    async def ws_live(ws: WebSocket) -> None:
        await ws.accept()
        queue: asyncio.Queue = asyncio.Queue(maxsize=5)
        hub.queues.add(queue)
        try:
            await ws.send_json(rt.status())
            while True:
                await ws.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.queues.discard(queue)

    @app.get("/api/samples", summary="기간 조회 (점이 많으면 간격 추림)", tags=["현재값"])
    def get_samples(
        from_: str | None = Query(
            None, alias="from", description="시작 시각(ISO 8601 또는 유닉스 초)"
        ),
        to: str | None = Query(None, description="끝 시각"),
        test_id: int | None = Query(None, description="시험 번호"),
        step: float | None = Query(None, gt=0, description="구간 평균 간격(초). 비우면 자동"),
    ) -> dict[str, Any]:
        start, end = _parse_time(from_), _parse_time(to)
        if test_id is not None:
            rt.storage.get_test(test_id)
        elif start is None:
            start = (end or datetime.now().astimezone()) - timedelta(seconds=DEFAULT_RANGE_S)
        rows = list(
            rt.storage.iter_samples(
                test_id=test_id,
                start=to_iso(start) if start else None,
                end=to_iso(end) if end else None,
            )
        )
        return thin(rows, step)

    # --- 시험 -----------------------------------------------------------------

    @app.get("/api/tests", summary="시험 목록 (검색·페이지)", tags=["시험"])
    def list_tests(
        search: str | None = Query(None, description="시편명의 일부"),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return {
            "total": rt.storage.count_tests(search),
            "items": [test_dict(t) for t in rt.storage.list_tests(search, limit, offset)],
        }

    @app.post("/api/tests", summary="시험 시작", status_code=201, tags=["시험"])
    def start_test(body: TestCreate) -> dict[str, Any]:
        return test_dict(rt.start_test(body.name, body.condition, body.note))

    @app.get("/api/tests/{test_id}", summary="시험 한 건 (요약, 경보 내역)", tags=["시험"])
    def get_test(test_id: int) -> dict[str, Any]:
        test = rt.storage.get_test(test_id)
        return {**test_dict(test), "alarms": rt.storage.list_alarms(test_id=test_id)}

    @app.post("/api/tests/{test_id}/stop", summary="시험 종료, 요약 계산", tags=["시험"])
    def stop_test(test_id: int, body: TestStop | None = None) -> dict[str, Any]:
        return test_dict(rt.stop_test(test_id, aborted=bool(body and body.aborted)))

    @app.post("/api/tests/{test_id}/resume", summary="중단된 시험 이어서 기록", tags=["시험"])
    def resume_test(test_id: int) -> dict[str, Any]:
        return test_dict(rt.resume_test(test_id))

    @app.patch("/api/tests/{test_id}", summary="메모·시편명 수정", tags=["시험"])
    def patch_test(test_id: int, body: TestPatch) -> dict[str, Any]:
        return test_dict(rt.update_test(test_id, body.name, body.note))

    @app.get("/api/tests/{test_id}/csv", summary="CSV 내려받기", tags=["시험"])
    def download_csv(test_id: int) -> Response:
        name = csv_filename(rt.storage.get_test(test_id))
        return Response(
            rt.storage.csv_bytes(test_id, rt.config.display.pressure_unit),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="test_{test_id}.csv"; '
                f"filename*=UTF-8''{quote(name)}"
            },
        )

    @app.post("/api/tests/{test_id}/export", summary="USB 등 지정 경로에 CSV 저장", tags=["시험"])
    def export_csv(test_id: int, body: ExportRequest | None = None) -> dict[str, Any]:
        rt.storage.get_test(test_id)
        path, kind = rt.export_test(test_id, body.path if body else None)
        return {"path": str(path), "target": kind}

    @app.get("/api/export/targets", summary="꽂혀 있는 USB 저장장치", tags=["시험"])
    def export_targets() -> dict[str, Any]:
        return {
            "usb": [str(p) for p in rt.usb_targets()],
            "local": str(rt.config.export_dir),
        }

    # --- 경보 -----------------------------------------------------------------

    @app.get("/api/alarms", summary="경보 목록", tags=["경보"])
    def list_alarms(
        active: bool | None = Query(None, description="true: 해제 안 된 것만, false: 해제된 것만"),
        test_id: int | None = Query(None),
        limit: int = Query(200, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        return rt.storage.list_alarms(active, test_id, limit)

    # --- 설정·보정 --------------------------------------------------------------

    @app.get("/api/config", summary="설정 조회", tags=["설정"])
    def get_config() -> dict[str, Any]:
        return rt.file_config.model_dump(mode="json", by_alias=True)

    @app.put("/api/config", summary="설정 저장 (검증 실패 시 사유 반환)", tags=["설정"])
    def put_config(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            new = parse_config(body)
        except ConfigError as exc:
            reasons = [line.strip(" -") for line in str(exc).splitlines()[1:]] or [str(exc)]
            raise HTTPException(422, detail=reasons) from exc
        try:
            restart = rt.apply_config(new)
        except OSError as exc:
            raise HTTPException(500, f"설정 파일을 저장하지 못했습니다: {exc}") from exc
        return {
            "restart_required": restart,
            "config": rt.file_config.model_dump(mode="json", by_alias=True),
        }

    @app.post("/api/calibration/zero", summary="영점 맞춤", tags=["설정"])
    def calibration_zero(body: ZeroRequest | None = None) -> dict[str, Any]:
        return rt.zero(force=bool(body and body.force))

    @app.get("/api/calibration/measure", summary="보정 전 전류의 최근 5초 평균", tags=["설정"])
    def calibration_measure(channel: str = Query(...)) -> dict[str, Any]:
        _check_channel(channel, rt.config)
        return rt.measure_current(channel)

    @app.post("/api/calibration/current", summary="전류 2점 보정값 계산·저장", tags=["설정"])
    def calibration_current(body: CurrentCalibration) -> dict[str, Any]:
        _check_channel(body.channel, rt.config)
        return rt.calibrate_current(body.channel, body.measured_at_4, body.measured_at_20)

    @app.get(
        "/api/diagnostics",
        summary="모듈별 최근 응답 시간·오류 횟수, 수온 센서 목록",
        tags=["설정"],
    )
    def diagnostics() -> dict[str, Any]:
        return rt.diagnostics()

    # --- 망 연결(이더넷·와이파이) ------------------------------------------------

    def _local_only(request: Request) -> None:
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1"):
            raise HTTPException(403, "망 설정은 장치 본체의 화면에서만 바꿀 수 있습니다.")

    @app.get("/api/network", summary="이더넷·와이파이 연결 상태", tags=["망·외부 저장"])
    def network_status() -> dict[str, Any]:
        return rt.network.status()

    @app.get("/api/network/wifi", summary="주변 와이파이 찾기", tags=["망·외부 저장"])
    def network_wifi_scan() -> list[dict[str, Any]]:
        try:
            return rt.network.scan()
        except NetworkError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.post("/api/network/wifi", summary="와이파이 연결 (본체 화면에서만)", tags=["망·외부 저장"])
    def network_wifi_connect(body: WifiConnect, request: Request) -> dict[str, Any]:
        _local_only(request)
        try:
            rt.network.connect(body.ssid, body.password or None)
        except NetworkError as exc:
            raise HTTPException(400, str(exc)) from exc
        rt.storage.add_event("network", f"와이파이 연결: {body.ssid}")
        rt.cloud.poke()
        return rt.network.status()

    @app.get("/api/cloud", summary="외부 저장 상태와 연결 코드", tags=["망·외부 저장"])
    def cloud_status() -> dict[str, Any]:
        return rt.cloud.status()

    # --- 다른 기기 접속 ----------------------------------------------------------

    @app.get("/api/system/network", summary="다른 기기 접속 상태와 접속 주소", tags=["설정"])
    def system_network() -> dict[str, Any]:
        port = rt.config.server.port
        return {
            "lan_access": rt.file_config.server.lan_access,  # 저장된 설정
            "active": rt.config.server.lan_access,  # 지금 실행 중인 상태
            "port": port,
            "addresses": [f"http://{ip}:{port}/" for ip in lan_addresses()],
        }

    @app.post("/api/system/restart", summary="프로그램 다시 시작 (시험 중에는 거부)", tags=["설정"])
    def system_restart() -> dict[str, Any]:
        if rt.recorder.current_test_id is not None:
            raise HTTPException(
                409, "시험 중에는 다시 시작할 수 없습니다. 시험을 종료한 뒤 하세요."
            )
        restart = getattr(app.state, "request_restart", None)
        if restart is None:
            raise HTTPException(501, "이 실행 방식에서는 다시 시작할 수 없습니다.")
        restart()
        return {"restarting": True}

    @app.get("/api/system/update", summary="프로그램 판과 마지막 갱신 결과", tags=["설정"])
    def get_update() -> dict[str, Any]:
        return {
            **read_version(),
            "auto": rt.file_config.update.auto,
            "status": read_status(rt.config.data_dir),
        }

    @app.post("/api/system/update", summary="지금 갱신 (시험 중에는 거부)", tags=["설정"])
    def post_update() -> dict[str, Any]:
        if rt.recorder.current_test_id is not None:
            raise HTTPException(409, "시험 중에는 갱신할 수 없습니다. 시험을 종료한 뒤 하세요.")
        try:
            getattr(app.state, "start_update", start_update)()
        except UpdateError as exc:
            raise HTTPException(501, str(exc)) from exc
        return {"started": True}

    # 화면 파일. API 경로 뒤에 둬야 /api/..., /docs가 먼저 잡힌다
    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


class WifiConnect(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    password: str | None = Field(None, max_length=63)


def lan_addresses() -> list[str]:
    """이 기기가 망에서 쓰는 IPv4 주소. 망에 연결되어 있지 않으면 빈 목록."""
    found: list[str] = []
    # 실제로 보내지는 것은 없다. 바깥으로 나갈 때 쓰는 주소만 알아낸다
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("10.254.254.254", 9))
            found.append(sock.getsockname()[0])
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    return [ip for ip in dict.fromkeys(found) if not ip.startswith("127.")]


def _check_channel(channel: str, config: Config) -> None:
    if channel not in CHANNEL_KEYS:
        raise HTTPException(400, f"채널은 {', '.join(CHANNEL_KEYS)} 중 하나여야 합니다")
    if channel not in config.channels:
        raise HTTPException(400, f"{channel} 채널은 설정에 없어 쓰지 않습니다")
