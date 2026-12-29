"""펌프 상태 기계: 시계와 소식을 손으로 넣어 본다(스레드·통신 없음)."""

import random

import pytest

from flowrig.pump.core import Action, Phase, PumpCore, Timing


class Rig:
    """상태 기계 하나와 손으로 돌리는 시계. 내보낸 명령을 (시각, 종류)로 모은다."""

    def __init__(self, link=True, has_power=True, **kw):
        self.now = 1000.0
        self.core = PumpCore(Timing(), self.now, has_power=has_power, **kw)
        self.sent = []
        if link:
            self.do(self.core.on_link, broker_up=True, bridge_up=True)

    def do(self, fn, *args, **kw):
        out = fn(self.now, *args, **kw)
        self.sent += [(self.now, a.kind) for a in out]
        return [a.kind for a in out]

    def run(self, seconds, answer=None, renew=False):
        """0.5초마다 때맞춘 일을 하고, answer가 있으면 물음에 바로 그 상태로 답한다."""
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now += 0.5
            kinds = self.do(self.core.tick, renew)
            if answer is not None and "get" in kinds:
                self.do(self.core.on_state, answer)

    def off(self):
        self.run(40, "OFF")
        assert self.core.phase is Phase.OFF
        return self

    def on(self):
        self.off()
        assert self.core.on_blockers(self.now) == []
        self.do(self.core.begin_on, "user")
        self.now += 0.3
        self.do(self.core.on_state, "ON")
        assert self.core.phase is Phase.ON
        self.core.events.clear()
        self.sent.clear()
        return self

    def kinds(self, *only):
        return [k for _, k in self.sent if not only or k in only]


# --- 시작과 꺼짐 확인 ----------------------------------------------------------------


def test_start_is_unknown_and_sends_off_until_confirmed():
    r = Rig()
    assert r.kinds() == ["off"] and r.core.state(r.now) == "unknown"
    r.run(60)  # 대답이 없다
    off_times = [round(t - 1000, 1) for t, k in r.sent if k == "off"]
    assert off_times[:5] == [0, 3, 6, 9, 19]
    assert r.core.state(r.now) == "unknown" and not r.core.stop_fail
    r.run(10, "OFF")
    r.run(20, "OFF")
    assert r.core.phase is Phase.OFF


def test_off_needs_two_answers_two_seconds_apart():
    r = Rig()
    r.now += 0.5
    r.do(r.core.tick)
    r.do(r.core.on_state, "OFF")
    first = r.now
    assert r.core.phase is Phase.TURNING_OFF
    r.do(r.core.on_state, "OFF")  # 묻지 않은 보고는 두 번째 확인이 아니다
    assert r.core.phase is Phase.TURNING_OFF
    while r.core.phase is not Phase.OFF:
        r.run(0.5, "OFF")
    assert r.now - first >= 2.0


def test_on_between_two_off_answers_restarts_the_confirmation():
    r = Rig()
    r.run(0.5, "OFF")
    r.do(r.core.on_state, "ON")
    r.run(1.0, "OFF")
    assert r.core.phase is Phase.TURNING_OFF
    r.run(5, "OFF")
    assert r.core.phase is Phase.OFF


def test_answer_to_a_question_asked_before_the_command_does_not_confirm():
    r = Rig().on()
    r.run(12)
    assert r.kinds("get")  # 답을 기다리는 물음이 있다
    r.do(r.core.request_off, "user")
    r.do(r.core.on_state, "OFF")  # 끄기 전에 물은 것의 늦은 답
    assert r.core._first_off_at is None
    r.run(6, "OFF")
    assert r.core.phase is Phase.OFF


def test_late_off_from_before_the_on_command_does_not_fail_or_confirm():
    r = Rig().off()
    r.do(r.core.begin_on, "user")
    r.do(r.core.on_state, "OFF")
    assert r.core.phase is Phase.TURNING_ON
    r.now += 0.5
    r.do(r.core.on_state, "ON")
    assert r.core.phase is Phase.ON


def test_power_only_messages_never_count_as_a_state_report():
    r = Rig().on()
    for _ in range(80):
        r.now += 0.5
        r.do(r.core.on_measure, power_w=380.0)
        r.do(r.core.tick)
    # 전력은 계속 오지만 상태 보고가 35초 넘게 없다: 연락이 끊긴 것이다
    assert r.core.phase is Phase.TURNING_OFF and r.core.latched.cause == "unreachable"


# --- 켜기 --------------------------------------------------------------------------


