"""Zigbee2MQTT와 주고받는 토픽과 내용의 형식.

기준: Zigbee2MQTT 2.x의 소스. 명령(/set, /get)에는 성공·실패 응답이 없다. 됐는지는 언제나
차단기가 알려 오는 상태로 판단한다.

쓰지 않는 것: {"state":"ON","on_time":N}(꺼진 차단기를 켤 수 있다), TOGGLE, retain을 붙인 명령.
"""

from __future__ import annotations

import json
import secrets
import threading
from dataclasses import dataclass
from typing import Any

from flowrig.pump.core import Action

OFF_PAYLOAD = '{"state":"OFF"}'
ON_PAYLOAD = '{"state":"ON"}'
GET_PAYLOAD = '{"state":""}'
READ_POWER_PAYLOAD = json.dumps(
    {
        "read": {
            "cluster": "haElectricalMeasurement",
            "attributes": ["rmsVoltage", "rmsCurrent", "activePower"],
        }
    }
)
PAIR_SECONDS = 120
MEASURE_POLL_S = 10
# 차단기 전원이 나갔다 들어올 때의 동작을 정하는 항목. 기종에 따라 이름이 다르다
MEMORY_PROPERTIES = ("power_outage_memory", "power_on_behavior")
# 이 값들이 아니면 옛 상태를 새 상태로 잘못 알릴 수 있다. 켜기를 받지 않는다
REQUIRED_ADVANCED = {
    "cache_state": False,
    "cache_state_persistent": False,
    "cache_state_send_on_startup": False,
}
REQUIRED_DEVICE = {"optimistic": False, "retain": False}


class ZigbeeError(Exception):
    """통신 프로그램이 요청을 들어주지 않았다."""


def set_topic(base: str, device: str) -> str:
    return f"{base}/{device}/set"


def get_topic(base: str, device: str) -> str:
    return f"{base}/{device}/get"


def subscriptions(base: str, device: str) -> tuple[str, ...]:
    return (
        f"{base}/{device}",
        f"{base}/bridge/state",
        f"{base}/bridge/info",
        f"{base}/bridge/devices",
        f"{base}/bridge/event",
        f"{base}/bridge/response/#",
        f"{base}/bridge/logging",
    )


def action_message(action: Action, base: str, device: str) -> tuple[str, str, int]:
    """명령 하나를 (토픽, 내용, QoS)로 바꾼다.

    켜기는 QoS 0: 늦게 배달되어 저절로 켜지는 일이 없게 한다. 끄기는 QoS 1.
    """
    if action.kind == "off":
        return set_topic(base, device), OFF_PAYLOAD, 1
    if action.kind == "on":
        return set_topic(base, device), ON_PAYLOAD, 0
    if action.kind == "get":
        return get_topic(base, device), GET_PAYLOAD, 0
    if action.kind == "read_power":
        return set_topic(base, device), READ_POWER_PAYLOAD, 0
    if action.kind == "timer":
        command = {
            "cluster": "genOnOff",
            "command": "onWithTimedOff",
            # ctrlbits 1: 켜져 있을 때만 받아들이게 한다
            "payload": {"ctrlbits": 1, "ontime": action.raw, "offwaittime": 0},
        }
        return set_topic(base, device), json.dumps({"command": command}), 0
    raise ValueError(action.kind)


def parse_json(payload: bytes) -> Any:
    """JSON이 아니거나 비었으면 None(장치를 지우거나 이름을 바꾸면 빈 메시지가 온다)."""
    if not payload:
        return None
    try:
        return json.loads(payload.decode("utf-8", "replace"))
    except ValueError:
        return None


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if abs(value) < 1e9 else None  # NaN·무한대는 여기서 걸러진다


def _features(device: dict[str, Any]) -> list[dict[str, Any]]:
    definition = device.get("definition")
    exposes = definition.get("exposes") if isinstance(definition, dict) else None
    out = []
    for item in exposes if isinstance(exposes, list) else []:
        if isinstance(item, dict):
            out.append(item)
            out += [
                {**f, "_group": item.get("type")}
                for f in item.get("features") or []
                if isinstance(f, dict)
            ]
    return out


def switch_problem(device: dict[str, Any]) -> str | None:
    """펌프 차단기로 쓸 수 없는 까닭. 쓸 수 있으면 None."""
    if not device.get("interview_completed", True):
        return "차단기 정보를 다 읽지 못했습니다. 차단기 가까이에서 다시 해 보세요."
    if not device.get("supported", True) or not isinstance(device.get("definition"), dict):
        return "이 프로그램이 모르는 기종입니다."
    switches = [
        f
        for f in _features(device)
        if f.get("_group") == "switch" and f.get("type") == "binary" and f.get("access", 0) & 2
    ]
    if any(f.get("property") == "state" for f in switches) and len(switches) == 1:
        return None
    if switches:
        return "켜고 끄는 단자가 여러 개인 기종이라 펌프용으로 쓸 수 없습니다."
    return "켜고 끄는 기능이 있는 차단기가 아닙니다."


