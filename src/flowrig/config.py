"""설정 읽기·검증·저장."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ENV_CONFIG = "FLOWRIG_CONFIG"
# 오류 재현 스위치의 환경 변수: FLOWRIG_SIM_<항목 이름 대문자>
ENV_SIM_PREFIX = "FLOWRIG_SIM_"
SIM_LIST_SWITCHES = ("wire_break", "over_range", "no_response", "temp_no_response")
SIM_FLAG_SWITCHES = ("temp_spike", "flow_low", "dp_high", "p_in_high")

# 저장 형식(9절)이 이 태그들에 맞춰져 있으므로 채널 구성은 고정이다
CHANNEL_KEYS = ("PT1", "PT2", "FT1", "CT1")
# CT1(전도도)은 선택이다. channels에서 빼면 읽지 않고 화면·경보에도 나오지 않는다
REQUIRED_CHANNEL_KEYS = ("PT1", "PT2", "FT1")
TEMPERATURE_KEYS = ("TT1", "TT2")
PRESSURE_KEYS = ("PT1", "PT2")
# 화면에서 빼고 다시 추가할 수 있는 정해진 센서(CT1은 channels에 적으면 쓰고 지우면 안 쓴다)
OPTIONAL_SENSOR_KEYS = (*REQUIRED_CHANNEL_KEYS, *TEMPERATURE_KEYS)
PUMP_SENSOR_KEYS = ("PT1", "FT1")  # 펌프의 자동 정지가 기대는 센서
FLOW_LOW_CUT_LPM = 0.05  # 설정에 low_cut이 없을 때: 이 미만의 유량은 0으로 본다
PRESSURE_UNITS = ("bar", "kgf/cm2", "kPa")

DEFAULT_PATHS = (Path("config/config.yaml"), Path("/etc/flowrig/config.yaml"))


class ConfigError(Exception):
    """설정 파일을 찾지 못했거나 내용이 올바르지 않을 때."""


class _Model(BaseModel):
    # 오타 난 항목을 조용히 무시하지 않도록 모르는 항목은 거부한다
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class SerialConfig(_Model):
    # auto: 꽂혀 있는 USB-RS485 컨버터를 스스로 찾는다. 여러 개면 경로를 직접 적는다
    port: str = "auto"
    baudrate: int = Field(9600, gt=0)
    parity: Literal["N", "E", "O"] = "N"
    stopbits: Literal[1, 2] = 1
    timeout_s: float = Field(0.3, gt=0)


class ModbusAiConfig(_Model):
    function: Literal[3, 4] = 4
    # YAML에서는 register. BaseModel에 같은 이름의 속성이 있어 코드에서는 register_address로 쓴다
    register_address: int = Field(0, ge=0, le=0xFFFF, alias="register")
    count: int = Field(1, ge=1, le=4)
    raw_offset: float = 30000
    raw_per_mA: float = Field(249, gt=0)
    reads_per_sample: int = Field(5, ge=1, le=20)


class ChannelConfig(_Model):
    name: str
    unit_id: int = Field(ge=1, le=247)
    min: float
    max: float
    unit: str
    cal_gain: float = Field(1.0, gt=0)
    cal_offset_mA: float = 0.0
    zero: float = 0.0
    # 유량(FT1)에만 쓴다: 이 값 미만은 0으로 본다. 비우면 기본값(0.05 L/min)
    low_cut: float | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _check_range(self) -> ChannelConfig:
        if self.max <= self.min:
            raise ValueError("max는 min보다 커야 합니다")
        return self


class TemperatureModule(_Model):
    """수온을 전류(4~20 mA)로 내보내는 기기를 변환 모듈로 읽을 때. 유량계의 출력 2가 그렇다."""

    unit_id: int = Field(4, ge=1, le=247)
    min: float = 0.0  # 4 mA일 때의 수온(℃)
    max: float = 50.0  # 20 mA일 때의 수온(℃)

    @model_validator(mode="after")
    def _check_range(self) -> TemperatureModule:
        if self.max <= self.min:
            raise ValueError("max는 min보다 커야 합니다")
        return self


class TemperatureConfig(_Model):
    name: str
    w1_id: str
    offset: float = 0.0
    # 있으면 w1_id 대신 이 모듈에서 읽는다. w1_id는 되돌릴 때 쓰도록 남겨 둔다
    module: TemperatureModule | None = None


class ExtraSensor(_Model):
    """정해진 센서 말고 더 단 센서. 측정값과 함께 저장되고 CSV·요약에 나온다."""

    unit_id: int = Field(ge=1, le=247)
    name: str = Field(min_length=1, max_length=20)
    unit: str = Field("", max_length=12)
    min: float = 0.0  # 4 mA일 때의 값
    max: float = 100.0  # 20 mA일 때의 값

    @model_validator(mode="after")
    def _check_range(self) -> ExtraSensor:
        if self.max <= self.min:
            raise ValueError("max는 min보다 커야 합니다")
        return self

    @property
    def label(self) -> str:
        """기록과 CSV 머리글에 쓰는 이름: 수위(cm)."""
        return f"{self.name}({self.unit})" if self.unit else self.name


class DisplayConfig(_Model):
    # 센서(TPS20, 0~10 kgf/cm²) 명판 단위에 맞춘다
    pressure_unit: Literal["bar", "kgf/cm2", "kPa"] = "kgf/cm2"


class AlarmConfig(_Model):
    temp_high_c: float = 40.0
    flow_low_lpm: float = Field(1.0, ge=0)
    # 압력 기준은 bar로 적는다. 기본값은 표시 단위(kgf/cm²)로 딱 떨어지는 1 과 5 kgf/cm²
    dp_high_bar: float = Field(0.980665, gt=0)
    p_in_high_bar: float = Field(4.903325, gt=0)
    wire_break_mA: float = 3.6
    over_range_mA: float = 21.0
    module_timeout_s: float = Field(5, gt=0)
    temp_timeout_s: float = Field(10, gt=0)

    @model_validator(mode="after")
    def _check_current_limits(self) -> AlarmConfig:
        if self.over_range_mA <= self.wire_break_mA:
            raise ValueError("over_range_mA는 wire_break_mA보다 커야 합니다")
        return self


class RetentionConfig(_Model):
    idle_days: int = Field(30, ge=1)


class ServerConfig(_Model):
    port: int = Field(8080, ge=1, le=65535)
    lan_access: bool = False  # true이면 내부망의 다른 기기에서도 화면을 볼 수 있다
    # 숫자 주소(IP)·localhost·장치 이름(<이름>.local) 말고 다른 이름으로 접속해야 할 때만 적는다.
    # 예: 사내 DNS가 붙여 준 이름 [flowrig.factory.lan]
    allowed_hosts: list[str] = Field(default_factory=list, max_length=20)

    @property
    def host(self) -> str:
        return "0.0.0.0" if self.lan_access else "127.0.0.1"


class CloudConfig(_Model):
    """외부 저장소(Supabase)로 올리기."""

    enabled: bool = False
    # url·key·viewer_url을 비워 두면 프로그램에 들어 있는 값(flowrig.cloud의 DEFAULT_*)을 쓴다
    url: str = ""  # https://xxxx.supabase.co
    key: str = ""  # 공개용 키(publishable key). 비밀 키를 넣지 않는다
    device_name: str = Field("수류 시험장치", max_length=80)
    push_interval_s: float = Field(5.0, ge=1, le=3600)
    viewer_url: str = ""  # 외부에서 보는 웹 화면 주소(안내용)

    @model_validator(mode="after")
    def _check_url(self) -> CloudConfig:
        local = ("http://127.0.0.1", "http://localhost")  # 개발·점검용
        if self.url and not self.url.startswith(("https://", *local)):
            raise ValueError("cloud.url은 https://로 시작해야 합니다")
        return self


class SimConfig(_Model):
    """모의 모드 오류 재현 스위치."""

    wire_break: list[str] = Field(default_factory=list)  # 채널 전류 0 mA
    over_range: list[str] = Field(default_factory=list)  # 채널 전류 22 mA
    no_response: list[str] = Field(default_factory=list)  # 모듈 무응답
    temp_no_response: list[str] = Field(default_factory=list)  # 수온 센서 무응답 (TT1, TT2)
    temp_spike: bool = False  # 수온 급상승
    flow_low: bool = False  # 유량 0.3 L/min
    dp_high: bool = False  # 차압 1.3 bar
    p_in_high: bool = False  # 전단 압력 5.5 bar
    read_delay_ms: float = Field(0.0, ge=0)  # 모듈 한 번 읽는 데 걸리는 시간 흉내


class UpdateConfig(_Model):
    auto: bool = True  # 새 판이 나오면 스스로 설치한다(시험 중에는 미룬다)


class SecurityConfig(_Model):
    """설정 잠금(실수 방지용). 번호 자체는 저장하지 않고 암호화한 값만 둔다."""

    # 비어 있으면 잠금 없음. 번호를 잊었으면 이 값을 ""로 고치고 프로그램을 다시 시작한다
    pin_hash: str = Field("", max_length=300)


class PumpMqttConfig(_Model):
    """펌프 차단기 통신(Zigbee2MQTT)의 중계 주소. 이 장치 안의 것만 쓴다."""

    host: str = Field("127.0.0.1", min_length=1, max_length=100)
    port: int = Field(1883, ge=1, le=65535)
    base_topic: str = Field("zigbee2mqtt", pattern=r"^[A-Za-z0-9_-]+$", max_length=40)
    device: str = Field("flowrig_pump", pattern=r"^[A-Za-z0-9_-]+$", max_length=40)


class PumpSimConfig(_Model):
    """모의 모드에서 차단기·펌프의 고장을 흉내 내는 스위치(mode: sim일 때만 쓰임)."""

    unreachable: bool = False  # 차단기가 대답하지 않는다
    ignore_commands: bool = False  # 명령은 받지만 켜지거나 꺼지지 않는다
    keeps_running: bool = False  # 꺼졌다고 알리지만 펌프는 계속 돈다(접점이 붙음)
    dry_run: bool = False  # 돌지만 물이 흐르지 않는다
    standby: bool = False  # 전원은 켜졌지만 펌프 스스로 멈춰 있다
    delay_s: float = Field(0.2, ge=0, le=60)  # 명령·대답이 걸리는 시간
    # 차단기 자체 타이머의 동작: standard(0.1초 단위), tuya(초 단위, 끝나면 뒤집힘), none
    firmware: Literal["standard", "tuya", "none"] = "none"


class PumpConfig(_Model):
    """펌프(전동 차단기) 켜고 끄기와 자동 정지 기준.

    enabled와 ieee_address는 화면의 '차단기 연결하기'가 적는다(손으로 켜지 않는다).
    """

    enabled: bool = False
    ieee_address: str = Field("", pattern=r"^(0x[0-9a-f]{16})?$")
    mqtt: PumpMqttConfig = Field(default_factory=PumpMqttConfig)

    # --- 자동 정지 기준. 압력은 bar(화면에서는 표시 단위) ---
    # 이 펌프는 최대 4.0 kgf/cm² 근처까지만 오르므로 압력 경보(5 kgf/cm²)와 따로 둔다
    stop_pressure_bar: float = Field(3.432328, gt=0, le=9.80665)  # 3.5 kgf/cm²
    stop_pressure_delay_s: float = Field(2, ge=0, le=30)
    stop_on_temp: bool = True
    stop_temp_c: float | None = Field(None, gt=0, le=100)  # 비우면 수온 경보 기준을 따른다
    stop_temp_delay_s: float = Field(10, ge=0, le=300)
    stop_on_no_flow: bool = True
    no_flow_lpm: float = Field(0.5, gt=0, le=25)  # 이보다 적으면 '물이 흐르지 않음'
    start_grace_s: float = Field(60, ge=10, le=300)  # 켠 뒤 첫 물이 나올 때까지 기다리는 시간
    no_flow_delay_s: float = Field(15, ge=5, le=300)  # 물이 흐르다 끊긴 뒤 멈출 때까지
    stop_on_pressure_sensor: bool = True
    pressure_sensor_delay_s: float = Field(5, ge=1, le=60)
    stop_on_flow_sensor: bool = True
    flow_sensor_delay_s: float = Field(10, ge=1, le=120)
    stop_on_temp_sensor: bool = False
    temp_sensor_delay_s: float = Field(30, ge=1, le=300)
    stop_on_dp: bool = False  # 차압은 필터 시험의 정상적인 끝이라 경보만 낸다
    stop_dp_delay_s: float = Field(10, ge=0, le=300)
    volume_unknown_delay_s: float = Field(10, ge=1, le=120)  # 목표 유량이 있는데 셀 수 없을 때
    # --- 펌프 특성 ---
    running_w: float = Field(30, gt=0, le=2000)  # 이 이상이면 '운전 중', 아래면 '대기'
    min_off_s: float = Field(30, ge=10, le=300)  # 끈 뒤 다시 켤 때까지(인버터 보호)
    sim: PumpSimConfig = Field(default_factory=PumpSimConfig)

    @model_validator(mode="after")
    def _check_device(self) -> PumpConfig:
        if self.enabled and not self.ieee_address:
            raise ValueError("pump.enabled를 켜려면 차단기 주소(ieee_address)가 있어야 합니다")
        return self


class Config(_Model):
    mode: Literal["real", "sim"] = "real"
    data_dir: Path = Path("/var/lib/flowrig")  # flowrig.db와 export/가 놓이는 곳
    sample_interval_s: float = Field(1.0, gt=0)
    serial: SerialConfig = Field(default_factory=SerialConfig)
    modbus_ai: ModbusAiConfig = Field(default_factory=ModbusAiConfig)
    channels: dict[str, ChannelConfig]
    temperature: dict[str, TemperatureConfig]
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    alarms: AlarmConfig = Field(default_factory=AlarmConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    update: UpdateConfig = Field(default_factory=UpdateConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    pump: PumpConfig = Field(default_factory=PumpConfig)
    extra_sensors: list[ExtraSensor] = Field(default_factory=list, max_length=10)
    # 추가하지 않은 센서: 읽지 않고 화면·경보에도 나오지 않는다. 범위와 보정값은 그대로 둔다
    unused_sensors: list[Literal["PT1", "PT2", "FT1", "TT1", "TT2"]] = Field(default_factory=list)
    sim: SimConfig = Field(default_factory=SimConfig)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "flowrig.db"

    @property
    def channel_keys(self) -> tuple[str, ...]:
        """쓰는 채널. 순서는 CHANNEL_KEYS를 따른다."""
        return tuple(k for k in CHANNEL_KEYS if k in self.channels and k not in self.unused_sensors)

    @property
    def temperature_keys(self) -> tuple[str, ...]:
        """쓰는 수온 센서."""
        return tuple(k for k in TEMPERATURE_KEYS if k not in self.unused_sensors)

    @property
    def temperature_modules(self) -> dict[str, TemperatureModule]:
        """변환 모듈로 읽는 수온(유량계 출력). 없으면 빈 묶음."""
        return {k: t.module for k in self.temperature_keys if (t := self.temperature[k]).module}

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "export"

    @model_validator(mode="after")
    def _check_cross_references(self) -> Config:
        missing = [k for k in REQUIRED_CHANNEL_KEYS if k not in self.channels]
        unknown = [k for k in self.channels if k not in CHANNEL_KEYS]
        if missing or unknown:
            raise ValueError(
                f"channels에는 {', '.join(REQUIRED_CHANNEL_KEYS)}가 있어야 하고, "
                "그 밖에는 CT1(전도도)만 더할 수 있습니다"
            )
        if set(self.temperature) != set(TEMPERATURE_KEYS):
            raise ValueError(
                f"temperature에는 {', '.join(TEMPERATURE_KEYS)}가 정확히 있어야 합니다"
            )
        for key in PRESSURE_KEYS:
            if self.channels[key].unit not in PRESSURE_UNITS:
                raise ValueError(
                    f"channels.{key}.unit은 {', '.join(PRESSURE_UNITS)} 중 하나여야 합니다"
                )
        seen: dict[int, str] = {}
        for key in self.channel_keys:
            ch = self.channels[key]
            if ch.unit_id in seen:
                raise ValueError(
                    f"채널 {seen[ch.unit_id]}와 {key}의 국번(unit_id)이 {ch.unit_id}로 같습니다"
                )
            seen[ch.unit_id] = key
        for key, module in self.temperature_modules.items():
            unit = module.unit_id
            if unit in seen:
                raise ValueError(f"{seen[unit]}와 {key}의 모듈 번호(unit_id)가 {unit}로 같습니다")
            seen[unit] = key
        for extra in self.extra_sensors:
            if extra.unit_id in seen:
                raise ValueError(
                    f"{seen[extra.unit_id]}와 {extra.name}의 모듈 번호(unit_id)가 "
                    f"{extra.unit_id}로 같습니다"
                )
            seen[extra.unit_id] = extra.name
        ids = [t.w1_id for k in self.temperature_keys if not (t := self.temperature[k]).module]
        if len(ids) != len(set(ids)):
            raise ValueError("수온 센서 고유번호(w1_id)가 겹칩니다")
        if self.pump.enabled and any(k in self.unused_sensors for k in PUMP_SENSOR_KEYS):
            raise ValueError("펌프를 쓰는 동안에는 전단 압력과 유량 센서가 있어야 합니다")
        for field in ("wire_break", "over_range", "no_response"):
            for key in getattr(self.sim, field):
                if key not in self.channels:
                    raise ValueError(f"sim.{field}의 '{key}'는 channels에 없는 채널입니다")
        for key in self.sim.temp_no_response:
            if key not in self.temperature:
                raise ValueError(f"sim.temp_no_response의 '{key}'는 temperature에 없는 센서입니다")
        return self


# 설치 수준 항목: 장치의 설정 파일에서만 바꾼다. 화면·API(PUT /api/config)로는 바꿀 수 없다.
# (데이터 위치, 실기/모의 전환, 통신 포트, 접속 포트, 외부 저장소 주소·키 등)
INSTALL_LEVEL_KEYS = (
    "mode",
    "data_dir",
    "serial",
    "server.port",
    "server.allowed_hosts",
    "cloud.url",
    "cloud.key",
    "cloud.viewer_url",
    "security",
    "sim",
    # 어느 차단기를 쓰는가는 화면의 '차단기 연결하기'만 바꾼다(백업에서도 되살리지 않는다)
    "pump.enabled",
    "pump.ieee_address",
    "pump.mqtt",
    "pump.sim",
)
# 시험 중에는 바꿀 수 없는 채널·수온 항목(측정값이 시험 도중에 달라진다)
CHANNEL_CALIBRATION_FIELDS = (
    "unit_id",
    "min",
    "max",
    "unit",
    "cal_gain",
    "cal_offset_mA",
    "zero",
    "low_cut",
)
TEMPERATURE_SOURCE_FIELDS = ("w1_id", "offset", "module")


# 펌프를 쓰는 장치의 측정 주기 상한. 측정이 뜸하면 자동 정지가 그만큼 늦는다
PUMP_MAX_SAMPLE_INTERVAL_S = 2.0
# 펌프를 지키는 판단이 기대는 설정. 하나라도 틀리면 실제로는 위험한데 화면에는 정상으로 보인다
PUMP_GUARD_FIELDS = (
    "mode",
    "sample_interval_s",
    "serial",
    "modbus_ai",
    "channels",
    "temperature",
    "extra_sensors",
    "unused_sensors",
    "alarms",
    "pump",
)


def pump_guard_changes(old: Config, new: Config, skip: tuple[str, ...] = ()) -> list[str]:
    """펌프 자동 정지에 영향을 주는 설정 묶음 가운데 달라진 것들.

    항목을 하나하나 적지 않고 묶음째 비교한다. 새 항목이 생겨도 빠뜨리지 않는다.
    """
    return [f for f in PUMP_GUARD_FIELDS if f not in skip and getattr(old, f) != getattr(new, f)]


def _dig(config: Config, dotted: str) -> object:
    value: object = config
    for part in dotted.split("."):
        value = getattr(value, part)
    return value


def install_level_changes(old: Config, new: Config) -> list[str]:
    """old와 new 사이에 값이 달라진 설치 수준 항목의 이름들."""
    return [key for key in INSTALL_LEVEL_KEYS if _dig(old, key) != _dig(new, key)]


def keep_install_level(current: Config, incoming: Config) -> Config:
    """incoming의 설치 수준 항목을 current의 값으로 되돌린 새 Config (백업에서 되살릴 때)."""
    data = incoming.model_dump(mode="json", by_alias=True)
    now = current.model_dump(mode="json", by_alias=True)
    for key in INSTALL_LEVEL_KEYS:
        parts = key.split(".")
        src, dst = now, data
        for part in parts[:-1]:
            src, dst = src[part], dst[part]
        dst[parts[-1]] = src[parts[-1]]
    return parse_config(data)


def calibration_changes(old: Config, new: Config) -> list[str]:
    """측정값이 달라지는 센서 설정(모듈 번호·범위·보정·영점) 가운데 바뀐 것("PT1.zero" 꼴)."""
    changed = []
    for key in sorted(set(old.channels) | set(new.channels)):
        a, b = old.channels.get(key), new.channels.get(key)
        if a is None or b is None:
            changed.append(key)
            continue
        changed += [
            f"{key}.{f}" for f in CHANNEL_CALIBRATION_FIELDS if getattr(a, f) != getattr(b, f)
        ]
    changed += [
        f"{key}.{f}"
        for key in TEMPERATURE_KEYS
        for f in TEMPERATURE_SOURCE_FIELDS
        if getattr(old.temperature[key], f) != getattr(new.temperature[key], f)
    ]
    if old.modbus_ai != new.modbus_ai:
        changed.append("modbus_ai")
    if old.extra_sensors != new.extra_sensors:
        changed.append("직접 입력한 센서")
    changed += sorted(set(old.unused_sensors) ^ set(new.unused_sensors))
    return changed


def sensor_names(config: Config) -> dict[str, str]:
    """sensor_texts의 이름표를 화면에서 부르는 이름으로 바꾸는 표."""
    fixed = {**config.channels, **config.temperature}
    return {key: f"{key} {s.name}" for key, s in fixed.items()}


def sensor_texts(config: Config) -> dict[str, str]:
    """쓰는 센서마다 측정값을 정하는 설정을 사람이 읽을 글로 적은 것.

    정해진 센서는 이름이 아니라 PT1 같은 이름표로 구분한다. 이름만 바꾼 것은 바뀐 것이 아니다.
    """
    out = {}
    for key in config.channel_keys:
        ch = config.channels[key]
        text = f"{ch.unit_id}번 {ch.min:g}~{ch.max:g} {ch.unit}"
        if (ch.cal_gain, ch.cal_offset_mA) != (1, 0):
            text += f" 보정 {ch.cal_gain:g}/{ch.cal_offset_mA:g}"
        if ch.zero:
            text += f" 영점 {ch.zero:g}"
        if ch.low_cut not in (None, FLOW_LOW_CUT_LPM):
            text += f" {ch.low_cut:g} 미만은 0"
        out[key] = text
    for key in config.temperature_keys:
        t = config.temperature[key]
        m = t.module
        text = f"{m.unit_id}번 {m.min:g}~{m.max:g} ℃" if m else t.w1_id
        out[key] = f"{text} 보정 {t.offset:g}" if t.offset else text
    for e in config.extra_sensors:
        label = e.label if e.label not in out else f"{e.label} {e.unit_id}번"
        out[label] = f"{e.unit_id}번 {e.min:g}~{e.max:g}"
    return out


_KOREAN_MESSAGES = {
    "missing": "필수 항목이 없습니다",
    "extra_forbidden": "알 수 없는 항목입니다 (오타인지 확인하세요)",
    "float_parsing": "숫자여야 합니다",
    "float_type": "숫자여야 합니다",
    "int_parsing": "정수여야 합니다",
    "int_type": "정수여야 합니다",
    "int_from_float": "정수여야 합니다",
    "bool_parsing": "true 또는 false여야 합니다",
    "bool_type": "true 또는 false여야 합니다",
    "string_type": "문자열이어야 합니다",
    "dict_type": "하위 항목을 가진 묶음이어야 합니다",
    "model_type": "하위 항목을 가진 묶음이어야 합니다",
    "list_type": "목록이어야 합니다",
    "json_invalid": "JSON 형식이 잘못되었습니다",
}
_KOREAN_LIMITS = {
    "greater_than": ("gt", "{}보다 커야 합니다"),
    "greater_than_equal": ("ge", "{} 이상이어야 합니다"),
    "less_than": ("lt", "{}보다 작아야 합니다"),
    "less_than_equal": ("le", "{} 이하여야 합니다"),
    "string_too_long": ("max_length", "{}자 이하여야 합니다"),
    "string_too_short": ("min_length", "{}자 이상이어야 합니다"),
    "too_long": ("max_length", "{}개 이하여야 합니다"),
    "string_pattern_mismatch": ("pattern", "형식이 맞지 않습니다"),
}


def describe_error(err: Mapping) -> str:
    """pydantic 검증 오류 한 건을 한국어 사유로 바꾼다."""
    kind = err["type"]
    ctx = err.get("ctx") or {}
    if kind in _KOREAN_MESSAGES:
        return _KOREAN_MESSAGES[kind]
    if kind in _KOREAN_LIMITS:
        key, text = _KOREAN_LIMITS[kind]
        return text.format(ctx.get(key))
    if kind == "literal_error":
        return f"{ctx.get('expected')} 중 하나여야 합니다"
    if kind == "value_error" and "error" in ctx:
        return str(ctx["error"])
    return err["msg"]


def format_validation_error(exc: ValidationError) -> list[str]:
    """검증 오류를 '항목: 사유' 형태의 한국어 문장 목록으로 바꾼다."""
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(전체)"
        lines.append(f"{loc}: {describe_error(err)}")
    return lines


def parse_config(data: object) -> Config:
    """딕셔너리를 검증해 Config로 만든다. 실패하면 ConfigError."""
    if not isinstance(data, dict):
        raise ConfigError("설정 파일의 최상위는 '항목: 값' 형태여야 합니다")
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        reasons = "\n".join(f"  - {line}" for line in format_validation_error(exc))
        raise ConfigError(f"설정이 올바르지 않습니다:\n{reasons}") from exc


def find_config_path(explicit: str | os.PathLike | None = None) -> Path:
    """설정 파일 위치를 정한다: 인자 → 환경 변수 → ./config → /etc/flowrig."""
    chosen = explicit or os.environ.get(ENV_CONFIG)
    if chosen:
        path = Path(chosen)
        if not path.is_file():
            raise ConfigError(f"설정 파일이 없습니다: {path}")
        return path
    for path in DEFAULT_PATHS:
        if path.is_file():
            return path
    searched = ", ".join(str(p) for p in DEFAULT_PATHS)
    raise ConfigError(
        f"설정 파일을 찾지 못했습니다 (찾은 위치: {searched}).\n"
        "config/config.example.yaml을 config/config.yaml로 복사한 뒤 다시 실행하세요."
    )


def load_config(path: str | os.PathLike) -> Config:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"설정 파일을 읽지 못했습니다: {path} ({exc})") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"설정 파일의 YAML 형식이 잘못되었습니다: {path}\n{exc}") from exc
    try:
        return parse_config(data)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def config_file_data(config: Config) -> dict:
    """파일에 적을 내용. 펌프를 쓰지 않으면 pump 묶음을 아예 적지 않는다.

    모르는 항목을 거부하는 옛 판으로 되돌아가도(갱신 실패 등) 설정을 읽을 수 있게 하려는 것이다.
    """
    data = config.model_dump(mode="json", by_alias=True)
    if config.pump == PumpConfig():
        data.pop("pump")
    for sensor in data["temperature"].values():
        if sensor["module"] is None:  # 쓰지 않으면 적지 않는다: 이전 판도 읽을 수 있다
            del sensor["module"]
    if not data["extra_sensors"]:
        del data["extra_sensors"]
    if not data["unused_sensors"]:
        del data["unused_sensors"]
    return data


class ModuleInUseError(ConfigError):
    """그 번호를 다른 센서가 쓰고 있다. 그 센서를 빼도 되는지 사람이 정해야 한다."""

    def __init__(self, unit_id: int, name: str) -> None:
        super().__init__(f"{unit_id}번은 지금 {name} 센서가 쓰고 있습니다")
        self.name = name


def assign_module(
    config: Config,
    unit_id: int | None,
    key: str | None = None,
    extra: dict | None = None,
    limits: tuple[float, float] | None = None,
    moved_from: int | None = None,
    replace: bool = False,
) -> Config:
    """모듈 번호 하나에 어떤 센서가 달렸는지 정한 새 Config. 추가하지 않았던 센서는 추가된다.

    key는 정해진 센서(PT1·PT2·FT1·CT1·TT1·TT2), extra는 직접 적은 센서다. 둘 다 없으면 그 번호의
    센서를 뺀다. unit_id 없이 수온을 고르면 모듈이 아니라 DS18B20으로 읽는다. 그 번호를 쓰던
    센서는 이 센서가 쓰던 번호로 옮긴다(서로 바뀐다). 옮길 번호가 없으면 거절하고, replace면
    뺀다. 다른 번호를 지어내지 않는다: 그 번호의 모듈 값이 엉뚱한 센서로 기록된다.
    limits는 4 mA·20 mA일 때의 값, moved_from은 직접 적은 센서가 지금까지 쓰던 번호.
    """
    data = config.model_dump(mode="json", by_alias=True)
    channels, temps, unused = data["channels"], data["temperature"], data["unused_sensors"]
    if key is not None and key not in channels and key not in temps:
        raise ConfigError(f"모르는 센서입니다: {key}")
    if unit_id is None:
        if key not in temps:
            raise ConfigError("모듈 번호를 고르세요")
        temps[key]["module"] = None
        data["unused_sensors"] = [k for k in unused if k != key]
        return parse_config(data)

    # 쓰는 센서마다 모듈 번호를 적어 둔 묶음(정해진 센서만). 안 쓰는 센서의 번호는 빈 번호다
    slots = {k: ch for k, ch in channels.items() if k not in unused}
    slots |= {k: t["module"] for k, t in temps.items() if t["module"] and k not in unused}
    extras = [e for e in data["extra_sensors"] if e["unit_id"] != moved_from]
    before = moved_from if key is None else slots[key]["unit_id"] if key in slots else None
    for name, slot in slots.items():
        if slot["unit_id"] != unit_id or name == key:
            continue
        if key is None and extra is None:
            unused = [*unused, name]
            continue
        if before:
            slot["unit_id"] = before
        elif replace and name in OPTIONAL_SENSOR_KEYS:
            unused = [*unused, name]
        else:
            raise ModuleInUseError(unit_id, (channels.get(name) or temps.get(name))["name"])
    for other in [e for e in extras if e["unit_id"] == unit_id]:
        if before and before != unit_id:
            other["unit_id"] = before
        elif key is None or replace:  # 직접 적은 센서를 고치거나 빼는 것이면 묻지 않는다
            extras.remove(other)
        else:
            raise ModuleInUseError(unit_id, other["name"])

    if key is not None:
        if key in temps:
            temps[key]["module"] = temps[key]["module"] or TemperatureModule().model_dump()
        target = channels[key] if key in channels else temps[key]["module"]
        target["unit_id"] = unit_id
        if limits is not None:
            target["min"], target["max"] = limits
        unused = [k for k in unused if k != key]
    elif extra is not None:
        extras.append({**extra, "unit_id": unit_id})
    data["unused_sensors"] = unused
    data["extra_sensors"] = sorted(extras, key=lambda e: e["unit_id"])
    return parse_config(data)


def remove_sensor(config: Config, key: str) -> Config:
    """정해진 센서를 뺀 새 Config. 범위와 보정값은 남아 있어 다시 추가하면 그대로 쓴다."""
    if key not in OPTIONAL_SENSOR_KEYS:
        raise ConfigError(f"모르는 센서입니다: {key}")
    data = config.model_dump(mode="json", by_alias=True)
    data["unused_sensors"] = sorted({*data["unused_sensors"], key})
    return parse_config(data)


def save_config(config: Config, path: str | os.PathLike) -> None:
    """설정을 저장한다. 임시 파일에 쓴 뒤 바꿔치기해 도중에 꺼져도 깨지지 않게 한다."""
    path = Path(path)
    text = yaml.safe_dump(config_file_data(config), allow_unicode=True, sort_keys=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def apply_sim_env(config: Config, env: Mapping[str, str] | None = None) -> Config:
    """환경 변수로 준 오류 재현 스위치를 설정에 덮어쓴 새 Config를 돌려준다."""
    env = os.environ if env is None else env
    sim = config.sim.model_dump()
    for name in SIM_LIST_SWITCHES:
        if (var := ENV_SIM_PREFIX + name.upper()) in env:
            sim[name] = _split(env[var])
    for name in SIM_FLAG_SWITCHES:
        if (var := ENV_SIM_PREFIX + name.upper()) in env:
            sim[name] = env[var].strip().lower() in ("1", "true", "yes", "on")
    if sim == config.sim.model_dump():
        return config
    data = config.model_dump(by_alias=True)
    data["sim"] = sim
    return parse_config(data)