def test_on_not_confirmed_turns_off_and_keeps_off():
    r = Rig().off()
    r.do(r.core.begin_on, "user")
    r.sent.clear()
    r.run(10.5, "OFF")
    assert r.core.phase is Phase.TURNING_OFF and "off" in r.kinds()
    assert r.core.last_stop.cause == "on_failed" and r.core.latched is None
    # 켜기가 통신 프로그램에 밀려 있다가 이제야 실행됐다
    r.do(r.core.on_state, "ON")
    assert r.core.phase is Phase.TURNING_OFF
    r.run(10, "OFF")
    assert r.core.phase is Phase.OFF


def test_blockers_before_link_answer_and_min_off():
    r = Rig(link=False)
    assert [c for c, _ in r.core.on_blockers(r.now)] == ["link", "not_off"]
    r.do(r.core.on_link, broker_up=True)
    assert "동글" in dict(r.core.on_blockers(r.now))["link"]
    r.do(r.core.on_link, bridge_up=True)
    assert "no_answer" in dict(r.core.on_blockers(r.now))
    r.run(5, "OFF")
    assert [c for c, _ in r.core.on_blockers(r.now)] == ["min_off"]
    r.run(30, "OFF")
    assert r.core.on_blockers(r.now) == []
    r.run(16)  # 최근 대답이 없다
    assert [c for c, _ in r.core.on_blockers(r.now)] == ["no_answer"]


def test_min_off_time_counts_from_the_confirmed_off():
    r = Rig().on()
    r.do(r.core.request_off, "user")
    r.run(4, "OFF")
    assert r.core.phase is Phase.OFF
    assert 26 < r.core.min_off_left(r.now) <= 30
    r.run(29, "OFF")
    assert r.core.on_blockers(r.now) == []


def test_begin_on_refuses_unless_confirmed_off():
    with pytest.raises(RuntimeError):
        Rig().core.begin_on(1000.0, "user")


# --- 끄기 --------------------------------------------------------------------------


def test_off_preempts_a_pending_on():
    r = Rig().off()
    r.do(r.core.begin_on, "user")
    generation = r.core.generation
    assert r.do(r.core.request_off, "user") == ["off"]
    assert r.core.generation != generation
    r.do(r.core.on_state, "ON")
    assert r.core.phase is Phase.TURNING_OFF


def test_stop_fail_after_ten_seconds_and_retries_never_end():
    r = Rig().on()
    r.do(r.core.request_off, "user")
    r.run(9.5, "ON")
    assert not r.core.stop_fail
    r.run(1, "ON")
    assert r.core.stop_fail and r.core.answers_on() and r.core.state(r.now) == "unknown"
    r.sent.clear()
    r.run(120, "ON")
    assert len(r.kinds("off")) >= 11
    r.run(6, "OFF")
    assert r.core.phase is Phase.OFF and not r.core.stop_fail


def test_unreachable_stop_latches_and_says_no_answer():
    r = Rig().on()
    r.run(36)
    assert r.core.phase is Phase.TURNING_OFF and r.core.latched.cause == "unreachable"
    r.run(11)
    assert r.core.stop_fail and not r.core.answers_on()


def test_unreachable_while_off_is_not_a_stop_fail_but_becomes_unknown():
    r = Rig().off()
    r.run(40)
    assert r.core.state(r.now) == "unknown" and r.core.latched is None
    r.run(95)
    assert r.core.quiet_unreachable(r.now) and not r.core.stop_fail


def test_off_while_already_off_still_sends_off():
    r = Rig().off()
    assert r.do(r.core.request_off, "user") == ["off"]
    assert r.core.phase is Phase.OFF


# --- 통신 끊김 -----------------------------------------------------------------------


@pytest.mark.parametrize("down", [{"broker_up": False}, {"bridge_up": False}])
def test_link_loss_while_on_latches_and_never_turns_back_on(down):
    r = Rig().on()
    r.do(r.core.on_link, **down)
    assert r.core.latched.cause == "link_lost" and r.core.phase is Phase.TURNING_OFF
    r.run(20)
    r.sent.clear()
    r.do(r.core.on_link, broker_up=True, bridge_up=True)
    assert r.kinds() == ["off"]  # 이어지자마자 끄기부터
    r.run(10, "OFF")
    assert r.core.phase is Phase.OFF and r.core.last_stop.cause == "link_lost"
    r.run(60, "OFF")
    assert "on" not in r.kinds()
    assert dict(r.core.on_blockers(r.now)).keys() == {"need_ack"}
    assert r.core.ack() and r.core.on_blockers(r.now) == []
    assert "on" not in r.kinds()