def has_property(device: dict[str, Any], name: str) -> bool:
    return any(f.get("property") == name for f in _features(device))


def memory_property(device: dict[str, Any]) -> str | None:
    return next((n for n in MEMORY_PROPERTIES if has_property(device, n)), None)


def has_option(device: dict[str, Any], name: str) -> bool:
    definition = device.get("definition")
    options = definition.get("options") if isinstance(definition, dict) else None
    return any(isinstance(o, dict) and o.get("property") == name for o in options or [])


@dataclass(frozen=True)
class Event:
    """bridge/event 한 건."""

    type: str  # device_joined | device_interview | device_announce | device_leave
    ieee: str
    status: str | None = None  # device_interview: started | successful | failed


class BridgeView:
    """통신 프로그램이 알려 온 것(버전, 설정, 연결된 장치)과 요청·응답 짝짓기."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._responses: dict[str, dict[str, Any]] = {}
        self._waiting: set[str] = set()
        self.info: dict[str, Any] = {}
        self.devices: list[dict[str, Any]] | None = None  # 아직 받지 못했으면 None

    def reset(self) -> None:
        """연결이 끊겼다. 다시 이어지면 남아 있는(retained) 최신 값을 새로 받는다."""
        with self._cond:
            self.info, self.devices = {}, None
            self._cond.notify_all()

    def on_info(self, data: Any) -> None:
        with self._cond:
            self.info = data if isinstance(data, dict) else {}
            self._cond.notify_all()

    def on_devices(self, data: Any) -> None:
        with self._cond:
            self.devices = (
                [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
            )
            self._cond.notify_all()

    def on_response(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        key = data.get("transaction")
        with self._cond:
            if isinstance(key, str) and key in self._waiting:
                self._responses[key] = data
                self._cond.notify_all()

    # --- 요청 -------------------------------------------------------------------

    def open_request(self) -> str:
        key = secrets.token_hex(6)
        with self._cond:
            self._waiting.add(key)
        return key

    def wait_response(self, key: str, timeout: float) -> dict[str, Any]:
        with self._cond:
            ok = self._cond.wait_for(lambda: key in self._responses, timeout)
            self._waiting.discard(key)
            data = self._responses.pop(key, None)
        if not ok or data is None:
            raise ZigbeeError("차단기 통신 프로그램이 대답하지 않습니다.")
        if data.get("status") != "ok":
            raise ZigbeeError(str(data.get("error") or "알 수 없는 오류")[:200])
        return data.get("data") if isinstance(data.get("data"), dict) else {}

    # --- 찾기 -------------------------------------------------------------------

    def device(self, ieee: str) -> dict[str, Any] | None:
        return next((d for d in self.devices or [] if d.get("ieee_address") == ieee), None)

    def named(self, name: str) -> dict[str, Any] | None:
        return next((d for d in self.devices or [] if d.get("friendly_name") == name), None)

    @staticmethod
    def _differs(actual: Any, required: dict[str, Any]) -> dict[str, Any]:
        actual = actual if isinstance(actual, dict) else {}
        return {k: v for k, v in required.items() if actual.get(k) != v}

    def wrong_advanced(self) -> dict[str, Any]:
        """안전에 필요한 값과 다르게 되어 있는 통신 프로그램 설정."""
        return self._differs((self.info.get("config") or {}).get("advanced"), REQUIRED_ADVANCED)

    def wrong_device_options(self, ieee: str) -> dict[str, Any]:
        config = self.info.get("config") or {}
        own = (config.get("devices") or {}).get(ieee) or {}
        # 장치에 따로 적지 않았으면 모든 장치 공통 값(device_options)이 쓰인다
        merged = {**(config.get("device_options") or {}), **own}
        return self._differs(merged, REQUIRED_DEVICE)

    def summary(self) -> dict[str, Any]:
        coordinator = self.info.get("coordinator")
        return {
            "version": self.info.get("version"),
            "coordinator": coordinator.get("type") if isinstance(coordinator, dict) else None,
            "permit_join": bool(self.info.get("permit_join")),
        }


def parse_event(data: Any) -> Event | None:
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        return None
    ieee = data["data"].get("ieee_address")
    if not isinstance(ieee, str):
        return None
    status = data["data"].get("status")
    return Event(str(data.get("type")), ieee, status if isinstance(status, str) else None)
