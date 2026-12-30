"""펌프 명령·감시·기록을 돌리는 곳.

스레드
- flowrig-pump: 감시(0.5초마다). 새 측정값으로 자동 정지 조건을 보고, 끄기를 되풀이하고, 차단기
  상태를 묻는다. 저장 파일·디스크·바깥 명령을 절대 건드리지 않는다(SD 카드가 느려도 멈추지 않게).
- flowrig-pump-push: 경보 판정과 화면 알림. 저장 파일을 건드리지 않아, 저장이 막혀도 제때 알린다.
- flowrig-pump-log: 기록·경보 저장·연결 설정 확인·시험 마무리처럼 느릴 수 있는 일.
- flowrig-pump-mqtt: 통신(transport). 소켓과 paho는 이 스레드만 만진다.
- flowrig-pump-guard: 상태 잠금이 영영 풀리지 않는지 본다(아래 '잠금이 풀리지 않을 때').

잠금의 차례(여기 한 곳에만 적는다). 앞의 것을 쥔 채 뒤의 것을 얻을 수 있고, 거꾸로는 안 된다.
  1. PumpController._op   켜기·연결하기·확인을 한 번에 하나만(얻지 못하면 기다리지 않고 거절한다)
  2. Runtime.config_lock  설정을 읽고 고쳐 저장하는 일을 한 번에 하나만
  3. Recorder.changing    시험의 시작·이어서 하기·끝내기를 한 번에 하나만
  4. _timer_io            타이머를 걸었다는 표시를 적고 지우는 동안
  5. Recorder의 나머지 잠금과 저장 파일(Storage)의 잠금
  6. PumpController._lock 상태 잠금
시험을 시작하거나 이어서 할 때는 _op를 쥔 채 changing을 얻는다. 시험을 끝내는 쪽은 changing만 쓴다.
센서 설정을 바꿀 때는 config_lock과 changing을 쥔 채 _op를 얻는다. _op는 얻지 못하면 기다리지 않고
거절하므로 거꾸로 얻어도 엇갈리지 않는다.
상태 잠금을 쥔 동안에는 계산과 '보낼 줄에 넣기'만 한다: 저장 파일·소켓·다른 스레드를 기다리지
않고, 다른 잠금도 얻지 않는다. 그래서 끄기는 켜짐을 기다리는 요청, 느린 저장, 막힌 통신에 막히지
않는다. 통신 스레드는 콜백 안에서 상태 잠금을 기다릴 수 있지만, 상태 잠금을 쥔 쪽이 통신 스레드를
기다리는 일은 없다.

잠금이 풀리지 않을 때(있어서는 안 되는 일이지만, 그때도 펌프는 꺼져야 한다)
- 끄기 요청은 0.5초만 기다리고, 쓰던 연결과 상관없는 새 연결로 끄기를 보낸다.
- 10초 동안 풀리지 않으면 그 끄기를 한 번 더 보내고 프로그램을 끝낸다. 중계가 유언(끄기)을 내보내고
  systemd가 끄기를 보낸 뒤 프로그램을 다시 시작한다. 펌프를 연결하지 않았으면 하지 않는다.
  프로그램이 통째로 멈춰 있던 시간(전체 일시 정지 등)은 이 10초에 넣지 않는다.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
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
from flowrig.logs import flush_logs
from flowrig.pump import zigbee
from flowrig.pump.core import CAUSE_TEXT, Action, Phase, PumpCore, Stop, Timing
from flowrig.pump.interlocks import Interlocks, PumpView, Trip, flow_present
from flowrig.pump.transport import Transport

log = logging.getLogger(__name__)

CLIENT_ID = "flowrig"  # 늘 같은 이름을 쓴다(다시 붙을 때 옛 유언이 새 연결보다 먼저 나가게)
KV_DEVICE = "pump_device"
KV_TIMER = "pump_timer_armed"  # 타이머 확인에서 건 타이머가 아직 차단기에 남아 있을 수 있다
LOCK_WAIT_S = 0.5
DIRECT_WAIT_S = 1.0  # 새 연결로 보낸 끄기의 결과를 기다리는 시간
LAST_OFF_S = 5.0  # 프로그램을 끝내기 전에 끄기를 보내는 데 쓰는 시간
EXIT_STUCK = 70
PRESSURE_LABEL = {"kgf/cm2": "kgf/cm²"}
CHECKING = ("checking", "차단기 통신을 확인하는 중입니다.")
HAND_OFF = "차단기 손잡이를 직접 내리세요"
ENDING = "프로그램을 끝내는 중입니다."
LOCK_TRIES = 10  # 잠금을 포기하기까지 나누어 기다리는 횟수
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


class _DirectOff:
    """새 연결로 보내는 끄기 하나. 보내는 동안 부른 쪽이 붙잡히지 않게 따로 돈다."""

    def __init__(self, transport: Transport, topic: str, payload: str, cause: str) -> None:
        self.ok = False
        self.done = threading.Event()

        def run() -> None:
            try:
                self.ok = transport.send_once(topic, payload)
            finally:
                self.done.set()
            log.error(
                "펌프 상태 잠금을 얻지 못해 새 연결로 끄기를 %s (%s)",
                "보냈습니다" if self.ok else "보냈지만 전해진 것을 확인하지 못했습니다",
                CAUSE_TEXT.get(cause, cause),
            )

        threading.Thread(target=run, name="flowrig-pump-direct", daemon=True).start()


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
        self._timer_io = threading.Lock()
        self._timer_saved = False
        # 끄기를 부탁받을 때마다 바뀐다(잠금 없이 읽고 쓴다). 줄에서 기다리던 켜기를 버리는 데 쓴다
        self._off_count = itertools.count(1)
        self._off_asked = 0
        self._off_at: dict[str, float] = {}  # 까닭마다 끄기를 마지막으로 부탁받은 때(잠금 없이)
        self._ending = False  # 프로그램이 끝나는 중이다. 되돌리지 않으며, 잠금 없이 켠다
        self._owed: deque[tuple[str, float | None, float | None]] = deque(maxlen=20)
        self._direct: _DirectOff | None = None
        # 시험을 끝내고 저장하는 중이면 비어 있지 않다(누름과 자동 마침이 겹치면 둘). 잠금 없이
        # 넣고 뺀다: 상태 잠금이 막혀 있어도 시험 종료가 끄기를 보내는 데까지는 가야 한다
        self._closing: deque[bool] = deque()
        self._die: Callable[[int], None] = os._exit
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
        self.cancel_check: Callable[[], None] = lambda: None  # 돌고 있는 확인을 그만두게 한다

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
        if self.is_open:
            return
        record, armed = self._read_record(), self._read_timer()
        with self._lock:
            if self.is_open:
                return
            self.record = record
            self.core = self._new_core()
            self._apply_record()
            self._timer_saved = armed
            if armed:  # 지난 실행이 타이머를 건 채 끝났다. 언제 걸었는지 모르므로 처음부터 센다
                self.core.guard_timer(self._clock())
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
            threading.Thread(target=self._guard_lock, name="flowrig-pump-guard", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def close(self, wait: bool = True) -> bool:
        """끄고, 꺼짐이 확인되기를 잠시 기다린 뒤 통신을 닫는다. 꺼짐이 확인됐으면 True."""
        if not self.is_open:
            return True
        ok = True
        if self.enabled:
            self.set_hold(ENDING, None)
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
        record = self._read_record()
        with self._lock:
            up, bridge = self.core.broker_up, self.core.bridge_up
            timer_until = self.core.timer_until
            self.record = record
            self.core = self._new_core()
            self.core.timer_until = timer_until
            self._apply_record()
            self.interlocks = Interlocks()
            self._memory, self._memory_seen = {"state": "checking"}, None
            self._setup_problem = CHECKING
            self._send(self.core.on_link(self._clock(), broker_up=up, bridge_up=bridge))
        self._changed()

    # --- 연결한 차단기의 기록(kv) ----------------------------------------------------

    def _read_record(self) -> dict[str, Any]:
        """저장 파일에서 읽는다. 상태 잠금을 쥐고 부르지 않는다."""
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
        return data

    def _read_timer(self) -> bool:
        try:
            return bool(self.hooks.kv_get(KV_TIMER))
        except Exception:
            log.exception("차단기 타이머를 걸어 두었는지 읽지 못했습니다. 걸려 있다고 봅니다")
            return True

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

    # --- 타이머 확인에서 건 타이머 -----------------------------------------------------

    def arm_timer(self, raw: int, wanted: Callable[[], bool]) -> bool:
        """타이머 확인에서 타이머를 건다. 보내지 않았으면 False.

        걸었다는 것을 먼저 적어 둔다. 그래서 확인을 그만두거나 프로그램이 죽어도, 타이머가 틀림없이
        끝날 때까지는 저절로 켜진 펌프를 끄고 켜기를 받지 않는다. 적지 못하면 걸지도 않는다.
        켜기를 받지 않는 동안(장치 끄기, 끝내기 등)에도 걸지 않는다: 곧 지켜볼 것이 없다.
        """
        with self._timer_io:
            with self._lock:
                if self.held is not None:
                    return False
                self.core.guard_timer(self._clock())
            self.hooks.kv_set(KV_TIMER, "1")
            self._timer_saved = True
            with self._lock:
                if self.held is not None or not wanted():
                    return False
                self.core.guard_timer(self._clock())  # 적는 데 걸린 시간은 치지 않는다
                return self._send([Action("timer", raw)])

    def _forget_timer(self) -> None:
        """건 타이머가 틀림없이 끝났으면 적어 둔 것을 지운다."""
        if not self._timer_saved:
            return
        with self._timer_io:
            with self._lock:
                if self.core.timer_left(self._clock()) > 0:
                    return
            self.hooks.kv_set(KV_TIMER, "")
            self._timer_saved = False
        self._changed()

    # --- 통신 --------------------------------------------------------------------

    def _send(self, actions: list[Action]) -> bool:
        """잠금 안에서 부른다. 보낼 줄에 넣기만 한다. 넣지 못한 것이 있으면 False."""
        ok = True
        if self._transport is None or not self.enabled:
            return False
        core, mine, asked = self.core, self.core.generation, self._off_asked

        def still() -> bool:
            """켜기가 나가기 직전: 그 뒤로 끄기 요청도, 상태가 바뀐 일도 없었는가."""
            return self.core is core and core.generation == mine and self._off_asked == asked

        for action in actions:
            topic, payload, qos = zigbee.action_message(action, self.base, self.device)
            late = still if action.kind in ("on", "timer") else None
            if not self._transport.publish(topic, payload, qos, late):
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
        said: list[str] = []
        try:
            self._see_change(said)
        finally:
            for detail in said:  # 로그를 쓰느라 기다릴 수 있으므로 잠금 밖에서 적는다
                log.warning("%s", detail)

    def _see_change(self, said: list[str]) -> None:
        with self._lock:
            core, now = self.core, self._clock()
            while core.events:
                said.append(self._note(*core.events.pop(0)))
            key = (
                core.state(now),
                core.activity(now),
                core.generation,
                core.stop_fail,
                core.latched and (core.latched.cause, core.latched.at),
                core.link_ok,
                self.test and self.test.end,
                bool(self._closing),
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

    def _note(self, kind: str, cause: str) -> str:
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
        self._events.append(("pump", detail))
        return detail

    def note(self, detail: str) -> None:
        """기록에 한 줄 남긴다(저장이 막혀 있어도 기다리지 않는다)."""
        self._events.append(("pump", detail))
        self._log_wake.set()

    # --- 명령 --------------------------------------------------------------------

    # 값 하나를 읽을 뿐이므로 잠금을 기다리지 않는다
    @property
    def confirmed_off(self) -> bool:
        return self.core.confirmed_off

    @property
    def confirmed_on(self) -> bool:
        return self.core.confirmed_on

    @property
    def generation(self) -> int:
        return self.core.generation

    def request_off(
        self, cause: str, value: float | None = None, threshold: float | None = None
    ) -> bool:
        """지금 바로 끄기를 내보낸다(기다리지 않는다). 확인될 때까지 감시 스레드가 되풀이한다.

        명령을 통신에 넘겼으면 True. 통신이 끊겨 있으면 False(이어지는 대로 다시 보낸다).
        """
        if not self.is_open or not self.enabled:
            return False
        self._off_at[cause] = self._clock()  # 이보다 먼저 누른 켜기는 이제 받지 않는다
        self._off_asked = next(self._off_count)  # 줄에서 기다리는 켜기는 이제 나가지 않는다
        if not self._lock.acquire(timeout=LOCK_WAIT_S):
            # 다른 스레드가 잠금을 쥔 채 멈췄다. 쓰던 연결도 막혀 있을 수 있으므로 새 연결로 끈다
            self._owed.append((cause, value, threshold))
            return self._direct_off(cause)
        error = None
        try:
            self._owed.clear()  # 지금 하는 끄기가 대신한다
            sent = self._send(self.core.request_off(self._clock(), cause, value, threshold))
        except Exception as exc:
            sent, error = self._raw_off(), exc
        finally:
            self._lock.release()
        if error is not None:
            log.error("끄기 처리 오류. 끄기를 바로 보냈습니다", exc_info=error)
        self._changed()
        self._wake.set()
        return sent and self.core.link_ok

    def off_asked_since(self, at: float, but: str | None = None) -> bool:
        """at 뒤에 끄기를 부탁받았는가(but은 셈에서 뺄 까닭)? 끄기가 하던 일을 앞지르게 한다."""
        return any(t >= at for cause, t in list(self._off_at.items()) if cause != but)

    def end_soon(self) -> None:
        """프로그램이 곧 끝난다: 이제부터 켜기를 받지 않고, 바로 끈다.

        열린 요청이 끝나기를 기다린 뒤에야 close가 불리므로, 그사이 들어온 켜기를 여기서 막는다.
        표시를 먼저 한다. 그 전에 받은 켜기는 바로 뒤의 끄기가 앞지른다.
        """
        self._ending = True
        if not self.is_open:
            return
        self.request_off("program_stop")
        self.set_hold(ENDING, None)

    def _raw_off(self) -> bool:
        topic, payload, qos = zigbee.action_message(Action("off"), self.base, self.device)
        return self.publish_raw(topic, payload, qos)

    def _direct_off(self, cause: str, wait_s: float = DIRECT_WAIT_S) -> bool:
        """상태 잠금 없이, 새 연결로 끄기를 보낸다. 중계가 받은 것을 확인했으면 True."""
        transport = self._transport
        if transport is None:
            return False
        going = self._direct
        if going is None or going.done.is_set():
            topic, payload, _ = zigbee.action_message(Action("off"), self.base, self.device)
            going = self._direct = _DirectOff(transport, topic, payload, cause)
        return going.done.wait(wait_s) and going.ok

    def _pay_owed(self, now: float) -> None:
        """잠금을 얻지 못해 상태에 적지 못한 끄기를 이제 처리한다(잠금 안에서 부른다)."""
        while self._owed:
            cause, value, threshold = self._owed.popleft()
            self._send(self.core.request_off(now, cause, value, threshold))

    def _guard_lock(self) -> None:
        """상태 잠금이 영영 풀리지 않으면 프로그램을 끝낸다(맨 위 설명 참조)."""
        dead, waited = self.timing.lock_dead_s, 0.0
        step = dead / LOCK_TRIES
        while not self._stop.is_set():
            began = self._clock()
            if self._lock.acquire(timeout=step):
                self._lock.release()
                waited = 0.0
                self._stop.wait(self.timing.loop_s)
                continue
            # 부탁한 것보다 오래 걸렸으면 프로그램이 통째로 멈춰 있었다. 그 시간은 치지 않는다
            waited += min(self._clock() - began, step)
            if waited < dead * 0.99:
                continue
            waited = 0.0
            stuck = self._clock() - self._heartbeat > self.timing.heartbeat_s
            if stuck and self.enabled and not self._stop.is_set():
                # 로그를 쓰는 길까지 막혀 있어도 끝낼 수 있게 따로 시키고 잠시만 기다린다
                last = threading.Thread(target=self._last_words, daemon=True)
                last.start()
                last.join(LAST_OFF_S + 1)
                self._die(EXIT_STUCK)
                return

    def _last_words(self) -> None:
        self._direct_off("supervisor", LAST_OFF_S)
        log.critical(
            "펌프 상태 잠금이 %g초 넘게 풀리지 않습니다. 끄기를 보내고 프로그램을 다시 시작합니다",
            self.timing.lock_dead_s,
        )
        flush_logs()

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
        wanted: Callable[[], bool] = lambda: True,
    ) -> int:
        """켜고, 차단기가 켜졌다고 알려 올 때까지 기다린다. 이미 켜져 있으면 그대로 돌아온다.

        돌려주는 번호(generation)는 '그 뒤로 끄라는 요청이 있었나'를 알아보는 데 쓴다.
        wanted는 켜기를 보내기 직전에 묻는다. 거짓이면(그사이 그만두었으면) 켜지 않는다.
        requested_at(켜기를 누른 때) 뒤에 끄기 요청이 있었으면, 아직 켜지 않았더라도 켜지 않는다:
        켜기가 저장이나 다른 요청을 기다리는 동안 누른 「펌프 정지」가 이긴다.
        """
        pressed_at = self._clock() if requested_at is None else requested_at
        if not self.enabled or not self.is_open:
            raise PumpError("펌프가 연결되어 있지 않습니다.", "pump_not_configured")
        if not in_operation:
            self.begin_operation()
        try:
            return self._turn_on(cause, requested_at, pressed_at, volume_target, checking, wanted)
        finally:
            if not in_operation:
                self.end_operation()

    def _turn_on(
        self,
        cause: str,
        requested_at: float | None,
        pressed_at: float,
        volume_target: bool | None,
        checking: bool,
        wanted: Callable[[], bool],
    ) -> int:
        with self._cond:
            core = self.core
            self._pay_owed(self._clock())
            if not wanted() or self.off_asked_since(pressed_at):
                raise PumpError("끄기 요청이 있어 펌프를 켜지 않았습니다.", "pump_on_cancelled")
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

    @property
    def held(self) -> str | None:
        """켜기를 받지 않는 까닭(장치 끄기, 끝내기 등)."""
        return ENDING if self._ending else self.core.hold

    def set_hold(self, reason: str, seconds: float | None) -> None:
        with self._lock:
            forever = self._ending or seconds is None
            self.core.hold = ENDING if self._ending else reason
            self._hold_until = None if forever else self._clock() + seconds

    def release_hold(self) -> None:
        with self._lock:
            self.core.hold, self._hold_until = ENDING if self._ending else None, None

    def refuse_while_timer(self, cause: str, hold: tuple[str, float] | None = None) -> None:
        """타이머 확인에서 건 타이머가 남아 있으면 끄기만 하고 거절한다.

        hold(까닭, 초)를 주면 남은 것이 없을 때 그 자리에서 켜기를 막는다. 그래서 보고 나서 막기까지
        사이에 새 타이머가 걸리지 않는다.

        그 타이머가 끝나며 펌프를 켤 수 있다. 이 프로그램이 지켜보지 않게 되는 일(연결 끊기, 장치
        끄기)은 확실히 끝난 뒤에만 한다. 길어도 timer_hold_s다.
        """
        with self._lock:
            left = self.core.timer_left(self._clock())
            if left <= 0 and hold is not None:
                self.set_hold(*hold)
        if left > 0:
            self.request_off(cause)
            raise PumpError(
                "차단기 자체 타이머 확인에서 건 타이머가 끝나기를 기다립니다. 그동안 펌프가 저절로 "
                f"켜지지 않는지 지켜봐야 합니다. {max(1, round(left))}초 뒤에 다시 누르세요.",
                "pump_timer_wait",
            )

    def make_safe(self, what: str, confirm: bool, hold_s: float = 120.0) -> None:
        """장치를 다시 시작하거나 끄기 전에: 켜기를 막고, 하던 확인을 그만두고, 끄고, 확인한다.

        이미 꺼져 있어도 끄기를 부탁한다: 그 전에 누른 켜기가 막은 것이 풀린 뒤에 켜지 않게.

        확인하지 못하면 PumpError(pump_not_confirmed). 그 안내를 받은 뒤 confirm으로 다시
        부른 경우에만 확인 없이 넘어간다. 걸어 둔 타이머가 남아 있으면 confirm이라도 거절한다.
        """
        if not self.enabled or not self.is_open:
            return
        self.refuse_while_timer("system", hold=(f"{what} 중입니다.", hold_s))
        self.cancel_check()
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
                self.request_off("supervisor")  # 로그보다 먼저 끈다
                log.error("펌프 감시가 멈춰 있어 끄기를 보냈습니다")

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
                # 감시를 못 했다고 넘어가지 않는다. 못 하면 끈다(로그보다 먼저)
                if not self.confirmed_off:
                    self.request_off("evaluate_error")
                log.exception("펌프 감시 오류")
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
            self._pay_owed(now)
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
        if not self.core.confirmed_on:
            return
        if self._closing:
            self._send(self.core.request_off(now, "test_end"))  # 끝내는 시험이다. 켜 두지 않는다
            return
        if run is None:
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
                self._forget_timer,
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
            if self._ending and self.core.hold is None:
                out.insert(0, ("hold", ENDING))
            codes = {c for c, _ in out}
            if self._setup_problem is not None and "link" not in codes:
                out.append(self._setup_problem)
            if self.test is not None and self.test.end is not None:
                out.append(("finishing", "목표에 도달해 시험을 마치는 중입니다."))
            elif self._closing:
                out.append(("finishing", "시험을 끝내고 저장하는 중입니다."))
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

    def begin_closing(self) -> None:
        """시험을 끝내기 시작했다. end_closing까지 켜기를 받지 않고, 저절로 켜지면 끈다.

        이 바로 뒤에 끄기를 보낸다. 그래서 앞서 받은 켜기는 그 끄기가 앞지른다.
        """
        self._closing.append(True)

    def end_closing(self) -> None:
        """시험이 저장되었거나, 저장하지 못해 시험이 이어진다."""
        self._closing.pop()
        self._changed()

    def end_test(self, run: TestRun) -> None:
        """이 시험이 끝나 저장되었다."""
        with self._lock:
            if self.test is not run:
                return
            self.test = None
            if self.core.phase is not Phase.ON:
                self._ended, self._ended_saved = run, True
                if self.core.stop_fail and not run.unconfirmed:
                    run.unconfirmed, self._ended_saved = True, False
        self._changed()
