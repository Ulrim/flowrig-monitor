"""Zigbee2MQTT + 동글 + 차단기 + 펌프를 흉내 내는 가짜.

모의 모드에서는 프로그램 안에서 바로 이어 쓰고(LocalTransport), 시험에서는 진짜 mosquitto에
붙여 쓴다(tests/pump_helpers.py의 FakeZ2M). 그래서 프로그램 쪽 코드는 실제와 같은 길을 탄다.

Zigbee2MQTT에서 읽은 대로 흉내 낸다: 한 차단기로 가는 명령은 하나씩 차례로 처리하고,
/set·/get에는 응답 토픽이 없으며, optimistic을 끄지 않으면 확인 없이 상태를 먼저 알린다.
"""

from __future__ import annotations

import copy
import heapq
import itertools
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from flowrig.pump.transport import Still

log = logging.getLogger(__name__)

SIM_IEEE = "0x00124b0000000001"
RUN_W, DRY_W, STANDBY_W = 380.0, 160.0, 5.0
MAINS_V = 221.0
Emit = Callable[[str, str, bool], None]  # (토픽, 내용, retain)


def _feature(name: str, kind: str, access: int = 1, **extra: Any) -> dict[str, Any]:
    return {"name": name, "property": name, "type": kind, "access": access, **extra}


def breaker_definition(properties: tuple[str, ...] = ("state",), memory: bool = True) -> dict:
    switch = {
        "type": "switch",
        "features": [
            _feature(p, "binary", 7, value_on="ON", value_off="OFF", value_toggle="TOGGLE")
            for p in properties
        ],
    }
    exposes: list[dict[str, Any]] = [
        switch,
        *(_feature(n, "numeric") for n in ("power", "current", "voltage", "energy")),
    ]
    if memory:
        exposes.append(_feature("power_outage_memory", "enum", 7, values=["on", "off", "restore"]))
    return {
        "model": "TS011F_din_smart_relay_polling",
        "vendor": "Tuya",
        "description": "Din smart relay (with power monitoring via polling)",
        "exposes": exposes,
        "options": [_feature("measurement_poll_interval", "numeric", 2)],
    }


def make_device(ieee: str = SIM_IEEE, name: str | None = None, **over: Any) -> dict[str, Any]:
    return {
        "ieee_address": ieee,
        "type": "Router",
        "supported": True,
        "friendly_name": name or ieee,
        "disabled": False,
        "definition": breaker_definition(),
        "model_id": "TS011F",
        "manufacturer": "_TZ3000_qeuvnohg",
        "interview_completed": True,
        "interview_state": "SUCCESSFUL",
        "power_source": "Mains (single phase)",
        **over,
    }


@dataclass
class Faults:
    """고장 흉내. 실행 중에 바꿔도 된다."""

    unreachable: bool = False
    ignore_commands: bool = False
    keeps_running: bool = False
    dry_run: bool = False
    standby: bool = False
    delay_s: float = 0.2
    firmware: str = "none"  # standard | tuya | none, seconds(초 단위, 뒤집지 않음)
    no_get_answer: bool = False  # 명령은 듣지만 물음에는 답하지 않는다
    no_power: bool = False  # 전력을 알리지 않는다
    memory_stuck: str | None = None  # 전원 복귀 동작을 바꿔도 이 값으로 남는다
    silent_toggle: bool = False  # 손으로 바꾼 것을 스스로 알리지 않는다
    off_keeps_timer: bool = False  # 끄기를 받아도 걸려 있던 타이머를 지우지 않는다


@dataclass
class _Breaker:
    relay: bool = False
    changed_at: float = -1e9
    level_then: float = 0.0  # 바뀌던 때의 물 흐름 비율
    memory: str = "restore"
    timer: int = 0  # 타이머가 새로 걸릴 때마다 오른다(옛 것을 무효로 만든다)
    energy_kwh: float = 12.3