def test_nothing_is_published_while_the_broker_is_away():
    r = Rig().on()
    r.do(r.core.on_link, broker_up=False)
    r.sent.clear()
    r.run(30)
    assert r.kinds() == []


def test_link_loss_while_off_only_makes_it_unknown():
    r = Rig().off()
    r.do(r.core.on_link, broker_up=False)
    assert r.core.state(r.now) == "unknown" and r.core.latched is None
    r.do(r.core.on_link, broker_up=True, bridge_up=True)
    r.run(5, "OFF")
    assert r.core.phase is Phase.OFF


# --- 차단기 손잡이 --------------------------------------------------------------------


def test_local_off_is_accepted_without_a_latch_and_without_fighting():
    r = Rig().on()
    r.do(r.core.on_state, "OFF")
    assert r.core.last_stop.cause == "local" and r.core.latched is None
    r.run(3, "OFF")
    assert r.core.phase is Phase.OFF and r.kinds("off", "on", "timer") == []


def test_local_on_after_a_settled_off_is_accepted():
    r = Rig().off()
    r.do(r.core.on_state, "ON")
    assert r.core.phase is Phase.ON and r.core.on_cause == "local_on"


def test_on_right_after_off_is_switched_off_again():
    r = Rig().on()
    r.do(r.core.request_off, "user")
    r.run(4, "OFF")
    assert r.core.phase is Phase.OFF
    r.sent.clear()
    r.do(r.core.on_state, "ON")
    assert r.kinds() == ["off"] and r.core.last_stop.cause == "unexpected_on"


def test_on_is_refused_while_latched_held_or_strict():
    for change in ({"latched": True}, {"hold": "끄는 중"}, {"strict": True}):
        r = Rig().off()
        if "latched" in change:
            r = Rig().on()
            r.do(r.core.request_off, "pressure")
            r.run(20, "OFF")
        else:
            for k, v in change.items():
                setattr(r.core, k, v)
        r.sent.clear()
        assert r.do(r.core.on_state, "ON") == ["off"], change


def test_on_while_unknown_or_after_announce_is_switched_off():
    r = Rig()
    r.do(r.core.on_state, "ON")
    r.run(3.5)
    assert r.core.phase is Phase.TURNING_OFF and len(r.kinds("off")) >= 2
    r = Rig().off()
    assert r.do(r.core.on_announce) == ["off"]
    r.do(r.core.on_state, "ON")
    assert r.core.phase is Phase.TURNING_OFF
    r = Rig().on()
    r.do(r.core.on_announce)
    assert r.core.latched.cause == "breaker_power"


# --- 꺼졌다는데 도는 경우 ----------------------------------------------------------------


def _switch_off(r):
    r.do(r.core.request_off, "user")
    r.run(4, "OFF")
    assert r.core.phase is Phase.OFF


def test_power_after_off_means_it_did_not_stop():
    r = Rig().on()
    _switch_off(r)
    r.do(r.core.on_measure, power_w=400.0)  # 꺼진 직후의 값은 보지 않는다
    assert r.core.phase is Phase.OFF
    for _ in range(2):
        r.run(4, "OFF")
        r.do(r.core.on_measure, power_w=400.0)
    r.run(3, "OFF")
    r.do(r.core.on_measure, power_w=400.0)
    assert r.core.stop_fail and r.core.still_running == "power" and r.core.answers_on()
    r.run(30, "OFF")  # 꺼졌다고 답해도 전력이 흐르는 동안은 꺼진 것이 아니다
    assert r.core.phase is Phase.TURNING_OFF
    r.do(r.core.on_measure, power_w=0.0)
    r.run(12, "OFF")
    assert r.core.phase is Phase.OFF and not r.core.stop_fail


def test_power_is_read_again_after_off():
    r = Rig().on()
    _switch_off(r)
    r.sent.clear()
    r.run(9, "OFF")
    assert r.kinds("read_power") == ["read_power"] * 2


def test_flow_after_off_means_it_did_not_stop():
    r = Rig(has_power=False).on()
    r.do(r.core.on_flow, True)
    _switch_off(r)
    r.run(27, "OFF")
    assert r.core.phase is Phase.OFF
    r.run(4, "OFF")
    assert r.core.stop_fail and r.core.still_running == "flow"
    r.do(r.core.on_flow, False)
    r.run(12, "OFF")
    assert r.core.phase is Phase.OFF


def test_flow_that_stops_after_off_is_fine_even_if_water_moves_later():
    r = Rig(has_power=False).on()
    r.do(r.core.on_flow, True)
    _switch_off(r)
    r.do(r.core.on_flow, False)
    r.do(r.core.on_flow, True)  # 나중에 다른 까닭으로 흐른다
    r.run(60, "OFF")
    assert r.core.phase is Phase.OFF


