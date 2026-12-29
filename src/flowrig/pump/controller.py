"""펌프 명령·감시·기록을 돌리는 곳.

스레드
- flowrig-pump: 감시(0.5초마다). 새 측정값으로 자동 정지 조건을 보고, 끄기를 되풀이하고, 차단기
  상태를 묻는다. 저장 파일·디스크·바깥 명령을 절대 건드리지 않는다(SD 카드가 느려도 멈추지 않게).
- flowrig-pump-push: 경보 판정과 화면 알림. 저장 파일을 건드리지 않아, 저장이 막혀도 제때 알린다.
- flowrig-pump-log: 기록·경보 저장·연결 설정 확인·시험 마무리처럼 느릴 수 있는 일.
- flowrig-pump-mqtt: 통신(transport).

잠금(_lock) 안에서는 상태 계산과 명령 내보내기만 한다. 기다림·저장은 하지 않는다. 그래서 끄기는
켜짐을 기다리는 요청이나 저장에 막히지 않는다. 그래도 잠금을 얻지 못하면 끄기를 그냥 내보낸다.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from flowrig.alarm import AlarmEngine, Condition
from flowrig.collector import PumpReading, Sample
from flowrig.config import PUMP_MAX_SAMPLE_INTERVAL_S, Config
from flowrig.convert import from_bar
from flowrig.pump import zigbee
from flowrig.pump.core import CAUSE_TEXT, Action, Phase, PumpCore, Stop, Timing
from flowrig.pump.interlocks import Interlocks, PumpView, Trip, flow_present
from flowrig.pump.transport import Transport

log = logging.getLogger(__name__)

CLIENT_ID = "flowrig"  # 늘 같은 이름을 쓴다(다시 붙을 때 옛 유언이 새 연결보다 먼저 나가게)
KV_DEVICE = "pump_device"
LOCK_WAIT_S = 0.5
PRESSURE_LABEL = {"kgf/cm2": "kgf/cm²"}
CHECKING = ("checking", "차단기 통신을 확인하는 중입니다.")
HAND_OFF = "차단기 손잡이를 직접 내리세요"
_TRIP_REASON = {
    "samples_stale": "측정값이 들어오지 않습니다",
    "pressure": "전단 압력이 정지 기준보다 높습니다",
    "temperature": "수온이 정지 기준보다 높습니다",
    "dp": "차압이 기준보다 높습니다",
    "pressure_sensor": "전단 압력 센서에 이상이 있습니다",
    "flow_sensor": "유량 센서에 이상이 있습니다",
    "temp_sensor": "수온 센서에 이상이 있습니다",
    "flow_uncountable": "유량을 셀 수 없어 목표 유량을 지킬 수 없습니다",
}


class PumpError(Exception):
    """펌프 요청을 들어줄 수 없다. code로 까닭을 구분한다(API가 그대로 돌려준다)."""

    def __init__(self, message: str, code: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


@dataclass
class TestRun:
    """진행 중인 시험의 펌프 쪽 기록. 시험과 함께 저장되어 다시 시작해도 이어진다."""

    __test__ = False

    test_id: int
    with_pump: bool = False
    target_duration_s: float | None = None
    target_volume_l: float | None = None
    run_s: float = 0.0  # 켜짐이 확인된 시간만 센다
    energy_wh: float = 0.0
    off_s: float = 0.0  # 시험은 진행 중인데 펌프가 꺼져 있던 시간
    stops: int = 0  # 시험 중 자동으로 멈춘 횟수
    end: str | None = None  # 목표에 닿은 까닭: target_duration | target_volume
    unconfirmed: bool = False  # 시험을 닫을 때 펌프 정지가 확인되지 않았다
    end_since: float | None = field(default=None, compare=False)

    def as_dict(self) -> dict[str, Any]:
        """시험 기록에 저장하는 모양."""
        return {
            "with_pump": self.with_pump,
            "target_duration_s": self.target_duration_s,
            "target_volume_l": self.target_volume_l,
            "run_s": round(self.run_s, 1),
            "off_s": round(self.off_s, 1),
            "energy_wh": round(self.energy_wh, 2),
            "stops": self.stops,
            "end_reason": self.end,
            "end_text": CAUSE_TEXT[self.end] if self.end else None,
            "stop_unconfirmed": self.unconfirmed,
        }

    @classmethod
    def from_dict(cls, test_id: int, data: dict[str, Any] | None) -> TestRun:
        data = data or {}
        return cls(
            test_id,
            bool(data.get("with_pump")),
            data.get("target_duration_s"),
            data.get("target_volume_l"),
            float(data.get("run_s") or 0.0),
            float(data.get("energy_wh") or 0.0),
            float(data.get("off_s") or 0.0),
            int(data.get("stops") or 0),
        )


@dataclass
class Hooks:
    """바깥(Runtime)이 넣어 주는 일들.

    on_change와 on_new_alarm은 flowrig-pump-push 스레드에서, 나머지는 flowrig-pump-log
    스레드에서 불린다.
    """

    kv_get: Callable[[str], str | None] = lambda key: None
    kv_set: Callable[[str, str], None] = lambda key, value: None
    add_event: Callable[[str, str], None] = lambda kind, detail: None
    on_change: Callable[[], None] = lambda: None
    on_new_alarm: Callable[[], None] = lambda: None
    save_test: Callable[[int, dict[str, Any]], None] = lambda test_id, data: None
    finish_test: Callable[[TestRun], None] = lambda run: None
    in_test: Callable[[Sample], bool] = lambda sample: False  # 이 값이 지금 시험의 것인가


class PumpController:
    def __init__(
        self,
        config: Config,
        transport_factory: Callable[[PumpController], Transport],
        hooks: Hooks | None = None,
        alarms: AlarmEngine | None = None,
        clock: Callable[[], float] = time.monotonic,
        timing: Timing | None = None,
    ) -> None:
        self.cfg = config
        self.hooks = hooks or Hooks()
        self.alarms = alarms
        self.timing = timing or Timing()
        self.bridge = zigbee.BridgeView()
        self._clock = clock
        self._factory = transport_factory
        self._transport: Transport | None = None
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._op = threading.Lock()  # 켜기·연결하기·확인처럼 한 번에 하나만 하는 일
        self._started = clock()
        self.core = self._new_core()
        self.interlocks = Interlocks()
        self.test: TestRun | None = None
        self._ended: TestRun | None = None  # 막 끝난 시험. 펌프가 정말 멈추는지 끝까지 본다
        self._ended_saved = True
        self._unpriced_s = 0.0  # 이번에 켠 뒤 전력을 아직 재지 못한 시간
        self._priced_on_at: float | None = None
        self.record: dict[str, Any] = {}
        self._sample: Sample | None = None
        self._last_round: float | None = None
        self._heartbeat = clock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._log_wake = threading.Event()
        self._push_wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._events: deque[tuple[str, str]] = deque(maxlen=1000)
        self._dirty = False
        self._seen: tuple[Any, ...] | None = None
        self._saved_at = clock()
        self._finish_retry_at = 0.0
        self._hold_until: float | None = None
        self._unconfirmed_at: float | None = None
        self._memory: dict[str, Any] = {"state": "checking"}
        self._memory_seen: tuple[str, float] | None = None
        self._setup_problem: tuple[str, str] | None = CHECKING
        self._fix_at = 0.0
        self._alarm_codes: set[str] = set()
        self._shown_alarms: dict[str, str] = {}
        self.last_bridge_error: str | None = None
        self.event_listener: Callable[[zigbee.Event], None] | None = None  # 연결하기가 듣는다

    # --- 켜고 끄는 때 -------------------------------------------------------------

    def _new_core(self) -> PumpCore:
        p = self.cfg.pump
        return PumpCore(self.timing, self._clock(), min_off_s=p.min_off_s, running_w=p.running_w)

    @property
    def enabled(self) -> bool:
        return self.cfg.pump.enabled

    @property
    def is_open(self) -> bool:
        return self._transport is not None

    @property
    def base(self) -> str:
        return self.cfg.pump.mqtt.base_topic

    @property
    def device(self) -> str:
        return self.cfg.pump.mqtt.device

    def start(self) -> None:
        """펌프가 연결되어 있을 때만 돈다."""
        if self.enabled:
            self.open()

    def open(self) -> None:
        """통신과 감시를 켠다(차단기를 연결하기 전의 '연결하기' 화면에서도 부른다)."""
        with self._lock:
            if self.is_open:
                return
            self._load_record()
            self.core = self._new_core()
            self._apply_record()
            self.interlocks = Interlocks()
            self._heartbeat = self._clock()
            self._last_round = None
            self._stop.clear()
            self._transport = self._factory(self)
            transport = self._transport
        transport.start(self._on_up, self._on_down, self._on_message)
        self._threads = [
            threading.Thread(target=self._supervise, name="flowrig-pump", daemon=True),
            threading.Thread(target=self._notify, name="flowrig-pump-push", daemon=True),
            threading.Thread(target=self._housekeep, name="flowrig-pump-log", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def close(self, wait: bool = True) -> bool:
        """끄고, 꺼짐이 확인되기를 잠시 기다린 뒤 통신을 닫는다. 꺼짐이 확인됐으면 True."""
        if not self.is_open:
            return True
        ok = True
        if self.enabled:
            self.set_hold("프로그램을 끝내는 중입니다.", None)
            self.request_off("program_stop")
            with self._lock:
                worth = self.core.link_ok or self.core.maybe_on
            ok = self.wait_off(self.timing.stop_wait_s) if wait and worth else self.confirmed_off
            if not ok:
                log.warning("펌프가 꺼진 것을 확인하지 못한 채 끝냅니다")
        self._stop.set()
        self._wake.set()
        self._log_wake.set()
        self._push_wake.set()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=5)
        self._threads = []
        with self._lock:
            transport, self._transport = self._transport, None
        last = (zigbee.set_topic(self.base, self.device), zigbee.OFF_PAYLOAD)
        transport.close(last if self.enabled else None)
        self.bridge.reset()
        self._flush_events()
        if self.alarms is not None:
            self.alarms.flush()
        self._persist(force=True)
        if self._ended is not None and not ok:
            self._ended.unconfirmed, self._ended_saved = True, False
        self._save_ended()
        return ok

    def reopen(self) -> None:
        """연결한 차단기가 바뀌었다. 상태를 처음부터(모름) 다시 확인한다."""
        with self._lock:
            up, bridge = self.core.broker_up, self.core.bridge_up
            self.core = self._new_core()
            self._load_record()
            self._apply_record()
            self.interlocks = Interlocks()
            self._memory, self._memory_seen = {"state": "checking"}, None
            self._setup_problem = CHECKING
            self._send(self.core.on_link(self._clock(), broker_up=up, bridge_up=bridge))
        self._changed()

    # --- 연결한 차단기의 기록(kv) ----------------------------------------------------

    def _load_record(self) -> None:
        ieee = self.cfg.pump.ieee_address
        try:
            data = json.loads(self.hooks.kv_get(KV_DEVICE) or "{}")
        except Exception:
            log.exception("차단기 기록을 읽지 못했습니다")
            data = {}
        if not isinstance(data, dict) or data.get("ieee") != ieee:
            data = {"ieee": ieee}
            if self.cfg.mode == "sim":
                data["check"] = "passed"  # 모의 모드에서 설정 파일로 켠 경우
        self.record = data

    def save_record(self, **changes: Any) -> None:
        with self._lock:
            self.record.update(changes)
            text = json.dumps(self.record, ensure_ascii=False)
            self._apply_record()
        self.hooks.kv_set(KV_DEVICE, text)
        self._changed()

    def _apply_record(self) -> None:
        timer = self.record.get("timer") or {}
        unit = timer.get("unit_s") if timer.get("state") == "supported" else None
        self.core.deadman_unit_s = unit
        self.core.has_power = bool(self.record.get("has_power", self.cfg.mode == "sim"))

    # --- 통신 --------------------------------------------------------------------

    def _send(self, actions: list[Action]) -> bool:
        """잠금 안에서 부른다. 보내지 못한 것이 있으면 False."""
        ok = True
        if self._transport is None or not self.enabled:
            return False
        for action in actions:
            topic, payload, qos = zigbee.action_message(action, self.base, self.device)
            if not self._transport.publish(topic, payload, qos):
                ok = False
        return ok

    def publish_raw(self, topic: str, payload: str, qos: int = 0) -> bool:
        transport = self._transport
        return transport is not None and transport.publish(topic, payload, qos)

    def request(self, name: str, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        """통신 프로그램에 부탁하고 답을 기다린다(연결하기에서만. 감시 스레드에서 부르지 않는다)."""
        key = self.bridge.open_request()
        body = json.dumps({**payload, "transaction": key})
        if not self.publish_raw(f"{self.base}/bridge/request/{name}", body, 1):
            raise zigbee.ZigbeeError("차단기 통신 프로그램에 연결되어 있지 않습니다.")
        return self.bridge.wait_response(key, timeout)

    def _fire(self, name: str, payload: dict[str, Any]) -> None:
        self.publish_raw(f"{self.base}/bridge/request/{name}", json.dumps(payload), 1)

    def _on_up(self) -> None:
        with self._lock:
            self._send(self.core.on_link(self._clock(), broker_up=True))
        self._changed()

    def _on_down(self) -> None:
        self.bridge.reset()
        with self._lock:
            self._send(self.core.on_link(self._clock(), broker_up=False))
        self._changed()

    def _on_message(self, topic: str, payload: bytes, retained: bool) -> None:
        if not topic.startswith(self.base + "/"):
            return
        rest, now = topic[len(self.base) + 1 :], self._clock()
        data = zigbee.parse_json(payload)
        if rest == self.device:
            if not retained and isinstance(data, dict):  # 남아 있던 옛 상태는 믿지 않는다
                self._on_device(now, data)
        elif rest == "bridge/state":
            online = isinstance(data, dict) and data.get("state") == "online"
            self._on_bridge(now, online, retained)
        elif rest == "bridge/info":
            self.bridge.on_info(data)
            self._log_wake.set()
        elif rest == "bridge/devices":
            self.bridge.on_devices(data)
            self._log_wake.set()
        elif rest == "bridge/event":
            self._on_event(now, zigbee.parse_event(data))
        elif rest.startswith("bridge/response/"):
            self.bridge.on_response(data)
        elif rest == "bridge/logging" and isinstance(data, dict) and data.get("level") == "error":
            self.last_bridge_error = str(data.get("message"))[:300]
            log.info("차단기 통신 프로그램의 오류: %s", self.last_bridge_error)
        self._changed()

    def _on_device(self, now: float, data: dict[str, Any]) -> None:
        for name in zigbee.MEMORY_PROPERTIES:
            if isinstance(data.get(name), str):
                self._memory_seen = (data[name], now)
                self._log_wake.set()
        with self._lock:
            if not self.enabled:
                return
            # 전력을 먼저 반영한다: 같은 메시지의 상태 판정이 최신 전력을 보게 된다
            out = self.core.on_measure(
                now,
                zigbee.number(data.get("power")),
                zigbee.number(data.get("current")),
                zigbee.number(data.get("voltage")),
                zigbee.number(data.get("energy")),
            )
            if isinstance(data.get("state"), str):
                out += self.core.on_state(now, data["state"])
            self._send(out)

    def _on_bridge(self, now: float, online: bool, retained: bool) -> None:
        with self._lock:
            if online and not retained and self.core.bridge_up:
                # 끊겼다는 소식 없이 새로 떴다(다시 시작함). 끊긴 것으로 치고 다시 확인한다
                self._send(self.core.on_link(now, bridge_up=False))
            self._send(self.core.on_link(now, bridge_up=online))

    def _on_event(self, now: float, event: zigbee.Event | None) -> None:
        if event is None:
            return
        listener = self.event_listener
        if listener is not None:
            listener(event)
        if event.type == "device_announce" and event.ieee == self.cfg.pump.ieee_address:
            with self._lock:
                if self.enabled:
                    self._send(self.core.on_announce(now))

    # --- 바뀜 알리기 ---------------------------------------------------------------

    def _changed(self) -> None:
        """상태가 바뀌었으면 기다리는 쪽을 깨우고 기록·화면 알림을 맡긴다."""
        with self._lock:
            core, now = self.core, self._clock()
            while core.events:
                self._note(*core.events.pop(0))
            key = (
                core.state(now),
                core.activity(now),
                core.generation,
                core.stop_fail,
                core.latched and (core.latched.cause, core.latched.at),
                core.link_ok,
                self.test and self.test.end,
                self._setup_problem,
                self._memory.get("state"),
            )
            if key == self._seen:
                return
            self._seen = key
            self._dirty = True
            if (ended := self._ended) is not None and core.stop_fail and not ended.unconfirmed:
                ended.unconfirmed, self._ended_saved = True, False
            self._cond.notify_all()
        self._push_wake.set()
        self._log_wake.set()

    def _note(self, kind: str, cause: str) -> None:
        """상태 기계의 사건을 기록할 문장으로 바꿔 둔다(저장은 다른 스레드가 한다)."""
        text = CAUSE_TEXT.get(cause, cause)
        stop = self.core.last_stop
        if kind == "on":
            detail = f"펌프 켜짐: {text}"
        elif kind == "stop":
            auto = stop is not None and stop.auto and stop.cause == cause
            detail = f"펌프 {'자동 정지' if auto else '꺼짐'}: {text}"
            if auto and (more := self.stop_values(stop)):
                detail += f" ({more})"
            if auto and self.test is not None:
                self.test.stops += 1
        elif kind == "stop_fail":
            detail = "펌프가 꺼진 것을 확인하지 못했습니다"
        elif kind == "off_late":
            detail = f"펌프 꺼짐을 늦게 확인했습니다 ({text})"
        elif kind == "off_at_start":
            detail = "프로그램을 시작할 때 켜져 있던 펌프를 껐습니다"
        else:
            detail = f"펌프: {kind} {text}"
        log.warning("%s", detail)
        self._events.append(("pump", detail))

    def note(self, detail: str) -> None:
        """기록에 한 줄 남긴다(저장이 막혀 있어도 기다리지 않는다)."""
        self._events.append(("pump", detail))
        self._log_wake.set()

    # --- 명령 --------------------------------------------------------------------

    @property
    def confirmed_off(self) -> bool:
        with self._lock:
            return self.core.confirmed_off

    @property
    def confirmed_on(self) -> bool:
        with self._lock:
            return self.core.confirmed_on

    @property
    def generation(self) -> int:
        with self._lock:
            return self.core.generation

    def request_off(
        self, cause: str, value: float | None = None, threshold: float | None = None
    ) -> bool:
        """지금 바로 끄기를 내보낸다(기다리지 않는다). 확인될 때까지 감시 스레드가 되풀이한다.

        명령을 통신에 넘겼으면 True. 통신이 끊겨 있으면 False(이어지는 대로 다시 보낸다).
        """
        if not self.is_open or not self.enabled:
            return False
        if not self._lock.acquire(timeout=LOCK_WAIT_S):
            # 다른 스레드가 잠금을 쥔 채 멈췄다. 순서를 따지지 않고 끄기부터 보낸다
            log.error("펌프 상태 잠금을 얻지 못해 끄기를 바로 보냅니다 (%s)", cause)
            return self._raw_off()
        try:
            sent = self._send(self.core.request_off(self._clock(), cause, value, threshold))
        except Exception:
            log.exception("끄기 처리 오류. 끄기를 바로 보냅니다")
            sent = self._raw_off()
        finally:
            self._lock.release()
        self._changed()
        self._wake.set()
        return sent and self.core.link_ok

    def _raw_off(self) -> bool:
        topic, payload, qos = zigbee.action_message(Action("off"), self.base, self.device)
        return self.publish_raw(topic, payload, qos)

    def wait_off(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        with self._cond:
            while not self.core.confirmed_off:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.25))
            return True

    def begin_operation(self) -> None:
        if not self._op.acquire(blocking=False):
            raise PumpError("펌프의 다른 일을 하는 중입니다. 끝난 뒤 다시 누르세요.", "pump_busy")

    def end_operation(self) -> None:
        self._op.release()

    @property
    def busy(self) -> bool:
        return self._op.locked()

    def turn_on(
        self,
        cause: str = "user",
        requested_at: float | None = None,
        volume_target: bool | None = None,
        in_operation: bool = False,
        checking: bool = False,
    ) -> int:
        """켜고, 차단기가 켜졌다고 알려 올 때까지 기다린다. 이미 켜져 있으면 그대로 돌아온다.

        돌려주는 번호(generation)는 '그 뒤로 끄라는 요청이 있었나'를 알아보는 데 쓴다.
        """
        if not self.enabled or not self.is_open:
            raise PumpError("펌프가 연결되어 있지 않습니다.", "pump_not_configured")
        if not in_operation:
            self.begin_operation()
        try:
            return self._turn_on(cause, requested_at, volume_target, checking)
        finally:
            if not in_operation:
                self.end_operation()

    def _turn_on(
        self, cause: str, requested_at: float | None, volume_target: bool | None, checking: bool
    ) -> int:
        with self._cond:
            core = self.core
            if core.confirmed_on:
                return core.generation
            now = self._clock()
            blockers = self.blockers(now, volume_target, checking)
            if blockers:
                raise PumpError(
                    blockers[0]["message"], f"pump_{blockers[0]['code']}", blockers=blockers
                )
            if requested_at is not None and now - requested_at > self.timing.on_request_max_age_s:
                raise PumpError(
                    "요청이 늦게 도착해 펌프를 켜지 않았습니다. 다시 누르세요.", "pump_expired"
                )
            sent = self._send(core.begin_on(now, cause))
            mine = core.generation
            if not sent:
                self._send(core.request_off(self._clock(), "on_failed"))
        self._changed()
        with self._cond:
            while core.generation == mine and core.phase is Phase.TURNING_ON:
                self._cond.wait(0.25)  # 시간이 다 되면 감시 스레드가 끄기로 돌린다
            if core.generation == mine and core.confirmed_on:
                return mine
            stop = core.last_stop
        if stop is not None and stop.cause == "on_failed":
            raise PumpError(
                "펌프가 켜진 것을 확인하지 못해 다시 껐습니다. 차단기에 전기가 들어오는지, "
                "손잡이가 내려가 있지 않은지 확인하세요.",
                "pump_on_failed",
            )
        why = stop.text if stop is not None else "끄기 요청"
        raise PumpError(f"켜는 중에 멈췄습니다: {why}", "pump_on_cancelled")

    def ack(self) -> bool:
        """자동 정지를 확인했다. 켜지는 않는다."""
        with self._lock:
            stop = self.core.latched
            done = self.core.ack()
        if done:
            self._events.append(("pump", f"자동 정지 확인: {stop.text}"))
        self._changed()
        return done

    # --- 켜기를 받지 않는 동안 ---------------------------------------------------------

    def set_hold(self, reason: str, seconds: float | None) -> None:
        with self._lock:
            self.core.hold = reason
            self._hold_until = None if seconds is None else self._clock() + seconds

    def release_hold(self) -> None:
        with self._lock:
            self.core.hold, self._hold_until = None, None

    def make_safe(self, what: str, confirm: bool, hold_s: float = 120.0) -> None:
        """장치를 다시 시작하거나 끄기 전에: 켜기를 막고, 끄고, 꺼짐을 확인한다.

        확인하지 못하면 PumpError(pump_not_confirmed). 그 안내를 받은 뒤 confirm으로 다시
        부른 경우에만 확인 없이 넘어간다.
        """
        if not self.enabled or not self.is_open:
            return
        self.set_hold(f"{what} 중입니다.", hold_s)
        if self.confirmed_off:
            return
        self.request_off("system")
        if self.wait_off(self.timing.stop_wait_s):
            return
        now = self._clock()
        warned = self._unconfirmed_at is not None and now - self._unconfirmed_at < 300
        if confirm and warned:
            self.note(f"펌프가 꺼진 것을 확인하지 못한 채 진행함: {what}")
            return
        self._unconfirmed_at = now
        self.release_hold()
        raise PumpError(
            f"펌프가 꺼진 것을 확인하지 못했습니다. {HAND_OFF}. "
            "펌프가 멈춘 것을 눈으로 확인했으면 한 번 더 눌러 진행하세요.",
            "pump_not_confirmed",
        )

    # --- 측정값 ------------------------------------------------------------------

    def on_sample(self, sample: Sample) -> None:
        """수집 스레드에서 저장보다 먼저 불린다. 감시가 멈췄는지도 여기서 본다."""
        self._sample = sample
        self._wake.set()
        if not self.is_open or not self.enabled:
            return
        if self._clock() - self._heartbeat > self.timing.heartbeat_s:
            phase = self.core.phase
            if phase is not Phase.OFF:
                log.error("펌프 감시가 멈춰 있어 바로 끕니다")
                self.request_off("supervisor")

    def reading(self) -> PumpReading | None:
        """측정값에 함께 적을 펌프 상태. 펌프를 쓰지 않으면 None."""
        if not self.enabled or not self.is_open:
            return None
        core = self.core
        on = {Phase.ON: True, Phase.OFF: False}.get(core.phase)
        return PumpReading(on, *self._measured(self._clock()))

    def _measured(self, now: float) -> tuple[float | None, float | None, float | None]:
        """지금 상태가 된 뒤에 잰 전력·전류·전압. 그 전에 잰 값은 지금의 값이 아니므로 None."""
        core = self.core
        since = {
            Phase.ON: core.on_at,
            Phase.OFF: core.off_at,
            Phase.TURNING_ON: core.on_sent_at,
        }.get(core.phase, core.off_since)  # 끄는 중이면 끄기를 보낸 뒤에 잰 것
        if not core.power_fresh(now) or core.power_at < (since or 0.0):
            return None, None, None
        return core.power_w, core.current_a, core.voltage_v

    # --- 감시 --------------------------------------------------------------------

    def _stale_limit(self) -> float:
        interval = min(self.cfg.sample_interval_s, PUMP_MAX_SAMPLE_INTERVAL_S)
        return max(self.timing.stale_min_s, 3 * interval)

    def _fresh_sample(self, now: float) -> Sample | None:
        s = self._sample
        if s is None or s.mono is None or now - s.mono > self._stale_limit():
            return None
        return s

    def _supervise(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.timing.loop_s)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self.round()
            except Exception:
                # 감시를 못 했다고 넘어가지 않는다. 못 하면 끈다
                log.exception("펌프 감시 오류")
                if not self.confirmed_off:
                    self.request_off("evaluate_error")
            self._heartbeat = self._clock()

    def round(self) -> None:
        """감시 한 번."""
        with self._lock:
            now = self._clock()
            transport = self._transport
            if transport is None:
                return
            if transport.alive() != self.core.broker_up:
                # 통신 스레드가 소식 없이 죽은 경우까지 여기서 잡는다
                self._send(self.core.on_link(now, broker_up=transport.alive()))
            if not self.enabled:
                return
            core, pump = self.core, self.cfg.pump
            core.min_off_s, core.running_w = pump.min_off_s, pump.running_w
            if self._hold_until is not None and now >= self._hold_until:
                self.release_hold()
            sample = self._fresh_sample(now)
            flowing = None if sample is None else flow_present(sample, self.cfg)
            self._send(core.on_flow(now, flowing))
            trip = self._evaluate(now, sample)
            if trip is not None:
                self._send(core.request_off(now, trip.cause, trip.value, trip.threshold))
            self._count(now)
            self._check_targets(now, sample)
            self._send(core.tick(now, renew_ok=trip is None and sample is not None))
        self._changed()

    def _volume_target(self) -> bool:
        return self.test is not None and self.test.target_volume_l is not None

    def _evaluate(self, now: float, sample: Sample | None) -> Trip | None:
        core = self.core
        if core.phase not in (Phase.ON, Phase.TURNING_ON):
            if sample is not None:
                self.interlocks.feed(sample, self.cfg, self._volume_target())
            return None
        if sample is None:
            return Trip("samples_stale")
        view = PumpView(core.on_at, core.activity(now) == "standby", core.on_sent_at)
        return self.interlocks.check(now, sample, self.cfg, view, self._volume_target())

    def _count(self, now: float) -> None:
        """시험의 펌프 가동 시간과 쓴 전력량. 켜짐이 확인된 동안만 센다."""
        last, self._last_round = self._last_round, now
        run, core = self.test, self.core
        if run is None or last is None:
            return
        if not core.confirmed_on:
            run.off_s += max(0.0, now - last)
            return
        dt = max(0.0, now - max(last, core.on_at))
        run.run_s += dt
        if core.on_at != self._priced_on_at:
            self._priced_on_at, self._unpriced_s = core.on_at, 0.0
        if core.activity(now) == "unknown":
            # 전력은 10초쯤마다 온다. 켠 직후처럼 아직 모르는 동안은 모아 두었다가 다음에 잰
            # 값으로 셈한다. 오래 모르면 짐작하지 않는다
            self._unpriced_s = min(self._unpriced_s + dt, self.timing.power_fresh_s)
            return
        run.energy_wh += (core.power_w or 0.0) * (dt + self._unpriced_s) / 3600
        self._unpriced_s = 0.0

    def _check_targets(self, now: float, sample: Sample | None) -> None:
        run = self.test
        if run is None or not self.core.confirmed_on:
            return
        if run.end is not None:
            # 목표에 닿은 시험을 아직 닫지 못했다(저장이 늦는 등). 그사이 켜지면 다시 끈다
            run.end_since = now
            self._send(self.core.request_off(now, run.end))
            return
        if run.target_duration_s is not None and run.run_s >= run.target_duration_s:
            run.end = "target_duration"
        elif (
            run.target_volume_l is not None
            and sample is not None
            and self.hooks.in_test(sample)
            and sample.total_l >= run.target_volume_l
        ):
            run.end = "target_volume"
        if run.end is not None:
            run.end_since = now
            self._send(self.core.request_off(now, run.end))

    # --- 알리기 ------------------------------------------------------------------

    def _notify(self) -> None:
        """경보와 화면 알림. 저장 파일에 손대는 일은 여기서 하지 않는다."""
        while not self._stop.is_set():
            self._push_wake.wait(self.timing.loop_s)
            self._push_wake.clear()
            if self._stop.is_set():
                return
            for work in (self._update_alarms, self._push):
                try:
                    work()
                except Exception:
                    log.exception("펌프 알림 오류 (%s)", work.__name__)

    # --- 느릴 수 있는 일 ------------------------------------------------------------

    def _housekeep(self) -> None:
        while not self._stop.is_set():
            self._log_wake.wait(self.timing.loop_s)
            self._log_wake.clear()
            if self._stop.is_set():
                return
            for work in (
                self._verify,
                self._flush_events,
                self._flush_alarms,
                self._finish,
                self._save_ended,
                self._persist,
            ):
                try:
                    work()
                except Exception:
                    log.exception("펌프 기록 작업 오류 (%s)", work.__name__)

    def _push(self) -> None:
        if self._dirty:
            self._dirty = False
            self.hooks.on_change()

    def _flush_events(self) -> None:
        while self._events:
            kind, detail = self._events[0]
            try:
                self.hooks.add_event(kind, detail)
            except Exception:
                log.exception("펌프 기록을 남기지 못했습니다. 잠시 뒤 다시 합니다")
                return
            self._events.popleft()

    def _update_alarms(self) -> None:
        if self.alarms is None:
            return
        run = self.test
        active = self.alarms.apply(self.alarm_conditions(), run.test_id if run else None)
        shown = {a.code: a.message for a in active}
        fresh = shown.keys() - self._alarm_codes
        if shown != self._shown_alarms:
            self._shown_alarms, self._dirty = shown, True
        self._alarm_codes = set(shown)
        if fresh:
            self._log_wake.set()
            self.hooks.on_new_alarm()

    def _flush_alarms(self) -> None:
        if self.alarms is not None:
            self.alarms.flush()

    def _finish(self) -> None:
        """목표에 닿은 시험을 끝낸다: 꺼짐이 확인된 뒤, 또는 오래 확인되지 않을 때."""
        run, now = self.test, self._clock()
        if run is None or run.end is None or now < self._finish_retry_at:
            return
        off = self.confirmed_off
        if not off and now - (run.end_since or now) < self.timing.finish_unconfirmed_s:
            return
        run.unconfirmed = not off
        self._finish_retry_at = now + 5.0  # 저장하지 못했으면 조금 뒤 다시 한다
        self.hooks.finish_test(run)
        self._finish_retry_at = 0.0

    def _save_ended(self) -> None:
        """끝난 시험 뒤에 펌프가 멈추지 않은 것이 드러나면 그 시험의 기록에 적는다."""
        with self._lock:
            run, core, now = self._ended, self.core, self._clock()
            if run is None:
                return
            save, self._ended_saved = not self._ended_saved, True
            data = run.as_dict()
            # 꺼졌다고 알린 뒤에도 물과 전력으로 정말 멈췄는지 보는 동안까지 기다린다
            settled = core.confirmed_off and core.off_for(now) > self.timing.flow_check_s + 5
            if run.unconfirmed or settled or core.confirmed_on:
                self._ended = None
        if save:
            try:
                self.hooks.save_test(run.test_id, data)
            except Exception:
                log.exception("시험의 펌프 정지 확인 결과를 저장하지 못했습니다")
                with self._lock:
                    if self._ended is None:
                        self._ended, self._ended_saved = run, False

    def _persist(self, force: bool = False) -> None:
        run, now = self.test, self._clock()
        if run is None or (not force and now - self._saved_at < self.timing.persist_s):
            return
        self._saved_at = now
        try:
            self.hooks.save_test(run.test_id, run.as_dict())
        except Exception:
            log.exception("펌프 가동 시간을 저장하지 못했습니다")

    # --- 통신 설정과 차단기 확인 -------------------------------------------------------

    def _verify(self) -> None:
        """안전에 필요한 통신 설정, 연결한 그 차단기인지, 전원 복귀 동작을 확인한다."""
        if not self.enabled:
            return
        now, ieee = self._clock(), self.cfg.pump.ieee_address
        with self._lock:
            link = self.core.link_ok
        if not link or not self.bridge.info or self.bridge.devices is None:
            self._set_problem(CHECKING)
            if not link and self._memory["state"] != "checking":
                self._memory = {"state": "checking"}
            return
        fix = now >= self._fix_at
        wrong = self.bridge.wrong_advanced()
        found = self.bridge.device(ieee)
        problem = None
        if wrong:
            problem = ("options", "차단기 통신 설정을 고치는 중입니다.")
            if fix:
                self._fire("options", {"options": {"advanced": wrong}})
        if found is None:
            problem = (
                "device",
                "연결해 둔 차단기를 찾을 수 없습니다. 설정에서 차단기를 다시 연결하세요.",
            )
        elif found.get("friendly_name") != self.device:
            problem = ("device", "차단기 이름을 고치는 중입니다.")
            if fix:
                self._fire("device/rename", {"from": ieee, "to": self.device})
        elif options := self.bridge.wrong_device_options(ieee):
            problem = ("options", "차단기 통신 설정을 고치는 중입니다.")
            if fix:
                self._fire("device/options", {"id": ieee, "options": options})
        if problem is not None and fix:
            self._fix_at = now + self.timing.verify_retry_s
        self._set_problem(problem)
        if problem is None:
            self._verify_memory(now, found)

    def _set_problem(self, problem: tuple[str, str] | None) -> None:
        if problem != self._setup_problem:
            self._setup_problem = problem
            self._changed()

    def _verify_memory(self, now: float, device: dict[str, Any]) -> None:
        """차단기 전원이 나갔다 들어와도 꺼진 채로 있게 되어 있는지 읽어 확인한다."""
        m = self._memory
        with self._lock:
            idle, answered = self.core.confirmed_off, self.core.answered_at
        if m["state"] == "no_answer" and answered is not None and answered > m["at"]:
            m = self._memory = {"state": "checking"}  # 차단기가 다시 대답한다
        if m["state"] != "checking" or not idle:
            return
        name = zigbee.memory_property(device)
        if name is None:
            self._memory = {"state": "missing", "at": now}
            self._changed()
            return
        base = f"{self.base}/{self.device}"
        seen = self._memory_seen
        asked = m.get("asked")
        if asked is not None and seen is not None and seen[1] >= asked:
            if seen[0] == "off":
                self._memory = {"state": "ok", "at": now}
            elif m.get("fixed"):
                self._memory = {"state": "not_off", "at": now, "value": seen[0]}
            else:
                self.publish_raw(f"{base}/set", json.dumps({name: "off"}), 1)
                self.publish_raw(f"{base}/get", json.dumps({name: ""}))
                m.update(asked=self._clock(), fixed=True)
        elif asked is None:
            m["asked"] = now
            self.publish_raw(f"{base}/get", json.dumps({name: ""}))
        elif now - asked > self.timing.memory_timeout_s:
            if m.get("again"):
                self._memory = {"state": "no_answer", "at": now}
            else:
                m.update(asked=now, again=True)
                self.publish_raw(f"{base}/get", json.dumps({name: ""}))
        self._changed()

    def memory_info(self) -> dict[str, Any]:
        state = self._memory["state"]
        text = {
            "checking": "확인하는 중입니다.",
            "ok": "정전 뒤에도 꺼진 채로 있습니다.",
            "not_off": "정전 뒤 전기가 들어오면 펌프가 저절로 켜질 수 있습니다.",
            "no_answer": "정전 뒤에 꺼진 채로 있는지 차단기에서 읽지 못했습니다.",
            "missing": "이 차단기는 정전 뒤의 동작을 정할 수 없습니다. "
            "전기가 다시 들어올 때 펌프가 켜지는지 직접 확인하세요.",
        }[state]
        return {
            "state": state,
            "text": text,
            "need_ack": state in ("not_off", "no_answer", "missing")
            and self.record.get("memory_ack") != state,
        }

    # --- 보기 --------------------------------------------------------------------

    def blockers(
        self, now: float | None = None, volume_target: bool | None = None, checking: bool = False
    ) -> list[dict[str, str]]:
        """지금 켤 수 없는 까닭들. 비어 있으면 켤 수 있다. checking은 '켜고 끄기 확인' 중."""
        if not self.enabled:
            return [{"code": "not_configured", "message": "펌프가 연결되어 있지 않습니다."}]
        with self._lock:
            now = self._clock() if now is None else now
            if self.core.phase is Phase.ON:
                return []
            out = list(self.core.on_blockers(now))
            codes = {c for c, _ in out}
            if self._setup_problem is not None and "link" not in codes:
                out.append(self._setup_problem)
            if self.test is not None and self.test.end is not None:
                out.append(("finishing", "목표에 도달해 시험을 마치는 중입니다."))
            if self.cfg.sample_interval_s > PUMP_MAX_SAMPLE_INTERVAL_S:
                out.append(
                    (
                        "interval",
                        f"측정 주기가 {PUMP_MAX_SAMPLE_INTERVAL_S:g}초보다 길어 펌프를 지킬 수 "
                        "없습니다. 설정 파일의 sample_interval_s를 1로 고치세요.",
                    )
                )
            memory = self.memory_info()
            if memory["state"] == "checking" and self._setup_problem is None:
                out.append(("checking", "정전 뒤의 동작을 확인하는 중입니다."))
            elif memory["need_ack"]:
                out.append(
                    ("memory", f"{memory['text']} 설정 > 설치·점검 > 펌프 연결에서 확인하세요.")
                )
            if not checking and self.record.get("check") != "passed":
                out.append(
                    (
                        "check",
                        "켜고 끄기 확인을 아직 하지 않았습니다. "
                        "설정 > 설치·점검 > 펌프 연결에서 먼저 하세요.",
                    )
                )
            target = self._volume_target() if volume_target is None else volume_target
            for trip in Interlocks.blockers(self._fresh_sample(now), self.cfg, target):
                more = self.stop_values(Stop(trip.cause, now, trip.value, trip.threshold))
                message = _TRIP_REASON.get(trip.cause, CAUSE_TEXT[trip.cause])
                out.append((trip.cause, message + (f" ({more})" if more else "") + "."))
        return [{"code": c, "message": m} for c, m in out]

    def _pressure(self, bar: float) -> str:
        unit = self.cfg.display.pressure_unit
        digits = 0 if unit == "kPa" else 2
        return f"{from_bar(bar, unit):.{digits}f} {PRESSURE_LABEL.get(unit, unit)}"

    def stop_values(self, stop: Stop | None) -> str:
        """멈춘 까닭의 값과 기준을 읽기 쉬운 단위로."""
        if stop is None or stop.value is None or stop.threshold is None:
            return ""
        if stop.cause in ("pressure", "dp"):
            return f"{self._pressure(stop.value)}, 기준 {self._pressure(stop.threshold)}"
        if stop.cause == "temperature":
            return f"{stop.value:.1f} ℃, 기준 {stop.threshold:.1f} ℃"
        if stop.cause == "no_flow":
            return f"유량 {stop.value:.1f} L/min"
        return ""

    def stop_fail_text(self) -> str | None:
        with self._lock:
            if not self.core.stop_fail:
                return None
            answers = self.core.answers_on()
        if answers:
            return f"펌프가 꺼지지 않습니다. {HAND_OFF}."
        s = self._fresh_sample(self._clock())
        flow = "모름" if s is None or s.flow_lpm is None else f"{s.flow_lpm:.1f} L/min"
        p_in = "모름" if s is None or s.p_in_bar is None else self._pressure(s.p_in_bar)
        return (
            "차단기와 연락이 되지 않습니다. 펌프가 도는지 보고, 돌고 있으면 "
            f"차단기를 직접 내리세요. (지금 유량 {flow}, 전단 압력 {p_in})"
        )

    def alarm_conditions(self) -> list[Condition]:
        """지금 떠 있어야 하는 펌프 경보만."""
        with self._lock:
            now, core = self._clock(), self.core
            latched, quiet = core.latched, core.quiet_unreachable(now)
            stale = now - self._heartbeat > self.timing.heartbeat_s
            stopped, failed = core.confirmed_off, core.stop_fail
        if not self.enabled:
            return []
        out = []
        if text := self.stop_fail_text():
            out.append(Condition("PUMP_STOP_FAIL", True, text, live=text))
        elif quiet:
            out.append(Condition("PUMP_UNREACHABLE", True, "펌프 차단기와 연락이 되지 않습니다"))
        if stale:
            out.append(Condition("PUMP_SUPERVISOR", True, "펌프 감시 기능이 멈췄습니다"))
        if latched is not None:
            # 꺼짐이 확인되기 전에는 '멈췄습니다'라고 하지 않는다(물이 아직 흐를 수 있다)
            if stopped:
                live = f"펌프가 자동으로 멈췄습니다: {latched.text}"
            elif failed:
                live = f"자동으로 껐지만 멈춘 것을 확인하지 못했습니다: {latched.text}"
            else:
                live = f"펌프를 자동으로 끄는 중입니다: {latched.text}"
            out.append(
                Condition(
                    f"PUMP_AUTO_{latched.cause.upper()}",
                    True,
                    f"펌프 자동 정지: {latched.text}",
                    latched.value,
                    latched.threshold,
                    live=live,
                )
            )
        return out

    def flow_low_muted(self) -> bool:
        """'시험 중 유량 낮음' 경보를 잠시 미룰 때인가(막 켰거나, 펌프가 자동으로 멈춘 동안)."""
        if not self.enabled or not self.is_open:
            return False
        with self._lock:
            core, now = self.core, self._clock()
            if core.phase is Phase.ON:
                grace = now - core.on_at < self.cfg.pump.start_grace_s
                return grace and not self.interlocks.flow_seen
            return core.latched is not None or core.phase is Phase.TURNING_ON

    @property
    def may_run(self) -> bool:
        """펌프가 돌고 있거나 막 끄는 중인가. 이때는 센서 값의 뜻을 바꾸는 일을 받지 않는다.

        끄기가 듣지 않고 차단기가 계속 '켜짐'이라고 답하는 때도 넣는다. 대답이 없는 '모름'은
        넣지 않는다: 차단기가 고장 나거나 전기가 없는 채로도 센서는 손볼 수 있어야 한다.
        """
        if not self.enabled or not self.is_open:
            return False
        with self._lock:
            active = self.core.state(self._clock()) in ("on", "turning_on", "turning_off")
            return active or (self.core.stop_fail and self.core.answers_on())

    @property
    def stop_failed(self) -> bool:
        with self._lock:
            return self.enabled and self.is_open and self.core.stop_fail

    def timer_state(self) -> str:
        """차단기 자체 타이머: supported | unsupported | unknown. 정말 쓰고 있을 때만 supported."""
        state = (self.record.get("timer") or {}).get("state", "unknown")
        return "unknown" if state == "supported" and not self.core.deadman_unit_s else state

    @property
    def blocks_update(self) -> bool:
        """갱신·다시 시작을 미뤄야 하는가: 꺼짐이 확인되지 않았고 켜진 것을 본 적이 있다."""
        if not self.enabled or not self.is_open:
            return False
        with self._lock:
            core = self.core
            active = core.phase in (Phase.ON, Phase.TURNING_ON) or core.maybe_on
            return not core.confirmed_off and (core.ever_on or active)

    def _stop_dict(self, stop: Stop | None) -> dict[str, Any] | None:
        if stop is None:
            return None
        return {
            "cause": stop.cause,
            "text": stop.text,
            "detail": self.stop_values(stop) or None,
            "value": stop.value,
            "threshold": stop.threshold,
            "auto": stop.auto,
            "ago_s": round(max(0.0, self._clock() - stop.at), 1),
        }

    _LABELS = {
        "off": "꺼짐",
        "turning_on": "켜는 중",
        "turning_off": "끄는 중",
        "unknown": "확인 안 됨",
    }
    _ON_LABELS = {"running": "운전 중", "standby": "대기", "unknown": "전원 켜짐"}

    def status(self) -> dict[str, Any] | None:
        """화면·다른 기기·인터넷 저장소에 보이는 펌프 상태. 펌프를 쓰지 않으면 None."""
        if not self.enabled or not self.is_open:
            return None
        fail = self.stop_fail_text()
        with self._lock:
            now, core = self._clock(), self.core
            state, activity = core.state(now), core.activity(now)
            power_w, current_a, voltage_v = self._measured(now)
            blockers = self.blockers(now)
            run = self.test
            stopped = (
                run is not None
                and run.with_pump
                and run.end is None
                and core.phase in (Phase.OFF, Phase.TURNING_OFF)
            )
            return {
                "state": state,
                "activity": activity,
                "label": self._ON_LABELS[activity] if state == "on" else self._LABELS[state],
                "power_w": power_w,
                "current_a": current_a,
                "voltage_v": voltage_v,
                "energy_kwh": core.energy_kwh,
                "on_s": round(now - core.on_at, 1) if core.confirmed_on else None,
                "link": {
                    "ok": core.link_ok and self._setup_problem is None,
                    "broker": core.broker_up,
                    "bridge": core.bridge_up,
                    "last_report_s": None
                    if core.relay_at is None
                    else round(now - core.relay_at, 1),
                },
                "can_start": not blockers and core.phase is Phase.OFF and not self.busy,
                "busy": self.busy,
                "blockers": blockers,
                "min_off_left_s": round(core.min_off_left(now), 1),
                "need_ack": core.latched is not None,
                "auto_stop": self._stop_dict(core.latched),
                "last_stop": self._stop_dict(core.last_stop),
                "stop_fail": fail,
                # 시험은 진행 중인데 펌프가 멈춰 있다: 다시 켜기 / 시험 종료를 고르게 한다
                "stopped_in_test": stopped,
                "target": None
                if run is None
                else {
                    "duration_s": run.target_duration_s,
                    "volume_l": run.target_volume_l,
                    "run_s": round(run.run_s, 1),
                    "reached": run.end,
                },
                "timer": self.timer_state(),
                "memory": self.memory_info()["state"],
                "blocks_update": self.blocks_update,
            }

    # --- 시험 --------------------------------------------------------------------

    def begin_test(self, run: TestRun) -> None:
        with self._lock:
            self.test = run
            if self._ended_saved:
                self._ended = None
            self._unpriced_s = 0.0
            self._last_round = self._clock()
            self._saved_at = self._clock()
        self._changed()

    def end_test(self) -> TestRun | None:
        with self._lock:
            run, self.test = self.test, None
            if run is not None and self.core.phase is not Phase.ON:
                self._ended, self._ended_saved = run, True
                if self.core.stop_fail and not run.unconfirmed:
                    run.unconfirmed, self._ended_saved = True, False
        self._changed()
        return run
