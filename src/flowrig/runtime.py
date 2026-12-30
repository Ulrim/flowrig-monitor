"""실행 중인 프로그램 전체를 묶는다: 드라이버, 수집, 저장, 경보, 설정 변경.

API는 이 객체만 상대한다.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from flowrig import __version__
from flowrig.advice import alarm_advice
from flowrig.alarm import AlarmEngine, build_conditions
from flowrig.cloud import CloudSync
from flowrig.collector import Collector, ModuleStats, Sample, TemperaturePoller
from flowrig.config import (
    PRESSURE_KEYS,
    PUMP_MAX_SAMPLE_INTERVAL_S,
    Config,
    apply_sim_env,
    calibration_changes,
    install_level_changes,
    pump_guard_changes,
    save_config,
)
from flowrig.convert import ChannelState, from_bar, to_bar, two_point_calibration
from flowrig.drivers.base import AnalogInputDriver, TemperatureDriver
from flowrig.exporting import Exporter
from flowrig.lock import SettingsLock
from flowrig.modscan import ModuleScanner
from flowrig.network import Network, lan_addresses
from flowrig.pump import zigbee
from flowrig.pump.controller import CLIENT_ID, Hooks, PumpController, TestRun
from flowrig.pump.core import CAUSE_TEXT, Phase, Timing
from flowrig.pump.setup import PumpSetup
from flowrig.pump.simbreaker import SIM_IEEE, FakeZigbee, LocalTransport, make_device
from flowrig.pump.transport import PahoTransport, Transport
from flowrig.pump_off import uses_mqtt
from flowrig.recorder import Recorder
from flowrig.storage import Storage, Test, to_iso
from flowrig.system import CLOCK_REFRESH_S, DeviceError, SystemControl, sd_notify
from flowrig.update import read_version

log = logging.getLogger(__name__)

RECENT_SAMPLES = 120
ZERO_WINDOW_S = 10.0
ZERO_MIN_SAMPLES = 5
ZERO_MAX_FLOW_LPM = 0.5
# 영점으로 지울 수 있는 차압의 상한. TPS20(0~10 kgf/cm²) 두 대의 오차를 더한 것보다 넉넉히 크다.
# 이보다 크면 센서 오차가 아니라 실제 압력 차이(펌프 가동, 밸브 닫힘)일 가능성이 높다
ZERO_MAX_DP_BAR = 0.3
# 펌프를 연결한 장치에서 압력 센서 하나의 영점이 0에서 벗어날 수 있는 한계. 압력 정지 기준이
# 그만큼 어긋나므로, 성한 센서의 오차보다 크면 맞추지 않고 점검하게 한다. 가장 크게 어긋나도
# 정지 기준(3.43 bar)이 이 펌프가 낼 수 있는 압력(약 3.9 bar) 안에 남는다
ZERO_PUMP_LIMIT_BAR = 0.3
KV_CLOCK_MANUAL = "clock_manual_boot"
KV_BRIGHTNESS = "brightness_pct"
KV_SETUP_DONE = "setup_done"  # 처음 설정(설치 점검)을 마쳤거나 건너뛴 시각
_STATE_WORDS = {
    ChannelState.WIRE_BREAK: "단선",
    ChannelState.OVER_RANGE: "범위 초과",
    ChannelState.NO_RESPONSE: "응답 없음",
}
_STATE_CODES = {
    ChannelState.WIRE_BREAK: "WIRE_BREAK_",
    ChannelState.OVER_RANGE: "OVER_RANGE_",
    ChannelState.NO_RESPONSE: "COMM_",
}
MEASURE_WINDOW_S = 5.0
USB_ROOTS = (Path("/media"), Path("/run/media"))
# 바뀌면 프로그램을 다시 시작해야 적용되는 항목
RESTART_FIELDS = ("mode", "data_dir", "sample_interval_s", "serial", "server")


class RequestError(Exception):
    """요청을 수행할 수 없는 상태(값 부족 등). API에서 409로 돌려준다.

    code는 화면이 까닭을 구분하는 데 쓴다(문구가 바뀌어도 그대로다).
    """

    def __init__(self, message: str, code: str = "cannot", **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


def create_drivers(
    config: Config, clock: Callable[[], float] = time.monotonic
) -> tuple[AnalogInputDriver, TemperatureDriver]:
    if config.mode == "sim":
        from flowrig.drivers.simulator import create_sim_drivers

        return create_sim_drivers(config, clock=clock)
    # 라즈베리파이 전용 코드는 실제 모드에서만 불러온다
    from flowrig.drivers.modbus_ai import ModbusAnalogInput
    from flowrig.drivers.w1_temp import W1Temperature

    return ModbusAnalogInput(config.serial, config.modbus_ai), W1Temperature()


def test_dict(test: Test | None) -> dict[str, Any] | None:
    if test is None:
        return None
    return {
        "id": test.id,
        "name": test.name,
        "condition": test.condition,
        "note": test.note,
        "started_at": test.started_at,
        "ended_at": test.ended_at,
        "status": test.status,
        "summary": test.summary,
        # 펌프와 함께 한 시험에만 있다: 목표, 켜져 있던 시간, 쓴 전력량, 자동 정지 횟수
        **({} if test.pump is None else {"pump": test.pump}),
    }


class Runtime:
    def __init__(
        self,
        file_config: Config,
        config_path: Path | None,
        storage: Storage,
        drivers: tuple[AnalogInputDriver, TemperatureDriver] | None = None,
        clock: Callable[[], float] = time.monotonic,
        env: dict[str, str] | None = None,
        pump_timing: Timing | None = None,
    ) -> None:
        self.file_config = file_config  # 파일에 적힌 그대로 (GET/PUT /api/config)
        self.config_path = config_path
        self._env = env
        # 실제로 쓰는 설정: 환경 변수의 오류 재현 스위치가 덮어써진 것.
        # 모든 부품이 이 객체 하나를 같이 보므로, 설정이 바뀌면 내용만 갈아 끼운다.
        self.config = apply_sim_env(file_config, env).model_copy(deep=True)
        self.storage = storage
        self._clock = clock
        self._started_mono = clock()
        self.ai, self.temp_driver = drivers or create_drivers(self.config, clock)
        self.poller = TemperaturePoller(self.config, self.temp_driver, clock=clock)
        version = read_version()
        self.build = version["commit"]
        self.tag = version["tag"]  # 출시 판 이름(v1.0.0). 개발 실행이면 None
        self.installed_at = version["installed_at"]
        self.collector = Collector(self.config, self.ai, self.poller, clock=clock)
        self.modules = ModuleScanner(self.ai, lambda: self.config, self._line_busy)
        self.recorder = Recorder(self.config, storage, self.collector, clock=clock)
        self.alarms = AlarmEngine(storage, clock=clock)
        self._make_pump(pump_timing)
        self.cloud = CloudSync(self.config, storage, self.status, env=env)
        self.network = Network()
        # 모의 모드에서는 개발 PC를 끄거나 시각을 바꾸지 않는다
        self.system = SystemControl(allow_power=self.config.mode != "sim")
        self.lock = SettingsLock(lambda: self.file_config.security.pin_hash, clock=clock)
        self.exporter = Exporter(self)
        self.usb_roots: tuple[Path, ...] = USB_ROOTS
        # 설정을 읽고 고쳐 저장하는 동안 쥔다. 겹친 두 저장이 서로의 것을 지우지 않게 한다.
        # 다른 잠금과의 차례는 pump/controller.py 맨 위에 있다
        self.config_lock = threading.RLock()
        self._lock = threading.Lock()
        self._recent: deque[Sample] = deque(maxlen=RECENT_SAMPLES)
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._latest: Sample | None = None  # 막 읽은 값(아직 저장하지 않았을 수 있다)
        self._last_payload: dict[str, Any] | None = None
        self._storage_status: dict[str, Any] | None = None  # 주기마다 새로 읽는다
        self._zeroed_at: float | None = None
        self._sensors_at: float | None = None  # 센서 설정을 마지막으로 바꾼 때
        self._alarm_codes: set[str] = set()
        self._clock_manual = False
        self._setup_done_at: str | None = None
        self._clock_stop = threading.Event()
        self._clock_thread: threading.Thread | None = None
        self.collector.subscribe(self._on_sample)
        try:
            mode = "모의" if self.config.mode == "sim" else "실제 장치"
            storage.add_event("start", f"프로그램 시작 ({mode})")
            boot = self.system.boot_id
            self._clock_manual = boot is not None and storage.kv_get(KV_CLOCK_MANUAL) == boot
            self._setup_done_at = storage.kv_get(KV_SETUP_DONE) or None
        except Exception:
            # 저장이 안 되는 상태로도 화면은 떠야 한다(저장 실패 경보로 알린다)
            log.exception("시작 기록을 남기지 못했습니다")

    @property
    def version_text(self) -> str:
        """사람에게 보여 주는 판 이름: 출시 판이면 v1.0.0, 아니면 '1.0.0 (개발)'."""
        return self.tag or f"{__version__} (개발)"

    # --- 시작·종료 -------------------------------------------------------------

    def _make_pump(self, timing: Timing | None) -> None:
        """펌프 부품을 만든다. 펌프를 연결하지 않았으면 만들어만 두고 돌지 않는다."""
        # 펌프 경보는 펌프 기록 스레드가 따로 판정한다. 측정이 멈춰도 알릴 수 있어야 한다
        self.pump_alarms = AlarmEngine(self.storage, clock=self._clock, close_open=False)
        self.sim_breaker: FakeZigbee | None = None
        if not uses_mqtt(self.config.mode, self._env):
            self.sim_breaker = self._make_sim_breaker()
        self.pump = PumpController(
            self.config,
            self._pump_transport,
            Hooks(
                kv_get=self.storage.kv_get,
                kv_set=self.storage.kv_set,
                add_event=self.storage.add_event,
                on_change=self._push_live,
                on_new_alarm=self.system_restore_brightness,
                save_test=self.storage.set_test_pump,
                finish_test=self._finish_target,
                in_test=self.recorder.owns,
            ),
            self.pump_alarms,
            clock=self._clock,
            timing=timing,
        )
        self.pump_setup = PumpSetup(
            self.pump,
            self._apply_pump,
            lambda: self.recorder.current_test_id is not None,
        )
        self.collector.watcher = self._watch
        self.collector.pump_reading = self.pump.reading
        self.collector.detach = lambda: self.pump.enabled and self.pump.is_open
        self._follow_pump()

    def _watch(self, sample: Sample) -> None:
        """수집 스레드에서 저장보다 먼저 불린다. 저장이 막혀도 감시와 현재값은 이어진다."""
        self._latest = sample
        self.pump.on_sample(sample)

    def _make_sim_breaker(self) -> FakeZigbee:
        p = self.config.pump
        paired = [make_device(p.ieee_address, p.mqtt.device)] if p.ieee_address else []
        fake = FakeZigbee(p.mqtt.base_topic, clock=self._clock, devices=paired)
        fake.joins = [make_device(p.ieee_address or SIM_IEEE)]
        fake.breaker.memory = "off" if paired else "restore"
        fake.set_fault(**p.sim.model_dump())
        return fake

    def _pump_transport(self, controller: PumpController) -> Transport:
        if self.sim_breaker is not None:
            return LocalTransport(self.sim_breaker)
        m = self.config.pump.mqtt
        return PahoTransport(
            m.host,
            m.port,
            CLIENT_ID,
            zigbee.subscriptions(m.base_topic, m.device),
            will=(zigbee.set_topic(m.base_topic, m.device), zigbee.OFF_PAYLOAD),
        )

    def _follow_pump(self) -> None:
        """모의 모드: 펌프를 연결했으면 물이 펌프를 따라 돌고 멈춘다."""
        follow = getattr(self.ai, "follow_pump", None)
        if follow is None:
            return
        if not self.config.pump.enabled:
            follow(None)
        elif self.sim_breaker is not None:
            follow(self.sim_breaker.level)
        else:
            follow(lambda: float(self.pump.core.phase is Phase.ON))

    def system_restore_brightness(self) -> None:
        self.system.restore_brightness()

    def start(self) -> None:
        self.pump.start()  # 먼저 끄기부터 보낸다(지난 실행에서 켜져 있었을 수 있다)
        self.poller.poll_once()  # 첫 주기부터 수온이 보이도록 한 번 읽고 시작한다
        self.poller.start()
        self.collector.start()
        self.cloud.start()
        try:
            saved = self.storage.kv_get(KV_BRIGHTNESS)
            self.system.remember_brightness(int(saved) if saved else None)
        except Exception:
            log.exception("화면 밝기를 되살리지 못했습니다")
        self._clock_stop.clear()
        self._clock_thread = threading.Thread(
            target=self._watch_system_clock, name="flowrig-clock", daemon=True
        )
        self._clock_thread.start()

    def _watch_system_clock(self) -> None:
        """인터넷 시각 맞춤 상태를 가끔 읽어 둔다(수집 주기 안에서는 명령을 실행하지 않는다)."""
        while not self._clock_stop.is_set():
            try:
                self.system.refresh_clock()
            except Exception:
                log.exception("시각 상태 확인 오류")
            self._clock_stop.wait(CLOCK_REFRESH_S)

    def prepare_stop(self) -> None:
        """곧 끝난다. 열린 요청을 다 기다린 뒤 stop이 불리기 전에, 펌프부터 끄고 켜기를 막는다."""
        self.pump.end_soon()
        self.pump_setup.cancel()

    def stop(self) -> None:
        # 무엇보다 먼저 펌프를 끄고 꺼짐을 확인한다(최대 10초). 측정은 그동안 계속된다
        self.pump_setup.cancel()
        self.pump.close()
        self._clock_stop.set()
        if self._clock_thread is not None:
            self._clock_thread.join(timeout=10)
            self._clock_thread = None
        self.exporter.job.cancel()
        self.exporter.job.wait(timeout=30)
        self.cloud.stop()
        self.collector.stop()
        self.recorder.wait_idle(timeout=5)
        self.poller.stop()
        self.ai.close()
        self.temp_driver.close()

    # --- 주기 처리 -------------------------------------------------------------

    def add_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """주기마다 화면용 자료를 받을 함수를 등록한다. 수집 스레드에서 불린다."""
        self._listeners.append(callback)

    def _temp_silent_s(self, key: str) -> float:
        age = self.poller.last_ok_age_s(key)
        return self._clock() - self._started_mono if age is None else age

    def _on_sample(self, sample: Sample) -> None:
        test_id = self.recorder.current_test_id
        try:
            self._storage_status = self.recorder.status()
        except Exception:
            log.exception("저장 상태 확인 오류")
        try:
            conditions = build_conditions(
                self.config,
                sample,
                test_running=test_id is not None,
                comm_failing_s={
                    k: self.collector.failing_for_s(k) for k in self.config.channel_keys
                },
                temp_silent_s={k: self._temp_silent_s(k) for k in self.config.temperature_keys},
                storage=self._storage_status,
                flow_low_muted=self.pump.flow_low_muted(),
            )
            active = self.alarms.update(conditions, test_id)
            codes = {a.code for a in active}
            if codes - self._alarm_codes:
                self.system.restore_brightness()  # 새 경보가 나면 어둡게 한 화면을 다시 밝힌다
            self._alarm_codes = codes
        except Exception:
            log.exception("경보 판정 오류")
        sd_notify("WATCHDOG=1")  # 유닛이 감시(WatchdogSec)를 쓸 때만 뜻이 있다
        with self._lock:
            self._recent.append(sample)
        if self._latest is None or (sample.mono or 0.0) >= (self._latest.mono or 0.0):
            self._latest = sample
        payload = self._payload(sample)
        self._last_payload = payload
        self._notify(payload)

    def _push_live(self) -> None:
        """펌프 상태가 바뀌었다. 다음 측정을 기다리지 않고 화면에 알린다."""
        if self.pump.enabled:
            self._notify(self.status())

    def _notify(self, payload: dict[str, Any]) -> None:
        for callback in self._listeners:
            try:
                callback(payload)
            except Exception:
                log.exception("화면 전달 오류")

    def _test_info(self) -> dict[str, Any] | None:
        """진행 중인 시험. 저장 파일은 읽지 않는다: 저장이 막혀도 현재값과 경보는 나가야 한다."""
        t = self.recorder.current_test
        if t is None:
            return None
        # 경과 시간은 벽시계가 아니라 멈추지 않는 시계로 센다(시계가 맞춰져도 튀지 않는다)
        elapsed = self.recorder.elapsed_s() or 0.0
        return {**test_dict(t), "elapsed_s": round(elapsed, 1)}

    def _payload(self, sample: Sample | None) -> dict[str, Any]:
        cfg = self.config
        data: dict[str, Any] = {
            "mode": cfg.mode,
            "build": self.build,  # 화면이 갱신을 알아채고 새로 읽는 데 쓴다
            "version": self.tag,  # 출시 판 이름(v1.0.0). 개발 실행이면 None
            "pressure_unit": cfg.display.pressure_unit,
            "test": self._test_info(),
            "interrupted": test_dict(self.recorder.interrupted),
            "alarms": [
                {**a.as_dict(), "advice": alarm_advice(a.code, cfg)}
                for a in (*self.pump_alarms.active(), *self.alarms.active())
            ],
            # 펌프를 연결하지 않았으면 None. 항목은 PumpController.status 참조
            "pump": self.pump.status(),
            # 저장 상태: ok, failing, write_failures, free_bytes, low_space, integrity,
            # recovered_from, clock_suspect, backlog, lost_samples 등 (Recorder.status 참조)
            "storage": self._storage_status or self.recorder.status(),
            # 시각: synced(인터넷 시각과 맞음), manual(이번 부팅에서 손으로 맞춤), ok, suspect
            "clock": self.clock_state(),
            "lock": {"enabled": self.lock.enabled},  # 설정 잠금이 켜져 있는가
            "setup_done": self._setup_done_at is not None,  # 처음 설정을 마쳤는가(건너뜀 포함)
            "last_sample_age_s": None,  # 마지막 측정 주기가 끝난 뒤 지난 시간(멈춤 감시용)
            "ts": None,
            "values": None,
            "channels": None,
            "extras": [],
            "unused_sensors": list(self.config.unused_sensors),  # 추가하지 않은 센서
            "status": None,
        }
        if sample is not None:
            if sample.mono is not None:
                data["last_sample_age_s"] = round(max(0.0, self._clock() - sample.mono), 1)
            data["ts"] = to_iso(sample.ts)
            data["status"] = sample.status
            data["values"] = {
                "p_in_bar": sample.p_in_bar,
                "p_out_bar": sample.p_out_bar,
                "dp_bar": sample.dp_bar,
                "flow_lpm": sample.flow_lpm,
                "total_l": sample.total_l,
                "temp_in_c": sample.temp_in_c,
                "temp_tank_c": sample.temp_tank_c,
                "cond_us": sample.cond_us,
            }
            # 직접 입력한 센서. 설정을 막 바꾼 주기에는 이름이 어긋날 수 있어 이름으로 맞춘다
            data["extras"] = [
                {"name": e.name, "unit": e.unit, "value": v}
                for e, (label, v) in zip(cfg.extra_sensors, sample.extras.items(), strict=False)
                if label.startswith(e.label)
            ]
            data["channels"] = {
                key: {"state": r.state.value, "ma": r.ma} for key, r in sample.channels.items()
            }
        return data

    def status(self) -> dict[str, Any]:
        """현재값, 통신 상태, 진행 중 시험, 활성 경보."""
        return self._payload(self._latest)

    # --- 시험 -----------------------------------------------------------------

    def start_warnings(self) -> list[dict[str, str]]:
        """시험을 시작하기 전에 작업자가 알아야 할 것들(시작을 막지는 않는다)."""
        cfg = self.config
        with self._lock:
            sample = self._recent[-1] if self._recent else None
        out: dict[str, str] = {}
        if sample is None:
            out["NO_DATA"] = "아직 측정값이 들어오지 않았습니다"
        else:
            for key in cfg.channel_keys:
                reading = sample.channels.get(key)
                if reading is not None and reading.state in _STATE_WORDS:
                    out[_STATE_CODES[reading.state] + key] = (
                        f"{cfg.channels[key].name} 센서: {_STATE_WORDS[reading.state]}"
                    )
            for key, value in (("TT1", sample.temp_in_c), ("TT2", sample.temp_tank_c)):
                if value is None and key in cfg.temperature_keys:
                    out[f"TEMP_COMM_{key}"] = f"{cfg.temperature[key].name} 센서: 응답 없음"
            for label, value in sample.extras.items():
                if value is None:
                    out[f"EXTRA_{label}"] = f"{label} 센서: 값 없음"
        for alarm in (*self.pump_alarms.active(), *self.alarms.active()):
            out.setdefault(alarm.code, alarm.message)
        if cfg.pump.enabled and cfg.pump.stop_on_temp and not cfg.temperature_keys:
            out["PUMP_NO_TEMP"] = "수온 센서가 없어 물이 뜨거워져도 펌프가 멈추지 않습니다"
        clock = self.clock_state()
        if clock["ok"] is False or clock["suspect"]:
            out["CLOCK"] = (
                "장치 시각이 맞춰지지 않았습니다. 기록되는 날짜와 시각이 틀릴 수 있습니다"
            )
        return [{"code": code, "message": message} for code, message in out.items()]

    def start_test(
        self,
        name: str,
        condition: str | None,
        note: str | None,
        confirm: bool | None = None,
        pump: bool = False,
        target_duration_s: float | None = None,
        target_volume_l: float | None = None,
        requested_at: float | None = None,
    ) -> Test:
        """시험을 시작한다.

        pump이면 펌프를 켜고, 켜진 것이 확인된 뒤에 시험을 시작한다. 켜지 못하면 시험도
        시작하지 않는다. 목표(켜져 있던 시간, 흐른 양)에 닿으면 펌프를 끄고 시험을 마친다.

        confirm이 False이면 알릴 것(센서 이상 등)이 있을 때 시작하지 않고 RequestError
        (code confirm_required, warnings)를 낸다. True나 None이면 그대로 시작한다.
        """
        if confirm is False:
            warnings = self.start_warnings()
            if warnings:
                raise RequestError(
                    "확인할 것이 있습니다: " + ", ".join(w["message"] for w in warnings),
                    code="confirm_required",
                    warnings=warnings,
                )
        targets = target_duration_s is not None or target_volume_l is not None
        if not self.pump.enabled:
            if pump or targets:
                raise RequestError(
                    "펌프가 연결되어 있지 않습니다. 펌프 없이 시작하세요.", "pump_not_configured"
                )
            return self.recorder.start_test(name, condition, note)
        if targets and not pump and not self.pump.confirmed_on:
            raise RequestError(
                "목표를 정하려면 '펌프도 함께 켜기'를 골라야 합니다.", "target_needs_pump"
            )
        self.recorder.check_start(name)  # 시작하지 못할 것이 뻔하면 펌프를 켜지 않는다
        self.pump.begin_operation()
        try:
            return self._start_with_pump(
                (name, condition, note),
                TestRun(0, pump, target_duration_s, target_volume_l),
                requested_at,
            )
        finally:
            self.pump.end_operation()

    def _start_with_pump(
        self,
        what: tuple[str, str | None, str | None],
        run: TestRun,
        requested_at: float | None,
    ) -> Test:
        if not run.with_pump:
            return self._begin_with_run(what, run)
        else:
            mine = self.pump.turn_on(
                "test_start",
                requested_at,
                volume_target=run.target_volume_l is not None,
                in_operation=True,
            )
            try:
                if self.pump.generation != mine:
                    raise RequestError(
                        "펌프가 바로 멈춰 시험을 시작하지 않았습니다.", "pump_on_cancelled"
                    )
                return self._begin_with_run(what, run)
            except BaseException:
                self.pump.request_off("test_start_failed")
                raise

    def _begin_with_run(self, what: tuple[str, str | None, str | None], run: TestRun) -> Test:
        with self.recorder.changing:  # 시험과 그 펌프 기록이 함께 시작되게(그사이 끝내지 못하게)
            test = self.recorder.start_test(*what)
            run.test_id = test.id
            run.with_pump = run.with_pump or self.pump.confirmed_on
            self.pump.begin_test(run)
        try:
            self.storage.set_test_pump(test.id, run.as_dict())
            test = self.storage.get_test(test.id)
            self.recorder.refresh(test)
        except Exception:
            log.exception("시험의 펌프 목표를 저장하지 못했습니다. 잠시 뒤 다시 합니다")
        return test

    def stop_test(self, test_id: int, aborted: bool = False) -> Test:
        """시험을 끝낸다. 저장이 안 되더라도 펌프는 먼저 끈다.

        누름과 목표 도달이 겹쳐도 끝내기는 한 번에 하나만 한다. 시작한 때부터 저장되거나
        실패할 때까지 펌프는 켤 수 없다.
        """
        if self.recorder.current_test_id != test_id:
            with self.recorder.changing:
                if self.recorder.current_test_id != test_id:
                    return self._close_test(test_id, aborted)
        self.pump.begin_closing()
        try:
            run = self.pump.test
            # 목표에 닿아 이미 끈 시험이라도, 그 뒤에 다시 켜졌을 수 있으므로 꺼짐을 보고 정한다
            if run is None or run.end is None or not self.pump.confirmed_off:
                self.pump.request_off(run.end if run is not None and run.end else "test_end")
            with self.recorder.changing:
                if self.recorder.current_test_id != test_id:
                    return self.storage.get_test(test_id)  # 기다리는 동안 다른 쪽이 끝냈다
                return self._close_test(test_id, aborted)
        finally:
            self.pump.end_closing()

    def _close_test(self, test_id: int, aborted: bool) -> Test:
        run = self.pump.test
        extra = None
        if self.recorder.current_test_id == test_id:
            self.collector.flush()  # 이미 읽은 값까지 이 시험에 넣는다
            if run is not None:
                # 방금 보낸 끄기의 확인은 몇 초 걸린다. 그 뒤에 드러난 것은 펌프 쪽이 덧붙인다
                run.unconfirmed = run.unconfirmed or self.pump.stop_failed
                extra = {"pump": run.as_dict()}
        else:
            stored = self.storage.get_test(test_id).pump  # 중단된 채 남은 시험
            extra = None if stored is None else {"pump": stored}
        test = self.recorder.stop_test(test_id, aborted, extra)
        if run is not None and run.test_id == test_id:
            self.pump.end_test(run)
            try:
                self.storage.set_test_pump(test_id, run.as_dict())
                test = self.storage.get_test(test_id)
            except Exception:
                log.exception("시험의 펌프 기록을 저장하지 못했습니다")
        return test

    def _finish_target(self, run: TestRun) -> None:
        """목표에 닿은 시험을 마친다(펌프 기록 스레드에서 불린다)."""
        if not self.recorder.changing.acquire(blocking=False):
            return  # 화면에서 누른 끝내기가 저장을 기다리는 중이다. 못 하면 잠시 뒤 다시 온다
        try:
            if self.recorder.current_test_id != run.test_id:
                self.pump.end_test(run)
                return
            self.stop_test(run.test_id)
        finally:
            self.recorder.changing.release()
        note = " (펌프 정지 확인 안 됨)" if run.unconfirmed else ""
        self.pump.note(f"시험 {run.test_id}번: {CAUSE_TEXT[run.end]}로 마침{note}")
        self._push_live()

    def resume_test(self, test_id: int) -> Test:
        """중단된 시험을 이어서 기록한다. 펌프는 켜지 않는다(사람이 따로 켜야 한다).

        펌프의 다른 일(켜고 끄기 확인 등)과 겹치지 않는다: 확인하느라 돈 시간이 시험에 들어간다.
        """
        with self._operation(), self.recorder.changing:
            test = self.recorder.resume_test(test_id)
            if self.pump.enabled:
                self.pump.begin_test(TestRun.from_dict(test.id, test.pump))
        return test

    @contextlib.contextmanager
    def _operation(self) -> Iterator[None]:
        """이 일을 하는 동안 펌프를 켜지 못한다. 펌프를 연결하지 않았으면 아무 일도 하지 않는다."""
        if not self.pump.enabled:
            yield
            return
        self.pump.begin_operation()
        try:
            yield
        finally:
            self.pump.end_operation()

    def update_test(self, test_id: int, name: str | None, note: str | None) -> Test:
        test = self.storage.update_test(test_id, name, note)
        self.recorder.refresh(test)
        return test

    def delete_test(self, test_id: int) -> Test:
        """끝난 시험을 측정값·경보 내역과 함께 지운다. 진행 중·중단된 시험은 StorageError."""
        return self.recorder.delete_test(test_id)

    # --- 내보내기 --------------------------------------------------------------

    def usb_targets(self) -> list[Path]:
        """꽂혀 있는 USB 저장장치의 위치(쓸 수 있는 것만)."""
        found = []
        for root in self.usb_roots:
            if not root.is_dir():
                continue
            candidates = [p for p in root.iterdir() if p.is_dir()]
            # /media/<사용자>/<이름> 형태와 /media/<이름> 형태를 모두 본다
            candidates += [q for p in candidates for q in _subdirs(p)]
            found += [p for p in candidates if os.path.ismount(p) and os.access(p, os.W_OK)]
        return sorted(set(found))

    def export_test(self, test_id: int, path: str | None = None) -> tuple[Path, str]:
        """CSV를 USB(있으면)나 내보내기 폴더에 저장한다. (경로, 'usb'|'local').

        같은 폴더에 요약 CSV(이름 끝이 _요약.csv)도 함께 쓴다.
        """
        usb = self.usb_targets()
        if path is not None:
            target = Path(path).resolve()
            allowed = [p.resolve() for p in usb] + [self.config.export_dir.resolve()]
            if not any(target == a or a in target.parents for a in allowed):
                raise RequestError(
                    "USB 저장장치나 내보내기 폴더 안의 경로만 지정할 수 있습니다", code="bad_path"
                )
            kind = "local" if target == allowed[-1] or allowed[-1] in target.parents else "usb"
        elif usb:
            target, kind = usb[0] / "flowrig", "usb"
        else:
            target, kind = self.config.export_dir, "local"
        try:
            # 측정값 CSV와 요약 CSV(시험 정보·평균·경보 내역)를 함께 쓴다
            return self.exporter.write_test(test_id, target)[0], kind
        except OSError as exc:
            raise RequestError(f"CSV를 저장하지 못했습니다: {exc}", code="io") from exc

    # --- 설정 -----------------------------------------------------------------

    def apply_config(self, new_file_config: Config, reason: str = "설정 저장") -> bool:
        """설정을 파일에 저장하고 실행 중인 부품에 반영한다.

        다시 시작해야 적용되는 항목이 바뀌었으면 True를 돌려준다. new_file_config를 지금 설정
        (file_config)을 고쳐 만들었으면, 읽을 때부터 config_lock을 쥐고 불러야 한다.
        """
        with self.config_lock:
            old = self.file_config
            restart = any(getattr(old, f) != getattr(new_file_config, f) for f in RESTART_FIELDS)
            effective = apply_sim_env(new_file_config, self._env)
            if self.config_path is not None:
                save_config(new_file_config, self.config_path)
            self.file_config = new_file_config
            fresh = effective.model_copy(deep=True)
            for field in Config.model_fields:
                if field not in RESTART_FIELDS:
                    setattr(self.config, field, getattr(fresh, field))
            if calibration_changes(old, new_file_config):
                self._sensors_at = self._clock()  # 이 앞에 읽은 값으로는 영점을 맞추지 않는다
            self.storage.add_event("config", reason)
            for text in pump_limit_changes(old, new_file_config):
                self.storage.add_event("pump", text)
            self._follow_pump()
            self.cloud.poke()
            return restart

    def change_config(self, new_file_config: Config) -> bool:
        """화면에서 고친 설정: 바꿔도 되는지 보는 것부터 반영까지 한 번에 한다.

        그동안 시험도 시작하지 못한다: 시험은 시작한 때의 센서 설정으로 끝까지 잰다.
        """
        with self.config_lock, self.recorder.changing:
            self.check_config_change(new_file_config)
            sensors = pump_guard_changes(self.file_config, new_file_config, skip=("alarms", "pump"))
            if not sensors:  # 경보·정지 기준은 펌프가 돌거나 켜지는 중에도 바꾼다
                return self.apply_config(new_file_config)
            with self._pump_stays_off("센서 설정을 바꿀"):
                return self.apply_config(new_file_config)

    def restore_config(self, backup: Config, reason: str) -> bool:
        """백업의 설정을 되살린다. 백업을 읽은 뒤에 차단기 연결이나 잠금이 바뀌었으면 거절한다."""
        with self.config_lock, self.recorder.changing:
            self._refuse_during_test("설정을 되살릴")
            if install_level_changes(self.file_config, backup):
                raise RequestError("그사이 다른 설정이 바뀌었습니다. 다시 하세요.", "changed")
            return self.apply_config(backup, reason=reason)

    def _apply_pump(self, enabled: bool, ieee: str, reason: str) -> None:
        """차단기를 연결했거나(enabled) 연결을 끊었다. 설정 파일에 적고 바로 쓴다."""
        with self.config_lock:
            if enabled:
                self.pump_setup.need_sensors()  # 연결하는 동안 뺐을 수 있다
            new = self.file_config.model_copy(deep=True)
            new.pump.enabled, new.pump.ieee_address = enabled, ieee
            self.apply_config(new, reason=reason)
        self.pump.reopen()
        self._push_live()

    def _line_busy(self) -> bool:
        """측정이 통신선을 먼저 써야 하는가: 시험 중이거나, 펌프의 꺼짐이 확인되지 않았다."""
        pump = self.pump
        return self.recorder.current_test_id is not None or (
            pump.enabled and pump.is_open and not pump.confirmed_off
        )

    def _refuse_while_pump_runs(self, what: str) -> None:
        """도는 동안 센서 값의 뜻이 바뀌면 자동 정지가 실제 압력을 못 보게 된다."""
        if self.pump.may_run:
            raise RequestError(
                f"펌프가 켜져 있는 동안에는 {what} 수 없습니다. 펌프를 끄고 멈춘 뒤 하세요.",
                code="pump_running",
            )

    @contextlib.contextmanager
    def _pump_stays_off(self, what: str) -> Iterator[None]:
        """센서 값의 뜻을 바꾸는 동안: 펌프가 돌고 있으면 거절하고, 끝날 때까지 켜지 못하게 한다."""
        self._refuse_while_pump_runs(what)
        with self._operation():
            self._refuse_while_pump_runs(what)  # 보고 나서 막기까지 사이에 켰을 수 있다
            yield

    def check_config_change(self, new_file_config: Config) -> None:
        """시험 중에는 모듈 번호·범위·보정·영점을 바꾸지 못한다(측정값이 도중에 달라진다).

        펌프가 도는 동안에는 센서·통신 설정 전부를 바꾸지 못한다. 경보·정지 기준은 바꿀 수
        있고 바로 적용된다.
        """
        old = self.file_config
        if old.pump.enabled:
            if pump_guard_changes(old, new_file_config, skip=("alarms", "pump")):
                self._refuse_while_pump_runs("센서 설정을 바꿀")
            interval = new_file_config.sample_interval_s
            if interval != old.sample_interval_s and interval > PUMP_MAX_SAMPLE_INTERVAL_S:
                raise RequestError(
                    "펌프를 연결한 장치의 측정 주기는 "
                    f"{PUMP_MAX_SAMPLE_INTERVAL_S:g}초보다 길게 할 수 없습니다.",
                    code="bad_values",
                )
        if self.recorder.current_test_id is None:
            return
        changed = calibration_changes(self.file_config, new_file_config)
        if changed:
            raise RequestError(
                "시험 중에는 센서의 번호·범위·보정·영점을 바꿀 수 없습니다. "
                "시험을 종료한 뒤 하세요. "
                f"(바꾸려던 항목: {', '.join(changed)})",
                code="test_running",
            )

    # --- 설정 잠금 --------------------------------------------------------------

    def set_pin_hash(self, pin_hash: str) -> None:
        """설정 잠금 번호(암호화된 값)를 저장한다. 빈 문자열이면 잠금을 끈다."""
        with self.config_lock:
            new = self.file_config.model_copy(deep=True)
            new.security.pin_hash = pin_hash
            self.apply_config(new, reason="설정 잠금 켬" if pin_hash else "설정 잠금 끔")
        self.lock.lock_now()

    # --- 시각·밝기·장치 정보 -------------------------------------------------------

    def setup_state(self) -> dict[str, Any]:
        return {"done": self._setup_done_at is not None, "done_at": self._setup_done_at}

    def set_setup_done(self, done: bool, skipped: bool = False) -> dict[str, Any]:
        """처음 설정을 마쳤다고(또는 다시 해야 한다고) 적어 둔다. 설정 파일은 건드리지 않는다."""
        stamp = to_iso(self._wall_now()) if done else ""
        self.storage.kv_set(KV_SETUP_DONE, stamp)
        self._setup_done_at = stamp or None
        if done:
            self.storage.add_event("setup", "처음 설정 건너뜀" if skipped else "처음 설정 마침")
        else:
            self.storage.add_event("setup", "처음 설정을 다시 하도록 표시")
        return self.setup_state()

    def clock_state(self) -> dict[str, Any]:
        """장치 시각을 믿을 수 있는가. 명령을 실행하지 않고 읽어 둔 값만 쓴다."""
        info = self.system.clock_info()
        synced = info["ntp_synchronized"]
        ok = True if (synced or self._clock_manual) else (None if synced is None else False)
        return {
            "synced": synced,  # 인터넷 시각과 맞춰졌는가 (모르면 None)
            "manual": self._clock_manual,  # 이번에 켠 뒤 손으로 맞췄는가
            "ok": ok,  # False이면 화면에 '시각 확인 필요'를 띄운다
            "suspect": bool(self.storage.clock_suspect),  # 켤 때 시각이 마지막 기록보다 과거였다
        }

    def set_time(self, text: str, confirm: bool = False) -> dict[str, Any]:
        """장치 시각을 손으로 맞춘다. 시험 중이거나 인터넷 시각과 맞아 있으면 거부한다."""
        self._refuse_during_test("시각을 바꿀")
        try:
            if self.system.clock_info(max_age_s=0)["ntp_synchronized"]:
                raise RequestError(
                    "인터넷 시각과 이미 맞춰져 있어 손으로 바꿀 필요가 없습니다.", code="synced"
                )
            new = self.system.check_new_time(text, confirm)
            before = to_iso(self._wall_now())
            self.system.set_time(new)
        except DeviceError as exc:
            raise RequestError(str(exc), code=exc.code) from exc
        self._clock_manual = True
        self.storage.clock_suspect = False
        try:
            if self.system.boot_id:
                self.storage.kv_set(KV_CLOCK_MANUAL, self.system.boot_id)
            self.storage.add_event(
                "clock_set", f"시각을 손으로 맞춤: {before} → {new:%Y-%m-%d %H:%M:%S}"
            )
        except Exception:
            log.exception("시각 변경 기록 실패")
        return self.time_info()

    @staticmethod
    def _wall_now() -> datetime:
        return datetime.now().astimezone()

    def time_info(self) -> dict[str, Any]:
        now = self._wall_now()
        info = self.system.clock_info()
        return {
            "now": to_iso(now),
            "epoch": now.timestamp(),
            "timezone": now.tzname(),
            "utc_offset_min": int(now.utcoffset().total_seconds() // 60) if now.utcoffset() else 0,
            "ntp_enabled": info["ntp_enabled"],
            "ntp_synchronized": info["ntp_synchronized"],
            **{k: v for k, v in self.clock_state().items() if k != "synced"},
            # 손으로 맞출 수 있는가: 인터넷 시각과 맞아 있지 않고 시험 중이 아닐 때
            "can_set": not info["ntp_synchronized"] and self.recorder.current_test_id is None,
        }

    def set_brightness(self, percent: int, dim: bool = False) -> dict[str, Any]:
        try:
            out = self.system.set_brightness(percent, dim=dim)
        except DeviceError as exc:
            raise RequestError(str(exc), code=exc.code) from exc
        if not dim:
            try:
                self.storage.kv_set(KV_BRIGHTNESS, str(out["saved_percent"]))
            except Exception:
                log.exception("밝기 저장 실패")
        return out

    def power(self, action: str) -> None:
        """장치를 끄거나 다시 켠다. 실패하면 RequestError."""
        # 꺼진 뒤에는 적을 수 없으므로 먼저 적고, 못 껐으면 그 사실을 이어서 적는다
        what = "장치 끄기" if action == "poweroff" else "장치 다시 켜기"
        try:
            self.storage.add_event("power", what)
        except Exception:
            log.exception("전원 기록 실패")
        try:
            self.system.power(action)
        except DeviceError as exc:
            try:
                self.storage.add_event("power", f"{what} 실패: {exc}")
            except Exception:
                log.exception("전원 기록 실패")
            raise RequestError(str(exc), code=exc.code) from exc

    def info(self) -> dict[str, Any]:
        """지원·점검에 필요한 장치 정보 한 묶음."""
        health = self._storage_status or self.recorder.status()
        total, free = health.get("total_bytes"), health.get("free_bytes")
        cloud = self.cloud.status()
        counts: dict[str, Any] = {"tests": None, "alarms": None, "samples_written": None}
        try:
            counts = {
                "tests": self.storage.count_tests(),
                "alarms": self.storage.count_alarms(),
                # 지금까지 적은 측정값의 수(보관 기간이 지나 지워진 것도 센다)
                "samples_written": self.storage.max_sample_rowid(),
            }
        except Exception:
            log.exception("기록 수를 세지 못했습니다")
        return {
            "version": self.tag,
            "version_text": self.version_text,
            "program_version": __version__,
            "commit": self.build,
            "installed_at": self.installed_at,
            "mode": self.config.mode,
            "device_name": self.config.cloud.device_name,
            "cloud_code": cloud["code"],
            "cloud_state": cloud["state"],
            "addresses": lan_addresses(),
            "port": self.config.server.port,
            "lan_access": self.config.server.lan_access,
            "uptime_s": round(self._clock() - self._started_mono, 1),
            "disk": {
                "total_bytes": total,
                "free_bytes": free,
                "used_bytes": total - free if total is not None and free is not None else None,
                "low_space": health.get("low_space"),
            },
            "db_bytes": health.get("db_bytes"),
            "storage_ok": health.get("ok"),
            "counts": counts,
            "clock": self.clock_state(),
            "serial_port": getattr(self.ai, "port", None) or self.config.serial.port,
            "last_backup_at": self.exporter.last_backup_at(),
            **self.system.info(),
        }

    def _recent_within(self, seconds: float) -> list[Sample]:
        # 벽시계는 뛸 수 있으므로 멈추지 않는 시계로 거른다
        cutoff = self._clock() - seconds
        with self._lock:
            return [s for s in self._recent if s.mono is not None and s.mono >= cutoff]

    def _refuse_during_test(self, what: str) -> None:
        if self.recorder.current_test_id is not None:
            raise RequestError(
                f"시험 중에는 {what} 수 없습니다. 시험을 종료한 뒤 하세요.", code="test_running"
            )

    def zero(self, force: bool = False) -> dict[str, Any]:
        """영점 맞춤: 최근 10초 평균으로 PT1·PT2의 zero를 조정해 차압이 0이 되게 한다.

        force는 '펌프가 멈춘 것을 직접 확인했다'는 뜻이다. 유량을 읽지 못하거나, 유량이
        있거나, 차압이 큰 경우, 차단기의 상태를 모르는 경우에만 필요하다. 시험 중이거나, 방금
        맞춘 직후이거나, 차단기가 켜져 있다고 알려 오는 동안에는 force로도 안 된다.
        """
        with self.config_lock, self.recorder.changing:
            self._refuse_during_test("영점을 맞출")
            with self._pump_stays_off("영점을 맞출"):
                return self._zero(force)

    def _zero(self, force: bool) -> dict[str, Any]:
        if any(k in self.config.unused_sensors for k in PRESSURE_KEYS):
            raise RequestError(
                "전단 압력과 후단 압력 센서를 모두 추가해야 영점을 맞출 수 있습니다.",
                code="no_pressure",
            )
        if self.pump.enabled and not self.pump.confirmed_off and not force:
            raise RequestError(
                "차단기와 연락이 되지 않아 펌프가 멈췄는지 알 수 없습니다. "
                "펌프가 멈춘 것을 직접 확인했을 때만 진행하세요.",
                code="pump_unknown",
            )
        now = self._clock()
        if self._zeroed_at is not None and now - self._zeroed_at < ZERO_WINDOW_S:
            wait = max(1, round(ZERO_WINDOW_S - (now - self._zeroed_at)))
            raise RequestError(
                f"방금 영점을 맞췄습니다. {wait}초 뒤 다시 시도하세요.", code="just_zeroed"
            )
        changed = self._sensors_at
        samples = [
            s
            for s in self._recent_within(ZERO_WINDOW_S)
            if s.p_in_bar is not None
            and s.p_out_bar is not None
            and (changed is None or s.mono > changed)
        ]
        if len(samples) < ZERO_MIN_SAMPLES:
            if changed is not None and now - changed < ZERO_WINDOW_S:
                raise RequestError(
                    "방금 센서 설정을 바꿨습니다. 몇 초 뒤 다시 시도하세요.", code="just_changed"
                )
            raise RequestError(
                "최근 10초 동안의 압력 값이 부족합니다. 센서 상태를 확인하세요.",
                code="no_pressure",
            )
        flows = [s.flow_lpm for s in samples if s.flow_lpm is not None]
        flow = sum(flows) / len(flows) if flows else None
        p_in = sum(s.p_in_bar for s in samples) / len(samples)
        p_out = sum(s.p_out_bar for s in samples) / len(samples)
        dp = p_in - p_out
        if not force:
            if flow is None:
                raise RequestError(
                    "유량을 읽지 못해 펌프가 멈췄는지 알 수 없습니다. "
                    "펌프가 멈춘 것을 직접 확인했을 때만 진행하세요.",
                    code="flow_unknown",
                    dp_bar=dp,
                )
            if flow > ZERO_MAX_FLOW_LPM:
                raise RequestError(
                    f"유량이 {flow:.1f} L/min입니다. 펌프를 멈추고 유량이 0일 때 영점을 맞추세요.",
                    code="flow_not_zero",
                    flow_lpm=flow,
                    dp_bar=dp,
                )
            if abs(dp) > ZERO_MAX_DP_BAR:
                raise RequestError(
                    f"두 압력의 차이가 {abs(dp):.2f} bar로 큽니다. 펌프가 멈춰 있고 "
                    "밸브가 열려 있는지 확인하세요. 센서 차이가 맞다면 그대로 진행할 수 있습니다.",
                    code="dp_too_large",
                    flow_lpm=flow,
                    dp_bar=dp,
                )
        new = self.file_config.model_copy(deep=True)
        before = {k: new.channels[k].zero for k in PRESSURE_KEYS}
        # 차이를 반씩 나눠 두 센서에 준다 (zero는 각 채널의 단위)
        new.channels["PT1"].zero -= from_bar(dp / 2, new.channels["PT1"].unit)
        new.channels["PT2"].zero += from_bar(dp / 2, new.channels["PT2"].unit)
        after = {k: round(new.channels[k].zero, 6) for k in PRESSURE_KEYS}
        for k in PRESSURE_KEYS:
            new.channels[k].zero = after[k]
        if self.pump.enabled:
            # 압력을 크게 옮기면 자동 정지가 실제 압력을 못 본다. 성한 센서의 영점은 이만큼
            # 어긋나지 않는다
            far = [k for k in PRESSURE_KEYS if self._zero_bar(new, k) > ZERO_PUMP_LIMIT_BAR]
            if far:
                names = "·".join(new.channels[k].name for k in far)
                raise RequestError(
                    f"{names} 센서가 0에서 너무 멀리 어긋나 영점을 맞출 수 없습니다. "
                    "배관의 압력을 빼고 다시 해 보세요. 그래도 같으면 센서를 점검하세요.",
                    code="zero_too_large",
                    dp_bar=dp,
                )
        detail = (
            f"영점 맞춤: 차압 {dp:+.4f} bar → 0. "
            f"PT1 zero {before['PT1']:g} → {after['PT1']:g}, "
            f"PT2 zero {before['PT2']:g} → {after['PT2']:g}"
        )
        self.apply_config(new, reason=detail)
        # 보정 전 값으로 한 번 더 맞추지 않도록, 평균 구간(10초)이 지날 때까지 다시 받지 않는다
        self._zeroed_at = self._clock()
        log.info("%s", detail)
        return {"dp_before_bar": dp, "flow_lpm": flow, "zero_before": before, "zero_after": after}

    @staticmethod
    def _zero_bar(config: Config, key: str) -> float:
        ch = config.channels[key]
        return abs(to_bar(ch.zero, ch.unit))

    def measure_current(self, channel: str) -> dict[str, Any]:
        """최근 5초 동안의 보정 전 전류 평균(전류 보정 화면에서 쓴다)."""
        values = [
            r.ma_measured
            for s in self._recent_within(MEASURE_WINDOW_S)
            if (r := s.channels.get(channel)) is not None and r.ma_measured is not None
        ]
        if len(values) < 3:
            raise RequestError(f"{channel} 모듈에서 최근 값을 읽지 못했습니다", code="no_data")
        return {
            "channel": channel,
            "ma_measured": sum(values) / len(values),
            # 최근 5초의 최소·최대: 화면이 '값이 안정됐는가'를 보여 주는 데 쓴다
            "ma_min": min(values),
            "ma_max": max(values),
            "samples": len(values),
        }

    def calibrate_current(
        self, channel: str, measured_at_4: float, measured_at_20: float
    ) -> dict[str, Any]:
        """전류 2점 보정값을 계산해 저장한다."""
        with self.config_lock, self.recorder.changing:
            self._refuse_during_test("전류를 보정할")
            with self._pump_stays_off("전류를 보정할"):
                return self._calibrate(channel, measured_at_4, measured_at_20)

    def _calibrate(
        self, channel: str, measured_at_4: float, measured_at_20: float
    ) -> dict[str, Any]:
        try:
            gain, offset = two_point_calibration(measured_at_4, measured_at_20)
        except ValueError as exc:
            raise RequestError(str(exc), code="bad_values") from exc
        if not 0.8 <= gain <= 1.25 or abs(offset) > 2.0:
            raise RequestError(
                f"측정값이 4·20 mA에서 너무 멉니다(4 mA 측정 {measured_at_4:.3f}, "
                f"20 mA 측정 {measured_at_20:.3f}). 기준 전류와 배선을 확인하세요.",
                code="bad_values",
            )
        new = self.file_config.model_copy(deep=True)
        ch = new.channels[channel]
        before = {"cal_gain": ch.cal_gain, "cal_offset_mA": ch.cal_offset_mA}
        ch.cal_gain, ch.cal_offset_mA = round(gain, 6), round(offset, 5)
        after = {"cal_gain": ch.cal_gain, "cal_offset_mA": ch.cal_offset_mA}
        self.apply_config(
            new,
            reason=f"전류 보정 {channel}: gain {before['cal_gain']:g} → {ch.cal_gain:g}, "
            f"offset {before['cal_offset_mA']:g} → {ch.cal_offset_mA:g} mA",
        )
        return {"channel": channel, "before": before, "after": after}

    # --- 통신 점검 -------------------------------------------------------------

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            sample = self._recent[-1] if self._recent else None
        cfg, collector = self.config, self.collector
        used = [
            (key, ch.name, ch.unit_id, ch.unit, sample.channels.get(key) if sample else None)
            for key in cfg.channel_keys
            if (ch := cfg.channels[key])
        ]
        used += [
            (key, cfg.temperature[key].name, m.unit_id, "℃", collector.temp_readings.get(key))
            for key, m in cfg.temperature_modules.items()
        ]
        used += [
            (f"X{e.unit_id}", e.name, e.unit_id, e.unit, collector.extra_readings.get(e.unit_id))
            for e in cfg.extra_sensors
        ]
        modules = []
        for key, name, unit_id, unit, reading in used:
            st = collector.stats.get(key) or ModuleStats()
            entry = {
                "key": key,
                "name": name,
                "unit_id": unit_id,
                "state": reading.state.value if reading else ChannelState.NO_RESPONSE.value,
                "raw": reading.raw if reading else None,
                "ma": reading.ma if reading else None,
                "ma_measured": reading.ma_measured if reading else None,
                "value": reading.value if reading else None,
                "unit": unit,
                "last_response_ms": st.last_response_ms,
                "error_count": st.error_count,
                "failing_s": collector.failing_for_s(key),
            }
            if key in cfg.temperature_modules:
                entry["temp_c"] = self.poller.latest(key)
            modules.append(entry)
        assigned = {
            t.w1_id: key for key in cfg.temperature_keys if not (t := cfg.temperature[key]).module
        }
        try:
            found = self.temp_driver.list_sensors()
        except Exception:
            log.exception("수온 센서 목록 읽기 실패")
            found = []
        sensors = []
        for w1_id in sorted(set(found) | set(assigned)):
            key = assigned.get(w1_id)
            sensors.append(
                {
                    "w1_id": w1_id,
                    "assigned": key,
                    "present": w1_id in found,
                    "temp_c": self.poller.latest(key) if key else None,
                    "last_ok_age_s": self.poller.last_ok_age_s(key) if key else None,
                }
            )
        t = self.collector.timing
        return {
            "modules": modules,
            "temperature_sensors": sensors,
            "timing": {
                "cycles": t.cycles,
                "max_start_error_ms": t.max_start_error_s * 1000,
                "max_cycle_ms": t.max_cycle_s * 1000,
                "overruns": t.overruns,
                "total_gaps": t.total_gaps,  # 주기가 길게 끊겨 적산을 다 더하지 못한 횟수
            },
            "serial_port": getattr(self.ai, "port", None) or self.config.serial.port,
        }


_PUMP_LABELS = {
    "stop_pressure_bar": "정지 압력(bar)",
    "stop_pressure_delay_s": "정지 압력 지속 시간(초)",
    "stop_on_temp": "수온 높음에 정지",
    "stop_temp_c": "정지 수온(℃)",
    "stop_temp_delay_s": "정지 수온 지속 시간(초)",
    "stop_on_no_flow": "물이 흐르지 않으면 정지",
    "no_flow_lpm": "물 없음 기준(L/min)",
    "start_grace_s": "켠 뒤 물을 기다리는 시간(초)",
    "no_flow_delay_s": "물 끊김 지속 시간(초)",
    "stop_on_pressure_sensor": "압력 센서 이상에 정지",
    "stop_on_flow_sensor": "유량 센서 이상에 정지",
    "stop_on_temp_sensor": "수온 센서 이상에 정지",
    "stop_on_dp": "차압 높음에 정지",
    "running_w": "운전 중으로 보는 전력(W)",
    "min_off_s": "다시 켤 때까지의 시간(초)",
}


def pump_limit_changes(old: Config, new: Config) -> list[str]:
    """바뀐 펌프 기준을 기록에 남길 문장으로. 실행 중인 펌프에도 바로 적용된다."""

    def say(value: Any) -> str:
        if isinstance(value, bool):
            return "켬" if value else "끔"
        return "따로 정하지 않음" if value is None else f"{value:g}"

    before, after = old.pump.model_dump(), new.pump.model_dump()
    skip = ("enabled", "ieee_address", "mqtt", "sim")
    return [
        f"펌프 기준 변경: {_PUMP_LABELS.get(k, k)} {say(before[k])} → {say(after[k])}"
        for k in after
        if k not in skip and before[k] != after[k]
    ]


def _subdirs(path: Path) -> list[Path]:
    try:
        return [q for q in path.iterdir() if q.is_dir()]
    except OSError:
        return []


def build_runtime(config_path: Path, file_config: Config) -> Runtime:
    return Runtime(file_config, config_path, Storage(apply_sim_env(file_config).db_path))
