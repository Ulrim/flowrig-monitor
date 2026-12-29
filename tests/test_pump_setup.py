"""차단기 연결하기, 켜고 끄기 확인, 차단기 자체 타이머 확인, 연결 끊기."""

import contextlib
import threading
import time
from types import SimpleNamespace

import pytest

from flowrig import serialports
from flowrig.pump.controller import PumpError
from flowrig.pump.setup import PumpSetup
from flowrig.pump.simbreaker import SIM_IEEE, breaker_definition, make_device
from tests.pump_helpers import details, quick, running, until

OTHER = "0x00124b0000000002"


@pytest.fixture
def unpaired(cfg3):
    return quick(cfg3, enabled=False)


@pytest.fixture
def pumped(cfg3):
    return quick(cfg3)


@contextlib.contextmanager
def installed(cfg):
    """설정 화면을 열어 둔 상태(1초마다 읽어 가는 것을 흉내 낸다)."""
    with running(cfg) as rt:
        rt.pump_setup._scale = 0.1
        rt.sim_breaker.time_scale = 0.1
        rt.sim_breaker.join_after_s, rt.sim_breaker.interview_s = 0.05, 0.05
        yield rt


def pair(rt, *devices, timeout=20):
    if devices:
        rt.sim_breaker.joins = list(devices)
    rt.pump_setup.info()
    rt.pump_setup.pair()
    rt.pump_setup.join(timeout)
    return rt.pump_setup.info()["pair"]


# --- 연결하기 -----------------------------------------------------------------------


def test_pairing_names_sets_up_and_enables_but_needs_the_check(unpaired):
    with installed(unpaired) as rt:
        assert rt.pump_setup.info()["configured"] is False
        assert pair(rt)["state"] == "done"
        assert rt.config.pump.enabled and rt.config.pump.ieee_address == SIM_IEEE
        assert rt.file_config.pump.enabled
        device = rt.sim_breaker.devices[0]
        assert device["friendly_name"] == "flowrig_pump"
        options = rt.sim_breaker.config["devices"][SIM_IEEE]
        assert options == {"optimistic": False, "retain": False, "measurement_poll_interval": 10}
        assert rt.sim_breaker._permit_until <= time.monotonic()  # 연결 받기가 닫혔다
        assert until(lambda: rt.sim_breaker.breaker.memory == "off")
        assert until(lambda: [b["code"] for b in rt.pump.blockers()] == ["check"], 6)
        with pytest.raises(PumpError) as err:
            rt.pump.turn_on()
        assert err.value.code == "pump_check"
        assert not rt.sim_breaker.relay_log  # 연결하는 동안 한 번도 켜지지 않았다


def answer(rt, state, yes):
    assert until(lambda: rt.pump_setup.info()["check"]["state"] == state, 8), rt.pump_setup.info()
    rt.pump_setup.answer(yes)


def test_guided_check_then_the_pump_can_be_used(unpaired):
    with installed(unpaired) as rt:
        pair(rt)
        rt.pump_setup.start_check()
        answer(rt, "ask_on", True)
        answer(rt, "ask_off", True)
        rt.pump_setup.join(5)
        assert rt.pump_setup.info()["check"]["result"] == "passed"
        assert until(lambda: not rt.pump.blockers())
        rt.pump.turn_on()
        assert "켜고 끄기 확인: 정상" in details(rt)


@pytest.mark.parametrize("answers", [(False,), (True, False)])
def test_check_answered_no_stays_unusable_and_off(unpaired, answers):
    with installed(unpaired) as rt:
        pair(rt)
        rt.pump_setup.start_check()
        for state, yes in zip(("ask_on", "ask_off"), answers, strict=False):
            answer(rt, state, yes)
        rt.pump_setup.join(5)
        info = rt.pump_setup.info()["check"]
        assert info["state"] == "failed" and info["result"] == "failed"
        assert rt.pump.wait_off(3) and not rt.sim_breaker.breaker.relay
        assert "check" in {b["code"] for b in rt.pump.blockers()}


def test_unanswered_or_cancelled_check_turns_the_pump_off(unpaired):
    with installed(unpaired) as rt:
        pair(rt)
        rt.pump_setup.start_check()
        assert until(lambda: rt.pump_setup.info()["check"]["state"] == "ask_on", 8)
        rt.pump_setup.cancel()
        rt.pump_setup.join(5)
        assert rt.pump_setup.info()["check"]["state"] == "cancelled"
        assert rt.pump.wait_off(3)
        with pytest.raises(PumpError) as err:
            rt.pump_setup.answer(True)
        assert err.value.code == "not_asked"


