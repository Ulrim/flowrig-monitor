"""설치할 때 하는 일: 차단기 연결하기, 켜고 끄기 확인, 차단기 자체 타이머 확인, 연결 끊기.

모두 장치 화면에서 사람이 누를 때만 돈다. 오래 걸리는 일은 따로 도는 스레드가 하고, 화면은
info()를 되풀이해 읽어 진행을 보여 준다. 화면을 떠나면(읽어 가지 않으면) 연결하기를 그만둔다.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from flowrig import serialports
from flowrig.config import PUMP_SENSOR_KEYS
from flowrig.pump import zigbee
from flowrig.pump.controller import HAND_OFF, PumpController, PumpError
from flowrig.pump.core import CAUSE_TEXT, Phase
from flowrig.pump.zigbee import PAIR_SECONDS, ZigbeeError

log = logging.getLogger(__name__)

LEAVE_S = 15.0  # 화면이 이만큼 읽어 가지 않으면 떠난 것으로 보고 연결하기를 그만둔다
IDLE_CLOSE_S = 60.0  # 연결한 차단기가 없을 때, 화면을 떠난 뒤 통신을 닫기까지
LINK_WAIT_S = 30.0
SETTLE_S = 2.0  # 하나가 들어온 뒤 다른 장치가 더 들어오는지 보는 시간
INTERVIEW_WAIT_S = 60.0
ANSWER_WAIT_S = 120.0  # '펌프가 돌았나요?'에 답하지 않으면 끈다
READY_WAIT_S = 60.0  # 여기에 '다시 켤 때까지의 시간'을 더한 만큼 기다린다
WATCH_S = 30.0  # 타이머 확인: 꺼진 채로 있는지 지켜보는 시간
# 잠시 기다리면 저절로 풀리는 '켤 수 없는 까닭'
_PASSING = frozenset(
    {"min_off", "checking", "not_off", "options", "no_answer", "link", "timer_wait"}
)


class _Failed(Exception):
    """단계가 실패했다. 화면에 보일 문장을 담는다."""


class _Cancelled(Exception):
    pass


class PumpSetup:
    def __init__(
        self,
        controller: PumpController,
        apply: Callable[[bool, str, str], None],
        busy_with_test: Callable[[], bool],
        scale: float = 1.0,
    ) -> None:
        """apply(enabled, ieee, reason)은 설정 파일에 적고 반영하는 일(Runtime이 준다)."""
        self.pump = controller
        self._apply = apply
        self._in_test = busy_with_test
        self._scale = scale  # 시험에서 기다리는 시간을 줄인다
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._answer: bool | None = None
        self._answered = threading.Event()
        self._thread: threading.Thread | None = None
        self._runs_pump: str | None = None  # 펌프를 켤 수 있는 확인이 도는 중이면 그 끄기 까닭
        self._pressed_at = 0.0  # 그 확인을 누른 때
        self._seen_at = time.monotonic()
        self._idle: threading.Thread | None = None
        self._ends_at: float | None = None
        self.pair_state: dict[str, Any] = {"state": "idle", "message": None}
        self.check_state: dict[str, Any] = {"state": "idle", "message": None}
        self.timer_state: dict[str, Any] = {"state": "idle", "message": None}
        controller.cancel_check = self.cancel

    # --- 화면 --------------------------------------------------------------------

    def touch(self) -> None:
        """설정 화면이 열려 있다. 연결한 차단기가 없어도 통신을 켜 둔다."""
        self._seen_at = time.monotonic()
        with self._lock:
            if self.pump.enabled:
                return
            self.pump.open()
            if self._idle is None or not self._idle.is_alive():
                self._idle = threading.Thread(
                    target=self._close_when_idle, name="flowrig-pump-idle", daemon=True
                )
                self._idle.start()

    def _close_when_idle(self) -> None:
        while self.pump.is_open and not self.pump.enabled:
            time.sleep(0.5)
            idle = time.monotonic() - self._seen_at > IDLE_CLOSE_S * self._scale
            if idle and not self.running:
                with self._lock:
                    if not self.pump.enabled:
                        self.pump.close()
                return

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def info(self) -> dict[str, Any]:
        """펌프 설정 화면에 보일 것 모두."""
        self.touch()
        pump, core = self.pump, self.pump.core
        ieee = pump.cfg.pump.ieee_address
        device = pump.bridge.device(ieee) if ieee else None
        record = pump.record
        definition = (device or {}).get("definition") or {}
        timer = record.get("timer") or {}
        left = None
        if self._ends_at is not None:
            left = max(0, round(self._ends_at - time.monotonic()))
        return {
            "configured": pump.enabled,
            "dongle": self._dongle(),
            "bridge": {**pump.bridge.summary(), "last_error": pump.last_bridge_error},
            "link": {"broker": core.broker_up, "bridge": core.bridge_up},
            "device": None
            if not ieee
            else {
                "ieee_address": ieee,
                "found": device is not None,
                "model": definition.get("model") or record.get("model"),
                "vendor": definition.get("vendor") or record.get("vendor"),
                "description": definition.get("description"),
            },
            "pair": {**self.pair_state, "remaining_s": left},
            "check": {**self.check_state, "result": record.get("check")},
            "timer_check": {
                **self.timer_state,
                "result": timer.get("state", "unknown"),
                "unit_s": timer.get("unit_s"),
                "reason": timer.get("reason"),
                "text": {
                    "supported": "차단기 자체 타이머: 사용 중 (통신이 끊겨도 2분 안에 꺼집니다)",
                    "unsupported": "차단기 자체 타이머: 사용 못 함",
                }.get(timer.get("state"), "차단기 자체 타이머: 아직 확인하지 않음"),
            },
            "memory": pump.memory_info() if pump.enabled else None,
            "pump": pump.status(),
        }

    def _dongle(self) -> dict[str, Any]:
        """동글 상황. 통신 서비스가 남긴 것을 그대로 옮긴다."""
        if self.pump.cfg.mode == "sim":
            return {"state": "started", "message": "모의 동글", "port": None, "candidates": []}
        status = serialports.service_status()
        if not status:
            return {
                "state": "not_installed",
                "message": "펌프 통신 프로그램이 설치되지 않았습니다. "
                "설치 안내서의 '펌프 설치'를 먼저 하세요.",
                "port": None,
                "candidates": [],
            }
        keys = ("state", "message", "port", "adapter", "source", "quick_exits", "at")
        out = {k: status.get(k) for k in keys}
        out["problem"] = None
        # 통신이 되고 있으면 앞 실행에서 남은 문제는 이미 풀린 것이다
        if status.get("state") == "started" and not self.pump.core.bridge_up:
            if status.get("firmware"):
                out["problem"] = {"code": "firmware", "text": str(status["firmware"])}
            elif (status.get("quick_exits") or 0) >= 2:
                text = "동글이 응답하지 않습니다. 다시 꽂아도 같으면 동글을 다시 고르세요."
                out["problem"] = {"code": "no_answer", "text": text}
        out["candidates"] = [
            {"port": p.port, "zigbee": p.kind == serialports.ZIGBEE, "adapter": p.adapter}
            for p in serialports.list_ports()
        ]
        return out

    def choose_dongle(self, port: str, adapter: str) -> None:
        try:
            serialports.choose_dongle(port, adapter)
        except ValueError as exc:
            raise PumpError(str(exc), "bad_dongle") from exc
        except OSError as exc:
            raise PumpError(f"고른 동글을 적어 두지 못했습니다: {exc}", "io") from exc
        self.pump.note(f"Zigbee 동글을 고름: {port} ({adapter})")

    # --- 뒤에서 도는 일 -------------------------------------------------------------

    def _launch(
        self,
        name: str,
        state: dict[str, Any],
        work: Callable[[], None],
        runs_pump: str | None = None,
        pressed_at: float | None = None,
    ) -> None:
        """한 번에 하나만. 펌프의 다른 일(켜기)과도 겹치지 않는다."""
        self.pump.begin_operation()
        try:
            self._refuse_in_test()
            self._cancel.clear()
            # 지운 뒤에 본다: 막은 쪽은 막고 나서 그만두게 하므로, 어느 차례로 겹쳐도 돌지 않는다
            if (why := self.pump.held) is not None:
                raise PumpError(why, "pump_hold")
        except PumpError:
            self.pump.end_operation()
            raise
        self._answered.clear()
        self._answer = None
        self._runs_pump = runs_pump
        self._pressed_at = self.pump._clock() if pressed_at is None else pressed_at
        state.clear()
        state.update(state="starting", message="준비하는 중입니다.")

        def run() -> None:
            try:
                work()
            except _Cancelled:
                state.update(state="cancelled", message="그만두었습니다.")
            except (_Failed, PumpError, ZigbeeError) as exc:
                if self._cancel.is_set() and getattr(exc, "code", None) == "pump_on_cancelled":
                    state.update(state="cancelled", message="그만두었습니다.")
                else:
                    state.update(state="failed", message=str(exc))
            except Exception:
                log.exception("펌프 설정 작업 오류")
                state.update(state="failed", message="알 수 없는 오류로 마치지 못했습니다.")
            finally:
                self._ends_at = None
                self._runs_pump = None
                self.pump.end_operation()

        self._thread = threading.Thread(target=run, name=f"flowrig-pump-{name}", daemon=True)
        self._thread.start()

    def _refuse_in_test(self) -> None:
        if self._in_test():
            raise PumpError("시험 중에는 할 수 없습니다. 시험을 종료한 뒤 하세요.", "test_running")

    def cancel(self) -> None:
        """하던 일을 그만둔다. 확인하느라 켰거나 켜는 중인 펌프는 여기서 바로 끈다."""
        self._cancel.set()
        self._answered.set()
        # 표시를 먼저 했으므로, 아직 켜기를 보내지 않았으면 보내지 않고 보냈으면 이 끄기가 앞지른다
        if (cause := self._runs_pump) is not None:
            self.pump.request_off(cause)

    def answer(self, yes: bool) -> None:
        if self.check_state["state"] not in ("ask_on", "ask_off"):
            raise PumpError("지금은 물어본 것이 없습니다.", "not_asked")
        self._answer = yes
        self._answered.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _sleep(self, seconds: float) -> None:
        if self._cancel.wait(seconds):
            raise _Cancelled
        self._give_way()

    def _stopped(self) -> bool:
        """확인을 누른 뒤에 바깥에서 끄기를 부탁했는가(「펌프 정지」, 프로그램 끝내기 등)."""
        mine = self._runs_pump
        return mine is not None and self.pump.off_asked_since(self._pressed_at, but=mine)

    def _give_way(self) -> None:
        """바깥의 끄기가 확인을 앞지른다. 기다렸다가 다시 켜지 않는다."""
        if self._stopped():
            raise _Failed("끄기 요청이 있어 확인을 그만두었습니다. 다시 하세요.")

    def _wait(self, check: Callable[[], bool], seconds: float, leave: bool = False) -> bool:
        """조건이 참이 되기를 기다린다. leave면 화면을 떠났을 때도 그만둔다."""
        end = time.monotonic() + seconds
        while not check():
            if time.monotonic() >= end:
                return False
            if leave and time.monotonic() - self._seen_at > LEAVE_S:
                raise _Cancelled
            self._sleep(0.05)
        return True

    # --- 차단기 연결하기 ------------------------------------------------------------

    def pair(self) -> None:
        if self.pump.enabled:
            raise PumpError(
                "이미 연결된 차단기가 있습니다. 바꾸려면 먼저 '연결 끊기'를 하세요.", "pump_paired"
            )
        self.need_sensors()
        self.touch()
        self._launch("pair", self.pair_state, self._pair)

    def need_sensors(self) -> None:
        """자동 정지가 기대는 센서 없이는 연결하지 않는다(그런 설정은 다시 읽히지 않는다)."""
        cfg = self.pump.cfg
        missing = [cfg.channels[k].name for k in PUMP_SENSOR_KEYS if k in cfg.unused_sensors]
        if missing:
            raise PumpError(
                f"펌프를 자동으로 멈추는 데 쓰는 센서가 빠져 있습니다: {', '.join(missing)}. "
                "설정 > 설치·점검 > 센서에서 센서를 먼저 추가하세요.",
                "pump_sensors",
            )

    def _pair(self) -> None:
        pump, state = self.pump, self.pair_state
        state.update(state="connecting", message="차단기 통신을 확인하는 중입니다.")
        bridge = pump.bridge
        ready = self._wait(
            lambda: pump.core.link_ok and bridge.devices is not None and bool(bridge.info),
            LINK_WAIT_S * self._scale,
            leave=True,
        )
        if not ready:
            raise _Failed(
                "차단기 통신이 준비되지 않았습니다. Zigbee 동글이 꽂혀 있는지 확인하세요."
            )
        if wrong := bridge.wrong_advanced():
            pump.request("options", {"options": {"advanced": wrong}})
        known = bridge.named(pump.device)
        if known is not None and zigbee.switch_problem(known) is None and self._answers():
            self._adopt(known)  # 전에 연결해 둔 것이 그대로 대답한다
            return
        ieee = self._search()
        device = bridge.device(ieee)
        problem = "차단기 정보를 읽지 못했습니다." if device is None else None
        if problem is None:
            problem = zigbee.switch_problem(device)
        if problem is not None:
            self._drop(ieee)
            raise _Failed(f"{problem} 연결하지 않았습니다.")
        self._adopt(device)

    def _answers(self) -> bool:
        """그 이름의 차단기가 지금 대답하는가(연결 전이라 상태 기계는 쓰지 않는다)."""
        pump = self.pump
        name = zigbee.memory_property(pump.bridge.named(pump.device) or {})
        if name is None:
            return False
        began = pump._clock()
        pump.publish_raw(f"{pump.base}/{pump.device}/get", f'{{"{name}":""}}')
        return self._wait(
            lambda: pump._memory_seen is not None and pump._memory_seen[1] >= began,
            12 * self._scale,
        )

    def _search(self) -> str:
        """연결을 열고 한 대가 들어오기를 기다린다. 두 대가 들어오면 아무것도 받지 않는다."""
        pump, state = self.pump, self.pair_state
        joined: list[str] = []
        finished: dict[str, str] = {}
        before = {
            d.get("ieee_address")
            for d in pump.bridge.devices or []
            if d.get("interview_completed") and d.get("type") != "Coordinator"
        }

        def listen(event: zigbee.Event) -> None:
            if event.type in ("device_joined", "device_interview"):
                if event.ieee not in joined:
                    joined.append(event.ieee)
                if event.status in ("successful", "failed"):
                    finished[event.ieee] = event.status
            elif event.type == "device_announce" and event.ieee in before:
                # 전에 알던 장치가 다시 들어왔다
                if event.ieee not in joined:
                    joined.append(event.ieee)
                finished[event.ieee] = "successful"

        pump.event_listener = listen
        try:
            pump.request("permit_join", {"time": PAIR_SECONDS})
            self._ends_at = time.monotonic() + PAIR_SECONDS * self._scale
            state.update(
                state="searching",
                message="차단기 앞면의 단추를 5초쯤 길게 눌러 불이 깜박이게 하세요.",
            )
            try:
                found = self._wait(lambda: bool(joined), PAIR_SECONDS * self._scale, leave=True)
                if found:
                    self._ends_at = None
                    state.update(state="interviewing", message="차단기를 찾아 읽는 중입니다.")
                    self._wait(lambda: bool(finished), INTERVIEW_WAIT_S * self._scale, leave=True)
            finally:
                self._ends_at = None
                self._close_join()
            if not found:
                raise _Failed(
                    "차단기를 찾지 못했습니다. 차단기에 전기가 들어오는지 확인하고, "
                    "단추를 길게 눌러 불이 깜박이는지 본 뒤 다시 하세요."
                )
            self._sleep(SETTLE_S * self._scale)
        finally:
            pump.event_listener = None
        if len(joined) > 1:
            for ieee in joined:
                self._drop(ieee)
            raise _Failed(
                "장치가 두 개 이상 들어와 어느 것이 펌프 차단기인지 알 수 없습니다. "
                "다른 Zigbee 장치를 끄고 다시 하세요."
            )
        ieee = joined[0]
        if finished.get(ieee) != "successful":
            self._drop(ieee)
            raise _Failed(
                "차단기 정보를 다 읽지 못했습니다. 차단기와 이 장치를 가까이 두고 다시 하세요."
            )
        self._wait(
            lambda: bool((pump.bridge.device(ieee) or {}).get("interview_completed")),
            5 * self._scale,
        )
        return ieee

    def _close_join(self) -> None:
        try:
            self.pump.request("permit_join", {"time": 0}, timeout=5.0)
        except ZigbeeError as exc:
            log.warning("연결 받기를 닫지 못했습니다(2분 안에 저절로 닫힙니다): %s", exc)

    def _drop(self, ieee: str) -> None:
        for extra in ({}, {"force": True}):
            try:
                self.pump.request("device/remove", {"id": ieee, **extra})
                return
            except ZigbeeError as exc:
                log.warning("쓰지 않을 장치를 지우지 못했습니다 (%s): %s", ieee, exc)

    def _adopt(self, device: dict[str, Any]) -> None:
        """이 장치를 펌프 차단기로 정한다. 끄고, 이름과 옵션을 맞춘 뒤 설정에 적는다."""
        pump, ieee = self.pump, device["ieee_address"]
        self.pair_state.update(state="naming", message="차단기를 설정하는 중입니다.")
        off = zigbee.set_topic(pump.base, ieee)
        pump.publish_raw(off, zigbee.OFF_PAYLOAD, 1)
        old = pump.bridge.named(pump.device)
        if old is not None and old.get("ieee_address") != ieee:
            other = str(old["ieee_address"])  # 전에 쓰던 차단기가 이름을 쥐고 있다
            pump.request("device/rename", {"from": other, "to": f"old_{other}"})
        if old is None or old.get("ieee_address") != ieee:
            pump.request("device/rename", {"from": ieee, "to": pump.device})
        options: dict[str, Any] = dict(zigbee.REQUIRED_DEVICE)
        if zigbee.has_option(device, "measurement_poll_interval"):
            options["measurement_poll_interval"] = zigbee.MEASURE_POLL_S
        pump.request("device/options", {"id": ieee, "options": options})
        definition = device.get("definition") or {}
        self._apply(True, ieee, "펌프 차단기를 연결함")
        pump.save_record(
            ieee=ieee,
            model=definition.get("model"),
            vendor=definition.get("vendor"),
            has_power=zigbee.has_property(device, "power"),
            check=None,
            timer=None,
            memory_ack=None,
        )
        pump.note(f"펌프 차단기를 연결함: {definition.get('model') or '기종 모름'} ({ieee})")
        self.pair_state.update(
            state="done", message="차단기를 연결했습니다. 이제 켜고 끄기를 확인하세요."
        )

    # --- 켜고 끄기 확인 ------------------------------------------------------------

    def start_check(self, pressed_at: float | None = None) -> None:
        self._need_pump()
        self._launch("check", self.check_state, self._check, "check", pressed_at)

    def _need_pump(self) -> None:
        if not self.pump.enabled:
            raise PumpError("펌프가 연결되어 있지 않습니다.", "pump_not_configured")

    def _wait_ready(self, state: dict[str, Any]) -> None:
        """잠시 뒤면 풀릴 까닭(다시 켤 때까지의 시간 등)은 기다려 준다."""
        end = time.monotonic() + READY_WAIT_S + self.pump.cfg.pump.min_off_s
        while blockers := self.pump.blockers(checking=True):
            lasting = [b for b in blockers if b["code"] not in _PASSING]
            if lasting or time.monotonic() > end:
                raise _Failed((lasting or blockers)[0]["message"])
            state.update(state="waiting", message=blockers[0]["message"])
            self._sleep(0.1)

    def _wanted(self) -> bool:
        return not self._cancel.is_set() and not self._stopped()

    def _ask(self, state: str, message: str) -> bool:
        self._answered.clear()
        self._answer = None
        self.check_state.update(state=state, message=message)
        end = time.monotonic() + ANSWER_WAIT_S * self._scale
        while not self._answered.wait(0.1):
            if self._cancel.is_set():  # 물어보기 전에 그만두었다
                raise _Cancelled
            if state == "ask_on" and not self.pump.confirmed_on:
                stop = self.pump.core.last_stop
                raise _Failed(f"확인하는 동안 펌프가 멈췄습니다: {stop.text if stop else '모름'}")
            if time.monotonic() > end:
                raise _Failed("답이 없어 펌프를 끄고 그만두었습니다. 다시 하세요.")
        if self._cancel.is_set():
            raise _Cancelled
        return bool(self._answer)

    def _check(self) -> None:
        pump, state = self.pump, self.check_state
        passed = tried = False
        try:
            self._wait_ready(state)
            state.update(state="turning_on", message="펌프를 켜는 중입니다.")
            tried = True
            pump.turn_on("check", in_operation=True, checking=True, wanted=self._wanted)
            if not self._ask("ask_on", "펌프가 돌았나요?"):
                raise _Failed(
                    "차단기는 켜졌다고 하는데 펌프가 돌지 않습니다. "
                    "차단기 손잡이와 펌프 전원선 연결을 확인하세요."
                )
            state.update(state="turning_off", message="펌프를 끄는 중입니다.")
            pump.request_off("check")
            if not pump.wait_off(pump.timing.stop_wait_s):
                raise _Failed(f"펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}.")
            if not self._ask("ask_off", "펌프가 멈췄나요?"):
                raise _Failed(
                    f"차단기는 꺼졌다고 하는데 펌프가 돕니다. {HAND_OFF}. "
                    "펌프가 이 차단기에 물려 있는지 확인하세요."
                )
            passed = True
        finally:
            if not pump.confirmed_off:
                pump.request_off("check")
            # 그만둔 것(정지를 누른 것도)과, 켜 보지도 못한 것은 전에 확인한 결과를 바꾸지 않는다
            if tried and (passed or self._wanted()):
                pump.save_record(check="passed" if passed else "failed")
                pump.note(f"켜고 끄기 확인: {'정상' if passed else '실패'}")
        state.update(state="done", message="켜고 끄기를 확인했습니다. 이제 펌프를 쓸 수 있습니다.")

    # --- 차단기 자체 타이머 확인 -------------------------------------------------------

    def start_timer_check(self, pressed_at: float | None = None) -> None:
        self._need_pump()
        if self.pump.record.get("check") != "passed":
            raise PumpError("켜고 끄기 확인을 먼저 하세요.", "pump_check")
        self._launch("timer", self.timer_state, self._timer_check, "timer_check", pressed_at)

    def _timer_check(self) -> None:
        """네 가지를 모두 지나야 쓴다. 하나라도 어긋나면 타이머 명령을 다시는 보내지 않는다."""
        pump, core = self.pump, self.pump.core
        while (left := core.timer_left(pump._clock())) > 0:
            # 앞서 그만둔 확인의 타이머가 남아 있으면 이번 결과를 믿을 수 없다
            text = f"앞서 건 타이머가 끝나기를 기다립니다 ({max(1, round(left))}초)."
            self.timer_state.update(state="waiting", message=text)
            self._sleep(0.1)
        with pump._lock:
            core.deadman_unit_s = None
            core.strict, core.local_cause = True, "timer_check"
            core.set_poll(pump._clock(), 1.0 * self._scale)
        try:
            unit, reason = self._try_timer()
        finally:
            pump.request_off("timer_check")
            with pump._lock:
                pump.core.strict, pump.core.local_cause = False, "local"
                pump.core.set_poll(pump._clock(), None)
                # 그만두었거나 끝내지 못했으면 전에 확인한 결과를 그대로 다시 쓴다
                pump._apply_record()
        result = {
            "state": "supported" if unit else "unsupported",
            "unit_s": unit,
            "reason": reason,
            "at": round(time.time()),
        }
        pump.save_record(timer=result)
        pump.note(f"차단기 자체 타이머 확인: {'사용' if unit else '사용 못 함 - ' + str(reason)}")
        self.timer_state.update(
            state="done",
            message="차단기 자체 타이머를 쓸 수 있습니다."
            if unit
            else f"차단기 자체 타이머: 사용 못 함 ({reason})",
        )

    def _arm(self, raw: int, mine: int) -> None:
        """타이머를 건다. mine 뒤로 펌프가 켜지거나 꺼졌으면(뒤집힐 수 있으므로) 걸지 않는다."""
        pump = self.pump
        if pump.arm_timer(raw, lambda: self._wanted() and pump.core.generation == mine):
            return
        if self._cancel.is_set():
            raise _Cancelled
        self._give_way()
        raise _Failed("확인하는 동안 펌프가 멈췄거나 차단기 통신이 끊겼습니다. 다시 해 보세요.")

    def _stays_off(self, seconds: float) -> bool:
        """그 시간 동안 한 번도 켜지지 않는가. 연락이 끊기면 판정하지 않는다."""
        pump = self.pump
        began, end = pump.generation, time.monotonic() + seconds * self._scale
        while time.monotonic() < end:
            with pump._lock:
                changed, link = pump.core.generation != began, pump.core.link_ok
                off = pump.core.phase is Phase.OFF
            if changed:
                self._give_way()  # 저절로 켜진 것이 아니라 정지를 누른 것이다
                return False
            if not link or not off:
                raise _Failed("확인하는 동안 차단기와 연락이 끊겼습니다. 다시 해 보세요.")
            self._sleep(0.05)
        return True

    def _switch_on(self) -> int:
        self._wait_ready(self.timer_state)
        self.timer_state.update(state="turning_on", message="펌프를 켜는 중입니다.")
        return self.pump.turn_on("timer_check", in_operation=True, wanted=self._wanted)

    def _try_timer(self) -> tuple[float | None, str | None]:
        pump, state = self.pump, self.timer_state
        s = self._scale
        if not pump.confirmed_off:
            pump.request_off("timer_check")
            if not pump.wait_off(pump.timing.stop_wait_s):
                raise _Failed(f"펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}.")
        # 1. 꺼져 있을 때 타이머를 보내도 켜지지 않아야 한다
        state.update(state="step1", message="1/4 꺼진 채로 있는지 봅니다 (30초).")
        self._arm(20, pump.generation)
        if not self._stays_off(WATCH_S):
            return None, "꺼져 있을 때 저절로 켜졌습니다"
        # 2. 켜져 있을 때 스스로 꺼지는가, 시간 단위는 무엇인가
        mine = self._switch_on()
        state.update(state="step2", message="2/4 스스로 꺼지는지 봅니다 (30초까지).")
        self._arm(20, mine)
        began = time.monotonic()
        while pump.generation == mine and time.monotonic() - began < WATCH_S * s:
            self._sleep(0.02)
        took = (time.monotonic() - began) / s
        with pump._lock:
            stop = pump.core.last_stop
        if pump.generation == mine:
            return None, "타이머 명령을 듣지 않습니다"
        if stop is None or stop.cause != "timer_check":
            raise _Failed(f"확인하는 동안 펌프가 멈췄습니다: {CAUSE_TEXT.get(stop.cause, '모름')}")
        if took <= 6:
            unit = 0.1
        elif 15 <= took <= 27:
            unit = 1.0
        else:
            return None, f"꺼지기까지의 시간이 맞지 않습니다 ({took:.0f}초)"
        if not pump.wait_off(pump.timing.stop_wait_s):
            raise _Failed(f"펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}.")
        # 3. 켜진 채로 시간을 늘릴 수 있는가
        mine = self._switch_on()
        state.update(state="step3", message="3/4 시간을 늘릴 수 있는지 봅니다.")
        self._arm(round(10 / unit), mine)
        self._sleep(6 * s)
        self._arm(round(10 / unit), mine)
        self._sleep(8 * s)
        if pump.generation != mine:
            return None, "시간을 늘려도 꺼졌습니다"
        # 4. 끄면 타이머도 없어져 다시 켜지지 않아야 한다
        state.update(state="step4", message="4/4 끈 뒤 다시 켜지지 않는지 봅니다 (30초).")
        pump.request_off("timer_check")
        if not pump.wait_off(pump.timing.stop_wait_s):
            raise _Failed(f"펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}.")
        if not self._stays_off(WATCH_S):
            return None, "끈 뒤에 저절로 켜졌습니다"
        return unit, None

    # --- 연결 끊기·확인 ------------------------------------------------------------

    def ack_memory(self) -> None:
        """'정전 뒤 저절로 켜질 수 있다'는 안내를 읽었다."""
        info = self.pump.memory_info()
        if info["need_ack"]:
            self.pump.save_record(memory_ack=info["state"])
            self.pump.note(f"정전 뒤 동작 안내를 확인함: {info['text']}")

    def unpair(self, by_hand: bool = False) -> None:
        """차단기 연결을 끊는다. 꺼짐을 확인하지 못하면 '직접 내렸다'고 한 때만 한다."""
        pump = self.pump
        pump.begin_operation()
        try:
            self._need_pump()
            self._refuse_in_test()
            pump.refuse_while_timer("unpair")  # 직접 내렸다고 해도 기다린다: 다시 올리면 돌 수 있다
            ieee = pump.cfg.pump.ieee_address
            pump.request_off("unpair")
            if not pump.wait_off(pump.timing.stop_wait_s) and not by_hand:
                raise PumpError(
                    f"펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}. "
                    "직접 내렸으면 '직접 내렸습니다'를 누르세요.",
                    "pump_not_confirmed",
                )
            for extra in ({}, {"force": True}):
                try:
                    pump.request("device/remove", {"id": ieee, **extra}, timeout=12.0)
                    break
                except ZigbeeError as exc:
                    log.warning("차단기를 망에서 지우지 못했습니다: %s", exc)
            self._apply(False, "", "펌프 차단기 연결을 끊음")
            pump.save_record(ieee="", check=None, timer=None, memory_ack=None)
            pump.note("펌프 차단기 연결을 끊음" + (" (손잡이를 직접 내림)" if by_hand else ""))
            self.pair_state = {"state": "idle", "message": None}
            self.check_state = {"state": "idle", "message": None}
            self.timer_state = {"state": "idle", "message": None}
        finally:
            pump.end_operation()
        self.touch()
