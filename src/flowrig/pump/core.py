"""펌프 차단기의 상태 기계.

스레드·통신·저장을 모르는 순수한 계산이다. 지금 시각(멈추지 않는 시계)과 들어온 소식을 받아
내보낼 명령(Action) 목록을 돌려준다. 부르는 쪽(controller)이 짧은 잠금 하나로 감싸고,
돌려받은 명령을 그 잠금 안에서 순서대로 내보낸다.

판정 규칙(위험 분석의 H01·H03·H11·H13):
- 켜짐 확인 = 켜라고 보낸 뒤에 받은 ON 보고.
- 꺼짐 확인 = 끄라고 보낸 뒤에 물은 두 번의 대답이 모두 OFF이고, 2초 이상 떨어져 있고,
  그 사이에 ON이 없었다. 명령 전에 물어 둔 것의 늦은 대답은 치지 않는다.
- 시작할 때와 통신이 끊겼다 이어진 뒤에는 '모름'이다. 끄라고 보내고 확인될 때까지 켤 수 없다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# 까닭 코드 → 화면·기록에 쓰는 글
CAUSE_TEXT = {
    "user": "화면 조작",
    "test_start": "시험 시작",
    "test_end": "시험 종료",
    "test_start_failed": "시험을 시작하지 못함",
    "target_duration": "목표 시간 도달",
    "target_volume": "목표 유량 도달",
    "pressure": "전단 압력 높음",
    "temperature": "수온 높음",
    "dp": "차압 높음",
    "no_flow": "물이 흐르지 않음",
    "pressure_sensor": "전단 압력 센서 이상",
    "flow_sensor": "유량 센서 이상",
    "temp_sensor": "수온 센서 이상",
    "flow_uncountable": "유량을 셀 수 없음",
    "samples_stale": "측정값 멈춤",
    "link_lost": "통신 끊김",
    "unreachable": "통신 끊김(차단기가 대답하지 않음)",
    "breaker_power": "차단기 전원이 나갔다 들어옴",
    "supervisor": "감시 기능 멈춤",
    "evaluate_error": "감시 기능 오류",
    "local": "차단기에서 직접",
    "local_on": "차단기에서 직접 켬",
    "unexpected_on": "누르지 않았는데 켜짐",
    "still_running": "꺼진 뒤에도 펌프가 돎",
    "on_failed": "켜짐이 확인되지 않음",
    "program_start": "프로그램 시작",
    "program_stop": "프로그램 종료",
    "system": "장치 다시 시작·끄기·설정 되살리기",
    "check": "켜고 끄기 확인",
    "timer_check": "차단기 자체 타이머 확인",
    "unpair": "차단기 연결 끊기",
}
# 이 까닭으로 멈추면 사람이 '확인'을 누르기 전에는 다시 켤 수 없다
AUTO_STOP_CAUSES = frozenset(
    {
        "pressure",
        "temperature",
        "dp",
        "no_flow",
        "pressure_sensor",
        "flow_sensor",
        "temp_sensor",
        "flow_uncountable",
        "samples_stale",
        "link_lost",
        "unreachable",
        "breaker_power",
        "supervisor",
        "evaluate_error",
    }
)


class Phase(Enum):
    OFF = "off"  # 꺼짐이 확인됨
    TURNING_ON = "turning_on"
    ON = "on"  # 켜짐이 확인됨
    TURNING_OFF = "turning_off"  # 끄라고 보냈고 아직 확인되지 않음(모름도 여기에 든다)


@dataclass(frozen=True)
class Timing:
    """시간 상수(초). 시험에서는 줄여서 쓴다."""

    loop_s: float = 0.5  # 감시 주기
    get_after_s: float = 0.5  # 명령을 보낸 뒤 상태를 묻기까지
    get_timeout_s: float = 11.0  # 물은 것의 대답을 포기하는 시간(Zigbee 쪽 제한이 10초)
    off_confirm_gap_s: float = 2.0  # 꺼짐 확인 두 번 사이
    off_retry_s: tuple[float, ...] = (3.0, 6.0, 9.0)  # 끄기를 다시 보내는 때
    off_retry_every_s: float = 10.0  # 그 뒤로는 끝없이 이 간격
    stop_fail_s: float = 10.0  # 이 안에 꺼짐이 확인되지 않으면 '꺼지지 않음' 경보
    on_confirm_s: float = 10.0
    on_request_max_age_s: float = 2.0  # 이보다 오래 기다린 켜기 요청은 버린다
    poll_s: float = 10.0
    unreachable_s: float = 35.0  # 상태 보고가 이만큼 없으면 연락 끊김
    answer_fresh_s: float = 15.0  # 켜려면 이 안에 대답이 있었어야 한다
    power_fresh_s: float = 30.0
    local_on_guard_s: float = 10.0  # 꺼짐 확인 뒤 이 안에 켜지면 사람이 켠 것으로 보지 않는다
    power_check_s: tuple[float, ...] = (5.0, 8.0)  # 꺼진 뒤 전력을 다시 재는 때
    flow_check_s: float = 30.0  # 꺼진 뒤에도 이만큼 물이 흐르면 꺼지지 않은 것이다
    flow_evidence_s: float = 10.0  # 모르는 상태에서 물이 이만큼 이어 흐르면 도는 것으로 본다
    quiet_unreachable_s: float = 90.0  # 켠 적이 없는데 연락이 안 될 때 경보까지
    stale_min_s: float = 5.0
    heartbeat_s: float = 5.0
    deadman_s: float = 120.0
    deadman_renew_s: float = 30.0
    stop_wait_s: float = 10.0  # 끝내기 전에 꺼짐 확인을 기다리는 시간
    finish_unconfirmed_s: float = 30.0  # 목표에 닿았는데 꺼짐이 확인되지 않을 때 시험을 닫는 때
    persist_s: float = 10.0  # 펌프 가동 시간을 저장하는 간격
    verify_retry_s: float = 30.0
    memory_timeout_s: float = 12.0
    # 타이머 확인에서 건 타이머가 차단기 안에서 틀림없이 끝났다고 볼 때까지. 가장 길게 가는 것은
    # 20단위(1초 단위면 20초)와 100단위(0.1초 단위로 확인된 뒤에만, 어긋나도 30초)다
    timer_hold_s: float = 35.0
    timer_poll_s: float = 1.0  # 그동안 상태를 묻는 간격(스스로 알리지 않는 차단기도 바로 끄게)
    lock_dead_s: float = 10.0  # 상태 잠금을 이만큼 얻지 못하면 프로그램을 끝내고 새로 시작한다

    def scaled(self, k: float) -> Timing:
        """모든 시간을 k배 한 것(시험용). 감시 주기도 함께 줄인다.

        lock_dead_s는 그대로 둔다: 바쁜 컴퓨터에서 시험이 스스로 끝나 버리지 않게.
        """
        values: dict[str, Any] = {"lock_dead_s": self.lock_dead_s}
        for name in self.__dataclass_fields__.keys() - values.keys():
            v = getattr(self, name)
            values[name] = tuple(x * k for x in v) if isinstance(v, tuple) else v * k
        return Timing(**values)


@dataclass(frozen=True)
class Action:
    """내보낼 명령: on | off | get | read_power | timer(raw)."""

    kind: str
    raw: int = 0


@dataclass
class Stop:
    """마지막으로 멈춘 까닭."""

    cause: str
    at: float
    value: float | None = None
    threshold: float | None = None
    auto: bool = False  # 자동 정지(확인을 눌러야 다시 켤 수 있다)

    @property
    def text(self) -> str:
        return CAUSE_TEXT.get(self.cause, self.cause)


@dataclass
class PumpCore:
    timing: Timing
    started: float  # 프로그램을 시작한 때
    min_off_s: float = 30.0
    running_w: float = 30.0
    has_power: bool = False  # 전력을 알려 주는 차단기인가

    phase: Phase = Phase.TURNING_OFF
    generation: int = 0  # 켜기·끄기를 할 때마다 오른다. 기다리던 쪽이 '그사이 바뀌었나'를 안다
    hold: str | None = None  # 켜기를 받지 않는 까닭(장치 다시 시작 중 등)
    strict: bool = False  # 저절로 켜지면 무조건 끈다(차단기 타이머 확인 중)
    timer_until: float | None = None  # 타이머 확인에서 건 타이머가 이때까지는 남아 있을 수 있다
    poll_override_s: float | None = None
    local_cause: str = "local"  # 끄라고 하지 않았는데 꺼졌을 때 적을 까닭
    deadman_unit_s: float | None = None  # 차단기 자체 타이머 단위. None이면 쓰지 않는다

    broker_up: bool = False
    bridge_up: bool = False

    relay: str | None = None  # 마지막 보고
    relay_at: float | None = None
    answered_at: float | None = None  # 물은 것에 대답한 때
    on_cause: str | None = None
    on_at: float | None = None
    off_at: float | None = None  # 마지막으로 꺼짐이 확인된 때(다시 켤 때까지의 시간 계산)
    ever_on: bool = False  # 이번 실행에서 켜진 것을 본 적이 있다

    power_w: float | None = None
    power_at: float | None = None
    current_a: float | None = None
    voltage_v: float | None = None
    energy_kwh: float | None = None

    latched: Stop | None = None  # 확인을 기다리는 자동 정지
    last_stop: Stop | None = None
    maybe_on: bool = False  # 끄는 중일 때: 실제로 돌고 있을 수 있는가
    stop_fail: bool = False
    still_running: str | None = None  # 꺼졌다고 알리는데 도는 증거: power | flow
    events: list[tuple[str, str]] = field(default_factory=list)  # (종류, 까닭)

    off_since: float = 0.0
    _off_confirmed: float = 0.0
    _burst_at: float = 0.0  # (다시) 이어진 뒤 끄기를 처음 보낸 때
    _off_cause: str = "program_start"
    _next_off: float = 0.0
    _off_tries: int = 0
    _first_off_at: float | None = None  # 첫 번째 꺼짐 대답
    _saw_on: bool = False  # 끄는 중에 ON 보고를 받았다
    on_sent_at: float = 0.0  # 켜라고 보낸 때
    _get_at: float | None = None  # 대답을 기다리는 물음
    _get_stale: bool = False  # 그 물음은 마지막 명령보다 먼저 보낸 것이다
    _next_get: float = 0.0
    _flow_since: float | None = None  # 물이 이어서 흐르기 시작한 때
    _flow_check: bool = False  # 꺼진 뒤 물이 멈추는지 보는 중
    _power_checks: list[float] = field(default_factory=list)
    _off_power_hits: int = 0
    _next_renew: float | None = None

    def __post_init__(self) -> None:
        self.off_since = self.started
        self._next_off = self.started
        self._next_get = self.started

    # --- 보기 -------------------------------------------------------------------

    @property
    def link_ok(self) -> bool:
        return self.broker_up and self.bridge_up

    @property
    def confirmed_off(self) -> bool:
        return self.phase is Phase.OFF

    @property
    def confirmed_on(self) -> bool:
        return self.phase is Phase.ON

    def state(self, now: float) -> str:
        """화면에 보일 상태: off | on | turning_on | turning_off | unknown."""
        if self.phase is Phase.TURNING_OFF:
            quick = now - self.off_since < self.timing.stop_fail_s
            return "turning_off" if self.maybe_on and quick and not self.stop_fail else "unknown"
        return self.phase.value

    def power_fresh(self, now: float) -> bool:
        return self.power_at is not None and now - self.power_at <= self.timing.power_fresh_s

    def activity(self, now: float) -> str:
        """펌프가 실제로 도는가: off | running | standby | unknown."""
        if self.phase is Phase.OFF:
            return "off"
        if self.phase is not Phase.ON or not self.power_fresh(now) or self.power_at < self.on_at:
            return "unknown"  # 켜기 전에 잰 전력은 쓰지 않는다
        return "running" if (self.power_w or 0.0) >= self.running_w else "standby"

    def off_for(self, now: float) -> float:
        """꺼짐이 확인된 뒤 지난 시간."""
        return now - self._off_confirmed if self.phase is Phase.OFF else 0.0

    def min_off_left(self, now: float) -> float:
        since = self.started if self.off_at is None else max(self.off_at, self.started)
        return max(0.0, self.min_off_s - (now - since))

    def timer_left(self, now: float) -> float:
        """타이머 확인에서 건 타이머가 아직 차단기에 남아 있을 수 있는 시간."""
        return 0.0 if self.timer_until is None else max(0.0, self.timer_until - now)

    def silent_s(self, now: float) -> float | None:
        return None if self.relay_at is None else now - self.relay_at

    def quiet_unreachable(self, now: float) -> bool:
        """꺼져 있던(또는 켠 적 없는) 차단기와 오래 연락이 되지 않는다."""
        return (
            self.phase is Phase.TURNING_OFF
            and not self.stop_fail
            and now - self.off_since >= self.timing.quiet_unreachable_s
        )

    def answers_on(self) -> bool:
        """끄라고 한 뒤에도 켜져 있다고 알려 오는가(대답이 없는 것과 구분한다)."""
        return self._saw_on or self.still_running is not None

    def on_blockers(self, now: float) -> list[tuple[str, str]]:
        """지금 켤 수 없는 까닭들."""
        out: list[tuple[str, str]] = []
        if self.hold is not None:
            out.append(("hold", self.hold))
        if self.latched is not None:
            # 꺼짐이 확인되기 전에는 멈췄다고 말하지 않는다
            what = "멈췄습니다" if self.phase is Phase.OFF else "끄는 중입니다"
            subject = "펌프가" if self.phase is Phase.OFF else "펌프를"
            out.append(
                (
                    "need_ack",
                    f"{subject} 자동으로 {what}({self.latched.text}). "
                    "까닭을 살펴본 뒤 '확인'을 먼저 누르세요.",
                )
            )
        if not self.broker_up:
            out.append(("link", "펌프 통신 프로그램이 응답하지 않습니다. 잠시 뒤 다시 보세요."))
        elif not self.bridge_up:
            out.append(
                (
                    "link",
                    "차단기 통신이 준비되지 않았습니다. Zigbee 동글이 꽂혀 있는지 확인하세요.",
                )
            )
        elif self.answered_at is None or now - self.answered_at > self.timing.answer_fresh_s:
            out.append(
                (
                    "no_answer",
                    "차단기가 대답하지 않습니다. 차단기에 전기가 들어오는지 확인하세요.",
                )
            )
        if self.phase is Phase.TURNING_OFF:
            out.append(("not_off", "펌프가 꺼진 것이 아직 확인되지 않았습니다."))
        elif self.phase is Phase.TURNING_ON:
            out.append(("busy", "펌프를 켜는 중입니다."))
        if not self.strict and (wait := self.timer_left(now)) > 0:
            # 남은 타이머가 끝나며 펌프를 거꾸로 켜거나 끌 수 있다(확인하는 동안은 확인이 맡는다)
            out.append(
                (
                    "timer_wait",
                    "차단기 자체 타이머 확인에서 건 타이머가 끝나기를 기다립니다. "
                    f"{max(1, round(wait))}초 뒤에 켤 수 있습니다.",
                )
            )
        left = self.min_off_left(now)
        if self.phase is Phase.OFF and left > 0:
            out.append(
                ("min_off", f"펌프 보호를 위해 {max(1, round(left))}초 뒤에 다시 켤 수 있습니다.")
            )
        return out

    # --- 명령 -------------------------------------------------------------------

    def request_off(
        self,
        now: float,
        cause: str,
        value: float | None = None,
        threshold: float | None = None,
    ) -> list[Action]:
        """끈다. 언제나 받아들이고, 무엇을 하던 중이든 앞지른다."""
        self.generation += 1
        auto = cause in AUTO_STOP_CAUSES
        stop = Stop(cause, now, value, threshold, auto)
        if self.phase is Phase.OFF:
            # 이미 꺼진 것이 확인되어 있다. 그래도 한 번 더 보내고 물어본다
            self._ask_soon(now)
            return [Action("off")]
        was_active = self.phase in (Phase.ON, Phase.TURNING_ON)
        if auto and self.latched is None:
            self.latched = stop
        if was_active:
            self.last_stop = stop
            self._enter_turning_off(now, cause, maybe_on=True)
            self.events.append(("stop", cause))
        elif auto and self.last_stop is not None and not self.last_stop.auto:
            self.last_stop = stop
        return self._send_off(now)

    def begin_on(self, now: float, cause: str) -> list[Action]:
        """켠다. on_blockers()가 빈 것을 확인한 뒤에만 부른다."""
        if self.phase is not Phase.OFF:
            raise RuntimeError(f"켤 수 없는 상태: {self.phase}")
        self.generation += 1
        self.phase = Phase.TURNING_ON
        self.on_cause = cause
        self.on_sent_at = now
        self._get_stale = self._get_at is not None
        self._next_get = now + self.timing.get_after_s
        self._flow_check = False
        self._power_checks = []
        return [Action("on")]

    def ack(self) -> bool:
        """자동 정지를 확인했다. 켜지는 않는다."""
        if self.latched is None:
            return False
        self.latched = None
        return True

    # --- 안쪽 동작 ---------------------------------------------------------------

    def _enter_turning_off(self, now: float, cause: str, maybe_on: bool) -> None:
        self.phase = Phase.TURNING_OFF
        self.maybe_on = maybe_on
        self.stop_fail = False
        self.still_running = None
        self.off_since = now
        self._off_cause = cause
        self._off_tries = 0
        self._first_off_at = None
        self._saw_on = False
        self._next_renew = None
        self._power_checks = []
        self._flow_check = False
        self._off_power_hits = 0
        self._next_off = now

    def _send_off(self, now: float) -> list[Action]:
        """끄기를 보내고 다음에 다시 보낼 때를 정한다."""
        if not self.broker_up:
            # 보낼 길이 없다. 이어지면 on_link가 곧바로 보낸다
            self._next_off = now + 1.0
            return []
        if self._off_tries == 0:
            self._burst_at = now
        since = now - self._burst_at
        self._next_off = next(
            (self._burst_at + r for r in self.timing.off_retry_s if r > since * 1.01),
            now + self.timing.off_retry_every_s * (2 if self._long_silent(now) else 1),
        )
        self._off_tries += 1
        if self._off_tries == 1:
            self._get_stale = self._get_at is not None
            self._ask_soon(now)
        return [Action("off")]

    def _long_silent(self, now: float) -> bool:
        """끄기를 보내기 시작한 뒤로 오래 대답이 없다.

        대답 없는 차단기에 보낸 명령은 하나마다 10초쯤 통신을 붙잡는다. 이때는 끄기와 묻기를
        번갈아 천천히 보내, 다시 이어졌을 때 밀린 명령에 막히지 않게 한다.
        """
        last = max(self._burst_at, self.relay_at or self._burst_at)
        return now - last > self.timing.unreachable_s

    def _ask_soon(self, now: float) -> None:
        self._next_get = min(self._next_get, now + self.timing.get_after_s)

    def _reset_reads(self, now: float) -> None:
        self._get_at = None
        self._get_stale = False
        self._first_off_at = None
        self._next_get = now + self.timing.get_after_s

    def _confirm_on(self, now: float) -> None:
        self.phase = Phase.ON
        self.on_at = now
        self.ever_on = True
        self.last_stop = None
        self._next_get = now + self._poll(now)
        self._next_renew = now
        self.events.append(("on", self.on_cause or "user"))

    def _confirm_off(self, now: float) -> None:
        was_on = self.maybe_on or self._saw_on
        late = self.stop_fail or now - self.off_since >= self.timing.stop_fail_s
        if self._off_cause == "program_start":
            if self._saw_on:
                self.events.append(("off_at_start", "program_start"))
        elif was_on and late:
            self.events.append(("off_late", self._off_cause))
        self.phase = Phase.OFF
        if was_on or self.off_at is None:
            self.off_at = now if was_on else self.started
        self._off_confirmed = now
        self.maybe_on = False
        self.stop_fail = False
        self.still_running = None
        self._saw_on = False
        self.on_at = None
        self.on_cause = None
        self._off_power_hits = 0
        self._power_checks = (
            [now + s for s in self.timing.power_check_s] if was_on and self.has_power else []
        )
        self._flow_check = was_on
        self._next_get = now + self._poll(now)

    def _poll(self, now: float) -> float:
        poll = self.timing.poll_s if self.poll_override_s is None else self.poll_override_s
        return min(poll, self.timing.timer_poll_s) if self.timer_left(now) > 0 else poll

    def guard_timer(self, now: float) -> None:
        """차단기에 타이머를 건다. 확실히 끝날 때까지 저절로 켜지면 끄고, 켜기를 받지 않는다."""
        self.timer_until = now + self.timing.timer_hold_s
        self._next_get = min(self._next_get, now + self._poll(now))

    def set_poll(self, now: float, override: float | None) -> None:
        self.poll_override_s = override
        self._next_get = min(self._next_get, now + self._poll(now))

    # --- 들어온 소식 --------------------------------------------------------------

    def on_link(
        self, now: float, broker_up: bool | None = None, bridge_up: bool | None = None
    ) -> list[Action]:
        """중계(broker)·통신 프로그램(bridge)과의 연결이 바뀌었다."""
        before = self.link_ok
        if broker_up is not None:
            self.broker_up = broker_up
            if not broker_up:
                self.bridge_up = False  # 다시 이어지면 새로 알려 온다
        if bridge_up is not None:
            self.bridge_up = bridge_up and self.broker_up
        after = self.link_ok
        if before and not after:
            return self._lost(now, "link_lost")
        if not before and after:
            # 끊겼던 동안 무슨 일이 있었는지 모른다. 확인될 때까지 '모름'이고 끄기부터 보낸다
            self._reset_reads(now)
            self.answered_at = None
            if self.phase is Phase.TURNING_OFF:
                self._off_tries = 0  # 경보 시각은 처음 끄려고 한 때부터 그대로 센다
                return self._send_off(now)
        return []

    def _lost(self, now: float, cause: str) -> list[Action]:
        """차단기와의 연락이 끊겼다."""
        self._get_at = None
        if self.phase in (Phase.ON, Phase.TURNING_ON):
            return self.request_off(now, cause)
        if self.phase is Phase.OFF:
            self._enter_turning_off(now, cause, maybe_on=False)
            return self._send_off(now)
        self._first_off_at = None
        return []

    def on_announce(self, now: float) -> list[Action]:
        """차단기가 망에 새로 들어왔다고 알렸다(전기가 나갔다 들어온 뒤 등)."""
        if self.phase in (Phase.ON, Phase.TURNING_ON):
            return self.request_off(now, "breaker_power")
        if self.phase is Phase.OFF:
            self._enter_turning_off(now, "breaker_power", maybe_on=False)
            return self._send_off(now)
        self._first_off_at = None
        return self._send_off(now)

    def on_state(self, now: float, value: str) -> list[Action]:
        """차단기가 스스로 알려 온 상태(ON/OFF)."""
        if value not in ("ON", "OFF"):
            return []
        asked = self._get_at is not None
        counted = asked and not self._get_stale
        self.relay, self.relay_at = value, now
        if asked:
            self.answered_at = now
            self._get_at = None
            self._get_stale = False
            self._next_get = now + self._poll(now)
        if self.phase is Phase.TURNING_ON:
            if value == "ON":
                self._confirm_on(now)
            else:  # 아직 아니다. 조금 뒤 다시 묻는다
                self._next_get = now + 2 * self.timing.get_after_s
            return []
        if self.phase is Phase.ON:
            if value == "ON":
                return []
            return self._stopped_at_breaker(now)
        if self.phase is Phase.OFF:
            if value == "OFF":
                return []
            healthy = now - self._off_confirmed >= self.timing.local_on_guard_s
            strict = self.strict or self.timer_left(now) > 0
            if healthy and self.latched is None and self.hold is None and not strict:
                self.generation += 1
                self.on_cause = "local_on"
                self.on_sent_at = now
                self._confirm_on(now)
                return []
            self._saw_on = True
            self.ever_on = True
            self.last_stop = Stop("unexpected_on", now)
            self._enter_turning_off(now, "unexpected_on", maybe_on=True)
            self._saw_on = True
            self.generation += 1
            self.events.append(("stop", "unexpected_on"))
            return self._send_off(now)
        return self._answer_while_turning_off(now, value, counted)

    def _stopped_at_breaker(self, now: float) -> list[Action]:
        """끄라고 하지 않았는데 꺼졌다: 사람이 손잡이·단추로 껐거나 차단기가 떨어졌다."""
        self.generation += 1
        self.last_stop = Stop(self.local_cause, now)
        self._enter_turning_off(now, self.local_cause, maybe_on=True)
        self.events.append(("stop", self.local_cause))
        # 끄기를 바로 보내지 않는다(이미 꺼져 있다). 한 번 더 물어 확인한다
        self._next_off = now + self.timing.off_retry_s[0]
        self._burst_at = now
        self._off_tries = 1
        self._first_off_at = now
        self._next_get = now + self.timing.off_confirm_gap_s
        return []

    def _answer_while_turning_off(self, now: float, value: str, counted: bool) -> list[Action]:
        if value == "ON":
            again = self._first_off_at is not None  # 꺼졌다가 다시 켜졌다
            self._first_off_at = None
            self._saw_on = True
            self.maybe_on = True
            self.ever_on = True
            self._next_get = now + 2 * self.timing.get_after_s
            return self._send_off(now) if again else []
        if not counted:
            self._ask_soon(now)
            return []
        gap = self.timing.off_confirm_gap_s
        if self._first_off_at is None:
            self._first_off_at = now
            self._next_get = now + gap
            return []
        if now - self._first_off_at < gap:
            self._next_get = self._first_off_at + gap
            return []
        if self.still_running is not None and not self._evidence_gone(now):
            self._next_get = now + self.timing.poll_s
            return [Action("read_power")] if self.still_running == "power" else []
        self._confirm_off(now)
        return []

    def _evidence_gone(self, now: float) -> bool:
        if self.still_running == "power":
            fresh = self.power_fresh(now) and self.power_at >= self.off_since
            return bool(fresh and (self.power_w or 0.0) < self.running_w)
        return self._flow_since is None

    def on_measure(
        self,
        now: float,
        power_w: float | None = None,
        current_a: float | None = None,
        voltage_v: float | None = None,
        energy_kwh: float | None = None,
    ) -> list[Action]:
        """차단기가 잰 전력 등. 상태 보고로 치지 않는다."""
        if current_a is not None:
            self.current_a = current_a
        if voltage_v is not None:
            self.voltage_v = voltage_v
        if energy_kwh is not None:
            self.energy_kwh = energy_kwh
        if power_w is None:
            return []
        self.power_w, self.power_at = power_w, now
        self.has_power = True
        if self.phase is not Phase.OFF or now - self._off_confirmed < self.timing.power_check_s[0]:
            return []
        if power_w < self.running_w:
            self._off_power_hits = 0
            return []
        self._off_power_hits += 1
        return self._not_stopped(now, "power") if self._off_power_hits >= 2 else []

    def on_flow(self, now: float, present: bool | None) -> list[Action]:
        """물이 흐르는가. None은 모름(센서 이상)."""
        if present is None:
            self._flow_since = None
            return []
        if not present:
            self._flow_since = None
            self._flow_check = False
            return []
        if self._flow_since is None:
            self._flow_since = now
        return []

    def _not_stopped(self, now: float, evidence: str) -> list[Action]:
        """꺼졌다고 알리는데 펌프가 돈다(접점이 붙었거나 다른 회로에 물렸다)."""
        self.last_stop = Stop("still_running", now)
        self._enter_turning_off(now, "still_running", maybe_on=True)
        self.still_running = evidence
        self.stop_fail = True
        self.generation += 1
        self.events.append(("stop_fail", evidence))
        return self._send_off(now)

    # --- 때맞춰 할 일 -------------------------------------------------------------

    def tick(self, now: float, renew_ok: bool = False) -> list[Action]:
        """시간이 되어 할 일. renew_ok는 방금 새 측정값으로 감시를 마쳤다는 뜻이다."""
        out: list[Action] = []
        if self.phase is Phase.TURNING_ON and now - self.on_sent_at >= self.timing.on_confirm_s:
            out += self.request_off(now, "on_failed")
        reachable_since = self.relay_at
        if self.phase is Phase.ON:
            reachable_since = max(self.on_at, reachable_since or self.on_at)
        if (
            self.phase in (Phase.ON, Phase.OFF)
            and reachable_since is not None
            and now - reachable_since > self.timing.unreachable_s
        ):
            out += self._lost(now, "unreachable")
        if self.phase is Phase.OFF:
            out += self._watch_after_off(now)
        if self.phase is Phase.TURNING_OFF:
            out += self._keep_turning_off(now)
        out += self._ask(now)
        if (
            renew_ok
            and self.phase is Phase.ON
            and self.deadman_unit_s
            and self._next_renew is not None
            and now >= self._next_renew
        ):
            self._next_renew = now + self.timing.deadman_renew_s
            out.append(Action("timer", max(1, round(self.timing.deadman_s / self.deadman_unit_s))))
        return out

    def _watch_after_off(self, now: float) -> list[Action]:
        out: list[Action] = []
        if self._power_checks and now >= self._power_checks[0]:
            self._power_checks.pop(0)
            if self.link_ok:
                out.append(Action("read_power"))
        if (
            self._flow_check
            and self._flow_since is not None
            and now - self._off_confirmed >= self.timing.flow_check_s
        ):
            out += self._not_stopped(now, "flow")
        return out

    def _keep_turning_off(self, now: float) -> list[Action]:
        t = self.timing
        if (
            not self.maybe_on
            and self._flow_since is not None
            and now - self._flow_since >= t.flow_evidence_s
        ):
            # 차단기는 모르겠지만 물이 계속 흐른다: 돌고 있다고 본다
            self.maybe_on = True
            self.off_since = min(self.off_since, now - t.stop_fail_s)
        if self.maybe_on and not self.stop_fail and now - self.off_since >= t.stop_fail_s:
            self.stop_fail = True
            self.events.append(("stop_fail", "answers_on" if self._saw_on else "no_answer"))
        if now < self._next_off:
            return []
        if self._first_off_at is not None and now - self._first_off_at < 2 * t.off_confirm_gap_s:
            return []  # 꺼졌다는 첫 대답을 받았다. 두 번째 확인을 기다린다
        return self._send_off(now)

    def _ask(self, now: float) -> list[Action]:
        if self._get_at is not None:
            slow = self.phase is Phase.TURNING_OFF and self._long_silent(now)
            if now - self._get_at < self.timing.get_timeout_s * (2 if slow else 1):
                return []  # 대답을 기다리는 물음은 늘 하나뿐이다
            self._get_at = None
            self._get_stale = False
            self._next_get = min(self._next_get, now)
        if now < self._next_get or not self.link_ok:
            return []
        self._get_at = now
        self._get_stale = False
        self._next_get = now + self._poll(now)
        return [Action("get")]