@dataclass
class FakeZigbee:
    base: str = "zigbee2mqtt"
    clock: Callable[[], float] = time.monotonic
    faults: Faults = field(default_factory=Faults)
    devices: list[dict[str, Any]] = field(default_factory=list)
    joins: list[dict[str, Any]] = field(default_factory=lambda: [make_device()])
    join_after_s: float = 2.0
    interview_s: float = 1.0
    poll_interval_s: float | None = None  # 전력을 재는 간격. None이면 옵션을 따른다(기본 60초)
    flow_tau_s: float = 1.2  # 펌프를 켜고 끌 때 물이 따라오는 빠르기(1차 지연)
    command_timeout_s: float = 10.0  # 대답 없는 장치에 보낸 명령 하나가 통신을 붙잡는 시간
    time_scale: float = 1.0  # 타이머 시간 줄이기(시험용)
    safe_defaults: bool = True  # 설치 스크립트가 만든 설정으로 떠 있는가

    def __post_init__(self) -> None:
        self.breaker = _Breaker()
        self._emit: Emit | None = None
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._heap: list[tuple[float, int, Callable[[], None]]] = []
        self._count = itertools.count()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._queue: deque[Callable[[], None]] = deque()  # 차단기로 갈 명령(하나씩 차례로)
        self._radio_free_at = 0.0
        self._permit_until = 0.0
        self._poll_at = 0.0
        self.set_log: list[tuple[float, dict[str, Any]]] = []  # 차단기로 온 명령(시험에서 본다)
        self.relay_log: list[tuple[float, bool]] = []
        off = {"optimistic": False, "retain": False} if self.safe_defaults else {}
        self.config: dict[str, Any] = {
            "advanced": {
                "cache_state": not self.safe_defaults,
                "cache_state_persistent": not self.safe_defaults,
                "cache_state_send_on_startup": not self.safe_defaults,
            },
            "device_options": off,
            "devices": {d["ieee_address"]: {} for d in self.devices},
        }

    # --- 물과 전력 ----------------------------------------------------------------

    def _spinning(self) -> bool:
        return self.breaker.relay or self.faults.keeps_running

    def level(self, now: float | None = None) -> float:
        """물 흐름 비율(0~1). 켜고 끄면 몇 초에 걸쳐 따라온다."""
        now = self.clock() if now is None else now
        with self._lock:
            goal = 1.0 if self.breaker.relay else 0.0
            if self.faults.keeps_running and self.breaker.changed_at > -1e8:
                goal = 1.0
            if self.faults.dry_run or self.faults.standby:
                goal = 0.0
            dt = max(0.0, now - self.breaker.changed_at)
            share = 2.718281828 ** (-dt / self.flow_tau_s) if dt < 60 else 0.0
            return goal + (self.breaker.level_then - goal) * share

    def power_w(self) -> float:
        if not self._spinning():
            return 0.0
        if self.faults.standby:
            return STANDBY_W
        return DRY_W if self.faults.dry_run else RUN_W

    def set_relay(self, on: bool) -> bool:
        with self._lock:
            if on == self.breaker.relay:
                return False
            level = self.level()
            self.breaker.relay, self.breaker.changed_at = on, self.clock()
            self.breaker.level_then = level
            self.relay_log.append((self.clock(), on))
            return True

    def set_fault(self, **changes: Any) -> None:
        with self._lock:
            level = self.level()
            for key, value in changes.items():
                if key not in Faults.__dataclass_fields__:
                    raise ValueError(key)
                setattr(self.faults, key, value)
            if self.breaker.changed_at > -1e8:
                self.breaker.level_then, self.breaker.changed_at = level, self.clock()

    def toggle(self, on: bool | None = None) -> bool:
        """사람이 차단기 손잡이를 움직였다. 새 상태를 돌려준다."""
        with self._lock:
            on = (not self.breaker.relay) if on is None else on
            changed = self.set_relay(on)
            self.breaker.timer += 1
        if changed and not self.faults.silent_toggle:
            self._report_state()
        return on

    def power_cut(self, back_after_s: float = 1.0) -> None:
        """차단기로 들어오는 전기가 나갔다 들어왔다."""
        was = self.breaker.relay
        self.set_relay(False)

        def back() -> None:
            self.set_relay({"on": True, "off": False}.get(self.breaker.memory, was))
            paired = self._paired()
            if paired is not None:
                self._event("device_announce", paired)

        self._later(back_after_s, back)

    # --- 돌리기 -------------------------------------------------------------------

    def start(self, emit: Emit) -> None:
        self._emit = emit
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="flowrig-sim-breaker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
        self._thread = None

    def announce(self) -> None:
        """막 이어진 쪽에 지금 상황(retained로 남아 있는 것)을 알린다."""
        self._publish("bridge/state", {"state": "online"}, retain=True)
        self._publish_info()
        self._publish_devices()

    def _later(self, delay: float, fn: Callable[[], None]) -> None:
        with self._cond:
            heapq.heappush(self._heap, (self.clock() + delay, next(self._count), fn))
            self._cond.notify_all()

    def _run(self) -> None:
        self._poll_at = self.clock() + self._poll_interval()
        while True:
            with self._cond:
                if self._stopping:
                    return
                now = self.clock()
                due = None
                if self._queue and self._radio_free_at <= now:
                    work = self._queue.popleft()
                    if self.faults.unreachable:  # 대답을 기다리다 포기한다
                        self._radio_free_at = now + self.command_timeout_s
                    else:
                        self._radio_free_at = now + self.faults.delay_s
                        self._later(self.faults.delay_s, work)
                    continue
                if self._heap and self._heap[0][0] <= now:
                    due = heapq.heappop(self._heap)[2]
                elif self._poll_at <= now:
                    self._poll_at = now + self._poll_interval()
                    due = self._report_power
                if due is None:
                    until = min(self._poll_at, self._heap[0][0] if self._heap else 1e18)
                    if self._queue:
                        until = min(until, self._radio_free_at)
                    self._cond.wait(max(0.001, min(0.5, until - now)))
                    continue
            try:
                due()
            except Exception:
                log.exception("모의 차단기 오류")

    # --- 내보내기 ------------------------------------------------------------------

    def _publish(self, topic: str, data: Any, retain: bool = False) -> None:
        if self._emit is not None:
            text = data if isinstance(data, str) else json.dumps(data)
            self._emit(f"{self.base}/{topic}", text, retain)

    def _paired(self) -> dict[str, Any] | None:
        return self.devices[0] if self.devices else None

    def _publish_info(self) -> None:
        self._publish(
            "bridge/info",
            {
                "version": "2.14.4",
                "coordinator": {"type": "zStack3x0", "ieee_address": "0x00124b00000000ff"},
                "permit_join": self.clock() < self._permit_until,
                "restart_required": False,
                "config": copy.deepcopy(self.config),
            },
            retain=True,
        )

    def _publish_devices(self) -> None:
        self._publish("bridge/devices", self.devices, retain=True)

    def _event(self, kind: str, device: dict[str, Any], **extra: Any) -> None:
        data = {"friendly_name": device["friendly_name"], "ieee_address": device["ieee_address"]}
        self._publish("bridge/event", {"type": kind, "data": {**data, **extra}})

    def _options(self) -> dict[str, Any]:
        device = self._paired()
        own = self.config["devices"].get(device["ieee_address"], {}) if device else {}
        return {**self.config["device_options"], **own}

    def _device_message(self, data: dict[str, Any]) -> None:
        device = self._paired()
        if device is None or self.faults.unreachable:
            return
        if self.config["advanced"]["cache_state"]:
            cached = {"state": "ON" if self.breaker.relay else "OFF"}
            data = {**cached, **data}
        self._publish(device["friendly_name"], data, retain=bool(self._options().get("retain")))

    def _report_state(self) -> None:
        self._device_message({"state": "ON" if self.breaker.relay else "OFF"})

    def _report_power(self) -> None:
        if self.faults.no_power:
            return
        watts = self.power_w()
        self._device_message(
            {
                "power": round(watts, 1),
                "current": round(watts / MAINS_V * 1.1, 3),
                "voltage": MAINS_V,
                "energy": self.breaker.energy_kwh,
            }
        )

    def _poll_interval(self) -> float:
        if self.poll_interval_s is not None:
            return self.poll_interval_s
        return float(self._options().get("measurement_poll_interval") or 60)

    # --- 받기 ---------------------------------------------------------------------

    def handle(self, topic: str, payload: str) -> None:
        """프로그램이 보낸 메시지 하나."""
        if not topic.startswith(self.base + "/"):
            return
        rest = topic[len(self.base) + 1 :]
        try:
            data = json.loads(payload) if payload else {}
        except ValueError:
            return
        if rest.startswith("bridge/request/"):
            self._later(0.0, lambda: self._request(rest[len("bridge/request/") :], data))
            return
        name, _, verb = rest.rpartition("/")
        with self._lock:
            device = self._paired()
            if device is None or name not in (device["friendly_name"], device["ieee_address"]):
                return
            now = self.clock()
            if verb == "set":
                self.set_log.append((now, data))
            work = {"set": self._set, "get": self._get}.get(verb)
            if work is not None:
                self._queue.append(lambda: work(data))
                self._cond.notify_all()

    def _set(self, data: dict[str, Any]) -> None:
        f = self.faults
        if f.unreachable:
            return
        if "read" in data:
            self._report_power()
            return
        if "command" in data:
            self._timed_off(data["command"])
            return
        for key in ("power_outage_memory", "power_on_behavior"):
            if key in data:
                self.breaker.memory = f.memory_stuck or str(data[key])
        state = str(data.get("state", "")).upper()
        if state not in ("ON", "OFF"):
            return
        if self._options().get("optimistic", True):
            self._device_message({"state": state})  # 확인하지 않고 됐다고 알린다
        if f.ignore_commands:
            return
        if state == "ON" or not f.off_keeps_timer:
            self.breaker.timer += 1  # 켜기·끄기는 걸려 있던 타이머를 지운다
        if self.set_relay(state == "ON") and not f.no_get_answer:
            self._report_state()

    def _get(self, data: dict[str, Any]) -> None:
        if self.faults.unreachable or self.faults.no_get_answer:
            return
        if "state" in data:
            self._report_state()
        for key in ("power_outage_memory", "power_on_behavior"):
            if key in data:
                self._device_message({key: self.faults.memory_stuck or self.breaker.memory})

    def _timed_off(self, command: dict[str, Any]) -> None:
        """onWithTimedOff. 표준 펌웨어와 Tuya 펌웨어의 동작이 다르다."""
        kind = self.faults.firmware
        raw = int(command.get("payload", {}).get("ontime", 0))
        only_when_on = bool(command.get("payload", {}).get("ctrlbits", 0) & 1)
        if kind == "none" or command.get("command") != "onWithTimedOff":
            return
        if kind != "tuya" and only_when_on and not self.breaker.relay:
            return
        self.breaker.timer += 1
        mine = self.breaker.timer

        def expire() -> None:
            if self.breaker.timer != mine:
                return
            # 표준: 꺼진다. Tuya: 뒤집힌다(꺼져 있었으면 켜진다)
            on = (not self.breaker.relay) if kind == "tuya" else False
            if self.set_relay(on):
                self._report_state()

        self._later(raw * (0.1 if kind == "standard" else 1.0) * self.time_scale, expire)

    def _request(self, name: str, data: Any) -> None:
        data = data if isinstance(data, dict) else {}
        try:
            result = self._do_request(name, data)
            reply: dict[str, Any] = {"data": result, "status": "ok"}
        except ValueError as exc:
            reply = {"data": {}, "status": "error", "error": str(exc)}
        if "transaction" in data:
            reply["transaction"] = data["transaction"]
        self._publish(f"bridge/response/{name}", reply)

    def _find(self, key: Any) -> dict[str, Any]:
        for d in self.devices:
            if key in (d["ieee_address"], d["friendly_name"]):
                return d
        raise ValueError(f"Device '{key}' does not exist")

    def _do_request(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        if name == "permit_join":
            seconds = float(data.get("time", 0))
            self._permit_until = self.clock() + seconds
            self._publish_info()
            if seconds > 0:
                for i, device in enumerate(copy.deepcopy(self.joins)):
                    self._later(self.join_after_s * (1 + 0.1 * i), lambda d=device: self._join(d))
            return {"time": seconds}
        if name == "device/rename":
            device = self._find(data.get("from"))
            to = data.get("to")
            if any(d["friendly_name"] == to and d is not device for d in self.devices):
                raise ValueError(f"friendly_name '{to}' is already in use")
            device["friendly_name"] = to
            self._publish_devices()
            return {"from": data.get("from"), "to": to}
        if name == "device/options":
            device = self._find(data.get("id"))
            self.config["devices"].setdefault(device["ieee_address"], {}).update(data["options"])
            with self._cond:
                self._poll_at = min(self._poll_at, self.clock() + self._poll_interval())
            self._publish_info()
            return {"id": data.get("id"), "to": data["options"], "restart_required": False}
        if name == "options":
            for key, value in (data.get("options") or {}).items():
                self.config.setdefault(key, {}).update(value)
            self._publish_info()
            return {"restart_required": False}
        if name == "device/remove":
            device = self._find(data.get("id"))
            if self.faults.unreachable and not data.get("force"):
                raise ValueError(f"Failed to remove device '{data.get('id')}' (timeout)")
            self.devices.remove(device)
            self.config["devices"].pop(device["ieee_address"], None)
            self._event("device_leave", device)
            self._publish(device["friendly_name"], "", retain=True)
            self._publish_devices()
            return {"id": data.get("id")}
        if name == "health_check":
            return {"healthy": True}
        raise ValueError(f"unknown request {name}")

    def _join(self, device: dict[str, Any]) -> None:
        if self.clock() >= self._permit_until:
            return
        if any(d["ieee_address"] == device["ieee_address"] for d in self.devices):
            return
        final = dict(device)
        device["interview_completed"] = False
        self.devices.append(device)
        self.config["devices"].setdefault(device["ieee_address"], {})
        self._event("device_joined", device)
        self._publish_devices()
        self._event("device_interview", device, status="started")

        def interviewed() -> None:
            device["interview_completed"] = final["interview_completed"]
            ok = final["interview_completed"]
            self._publish_devices()
            self._event("device_interview", device, status="successful" if ok else "failed")
            self._event("device_announce", device)

        self._later(self.interview_s, interviewed)


class LocalTransport:
    """모의 모드의 통신로: 중계 없이 가짜에 바로 잇는다."""

    def __init__(self, fake: FakeZigbee) -> None:
        self.fake = fake
        self._up = False

    def start(
        self,
        on_up: Callable[[], None],
        on_down: Callable[[], None],
        on_message: Callable[[str, bytes, bool], None],
    ) -> None:
        self._on_down = on_down

        def emit(topic: str, text: str, retain: bool) -> None:
            # 이미 붙어 있는 쪽에는 retain 표시 없이 간다(실제 중계와 같다)
            on_message(topic, text.encode("utf-8"), False)

        self.fake.start(emit)

        def connect() -> None:
            self._up = True
            on_up()
            self.fake.announce()

        self.fake._later(0.0, connect)

    def alive(self) -> bool:
        return self._up

    def publish(self, topic: str, payload: str, qos: int = 0, still: Still | None = None) -> bool:
        if not self._up:
            return False
        if still is None or still():
            self.fake.handle(topic, payload)
        return True

    def send_once(self, topic: str, payload: str) -> bool:
        return self.publish(topic, payload, 1)

    def close(self, last: tuple[str, str] | None = None) -> bool:
        ok = last is None or self.publish(*last, qos=1)
        self._up = False
        self.fake.stop()
        return ok