def _bulb():
    definition = {
        "model": "LED",
        "vendor": "x",
        "exposes": [{"type": "light", "features": breaker_definition()["exposes"][0]["features"]}],
    }
    return make_device(OTHER, definition=definition)


@pytest.mark.parametrize(
    "devices,text",
    [
        ([make_device(OTHER, definition=breaker_definition(("state_l1", "state_l2")))], "여러 개"),
        ([make_device(OTHER, definition=breaker_definition(("state", "state_l2")))], "여러 개"),
        ([_bulb()], "차단기가 아닙니다"),
        ([make_device(OTHER, definition=None, supported=False)], "모르는 기종"),
        ([make_device(OTHER, interview_completed=False)], "다 읽지 못했습니다"),
        ([make_device(OTHER), make_device("0x00124b0000000003")], "두 개 이상"),
        ([], None),
    ],
)
def test_unsuitable_devices_never_become_the_pump(unpaired, devices, text):
    with installed(unpaired) as rt:
        rt.sim_breaker.joins = devices
        if text is None:
            rt.pump_setup._scale = 0.02  # 아무것도 들어오지 않는다(2분을 줄인다)
            text = "찾지 못했습니다"
        state = pair(rt)
        assert state["state"] == "failed" and text in state["message"]
        assert not rt.config.pump.enabled and rt.status()["pump"] is None
        assert rt.sim_breaker.devices == []  # 잘못 들어온 것은 내보냈다


@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("key", ["PT1", "FT1"])
def test_pairing_needs_the_sensors_the_pump_relies_on(unpaired, key, when):
    """그 센서를 뺀 채 펌프를 켜 두면 설정을 다시 읽을 수 없어 프로그램이 뜨지 않는다."""
    with installed(unpaired) as rt:
        rt.pump_setup.info()
        if when == "before":
            rt.config.unused_sensors = [key]
            with pytest.raises(PumpError) as err:
                rt.pump_setup.pair()
            assert err.value.code == "pump_sensors"
        else:
            rt.pump_setup.pair()
            rt.config.unused_sensors = [key]
            rt.pump_setup.join(20)
            state = rt.pump_setup.info()["pair"]
            assert state["state"] == "failed" and "센서를 먼저 추가" in state["message"]
        assert not rt.config.pump.enabled and not rt.file_config.pump.enabled
        rt.config.unused_sensors = []
        assert pair(rt)["state"] == "done"


def test_old_breaker_with_the_same_name_gives_way(unpaired):
    """이름을 쥔 옛 차단기는 대답이 없고 새 차단기가 들어왔다."""
    with installed(unpaired) as rt:
        old = make_device(OTHER, "flowrig_pump", definition=breaker_definition(memory=False))
        rt.sim_breaker.devices.append(old)
        rt.sim_breaker.config["devices"][OTHER] = {}
        assert pair(rt, make_device(SIM_IEEE))["state"] == "done"
        names = {d["ieee_address"]: d["friendly_name"] for d in rt.sim_breaker.devices}
        assert names == {OTHER: f"old_{OTHER}", SIM_IEEE: "flowrig_pump"}
        assert rt.config.pump.ieee_address == SIM_IEEE


def test_known_breaker_that_answers_is_adopted_without_joining(unpaired):
    with installed(unpaired) as rt:
        rt.sim_breaker.devices.append(make_device(SIM_IEEE, "flowrig_pump"))
        assert pair(rt)["state"] == "done"
        assert rt.config.pump.ieee_address == SIM_IEEE


def test_leaving_the_screen_closes_joining(unpaired, monkeypatch):
    monkeypatch.setattr("flowrig.pump.setup.LEAVE_S", 0.3)
    with installed(unpaired) as rt:
        rt.sim_breaker.joins = []
        rt.pump_setup.info()
        rt.pump_setup.pair()
        assert until(lambda: rt.sim_breaker._permit_until > time.monotonic())
        rt.pump_setup.join(5)  # 화면이 더 읽어 가지 않는다
        assert rt.pump_setup.pair_state["state"] == "cancelled"
        assert rt.sim_breaker._permit_until <= time.monotonic()


def test_unused_setup_screen_closes_the_link(unpaired, monkeypatch):
    monkeypatch.setattr("flowrig.pump.setup.IDLE_CLOSE_S", 1.0)
    with installed(unpaired) as rt:
        rt.pump_setup.info()
        assert rt.pump.is_open
        assert until(lambda: not rt.pump.is_open, 5)
        assert until(
            lambda: not [t for t in threading.enumerate() if t.name.startswith("flowrig-pump")]
        )


