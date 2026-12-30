"""REST·WebSocket (요청서 10절)과 화면 파일 제공."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import Body, FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from flowrig import __version__
from flowrig.advice import alarm_advice
from flowrig.cloud import CloudError
from flowrig.config import (
    CHANNEL_KEYS,
    Config,
    ConfigError,
    ModuleInUseError,
    assign_module,
    describe_error,
    install_level_changes,
    parse_config,
    pump_guard_changes,
    remove_sensor,
)
from flowrig.drivers.base import DriverError
from flowrig.exporting import (
    ExportError,
    iter_report_csv_bytes,
    parse_day,
    summary_csv_bytes,
    summary_filename,
)
from flowrig.lock import HEADER as UNLOCK_HEADER
from flowrig.lock import LockError, check_pin_format, hash_pin
from flowrig.modscan import FULL_LAST, QUICK_LAST
from flowrig.network import NetworkError, lan_addresses
from flowrig.pump.controller import HAND_OFF, PumpError
from flowrig.recorder import NOTE_MAX
from flowrig.runtime import RequestError, Runtime, test_dict
from flowrig.security import SecurityMiddleware
from flowrig.storage import NotFoundError, StorageError, csv_filename, to_iso
from flowrig.system import MIN_BRIGHTNESS_PCT, sd_notify
from flowrig.update import UpdateError, read_status, start_update

__all__ = ["create_app", "lan_addresses"]

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_RANGE_S = 600
# 시험을 지정하지 않은 조회(대기 중 값 포함)는 이 폭까지만 돌려준다
MAX_RANGE_S = 24 * 3600
NAME_MAX, CONDITION_MAX = 80, 200
SAVES_MAX = 4  # 함께 기다릴 수 있는 설정 저장. 저장이 느려도 시험 종료가 쓸 작업 스레드를 남긴다
LOCAL_HOSTS = ("127.0.0.1", "::1")
BEAT_S = 0.1  # 화면 서버가 제때 도는지 재는 간격
STALL_S = 0.5  # 이보다 늦었으면 멈춰 있었던 것이다. 바쁘기만 해서는 0.2초도 늦지 않았다
AFTER_STALL_S = 1.0  # 멈춰 있던 동안 쌓인 요청은 풀린 뒤 이 안에 다 읽힌다
# 코드별 HTTP 상태. 여기 없는 것은 409(지금은 할 수 없음)
_STATUS_BY_CODE = {
    "unsupported": 501,
    "not_found": 404,
    "bad_date": 400,
    "bad_name": 400,
    "bad_time": 400,
    "bad_pin": 400,
    "bad_path": 409,
    "wrong_pin": 403,
    "too_many": 429,
    "denied": 500,
    "io": 500,
    "bad_dongle": 400,
}


class ApiError(Exception):
    """화면에 그대로 보여 줄 한국어 문장(detail)과 까닭 코드(code)를 가진 오류."""

    def __init__(self, status: int, detail: Any, code: str = "error", **extra: Any) -> None:
        super().__init__(str(detail))
        self.status, self.detail, self.code, self.extra = status, detail, code, extra


class TestCreate(BaseModel):
    __test__ = False
    name: str = Field(max_length=NAME_MAX, description="시편명 (필수)")
    condition: str | None = Field(None, max_length=CONDITION_MAX, description="시험 조건")
    note: str | None = Field(None, max_length=NOTE_MAX, description="메모")
    confirm: bool | None = Field(
        None,
        description="false: 알릴 것(센서 이상 등)이 있으면 시작하지 않고 409로 목록을 돌려준다. "
        "true: 알고 시작한다. 비우면 그대로 시작한다",
    )
    pump: bool = Field(
        False, description="펌프도 함께 켠다. 켜진 것이 확인된 뒤에 시험이 시작된다 (본체 화면만)"
    )
    target_duration_s: float | None = Field(
        None,
        ge=1,
        le=30 * 24 * 3600,
        description="펌프가 켜져 있던 시간이 이만큼 되면 끄고 마친다",
    )
    target_volume_l: float | None = Field(
        None, gt=0, le=1_000_000, description="물이 이만큼(L) 흐르면 끄고 마친다"
    )


class TestStop(BaseModel):
    __test__ = False
    aborted: bool = Field(False, description="true이면 '중단'으로 기록")


class TestPatch(BaseModel):
    __test__ = False
    name: str | None = Field(None, max_length=NAME_MAX)
    note: str | None = Field(None, max_length=NOTE_MAX)


class ExportRequest(BaseModel):
    path: str | None = Field(
        None, max_length=500, description="저장할 폴더. 비우면 USB(있으면) 또는 내보내기 폴더"
    )


class ExportAllRequest(BaseModel):
    from_: str | None = Field(None, alias="from", max_length=40, description="첫 날 (2026-12-01)")
    to: str | None = Field(None, max_length=40, description="마지막 날 (그날 포함)")
    search: str | None = Field(None, max_length=NAME_MAX, description="시편명의 일부")


class ZeroRequest(BaseModel):
    force: bool = Field(
        False, description="펌프가 멈춘 것을 직접 확인했다(유량·차압 확인을 넘긴다)"
    )


class ModuleScan(BaseModel):
    full: bool = Field(False, description="true면 247번까지(1분쯤), 아니면 10번까지")


class ModuleNumber(BaseModel):
    current: int = Field(ge=1, le=247, description="지금 번호")
    new: int = Field(ge=1, le=247, description="바꿀 번호")


class ExtraSensorBody(BaseModel):
    name: str = Field(min_length=1, max_length=20, description="센서 이름")
    unit: str = Field("", max_length=12, description="단위")
    min: float = Field(description="4 mA일 때의 값")
    max: float = Field(description="20 mA일 때의 값")


class ModuleAssign(BaseModel):
    unit_id: int | None = Field(
        None, ge=1, le=247, description="모듈 번호. 비우면 DS18B20으로 읽는 수온"
    )
    key: str | None = Field(None, max_length=8, description="PT1 | PT2 | FT1 | CT1 | TT1 | TT2")
    extra: ExtraSensorBody | None = Field(
        None, description="직접 적은 센서. key와 함께 쓰지 않는다"
    )
    min: float | None = Field(None, description="key의 센서가 4 mA일 때의 값")
    max: float | None = Field(None, description="key의 센서가 20 mA일 때의 값")
    moved_from: int | None = Field(
        None, ge=1, le=247, description="직접 적은 센서가 지금까지 쓰던 번호(번호를 바꿀 때)"
    )
    replace: bool = Field(False, description="그 번호를 쓰던 센서를 빼고 이 센서로 바꾼다")


class SensorRemove(BaseModel):
    key: str | None = Field(None, max_length=8, description="PT1 | PT2 | FT1 | TT1 | TT2")
    unit_id: int | None = Field(None, ge=1, le=247, description="직접 적은 센서의 모듈 번호")


class CurrentCalibration(BaseModel):
    channel: str = Field(max_length=8, description="PT1 | PT2 | FT1 | CT1")
    measured_at_4: float = Field(description="기준 4 mA를 넣었을 때의 보정 전 측정값(mA)")
    measured_at_20: float = Field(description="기준 20 mA를 넣었을 때의 보정 전 측정값(mA)")


class WifiConnect(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    password: str | None = Field(None, max_length=63)


class Confirm(BaseModel):
    confirm: bool = Field(False, description="시험 중이어도 진행한다")


class PumpAnswer(BaseModel):
    yes: bool = Field(description="'펌프가 돌았나요?' '멈췄나요?'에 대한 답")


class PumpUnpair(BaseModel):
    by_hand: bool = Field(False, description="차단기 손잡이를 직접 내렸다(꺼짐 확인 없이 끊는다)")


class DongleChoice(BaseModel):
    port: str = Field(max_length=200, description="setup.dongle.candidates의 port")
    adapter: str = Field(max_length=10, description="zstack | ember")


class SimPump(BaseModel):
    """모의 모드의 차단기 고장 흉내. 준 것만 바꾼다."""

    model_config = {"extra": "forbid"}
    unreachable: bool | None = None
    ignore_commands: bool | None = None
    keeps_running: bool | None = None
    dry_run: bool | None = None
    standby: bool | None = None
    delay_s: float | None = Field(None, ge=0, le=30)
    firmware: Literal["none", "standard", "tuya"] | None = None
    toggle: bool | None = Field(None, description="차단기 손잡이를 이 상태로 움직인다")
    power_cut: bool | None = Field(None, description="true: 차단기 전기가 1초 나갔다 들어온다")


class TimeSet(BaseModel):
    time: str = Field(max_length=40, description="장치 시간대의 날짜와 시각: 2026-12-25 14:30:00")
    confirm: bool = Field(False, description="지금 시각과 1년 넘게 달라도 진행한다")


class BrightnessSet(BaseModel):
    percent: int = Field(
        ge=1, le=100, description=f"밝기(%). {MIN_BRIGHTNESS_PCT}% 미만은 올려 적용"
    )
    dim: bool = Field(False, description="true: 잠시 어둡게(정해 둔 밝기는 그대로 기억한다)")


class BackupRequest(BaseModel):
    include_data: bool = Field(True, description="false이면 설정만 백업한다(빠르다)")


class RestoreRequest(BaseModel):
    name: str = Field(max_length=40, description="백업 이름 (backup_20261225_143000)")
    confirm: bool = Field(False, description="펌프 꺼짐을 확인하지 못했어도 진행한다")


class SetupState(BaseModel):
    done: bool = Field(description="true: 처음 설정을 마쳤다. false: 다시 하도록 표시")
    skipped: bool = Field(False, description="true: 하지 않고 건너뛰었다(기록에만 남는다)")


class PinBody(BaseModel):
    pin: str = Field(max_length=12, description="숫자 4~6자리")


def _parse_time(text: str | None) -> datetime | None:
    """ISO 8601 문자열이나 유닉스 초를 현지 시각으로 바꾼다."""
    if text is None or text == "":
        return None
    try:
        try:
            ts = datetime.fromtimestamp(float(text)).astimezone()
        except ValueError:
            ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return ts.astimezone()
    except (ValueError, OverflowError, OSError) as exc:
        raise ApiError(400, f"시각 형식이 잘못되었습니다: {text[:40]}", "bad_time") from exc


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


class LoopWatch:
    """화면 서버(이벤트 루프)가 멈췄다 풀린 때를 안다.

    멈춰 있는 동안 온 요청은 풀린 뒤에 한꺼번에 읽히고, 새 연결로 온 것이 더 늦게 읽힌다. 그래서
    먼저 누른 켜기가 나중에 누른 정지보다 늦게 온 것으로 보일 수 있다. 그 무렵의 켜기는 받지 않는다.
    """

    def __init__(self) -> None:
        self._beat: float | None = None
        self._stalls: deque[tuple[float, float]] = deque(maxlen=20)  # (멈추기 전, 풀린 때)

    async def run(self) -> None:
        while True:
            self._beat = time.monotonic()
            await asyncio.sleep(BEAT_S)
            if (now := time.monotonic()) - self._beat > BEAT_S + STALL_S:
                self._stalls.append((self._beat, now))

    def near_stall(self, at: float) -> bool:
        """at에 받은 요청의 차례를 믿을 수 없는가. 아무 스레드에서나 부른다."""
        beat = self._beat
        if beat is not None and time.monotonic() - beat > BEAT_S + STALL_S:
            return True  # 지금도 멈춰 있다
        return any(a <= at <= b + AFTER_STALL_S for a, b in list(self._stalls))


def _not_ended_text(rt: Runtime, test_id: int) -> str:
    """시험 종료를 저장하지 못했을 때: 시험이 어떻게 되었는지와, 펌프는 어떤 상태인지."""
    pump = ""
    if rt.pump.enabled:
        if rt.pump.confirmed_off:
            pump = " 펌프는 꺼졌습니다."
        elif rt.pump.stop_failed:
            pump = f" 펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}."
        else:
            pump = " 펌프는 끄는 중입니다. 화면에서 꺼진 것을 확인하세요."
    return (
        f"시험 {test_id}번의 종료를 저장하지 못해 시험이 아직 진행 중입니다.{pump} "
        "잠시 뒤 「시험 종료」를 다시 누르세요."
    )


def _attachment(fallback: str, name: str) -> dict[str, str]:
    value = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"
    return {"Content-Disposition": value}


def create_app(
    rt: Runtime,
    manage_runtime: bool = True,
    on_shutdown: Callable[[], None] | None = None,
) -> FastAPI:
    """앱을 만든다. on_shutdown은 수집을 멈춘 뒤(프로그램이 끝나기 직전) 한 번 불린다."""
    hub = LiveHub()
    rt.add_listener(hub.publish_threadsafe)
    watch = LoopWatch()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        hub.loop = asyncio.get_running_loop()
        if manage_runtime:
            rt.start()
        sd_notify("READY=1")
        beating = asyncio.create_task(watch.run())
        yield
        beating.cancel()
        sd_notify("STOPPING=1")
        if manage_runtime:
            await asyncio.to_thread(rt.stop)
        if on_shutdown is not None:
            # SIGTERM으로 끝날 때도 여기까지는 반드시 실행된다(종료 기록, 저장 파일 닫기)
            await asyncio.to_thread(on_shutdown)

    docs = rt.config.mode == "sim"  # API 문서 화면은 외부 CDN을 쓰므로 실제 장치에서는 닫는다
    app = FastAPI(
        title="수류 시험장치 모니터링",
        version=__version__,
        description="샤워필터 시험용 순환 수류 시험장치 모니터링 API",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.runtime = rt
    app.add_middleware(SecurityMiddleware, allowed_hosts=rt.config.server.allowed_hosts)

    # --- 오류 응답: 모두 {"detail": 한국어 문장, "code": 까닭} 꼴 --------------------------

    def _error(status: int, detail: Any, code: str, **extra: Any) -> JSONResponse:
        return JSONResponse({"detail": detail, "code": code, **extra}, status_code=status)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return _error(exc.status, exc.detail, exc.code, **exc.extra)

    @app.exception_handler(NotFoundError)
    async def _not_found(request: Request, exc: NotFoundError):
        return _error(404, str(exc), "not_found")

    @app.exception_handler(StorageError)
    async def _conflict(request: Request, exc: StorageError):
        return _error(409, str(exc), "storage")

    @app.exception_handler(RequestError)
    async def _cannot(request: Request, exc: RequestError):
        return _error(_STATUS_BY_CODE.get(exc.code, 409), str(exc), exc.code, **exc.extra)

    @app.exception_handler(PumpError)
    async def _pump_error(request: Request, exc: PumpError):
        return _error(_STATUS_BY_CODE.get(exc.code, 409), str(exc), exc.code, **exc.extra)

    @app.exception_handler(ExportError)
    async def _export_error(request: Request, exc: ExportError):
        return _error(_STATUS_BY_CODE.get(exc.code, 409), str(exc), exc.code)

    @app.exception_handler(LockError)
    async def _lock_error(request: Request, exc: LockError):
        extra = {} if exc.retry_after_s is None else {"retry_after_s": round(exc.retry_after_s)}
        return _error(_STATUS_BY_CODE.get(exc.code, 409), str(exc), exc.code, **extra)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        reasons = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"] if p not in ("body", "query", "path"))
            reasons.append(f"{loc or '요청'}: {describe_error(err)}")
        return _error(422, reasons, "invalid")

    # --- 요청 확인 ------------------------------------------------------------------

    def _is_local(request: Request) -> bool:
        return (request.client.host if request.client else "") in LOCAL_HOSTS

    def _local_only(request: Request, what: str = "이 기능은") -> None:
        if not _is_local(request):
            raise ApiError(403, f"{what} 장치 본체의 화면에서만 쓸 수 있습니다.", "local_only")

    def _need_unlock(request: Request) -> None:
        """설정 잠금이 켜져 있으면 열쇠(X-Flowrig-Unlock)가 있어야 한다."""
        if not rt.lock.is_unlocked(request.headers.get(UNLOCK_HEADER)):
            raise ApiError(423, "설정이 잠겨 있습니다. 잠금 번호를 넣어 주세요.", "locked")

    def _refuse_during_test(what: str) -> None:
        if rt.recorder.current_test_id is not None:
            raise ApiError(
                409, f"시험 중에는 {what} 수 없습니다. 시험을 종료한 뒤 하세요.", "test_running"
            )

    def _pump_active() -> bool:
        """펌프가 연결되어 있고 꺼짐이 확인되지 않았는가."""
        return rt.pump.enabled and rt.pump.is_open and not rt.pump.confirmed_off

    def _local_while_pump(request: Request, what: str) -> None:
        """펌프를 멈추게 하는 일은 펌프가 켜져 있는 동안 본체 화면에서만 할 수 있다."""
        if _pump_active():
            _local_only(request, f"펌프가 켜져 있는 동안 {what}")

    def _local_with_pump(request: Request) -> None:
        """펌프를 연결한 장치의 센서·정지 기준은 본체 화면에서만 바꾼다.

        자동 정지는 이 값들을 믿고 판단한다. 펌프가 꺼져 있을 때 바꿔 두어도 다음에 켤 때
        위험하므로 켜짐과 상관없이 막는다.
        """
        if not _is_local(request):
            raise ApiError(
                403,
                "펌프를 연결한 장치의 센서·경보·펌프 설정은 장치 본체의 화면에서만 "
                "바꿀 수 있습니다.",
                "local_only",
            )

    def _received_at(request: Request) -> float | None:
        return request.scope.get("flowrig_received_at")

    def _pressed_at(request: Request) -> float | None:
        """펌프를 켤 수 있는 요청을 받은 때. 정지와의 차례를 알 수 없으면 거절한다."""
        at = _received_at(request)
        if at is not None and rt.pump.enabled and watch.near_stall(at):
            raise ApiError(
                409,
                "프로그램이 잠깐 멈춰 있어 언제 누른 것인지 알 수 없습니다. 다시 누르세요.",
                "pump_expired",
            )
        return at

    def _with_advice(alarm: dict[str, Any]) -> dict[str, Any]:
        return {**alarm, "advice": alarm_advice(alarm["code"], rt.config)}

    def _config_json() -> dict[str, Any]:
        data = rt.file_config.model_dump(mode="json", by_alias=True)
        data.pop("security", None)  # 잠금 번호는 암호화된 값이라도 내보내지 않는다
        return data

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
            # 펌프의 상태 잠금을 기다릴 수 있다. 여기서 기다리면 「펌프 정지」도 받지 못한다
            await ws.send_json(await asyncio.to_thread(rt.status))
            while True:
                await ws.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.queues.discard(queue)

    @app.get("/api/samples", summary="기간 조회 (점이 많으면 간격 추림)", tags=["현재값"])
    def get_samples(
        from_: str | None = Query(
            None, alias="from", max_length=40, description="시작 시각(ISO 8601 또는 유닉스 초)"
        ),
        to: str | None = Query(None, max_length=40, description="끝 시각"),
        test_id: int | None = Query(None, ge=1, description="시험 번호"),
        step: float | None = Query(
            None, gt=0, le=86400, description="구간 평균 간격(초). 비우면 자동"
        ),
    ) -> dict[str, Any]:
        start, end = _parse_time(from_), _parse_time(to)
        clamped = False
        if test_id is None:
            last = end or datetime.now().astimezone()
            if start is None:
                start = last - timedelta(seconds=DEFAULT_RANGE_S)
            elif (last - start).total_seconds() > MAX_RANGE_S:
                # 시험 밖의 값은 양이 많다. 한 번에 하루치까지만 준다
                start, clamped = last - timedelta(seconds=MAX_RANGE_S), True
        data = rt.storage.series(
            test_id=test_id,
            start=to_iso(start) if start else None,
            end=to_iso(end) if end else None,
            step=step,
            pump=rt.pump.enabled,
        )
        data["clamped"] = clamped
        return data

    # --- 시험 -----------------------------------------------------------------

    @app.get("/api/tests", summary="시험 목록 (검색·페이지)", tags=["시험"])
    def list_tests(
        search: str | None = Query(None, max_length=NAME_MAX, description="시편명의 일부"),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0, le=10_000_000),
    ) -> dict[str, Any]:
        return {
            "total": rt.storage.count_tests(search),
            "items": [test_dict(t) for t in rt.storage.list_tests(search, limit, offset)],
        }

    @app.get("/api/tests/precheck", summary="시험 시작 전 점검", tags=["시험"])
    def precheck() -> dict[str, Any]:
        blockers = []
        health = rt.recorder.status()
        if rt.recorder.current_test_id is not None:
            blockers.append({"code": "test_running", "message": "이미 시험이 진행 중입니다"})
        elif rt.recorder.interrupted is not None:
            blockers.append(
                {
                    "code": "interrupted",
                    "message": "중단된 시험이 남아 있습니다. 이어서 기록하거나 종료하세요",
                }
            )
        if not health["ok"]:
            blockers.append({"code": "storage", "message": "측정값을 저장하지 못하고 있습니다"})
        elif health["low_space"]:
            blockers.append({"code": "disk_low", "message": "저장 공간이 부족합니다"})
        out = {"can_start": not blockers, "blockers": blockers, "warnings": rt.start_warnings()}
        if rt.pump.enabled:
            # 펌프도 함께 켤 때만 걸리는 것들. 펌프 없이는 그대로 시작할 수 있다
            pump_blockers = rt.pump.blockers()
            out["pump"] = {
                "can_start": not pump_blockers and not rt.pump.busy,
                "blockers": pump_blockers,
                "already_on": rt.pump.confirmed_on,
            }
        return out

    @app.post("/api/tests", summary="시험 시작", status_code=201, tags=["시험"])
    def start_test(body: TestCreate, request: Request) -> dict[str, Any]:
        targets = body.target_duration_s is not None or body.target_volume_l is not None
        if body.pump or targets:
            _local_only(request, "펌프 조작은")
        # 알릴 것은 시작하기 전의 상태로 적어 둔다
        warnings = [] if body.confirm is False else rt.start_warnings()
        test = rt.start_test(
            body.name,
            body.condition,
            body.note,
            confirm=body.confirm,
            pump=body.pump,
            target_duration_s=body.target_duration_s,
            target_volume_l=body.target_volume_l,
            requested_at=_pressed_at(request) if body.pump else _received_at(request),
        )
        return {**test_dict(test), "warnings": warnings}

    @app.post(
        "/api/tests/export-all",
        summary="기간 안의 시험을 모두 내보내기(뒤에서 진행)",
        tags=["시험"],
    )
    def export_all(body: ExportAllRequest | None = None) -> dict[str, Any]:
        body = body or ExportAllRequest()
        return rt.exporter.start_export_all(
            parse_day(body.from_, "시작"), parse_day(body.to, "끝"), body.search or None
        )

    @app.get("/api/tests/{test_id}", summary="시험 한 건 (요약, 경보 내역)", tags=["시험"])
    def get_test(test_id: int) -> dict[str, Any]:
        test = rt.storage.get_test(test_id)
        # 시험 중에 난 경보와, 시작할 때 이미 떠 있던 경보(active_at_start)를 함께 준다
        alarms = [_with_advice(a) for a in rt.storage.list_test_alarms(test_id)]
        return {**test_dict(test), "alarms": alarms}

    @app.post("/api/tests/{test_id}/stop", summary="시험 종료, 요약 계산", tags=["시험"])
    def stop_test(test_id: int, request: Request, body: TestStop | None = None) -> dict[str, Any]:
        _local_while_pump(request, "시험 종료는")
        try:
            return test_dict(rt.stop_test(test_id, aborted=bool(body and body.aborted)))
        except (sqlite3.Error, OSError) as exc:
            log.exception("시험 %d번을 끝내지 못했습니다", test_id)
            raise ApiError(503, _not_ended_text(rt, test_id), "storage") from exc

    @app.post("/api/tests/{test_id}/resume", summary="중단된 시험 이어서 기록", tags=["시험"])
    def resume_test(test_id: int) -> dict[str, Any]:
        return test_dict(rt.resume_test(test_id))

    @app.patch("/api/tests/{test_id}", summary="메모·시편명 수정", tags=["시험"])
    def patch_test(test_id: int, body: TestPatch) -> dict[str, Any]:
        return test_dict(rt.update_test(test_id, body.name, body.note))

    @app.delete(
        "/api/tests/{test_id}", summary="끝난 시험 지우기 (confirm=true 필요)", tags=["시험"]
    )
    def delete_test(test_id: int, request: Request, confirm: bool = Query(False)) -> dict[str, Any]:
        _need_unlock(request)
        test = rt.storage.get_test(test_id)
        if not confirm:
            raise ApiError(
                409,
                f"시험 {test.id}번({test.name})의 측정값과 경보 내역을 모두 지웁니다. "
                "지우면 되돌릴 수 없습니다. 필요하면 먼저 내보내세요.",
                "confirm_required",
            )
        return {"deleted": test_dict(rt.delete_test(test_id))}

    @app.get("/api/tests/{test_id}/csv", summary="CSV 내려받기", tags=["시험"])
    def download_csv(
        test_id: int,
        plain: bool = Query(False, description="측정값 표만(기본과 같다)"),
        report: bool = Query(False, description="시험 정보·요약·경보를 앞에 붙인 한 파일"),
    ) -> Response:
        test = rt.storage.get_test(test_id)
        name = csv_filename(test)
        if report and not plain:
            pieces = iter_report_csv_bytes(rt, test_id)
            name = name[:-4] + "_보고.csv"
        else:
            pieces = rt.storage.iter_csv_bytes(test_id, rt.config.display.pressure_unit)
        return StreamingResponse(
            pieces,
            media_type="text/csv; charset=utf-8",
            headers=_attachment(f"test_{test_id}.csv", name),
        )

    @app.get("/api/tests/{test_id}/summary.csv", summary="요약 CSV 내려받기", tags=["시험"])
    def download_summary(test_id: int) -> Response:
        test = rt.storage.get_test(test_id)
        return Response(
            summary_csv_bytes(rt, test_id),
            media_type="text/csv; charset=utf-8",
            headers=_attachment(f"test_{test_id}_summary.csv", summary_filename(test)),
        )

    @app.post("/api/tests/{test_id}/export", summary="USB 등 지정 경로에 CSV 저장", tags=["시험"])
    def export_csv(
        test_id: int, request: Request, body: ExportRequest | None = None
    ) -> dict[str, Any]:
        test = rt.storage.get_test(test_id)
        path, kind = rt.export_test(test_id, body.path if body else None)
        if kind == "usb":
            message = f"USB에 저장했습니다: {path.name}. 이제 USB를 뽑아도 됩니다."
        else:
            message = (
                "USB 저장장치가 꽂혀 있지 않아 장치 안에 보관했습니다. "
                "USB를 꽂은 뒤 '보관한 파일을 USB로 옮기기'를 누르세요."
            )
        return {
            "path": str(path),
            "target": kind,
            "files": [path.name, summary_filename(test)],
            "pending": kind == "local",
            "local_screen": _is_local(request),
            "message": message,
        }

    @app.get("/api/export/targets", summary="꽂혀 있는 USB 저장장치", tags=["시험"])
    def export_targets(request: Request) -> dict[str, Any]:
        return {
            "usb": [str(p) for p in rt.usb_targets()],
            "local": str(rt.config.export_dir),
            "pending": len(rt.exporter.pending()),  # 장치 안에 보관 중인 파일 수
            # 본체 화면에서 온 요청인가. 본체에서는 브라우저 내려받기를 쓰지 않는다
            "local_screen": _is_local(request),
        }

    @app.get("/api/export/pending", summary="USB가 없어 장치 안에 보관한 파일", tags=["시험"])
    def export_pending() -> dict[str, Any]:
        return {"items": rt.exporter.pending(), "usb": [str(p) for p in rt.usb_targets()]}

    @app.post("/api/export/pending/copy", summary="보관한 파일을 USB로 옮기기", tags=["시험"])
    def export_pending_copy() -> dict[str, Any]:
        out = rt.exporter.copy_pending()
        count = len(out["copied"])
        out["message"] = f"파일 {count}개를 USB로 옮겼습니다. 이제 USB를 뽑아도 됩니다."
        return out

    @app.delete("/api/export/pending", summary="보관한 파일 지우기", tags=["시험"])
    def export_pending_clear(confirm: bool = Query(False)) -> dict[str, Any]:
        if not confirm:
            raise ApiError(
                409, "장치 안에 보관한 내보내기 파일을 모두 지웁니다.", "confirm_required"
            )
        return {"removed": rt.exporter.clear_pending()}

    @app.get("/api/export/job", summary="한꺼번에 내보내기·백업의 진행 상황", tags=["시험"])
    def export_job() -> dict[str, Any]:
        return rt.exporter.job.snapshot()

    @app.post("/api/export/job/cancel", summary="진행 중인 내보내기 그만두기", tags=["시험"])
    def export_job_cancel() -> dict[str, Any]:
        rt.exporter.job.cancel()
        return rt.exporter.job.snapshot()

    # --- 경보 -----------------------------------------------------------------

    @app.get("/api/alarms", summary="경보 목록 (최신순)", tags=["경보"])
    def list_alarms(
        active: bool | None = Query(None, description="true: 해제 안 된 것만, false: 해제된 것만"),
        test_id: int | None = Query(None, ge=1),
        limit: int = Query(200, ge=1, le=1000),
        offset: int = Query(0, ge=0, le=10_000_000),
    ) -> list[dict[str, Any]]:
        return [_with_advice(a) for a in rt.storage.list_alarms(active, test_id, limit, offset)]

    @app.get("/api/alarms/history", summary="경보 이력 (페이지, 전체 건수 포함)", tags=["경보"])
    def alarm_history(
        active: bool | None = Query(None, description="true: 해제 안 된 것만, false: 해제된 것만"),
        limit: int = Query(20, ge=1, le=200),
        offset: int = Query(0, ge=0, le=10_000_000),
    ) -> dict[str, Any]:
        items = rt.storage.list_alarms(active, None, limit, offset)
        return {
            "total": rt.storage.count_alarms(active),
            "items": [_with_advice(a) for a in items],
        }

    @app.get("/api/events", summary="최근 기록(설정 변경, 영점, 시작·종료 등)", tags=["설정"])
    def list_events(limit: int = Query(20, ge=1, le=200)) -> list[dict[str, Any]]:
        return [dict(row) for row in rt.storage.list_events(limit)]

    # --- 설정·보정 --------------------------------------------------------------

    @app.get("/api/config", summary="설정 조회", tags=["설정"])
    def get_config() -> dict[str, Any]:
        return _config_json()

    saves = threading.BoundedSemaphore(SAVES_MAX)

    @contextlib.contextmanager
    def _one_save() -> Iterator[None]:
        """지금 설정과 견주는 것부터 저장까지, 다른 저장이 끼어들지 못하게 한다."""
        if not saves.acquire(blocking=False):
            raise ApiError(409, "다른 설정을 저장하는 중입니다. 잠시 뒤 다시 하세요.", "busy")
        try:
            with rt.config_lock:
                yield
        finally:
            saves.release()

    @app.put("/api/config", summary="설정 저장 (검증 실패 시 사유 반환)", tags=["설정"])
    def put_config(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _need_unlock(request)
        with _one_save():
            return _save_config(request, body)

    def _save_config(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        body = dict(body)
        # 잠금 번호는 이 경로로 바꾸지 않는다(/api/system/lock). 저장된 값을 그대로 둔다
        body["security"] = rt.file_config.security.model_dump(mode="json")
        if "pump" not in body:  # 펌프를 모르는 옛 화면이 보낸 설정: 펌프 항목은 그대로 둔다
            body["pump"] = rt.file_config.pump.model_dump(mode="json")
        try:
            new = parse_config(body)
        except ConfigError as exc:
            reasons = [line.strip(" -") for line in str(exc).splitlines()[1:]] or [str(exc)]
            raise ApiError(422, reasons, "invalid") from exc
        fixed = install_level_changes(rt.file_config, new)
        if fixed:
            raise ApiError(
                422,
                [f"{key}: 이 항목은 장치의 설정 파일에서만 바꿀 수 있습니다" for key in fixed],
                "install_level",
            )
        if new.server.lan_access != rt.file_config.server.lan_access:
            _local_only(request, "다른 기기 접속 허용은")
        old = rt.file_config
        if new.pump != old.pump or (old.pump.enabled and pump_guard_changes(old, new)):
            _local_with_pump(request)
        try:
            restart = rt.change_config(new)
        except OSError as exc:
            raise ApiError(500, f"설정 파일을 저장하지 못했습니다: {exc}", "io") from exc
        return {"restart_required": restart, "config": _config_json()}

    @app.post("/api/calibration/zero", summary="영점 맞춤", tags=["설정"])
    def calibration_zero(request: Request, body: ZeroRequest | None = None) -> dict[str, Any]:
        _need_unlock(request)
        if rt.pump.enabled:
            _local_with_pump(request)
        with _one_save():
            return rt.zero(force=bool(body and body.force))

    @app.get("/api/calibration/measure", summary="보정 전 전류의 최근 5초 평균", tags=["설정"])
    def calibration_measure(channel: str = Query(..., max_length=8)) -> dict[str, Any]:
        _check_channel(channel, rt.config)
        return rt.measure_current(channel)

    @app.post("/api/calibration/current", summary="전류 2점 보정값 계산·저장", tags=["설정"])
    def calibration_current(body: CurrentCalibration, request: Request) -> dict[str, Any]:
        _need_unlock(request)
        if rt.pump.enabled:
            _local_with_pump(request)
        _check_channel(body.channel, rt.config)
        with _one_save():
            return rt.calibrate_current(body.channel, body.measured_at_4, body.measured_at_20)

    @app.get(
        "/api/diagnostics",
        summary="모듈별 최근 응답 시간·오류 횟수, 수온 센서 목록",
        tags=["설정"],
    )
    def diagnostics() -> dict[str, Any]:
        return rt.diagnostics()

    def _refuse_module_work(what: str) -> None:
        # 통신선을 함께 쓰므로 측정이 늦어진다: 기록 중이거나 펌프를 감시하는 동안은 하지 않는다
        _refuse_during_test(what)
        if _pump_active():
            raise ApiError(409, f"펌프가 켜져 있는 동안에는 {what} 수 없습니다.", "pump_on")

    @app.get("/api/modules/scan", summary="모듈 찾기의 진행과 마지막 결과", tags=["설정"])
    def modules_scan_status() -> dict[str, Any]:
        return rt.modules.status()

    @app.post("/api/modules/scan", summary="연결된 변환 모듈 찾기 시작", tags=["설정"])
    def modules_scan(body: ModuleScan | None = None) -> dict[str, Any]:
        _refuse_module_work("모듈을 찾을")
        rt.modules.start(FULL_LAST if body and body.full else QUICK_LAST)
        return rt.modules.status()

    @app.post("/api/modules/number", summary="모듈 번호 바꾸기 (본체 화면에서만)", tags=["설정"])
    def modules_number(body: ModuleNumber, request: Request) -> dict[str, Any]:
        _local_only(request, "모듈 번호 바꾸기는")
        _need_unlock(request)
        _refuse_module_work("모듈 번호를 바꿀")
        if body.current == body.new:
            raise ApiError(422, "지금 번호와 같습니다.", "invalid")
        try:
            rt.modules.change_number(body.current, body.new)
        except DriverError as exc:
            raise ApiError(409, f"{exc}.", "module") from exc
        return {"current": body.current, "new": body.new}

    @app.post("/api/modules/assign", summary="모듈 번호에 센서 정하기", tags=["설정"])
    def modules_assign(body: ModuleAssign, request: Request) -> dict[str, Any]:
        _refuse_module_work("센서를 정할")
        if body.key is not None and body.extra is not None:
            raise ApiError(422, "센서는 하나만 고르세요.", "invalid")
        if (body.min is None) != (body.max is None):
            raise ApiError(422, "4 mA와 20 mA일 때의 값을 함께 적으세요.", "invalid")
        extra = body.extra.model_dump() if body.extra else None
        limits = None if body.min is None else (body.min, body.max)
        return _save_sensors(
            request,
            lambda c: assign_module(
                c, body.unit_id, body.key, extra, limits, body.moved_from, body.replace
            ),
        )

    @app.post("/api/modules/remove", summary="센서 빼기", tags=["설정"])
    def modules_remove(body: SensorRemove, request: Request) -> dict[str, Any]:
        _refuse_module_work("센서를 뺄")
        if (body.key is None) == (body.unit_id is None):
            raise ApiError(422, "뺄 센서를 하나만 고르세요.", "invalid")
        if body.key is not None:
            return _save_sensors(request, lambda c: remove_sensor(c, body.key))
        return _save_sensors(request, lambda c: assign_module(c, body.unit_id))

    def _save_sensors(request: Request, change: Callable[[Config], Config]) -> dict[str, Any]:
        with _one_save():
            try:
                new = change(rt.file_config)
            except ModuleInUseError as exc:
                raise ApiError(409, f"{exc}.", "module_in_use") from exc
            except ConfigError as exc:
                reasons = [line.strip(" -") for line in str(exc).splitlines()[1:]] or [str(exc)]
                raise ApiError(422, reasons, "invalid") from exc
            # 저장은 설정 저장과 같은 길로 한다: 잠금, 펌프 보호, 시험 중 제한이 그대로 걸린다
            _need_unlock(request)
            return _save_config(request, new.model_dump(mode="json", by_alias=True))

    # --- 망 연결(이더넷·와이파이) ------------------------------------------------

    @app.get("/api/network", summary="이더넷·와이파이 연결 상태", tags=["망·외부 저장"])
    def network_status() -> dict[str, Any]:
        return rt.network.status()

    @app.get("/api/network/wifi", summary="주변 와이파이 찾기", tags=["망·외부 저장"])
    def network_wifi_scan() -> list[dict[str, Any]]:
        try:
            return rt.network.scan()
        except NetworkError as exc:
            raise ApiError(503, str(exc), "network") from exc

    wifi_busy = threading.Lock()  # 연결은 최대 45초 걸린다. 그동안 온 요청은 겹치지 않게 돌려보낸다

    @app.post("/api/network/wifi", summary="와이파이 연결 (본체 화면에서만)", tags=["망·외부 저장"])
    def network_wifi_connect(body: WifiConnect, request: Request) -> dict[str, Any]:
        _local_only(request, "와이파이 연결은")
        if not wifi_busy.acquire(blocking=False):
            raise ApiError(409, "이미 와이파이에 연결하는 중입니다. 잠시 기다려 주세요.", "busy")
        try:
            rt.network.connect(body.ssid, body.password or None)
        except NetworkError as exc:
            raise ApiError(400, str(exc), "network") from exc
        finally:
            wifi_busy.release()
        rt.storage.add_event("network", f"와이파이 연결: {body.ssid}")
        rt.cloud.poke()
        return rt.network.status()

    @app.get("/api/cloud", summary="외부 저장 상태와 연결 코드", tags=["망·외부 저장"])
    def cloud_status() -> dict[str, Any]:
        return rt.cloud.status()

    @app.post(
        "/api/cloud/rotate-code",
        summary="연결 코드 새로 받기 (본체 화면에서만)",
        tags=["망·외부 저장"],
    )
    def cloud_rotate_code(request: Request) -> dict[str, Any]:
        """옛 코드는 그 자리에서 못 쓰게 된다. 기록은 그대로 남는다. (시간이 걸려 따로 돌린다)"""
        _local_only(request, "연결 코드 바꾸기는")
        try:
            rt.cloud.rotate_code()
        except CloudError as exc:
            raise ApiError(503, str(exc), f"cloud_{exc.kind}") from exc
        return rt.cloud.status()

    # --- 장치: 접속·다시 시작·갱신 ---------------------------------------------------

    @app.get("/api/system/network", summary="다른 기기 접속 상태와 접속 주소", tags=["장치"])
    def system_network() -> dict[str, Any]:
        port = rt.config.server.port
        return {
            "lan_access": rt.file_config.server.lan_access,  # 저장된 설정
            "active": rt.config.server.lan_access,  # 지금 실행 중인 상태
            "port": port,
            "addresses": [f"http://{ip}:{port}/" for ip in lan_addresses()],
        }

    @app.post("/api/system/restart", summary="프로그램 다시 시작 (시험 중에는 거부)", tags=["장치"])
    def system_restart(request: Request, body: Confirm | None = None) -> dict[str, Any]:
        _refuse_during_test("다시 시작할")
        _local_while_pump(request, "다시 시작은")
        restart = getattr(app.state, "request_restart", None)
        if restart is None:
            raise ApiError(501, "이 실행 방식에서는 다시 시작할 수 없습니다.", "unsupported")
        rt.pump.make_safe("프로그램 다시 시작", confirm=bool(body and body.confirm))
        restart()
        return {"restarting": True}

    @app.get("/api/system/update", summary="프로그램 판과 마지막 갱신 결과", tags=["장치"])
    def get_update() -> dict[str, Any]:
        return {
            "commit": rt.build,
            "installed_at": rt.installed_at,
            "tag": rt.tag,  # 출시 판 이름(v1.0.0). 개발 실행이면 None
            "version": rt.version_text,  # 화면에 보여 줄 판 이름
            "program_version": __version__,
            "auto": rt.file_config.update.auto,
            # update.sh가 남긴 마지막 결과. available에 새 출시 판 이름이 들어 있다
            "status": read_status(rt.config.data_dir),
        }

    @app.post("/api/system/update", summary="지금 갱신 (시험 중에는 거부)", tags=["장치"])
    def post_update(request: Request, body: Confirm | None = None) -> dict[str, Any]:
        _refuse_during_test("업데이트할")
        _local_while_pump(request, "업데이트는")
        rt.pump.make_safe("업데이트", confirm=bool(body and body.confirm))
        try:
            getattr(app.state, "start_update", start_update)()
        except UpdateError as exc:
            rt.pump.release_hold()
            raise ApiError(501, str(exc), "unsupported") from exc
        return {"started": True}

    # --- 장치: 끄기·다시 켜기 ------------------------------------------------------

    def _power(action: str, request: Request, body: Confirm | None) -> dict[str, Any]:
        _local_only(request, "장치 끄기와 다시 켜기는")
        word = "끄면" if action == "poweroff" else "다시 켜면"
        if rt.recorder.current_test_id is not None and not (body and body.confirm):
            raise ApiError(
                409,
                f"시험이 진행 중입니다. 지금 {word} 시험이 '중단됨'으로 남고, "
                "다시 켠 뒤에 이어서 기록할 수 있습니다.",
                "test_running",
            )
        what = "장치 끄기" if action == "poweroff" else "장치 다시 켜기"
        rt.pump.make_safe(what, confirm=bool(body and body.confirm))
        try:
            rt.power(action)
        except RequestError:
            rt.pump.release_hold()
            raise
        if action == "poweroff":
            message = "장치를 끕니다. 본체의 초록 불이 꺼진 뒤에 전원을 내리세요."
        else:
            message = "장치를 다시 켭니다. 1~2분 뒤 화면이 다시 나옵니다."
        return {"ok": True, "action": action, "message": message}

    @app.post("/api/system/poweroff", summary="장치 끄기 (본체 화면에서만)", tags=["장치"])
    def system_poweroff(request: Request, body: Confirm | None = None) -> dict[str, Any]:
        return _power("poweroff", request, body)

    @app.post("/api/system/reboot", summary="장치 다시 켜기 (본체 화면에서만)", tags=["장치"])
    def system_reboot(request: Request, body: Confirm | None = None) -> dict[str, Any]:
        return _power("reboot", request, body)

    # --- 장치: 시각·밝기·정보 -------------------------------------------------------

    @app.get("/api/system/time", summary="장치 시각과 인터넷 시각 맞춤 상태", tags=["장치"])
    def system_time() -> dict[str, Any]:
        rt.system.clock_info(max_age_s=5)  # 이 화면에서는 최신 상태를 보여 준다
        return rt.time_info()

    @app.post(
        "/api/system/time", summary="장치 시각 손으로 맞추기 (본체 화면에서만)", tags=["장치"]
    )
    def system_time_set(body: TimeSet, request: Request) -> dict[str, Any]:
        _local_only(request, "시각 맞추기는")
        _need_unlock(request)
        return rt.set_time(body.time, confirm=body.confirm)

    @app.get("/api/system/brightness", summary="화면 밝기", tags=["장치"])
    def system_brightness() -> dict[str, Any]:
        return rt.system.brightness()

    @app.post("/api/system/brightness", summary="화면 밝기 바꾸기 (본체 화면에서만)", tags=["장치"])
    def system_brightness_set(body: BrightnessSet, request: Request) -> dict[str, Any]:
        _local_only(request, "화면 밝기는")
        return rt.set_brightness(body.percent, dim=body.dim)

    @app.get(
        "/api/system/info", summary="장치 정보(판, 주소, 저장 공간, 가동 시간 등)", tags=["장치"]
    )
    def system_info() -> dict[str, Any]:
        return rt.info()

    @app.get("/api/system/setup", summary="처음 설정을 마쳤는가", tags=["장치"])
    def system_setup() -> dict[str, Any]:
        return rt.setup_state()

    @app.post("/api/system/setup", summary="처음 설정 마침·다시 하기 표시", tags=["장치"])
    def system_setup_set(body: SetupState) -> dict[str, Any]:
        return rt.set_setup_done(body.done, skipped=body.skipped)

    @app.post(
        "/api/system/storage/ack-recovery",
        summary="'저장 파일을 새로 만들었습니다' 알림 확인",
        tags=["장치"],
    )
    def ack_recovery() -> dict[str, Any]:
        rt.storage.ack_recovery()
        return {"ok": True}

    # --- 장치: 백업·되살리기 --------------------------------------------------------

    @app.post(
        "/api/system/backup", summary="USB로 백업 (본체 화면에서만, 뒤에서 진행)", tags=["장치"]
    )
    def system_backup(request: Request, body: BackupRequest | None = None) -> dict[str, Any]:
        _local_only(request, "백업은")
        return rt.exporter.start_backup(include_data=body.include_data if body else True)

    @app.get("/api/system/backups", summary="USB에 있는 백업 목록", tags=["장치"])
    def system_backups() -> dict[str, Any]:
        return {
            "items": rt.exporter.backups(),
            "usb": [str(p) for p in rt.usb_targets()],
            "last_backup_at": rt.exporter.last_backup_at(),
        }

    @app.post(
        "/api/system/restore", summary="백업에서 설정 되살리기 (본체 화면에서만)", tags=["장치"]
    )
    def system_restore(body: RestoreRequest, request: Request) -> dict[str, Any]:
        _local_only(request, "설정 되살리기는")
        _need_unlock(request)
        _refuse_during_test("설정을 되살릴")
        new = rt.exporter.load_backup_config(body.name)
        rt.pump.make_safe("설정 되살리기", confirm=body.confirm)
        try:
            restart = rt.restore_config(new, reason=f"백업에서 설정 되살림: {body.name}")
        except OSError as exc:
            raise ApiError(500, f"설정 파일을 저장하지 못했습니다: {exc}", "io") from exc
        finally:
            rt.pump.release_hold()
        return {"restart_required": restart, "config": _config_json()}

    # --- 펌프 ------------------------------------------------------------------

    @app.get("/api/pump", summary="펌프 상태 (연결하지 않았으면 null)", tags=["펌프"])
    def pump_status() -> dict[str, Any]:
        return {"configured": rt.pump.enabled, "pump": rt.pump.status()}

    @app.post("/api/pump/on", summary="펌프 켜기 (본체 화면만, 확인까지 기다림)", tags=["펌프"])
    def pump_on(request: Request) -> dict[str, Any]:
        _local_only(request, "펌프 조작은")
        rt.pump.turn_on("user", _pressed_at(request))
        return {"ok": True, "pump": rt.pump.status()}

    @app.post("/api/pump/off", summary="펌프 정지 (본체 화면만, 기다리지 않음)", tags=["펌프"])
    async def pump_off(request: Request) -> dict[str, Any]:
        # 다른 요청이 작업 스레드를 다 쓰고 있어도 바로 나가게 여기서 직접 보낸다
        _local_only(request, "펌프 조작은")
        if not rt.pump.enabled:
            raise ApiError(409, "펌프가 연결되어 있지 않습니다.", "pump_not_configured")
        sent = rt.pump.request_off("user")
        message = (
            "끄기를 보냈습니다. 꺼진 것을 확인하는 중입니다."
            if sent
            else "차단기에 끄기를 보내지 못했습니다. 차단기 손잡이를 직접 내리세요."
        )
        return {"sent": sent, "message": message}

    @app.post("/api/pump/ack", summary="자동 정지 확인 (켜지는 않음, 본체 화면만)", tags=["펌프"])
    def pump_ack(request: Request) -> dict[str, Any]:
        _local_only(request, "펌프 조작은")
        return {"acknowledged": rt.pump.ack(), "pump": rt.pump.status()}

    def _setup_allowed(request: Request) -> None:
        _local_only(request, "펌프 설정은")
        _need_unlock(request)

    @app.get("/api/pump/setup", summary="펌프 설정 화면의 모든 상태", tags=["펌프"])
    def pump_setup(request: Request) -> dict[str, Any]:
        """화면이 열려 있는 동안 1초쯤마다 부른다. 부르지 않으면 연결하기를 그만둔다."""
        _local_only(request, "펌프 설정은")
        return rt.pump_setup.info()

    @app.post("/api/pump/setup/dongle", summary="Zigbee 동글 직접 고르기", tags=["펌프"])
    def pump_dongle(body: DongleChoice, request: Request) -> dict[str, Any]:
        _setup_allowed(request)
        rt.pump_setup.choose_dongle(body.port, body.adapter)
        return rt.pump_setup.info()

    @app.post("/api/pump/setup/pair", summary="차단기 연결하기", tags=["펌프"])
    def pump_pair(request: Request) -> dict[str, Any]:
        _setup_allowed(request)
        rt.pump_setup.pair()
        return rt.pump_setup.info()

    @app.post("/api/pump/setup/cancel", summary="하던 연결·확인 그만두기", tags=["펌프"])
    def pump_cancel(request: Request) -> dict[str, Any]:
        _local_only(request, "펌프 설정은")  # 그만두기는 잠겨 있어도 된다
        rt.pump_setup.cancel()
        return rt.pump_setup.info()

    @app.post("/api/pump/setup/unpair", summary="차단기 연결 끊기", tags=["펌프"])
    def pump_unpair(request: Request, body: PumpUnpair | None = None) -> dict[str, Any]:
        _setup_allowed(request)
        rt.pump_setup.unpair(by_hand=bool(body and body.by_hand))
        return rt.pump_setup.info()

    @app.post("/api/pump/setup/memory-ack", summary="정전 뒤 동작 안내 확인", tags=["펌프"])
    def pump_memory_ack(request: Request) -> dict[str, Any]:
        _setup_allowed(request)
        rt.pump_setup.ack_memory()
        return rt.pump_setup.info()

    @app.post("/api/pump/check/start", summary="켜고 끄기 확인 시작", tags=["펌프"])
    def pump_check(request: Request) -> dict[str, Any]:
        _setup_allowed(request)
        rt.pump_setup.start_check(_pressed_at(request))
        return rt.pump_setup.info()

    @app.post("/api/pump/check/answer", summary="켜고 끄기 확인의 답", tags=["펌프"])
    def pump_answer(body: PumpAnswer, request: Request) -> dict[str, Any]:
        _local_only(request, "펌프 설정은")
        rt.pump_setup.answer(body.yes)
        return rt.pump_setup.info()

    @app.post("/api/pump/timer-check/start", summary="차단기 자체 타이머 확인", tags=["펌프"])
    def pump_timer_check(request: Request) -> dict[str, Any]:
        _setup_allowed(request)
        rt.pump_setup.start_timer_check(_pressed_at(request))
        return rt.pump_setup.info()

    if rt.sim_breaker is not None:

        @app.post("/api/sim/pump", summary="모의 차단기 고장 흉내 (모의 모드만)", tags=["펌프"])
        def sim_pump(body: SimPump, request: Request) -> dict[str, Any]:
            _local_only(request, "모의 고장은")
            changes = body.model_dump(exclude_none=True)
            toggle, cut = changes.pop("toggle", None), changes.pop("power_cut", False)
            rt.sim_breaker.set_fault(**changes)
            if toggle is not None:
                rt.sim_breaker.toggle(toggle)
            if cut:
                rt.sim_breaker.power_cut()
            return {"relay": rt.sim_breaker.breaker.relay, "faults": vars(rt.sim_breaker.faults)}

    # --- 장치: 설정 잠금 -----------------------------------------------------------

    def _lock_state(request: Request) -> dict[str, Any]:
        return {
            "enabled": rt.lock.enabled,
            "unlocked": rt.lock.is_unlocked(request.headers.get(UNLOCK_HEADER)),
        }

    @app.get("/api/system/lock", summary="설정 잠금 상태", tags=["장치"])
    def lock_state(request: Request) -> dict[str, Any]:
        return _lock_state(request)

    @app.post(
        "/api/system/lock/unlock", summary="잠금 번호로 열기 (열쇠를 돌려준다)", tags=["장치"]
    )
    def lock_unlock(body: PinBody) -> dict[str, Any]:
        token, ttl = rt.lock.unlock(body.pin)
        return {"token": token, "expires_in_s": ttl, "header": UNLOCK_HEADER}

    @app.post(
        "/api/system/lock", summary="잠금 번호 정하기·바꾸기 (본체 화면에서만)", tags=["장치"]
    )
    def lock_set(body: PinBody, request: Request) -> dict[str, Any]:
        _local_only(request, "설정 잠금은")
        _need_unlock(request)
        rt.set_pin_hash(hash_pin(check_pin_format(body.pin)))
        return {"enabled": True, "unlocked": False}

    @app.delete("/api/system/lock", summary="설정 잠금 끄기 (본체 화면에서만)", tags=["장치"])
    def lock_clear(request: Request) -> dict[str, Any]:
        _local_only(request, "설정 잠금은")
        _need_unlock(request)
        rt.set_pin_hash("")
        return {"enabled": False, "unlocked": True}

    @app.post("/api/system/lock/lock-now", summary="지금 다시 잠그기", tags=["장치"])
    def lock_now(request: Request) -> dict[str, Any]:
        rt.lock.lock_now()
        return _lock_state(request)

    # 화면 파일. API 경로 뒤에 둬야 /api/..., /docs가 먼저 잡힌다.
    # 캐시 머리말은 SecurityMiddleware가 붙인다(첫 문서는 no-store, 나머지는 no-cache + ETag)
    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


def _check_channel(channel: str, config: Config) -> None:
    if channel not in CHANNEL_KEYS:
        raise ApiError(400, f"채널은 {', '.join(CHANNEL_KEYS)} 중 하나여야 합니다", "bad_channel")
    if channel not in config.channel_keys:
        raise ApiError(400, f"{channel} 채널은 설정에 없어 쓰지 않습니다", "bad_channel")
