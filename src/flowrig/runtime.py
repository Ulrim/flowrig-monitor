"""실행 중인 프로그램 전체를 묶는다: 드라이버, 수집, 저장, 경보, 설정 변경.

API는 이 객체만 상대한다.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from flowrig.alarm import AlarmEngine, build_conditions
from flowrig.cloud import CloudSync
from flowrig.collector import Collector, Sample, TemperaturePoller
from flowrig.config import (
    PRESSURE_KEYS,
    TEMPERATURE_KEYS,
    Config,
    apply_sim_env,
    save_config,
)
from flowrig.convert import ChannelState, from_bar, two_point_calibration
from flowrig.drivers.base import AnalogInputDriver, TemperatureDriver
from flowrig.network import Network
from flowrig.recorder import Recorder
from flowrig.storage import Storage, Test, to_iso
from flowrig.update import read_version

log = logging.getLogger(__name__)

RECENT_SAMPLES = 120
ZERO_WINDOW_S = 10.0
ZERO_MIN_SAMPLES = 5
ZERO_MAX_FLOW_LPM = 0.5
MEASURE_WINDOW_S = 5.0
USB_ROOTS = (Path("/media"), Path("/run/media"))
# 바뀌면 프로그램을 다시 시작해야 적용되는 항목
RESTART_FIELDS = ("mode", "data_dir", "sample_interval_s", "serial", "server")


class RequestError(Exception):
    """요청을 수행할 수 없는 상태(값 부족 등). API에서 409로 돌려준다."""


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
        self.build = read_version()["commit"]
        self.collector = Collector(self.config, self.ai, self.poller, clock=clock)
        self.recorder = Recorder(self.config, storage, self.collector, clock=clock)
        self.alarms = AlarmEngine(storage, clock=clock)
        self.cloud = CloudSync(self.config, storage, self.status)
        self.network = Network()
        self.usb_roots: tuple[Path, ...] = USB_ROOTS
        self._lock = threading.Lock()
        self._recent: deque[Sample] = deque(maxlen=RECENT_SAMPLES)
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._last_payload: dict[str, Any] | None = None
        self._current_test: Test | None = None
        self.collector.subscribe(self._on_sample)
        storage.add_event("start", f"프로그램 시작 (모드: {self.config.mode})")

    # --- 시작·종료 -------------------------------------------------------------

    def start(self) -> None:
        self.poller.poll_once()  # 첫 주기부터 수온이 보이도록 한 번 읽고 시작한다
        self.poller.start()
        self.collector.start()
        self.cloud.start()

    def stop(self) -> None:
        self.cloud.stop()
        self.collector.stop()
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
            conditions = build_conditions(
                self.config,
                sample,
                test_running=test_id is not None,
                comm_failing_s={
                    k: self.collector.failing_for_s(k) for k in self.config.channel_keys
                },
                temp_silent_s={k: self._temp_silent_s(k) for k in TEMPERATURE_KEYS},
            )
            self.alarms.update(conditions, test_id)
        except Exception:
            log.exception("경보 판정 오류")
        with self._lock:
            self._recent.append(sample)
        payload = self._payload(sample)
        self._last_payload = payload
        for callback in self._listeners:
            try:
                callback(payload)
            except Exception:
                log.exception("화면 전달 오류")

    def _test_info(self) -> dict[str, Any] | None:
        test_id = self.recorder.current_test_id
        if test_id is None:
            self._current_test = None
            return None
        if self._current_test is None or self._current_test.id != test_id:
            self._current_test = self.storage.get_test(test_id)
        t = self._current_test
        started = datetime.fromisoformat(t.started_at)
        elapsed = (datetime.now().astimezone() - started).total_seconds()
        return {**test_dict(t), "elapsed_s": round(max(0.0, elapsed), 1)}

    def _payload(self, sample: Sample | None) -> dict[str, Any]:
        cfg = self.config
        data: dict[str, Any] = {
            "mode": cfg.mode,
            "build": self.build,  # 화면이 갱신을 알아채고 새로 읽는 데 쓴다
            "pressure_unit": cfg.display.pressure_unit,
            "test": self._test_info(),
            "interrupted": test_dict(self.recorder.interrupted),
            "alarms": [a.as_dict() for a in self.alarms.active()],
            "ts": None,
            "values": None,
            "channels": None,
            "status": None,
        }
        if sample is not None:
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
            data["channels"] = {
                key: {"state": r.state.value, "ma": r.ma} for key, r in sample.channels.items()
            }
        return data

    def status(self) -> dict[str, Any]:
        """현재값, 통신 상태, 진행 중 시험, 활성 경보."""
        with self._lock:
            sample = self._recent[-1] if self._recent else None
        return self._payload(sample)

    # --- 시험 -----------------------------------------------------------------

    def start_test(self, name: str, condition: str | None, note: str | None) -> Test:
        return self.recorder.start_test(name, condition, note)

    def stop_test(self, test_id: int, aborted: bool = False) -> Test:
        return self.recorder.stop_test(test_id, aborted)

    def resume_test(self, test_id: int) -> Test:
        return self.recorder.resume_test(test_id)

    def update_test(self, test_id: int, name: str | None, note: str | None) -> Test:
        test = self.storage.update_test(test_id, name, note)
        self._current_test = None  # 다음 주기에 새 이름을 다시 읽는다
        return test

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
        """CSV를 USB(있으면)나 내보내기 폴더에 저장한다. (경로, 'usb'|'local')."""
        usb = self.usb_targets()
        if path is not None:
            target = Path(path).resolve()
            allowed = [p.resolve() for p in usb] + [self.config.export_dir.resolve()]
            if not any(target == a or a in target.parents for a in allowed):
                raise RequestError("USB 저장장치나 내보내기 폴더 안의 경로만 지정할 수 있습니다")
            kind = "local" if target == allowed[-1] or allowed[-1] in target.parents else "usb"
        elif usb:
            target, kind = usb[0] / "flowrig", "usb"
        else:
            target, kind = self.config.export_dir, "local"
        try:
            return (
                self.storage.export_csv(test_id, target, self.config.display.pressure_unit),
                kind,
            )
        except OSError as exc:
            raise RequestError(f"CSV를 저장하지 못했습니다: {exc}") from exc

    # --- 설정 -----------------------------------------------------------------

    def apply_config(self, new_file_config: Config, reason: str = "설정 저장") -> bool:
        """설정을 파일에 저장하고 실행 중인 부품에 반영한다.

        다시 시작해야 적용되는 항목이 바뀌었으면 True를 돌려준다.
        """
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
        self.storage.add_event("config", reason)
        self.cloud.poke()
        return restart

    def _recent_within(self, seconds: float) -> list[Sample]:
        cutoff = time.time() - seconds
        with self._lock:
            return [s for s in self._recent if s.ts.timestamp() >= cutoff]

    def zero(self, force: bool = False) -> dict[str, Any]:
        """영점 맞춤: 최근 10초 평균으로 PT1·PT2의 zero를 조정해 차압이 0이 되게 한다."""
        samples = [
            s
            for s in self._recent_within(ZERO_WINDOW_S)
            if s.p_in_bar is not None and s.p_out_bar is not None
        ]
        if len(samples) < ZERO_MIN_SAMPLES:
            raise RequestError("최근 10초 동안의 압력 값이 부족합니다. 센서 상태를 확인하세요.")
        flows = [s.flow_lpm for s in samples if s.flow_lpm is not None]
        flow = sum(flows) / len(flows) if flows else None
        if not force and flow is not None and flow > ZERO_MAX_FLOW_LPM:
            raise RequestError(
                f"유량이 {flow:.1f} L/min입니다. 펌프를 멈추고 유량이 0일 때 영점을 맞추세요."
            )
        p_in = sum(s.p_in_bar for s in samples) / len(samples)
        p_out = sum(s.p_out_bar for s in samples) / len(samples)
        dp = p_in - p_out
        new = self.file_config.model_copy(deep=True)
        before = {k: new.channels[k].zero for k in PRESSURE_KEYS}
        # 차이를 반씩 나눠 두 센서에 준다 (zero는 각 채널의 단위)
        new.channels["PT1"].zero -= from_bar(dp / 2, new.channels["PT1"].unit)
        new.channels["PT2"].zero += from_bar(dp / 2, new.channels["PT2"].unit)
        after = {k: round(new.channels[k].zero, 6) for k in PRESSURE_KEYS}
        for k in PRESSURE_KEYS:
            new.channels[k].zero = after[k]
        detail = (
            f"영점 맞춤: 차압 {dp:+.4f} bar → 0. "
            f"PT1 zero {before['PT1']:g} → {after['PT1']:g}, "
            f"PT2 zero {before['PT2']:g} → {after['PT2']:g}"
        )
        self.apply_config(new, reason=detail)
        log.info("%s", detail)
        return {"dp_before_bar": dp, "flow_lpm": flow, "zero_before": before, "zero_after": after}

    def measure_current(self, channel: str) -> dict[str, Any]:
        """최근 5초 동안의 보정 전 전류 평균(전류 보정 화면에서 쓴다)."""
        values = [
            s.channels[channel].ma_measured
            for s in self._recent_within(MEASURE_WINDOW_S)
            if s.channels[channel].ma_measured is not None
        ]
        if len(values) < 3:
            raise RequestError(f"{channel} 모듈에서 최근 값을 읽지 못했습니다")
        return {
            "channel": channel,
            "ma_measured": sum(values) / len(values),
            "samples": len(values),
        }

    def calibrate_current(
        self, channel: str, measured_at_4: float, measured_at_20: float
    ) -> dict[str, Any]:
        """전류 2점 보정값을 계산해 저장한다."""
        try:
            gain, offset = two_point_calibration(measured_at_4, measured_at_20)
        except ValueError as exc:
            raise RequestError(str(exc)) from exc
        if not 0.8 <= gain <= 1.25 or abs(offset) > 2.0:
            raise RequestError(
                f"측정값이 4·20 mA에서 너무 멉니다(4 mA 측정 {measured_at_4:.3f}, "
                f"20 mA 측정 {measured_at_20:.3f}). 기준 전류와 배선을 확인하세요."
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
        modules = []
        for key in self.config.channel_keys:
            ch, st = self.config.channels[key], self.collector.stats[key]
            reading = sample.channels.get(key) if sample else None
            modules.append(
                {
                    "key": key,
                    "name": ch.name,
                    "unit_id": ch.unit_id,
                    "state": reading.state.value if reading else ChannelState.NO_RESPONSE.value,
                    "raw": reading.raw if reading else None,
                    "ma": reading.ma if reading else None,
                    "ma_measured": reading.ma_measured if reading else None,
                    "last_response_ms": st.last_response_ms,
                    "error_count": st.error_count,
                    "failing_s": self.collector.failing_for_s(key),
                }
            )
        assigned = {t.w1_id: key for key, t in self.config.temperature.items()}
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
            },
            "serial_port": getattr(self.ai, "port", None) or self.config.serial.port,
        }


def _subdirs(path: Path) -> list[Path]:
    try:
        return [q for q in path.iterdir() if q.is_dir()]
    except OSError:
        return []


def build_runtime(config_path: Path, file_config: Config) -> Runtime:
    return Runtime(file_config, config_path, Storage(apply_sim_env(file_config).db_path))