def test_a_different_breaker_is_refused(pumped):
    with installed(pumped) as rt:
        rt.sim_breaker.devices[0]["ieee_address"] = OTHER
        rt.sim_breaker._publish_devices()
        assert until(lambda: "device" in {b["code"] for b in rt.pump.blockers()})
        with pytest.raises(PumpError):
            rt.pump.turn_on()


def test_memory_that_cannot_be_set_needs_one_acknowledgement(pumped, monkeypatch):
    from flowrig.runtime import Runtime

    make = Runtime._make_sim_breaker

    def stuck(self):
        fake = make(self)
        fake.faults.memory_stuck = "restore"
        return fake

    monkeypatch.setattr(Runtime, "_make_sim_breaker", stuck)
    with running(pumped, ready=False) as rt:
        assert until(lambda: [b["code"] for b in rt.pump.blockers()] == ["memory"], 8)
        assert "저절로 켜질 수 있습니다" in rt.pump_setup.info()["memory"]["text"]
        rt.pump_setup.ack_memory()
        assert not rt.pump.blockers()
        rt.pump.turn_on()


def test_wrong_bridge_settings_are_fixed_before_on(pumped, monkeypatch):
    from flowrig.pump.simbreaker import FakeZigbee
    from flowrig.runtime import Runtime

    make = Runtime._make_sim_breaker

    def careless(self):
        fake = make(self)
        fake.safe_defaults = False
        FakeZigbee.__post_init__(fake)
        fake.breaker.memory = "off"
        return fake

    monkeypatch.setattr(Runtime, "_make_sim_breaker", careless)
    with running(pumped) as rt:  # 고쳐진 뒤에야 켤 수 있게 된다
        advanced = rt.sim_breaker.config["advanced"]
        assert not any(advanced.values())
        own = rt.sim_breaker.config["devices"][SIM_IEEE]
        assert own["optimistic"] is False and own["retain"] is False


# --- 연결 끊기 ----------------------------------------------------------------------


def test_unpair_switches_off_first_and_forgets(pumped):
    with installed(pumped) as rt:
        rt.pump.turn_on()
        rt.pump_setup.unpair()
        assert not rt.sim_breaker.breaker.relay and rt.sim_breaker.devices == []
        assert not rt.config.pump.enabled and rt.config.pump.ieee_address == ""
        assert rt.status()["pump"] is None
        assert until(lambda: rt.status()["values"]["flow_lpm"] > 5)  # 모의 물은 다시 늘 돈다


def test_unpair_unreachable_needs_by_hand(pumped):
    with installed(pumped) as rt:
        rt.pump.turn_on()
        rt.sim_breaker.set_fault(unreachable=True)
        with pytest.raises(PumpError) as err:
            rt.pump_setup.unpair()
        assert err.value.code == "pump_not_confirmed" and rt.config.pump.enabled
        rt.pump_setup.unpair(by_hand=True)
        assert not rt.config.pump.enabled


def test_nothing_during_a_test(pumped):
    with installed(pumped) as rt:
        test = rt.start_test("가", None, None)
        for work in (rt.pump_setup.start_check, rt.pump_setup.unpair):
            with pytest.raises(PumpError) as err:
                work()
            assert err.value.code == "test_running"
        rt.stop_test(test.id)


# --- 차단기 자체 타이머 ---------------------------------------------------------------


def timers(rt):
    return [t for t, d in rt.sim_breaker.set_log if "command" in d]


@pytest.mark.parametrize(
    "firmware,result,unit,reason",
    [
        ("standard", "supported", 0.1, None),
        ("seconds", "supported", 1.0, None),
        ("tuya", "unsupported", None, "저절로 켜졌습니다"),
        ("none", "unsupported", None, "듣지 않습니다"),
    ],
)
def test_timer_check_in_each_firmware(pumped, firmware, result, unit, reason):
    with installed(pumped) as rt:
        rt.config.pump.stop_on_no_flow = False
        rt.sim_breaker.set_fault(firmware=firmware)
        rt.pump_setup.start_timer_check()
        rt.pump_setup.join(40)
        info = rt.pump_setup.info()["timer_check"]
        assert (info["state"], info["result"], info["unit_s"]) == ("done", result, unit), info
        if reason:
            assert reason in info["reason"] and "사용 못 함" in info["text"]
        assert rt.pump.wait_off(3)
        # 이제 실제로 켰을 때: 되면 늘려 가며 쓰고, 안 되면 다시는 보내지 않는다
        assert until(lambda: not rt.pump.blockers(), 5)
        before = len(timers(rt))
        rt.pump.turn_on()
        time.sleep(1.0)
        if result == "supported":
            assert len(timers(rt)) > before
            last = [d for _, d in rt.sim_breaker.set_log if "command" in d][-1]["command"]
            assert last["payload"]["ctrlbits"] == 1
            assert last["payload"]["ontime"] == round(rt.pump.timing.deadman_s / unit)
        else:
            assert len(timers(rt)) == before
        rt.pump.request_off("user")
        assert rt.pump.wait_off(3)
        offs = time.monotonic()
        time.sleep(1.0)
        assert not rt.sim_breaker.breaker.relay
        assert not [t for t in timers(rt) if t > offs]