def test_flow_with_unknown_relay_raises_the_alarm():
    r = Rig(link=False)
    r.do(r.core.on_flow, True)
    r.run(11)
    assert r.core.stop_fail  # 켠 적은 없지만 물이 돌고 있다


# --- 차단기 자체 타이머 ------------------------------------------------------------------


def test_timer_is_used_only_when_supported_and_scaled():
    r = Rig().on()
    r.run(60, "ON", renew=True)
    assert r.kinds("timer") == []
    for unit, raw in ((0.1, 1200), (1.0, 120)):
        r = Rig().on()
        r.core.deadman_unit_s = unit
        assert r.core.tick(r.now, renew_ok=True)[-1] == Action("timer", raw)
        r.run(61, "ON", renew=True)
        assert len(r.kinds("timer")) == 2
        r.sent.clear()
        r.run(31, "ON", renew=False)  # 감시를 마치지 못했으면 늘리지 않는다
        assert r.kinds("timer") == []


def test_timer_is_never_sent_after_an_off():
    r = Rig().on()
    r.core.deadman_unit_s = 0.1
    r.do(r.core.request_off, "user")
    r.run(120, "OFF", renew=True)
    assert r.kinds("timer") == []
    r = Rig().on()
    r.core.deadman_unit_s = 0.1
    r.do(r.core.on_state, "OFF")
    r.run(120, "OFF", renew=True)
    assert r.kinds("timer") == []


# --- 운전 중·대기, 물음 하나만 --------------------------------------------------------------


def test_activity_uses_only_fresh_power_from_this_on_period():
    r = Rig()
    r.do(r.core.on_measure, power_w=400.0)
    r.off()
    r.do(r.core.on_measure, power_w=400.0)
    r.do(r.core.begin_on, "user")
    r.now += 1
    r.do(r.core.on_state, "ON")
    assert r.core.activity(r.now) == "unknown"  # 켜기 전에 잰 값
    r.do(r.core.on_measure, power_w=5.0)
    assert r.core.activity(r.now) == "standby"
    r.do(r.core.on_measure, power_w=380.0)
    assert r.core.activity(r.now) == "running"
    r.run(31, "ON")
    assert r.core.activity(r.now) == "unknown"


def test_only_one_unanswered_question_at_a_time():
    r = Rig().on()
    r.run(34)
    gets = [t for t, k in r.sent if k == "get"]
    assert all(b - a >= 11 for a, b in zip(gets, gets[1:], strict=False))


# --- 뒤섞기 ------------------------------------------------------------------------


def test_random_interleavings_end_off_when_off_was_last():
    """지연·유실이 있는 차단기 앞에서 아무렇게나 섞어도, 마지막이 끄기면 끝내 꺼져 있다."""
    for seed in range(200):
        rng = random.Random(seed)
        r = Rig()
        relay, queue, free_at = True, [], 0.0

        def step(actions, r=r, rng=rng, queue=queue):
            for a in actions:
                if a.kind in ("on", "off", "get"):
                    queue.append((a.kind, rng.choice([0.1, 0.5, 2, 6, 15])))

        def advance(seconds, r=r, queue=queue, rng=rng):
            nonlocal relay, free_at
            for _ in range(int(seconds * 2)):
                r.now += 0.5
                while queue and free_at <= r.now:
                    kind, cost = queue.pop(0)
                    free_at = max(free_at, r.now) + cost
                    if kind != "get":
                        relay = kind == "on"
                    if rng.random() < 0.9:  # 열에 하나는 대답이 사라진다
                        step(r.core.on_state(r.now, "ON" if relay else "OFF"))
                step(r.core.tick(r.now))

        advance(60)
        for _ in range(12):
            what = rng.choice(["on", "off", "off", "auto", "local", "ack"])
            if what == "on" and not r.core.on_blockers(r.now) and r.core.phase is Phase.OFF:
                step(r.core.begin_on(r.now, "user"))
            elif what == "off":
                step(r.core.request_off(r.now, "user"))
            elif what == "auto":
                step(r.core.request_off(r.now, "pressure"))
            elif what == "local":
                relay = not relay
                step(r.core.on_state(r.now, "ON" if relay else "OFF"))
            elif what == "ack":
                r.core.ack()
            advance(rng.choice([0.5, 1, 3, 12, 40]))
        step(r.core.request_off(r.now, "user"))
        advance(120)
        assert relay is False, seed
        assert r.core.phase is Phase.OFF, (seed, r.core.phase)