def test_timer_that_only_lapses_switches_the_pump_off_by_itself(pumped):
    """프로그램이 통째로 멈춘 경우: 차단기가 스스로 끈다."""
    with installed(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="standard")
        rt.pump.save_record(timer={"state": "supported", "unit_s": 0.1})
        rt.pump.turn_on()
        assert until(lambda: timers(rt))
        rt.sim_breaker.time_scale = 1.0
        gate = threading.Event()
        rt.pump.round = lambda: gate.wait(20)
        rt.collector.watcher = None  # 서로 감시하는 쪽도 멈췄다
        try:
            assert until(lambda: not rt.sim_breaker.breaker.relay, 15)
            assert {"state": "OFF"} != rt.sim_breaker.set_log[-1][1]
        finally:
            del rt.pump.round
            gate.set()


def test_timer_check_needs_the_on_off_check_first(unpaired):
    with installed(unpaired) as rt:
        pair(rt)
        with pytest.raises(PumpError) as err:
            rt.pump_setup.start_timer_check()
        assert err.value.code == "pump_check"


@pytest.mark.parametrize("how", ["cancel", "fail"])
def test_unfinished_recheck_keeps_using_the_proven_timer(pumped, how):
    """다시 확인하다 그만두면 전의 결과가 살아 있어야 한다. 화면의 말과 실제가 같아야 한다."""
    with running(pumped) as rt:
        rt.sim_breaker.set_fault(firmware="standard")
        rt.pump.save_record(timer={"state": "supported", "unit_s": 0.1})
        assert rt.status()["pump"]["timer"] == "supported"
        rt.pump_setup.start_timer_check()
        assert until(lambda: rt.pump_setup.timer_state["state"] == "step1")
        assert rt.status()["pump"]["timer"] == "unknown"  # 확인하는 동안에는 쓰지 않는다
        if how == "cancel":
            rt.pump_setup.cancel()
        else:
            rt.sim_breaker.set_fault(unreachable=True)
            assert until(lambda: rt.pump_setup.timer_state["state"] == "failed", 15)
            rt.sim_breaker.set_fault(unreachable=False)
        assert until(lambda: not rt.pump_setup.running)
        assert rt.pump_setup.info()["timer_check"]["result"] == "supported"
        assert rt.status()["pump"]["timer"] == "supported"
        rt.pump.ack()
        assert until(lambda: not rt.pump.blockers(), 15), rt.pump.blockers()
        before = len(timers(rt))
        rt.pump.turn_on()
        assert until(lambda: len(timers(rt)) > before, 3)


@pytest.mark.parametrize(
    ("status", "bridge_up", "code"),
    [
        ({"firmware": "동글 펌웨어가 오래되었습니다."}, False, "firmware"),
        ({"firmware": "동글 펌웨어가 오래되었습니다."}, True, None),  # 올린 뒤에는 남지 않는다
        ({"quick_exits": 3}, False, "no_answer"),
        ({"quick_exits": 3}, True, None),
        ({"quick_exits": 1}, False, None),
        ({}, False, None),
    ],
)
def test_dongle_problem_is_shown_until_it_talks(monkeypatch, status, bridge_up, code):
    monkeypatch.setattr(serialports, "service_status", lambda: {"state": "started", **status})
    monkeypatch.setattr(serialports, "list_ports", lambda: [])
    fake = SimpleNamespace(
        cfg=SimpleNamespace(mode="real"), core=SimpleNamespace(bridge_up=bridge_up)
    )
    problem = PumpSetup._dongle(SimpleNamespace(pump=fake))["problem"]
    assert (problem or {}).get("code") == code
