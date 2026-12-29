"""펌프를 끄기만 하는 작은 명령: python -m flowrig.pump_off [--config 경로]

flowrig 서비스가 멈추거나 죽은 뒤 systemd(ExecStopPost)가 실행한다. 저장 파일도 화면도 열지 않고,
설정 파일에서 펌프 항목만 읽는다(다른 항목이 잘못돼 있어도 끈다). 길어도 8초 안에 끝나고,
펌프를 연결하지 않았거나 통신이 안 되면 조용히 0으로 끝난다.

OffLoop는 같은 일을 프로그램 안에서 확인될 때까지 되풀이한다(저장 파일을 열지 못해 안내 화면만
띄웠을 때 쓴다. 그때는 펌프를 감시할 수 없으므로 꺼 둔다).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from flowrig.config import ConfigError, PumpMqttConfig, find_config_path
from flowrig.pump import zigbee
from flowrig.pump.core import PumpCore, Timing
from flowrig.pump.transport import PahoTransport, wait_until

log = logging.getLogger("flowrig.pump_off")

LIMIT_S = 8.0
TRIES = 3
ANSWER_S = 1.5
ENV_SIM_PUMP = "FLOWRIG_SIM_PUMP"  # mqtt: 모의 모드에서도 펌프는 진짜 통신으로(개발·시험용)


def uses_mqtt(mode: str, env: Mapping[str, str] | None = None) -> bool:
    """펌프 통신을 진짜 MQTT로 하는가. 모의 모드는 프로그램 안의 가짜 차단기를 쓴다."""
    return mode != "sim" or (os.environ if env is None else env).get(ENV_SIM_PUMP) == "mqtt"


def read_target(path: Path) -> PumpMqttConfig | None:
    """설정 파일에서 펌프 통신 정보만 읽는다. 펌프를 연결하지 않았으면 None.

    파일을 읽을 수 없으면 기본값으로 끄기를 보낸다(차단기가 없으면 아무 일도 없다).
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return PumpMqttConfig()
    if not isinstance(data, dict):
        return PumpMqttConfig()
    pump: Any = data.get("pump")
    if not isinstance(pump, dict) or pump.get("enabled") is not True:
        return None
    if not uses_mqtt(str(data.get("mode"))):
        return None
    try:
        return PumpMqttConfig.model_validate(pump.get("mqtt") or {})
    except ValueError:
        return PumpMqttConfig()


def send_off(target: PumpMqttConfig, limit_s: float = LIMIT_S) -> bool:
    """끄기를 보낸다. 차단기가 '꺼짐'이라고 대답했으면 True."""
    end = time.monotonic() + limit_s
    base, device = target.base_topic, target.device
    answers: list[str] = []
    bridge: list[bool] = []

    def on_message(topic: str, payload: bytes, retained: bool) -> None:
        data = zigbee.parse_json(payload)
        if not isinstance(data, dict):
            return
        if topic == f"{base}/bridge/state":
            bridge.append(data.get("state") == "online")
        elif topic == f"{base}/{device}" and not retained and "state" in data:
            answers.append(str(data["state"]))

    link = PahoTransport(
        target.host,
        target.port,
        f"flowrig-off-{os.getpid()}",
        (f"{base}/{device}", f"{base}/bridge/state"),
    )
    link.start(lambda: None, lambda: None, on_message)
    try:
        if not wait_until(link.alive, min(3.0, limit_s)):
            return False
        for _ in range(TRIES):
            answers.clear()
            link.publish(zigbee.set_topic(base, device), zigbee.OFF_PAYLOAD, 1)
            time.sleep(0.3)
            link.publish(zigbee.get_topic(base, device), zigbee.GET_PAYLOAD)
            left = max(0.0, end - time.monotonic() - 1.0)
            if wait_until(lambda: bool(answers) and answers[-1] == "OFF", min(ANSWER_S, left)):
                return True
            if left <= 0 or (bridge and not bridge[-1]):
                return False  # 통신 프로그램이 꺼져 있으면 더 보내도 전해지지 않는다
        return False
    finally:
        link.close((zigbee.set_topic(base, device), zigbee.OFF_PAYLOAD))


class OffLoop:
    """꺼짐이 확인될 때까지 끄기를 되풀이하고, 그 뒤로도 저절로 켜지면 다시 끈다."""

    def __init__(self, target: PumpMqttConfig, timing: Timing | None = None) -> None:
        self._base, self._device = target.base_topic, target.device
        self._core = PumpCore(timing or Timing(), time.monotonic())
        self._core.hold, self._core.strict = "저장 파일을 열지 못함", True
        self._lock = threading.Lock()
        self._stop = threading.Event()
        will = (zigbee.set_topic(self._base, self._device), zigbee.OFF_PAYLOAD)
        self._link = PahoTransport(
            target.host,
            target.port,
            "flowrig",
            zigbee.subscriptions(self._base, self._device)[:2],
            will=will,
        )
        self._thread = threading.Thread(target=self._run, name="flowrig-pump-off", daemon=True)

    @property
    def confirmed(self) -> bool:
        return self._core.confirmed_off

    def start(self) -> OffLoop:
        self._link.start(
            lambda: self._feed(lambda now: self._core.on_link(now, broker_up=True)),
            lambda: self._feed(lambda now: self._core.on_link(now, broker_up=False)),
            self._message,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self._link.close((zigbee.set_topic(self._base, self._device), zigbee.OFF_PAYLOAD))

    def _feed(self, step: Any) -> None:
        with self._lock:
            for action in step(time.monotonic()):
                self._link.publish(*zigbee.action_message(action, self._base, self._device))
            self._core.events.clear()

    def _message(self, topic: str, payload: bytes, retained: bool) -> None:
        data = zigbee.parse_json(payload)
        if not isinstance(data, dict):
            return
        if topic == f"{self._base}/bridge/state":
            up = data.get("state") == "online"
            self._feed(lambda now: self._core.on_link(now, bridge_up=up))
        elif topic == f"{self._base}/{self._device}" and not retained and "state" in data:
            self._feed(lambda now: self._core.on_state(now, str(data["state"])))

    def _run(self) -> None:
        said = False
        while not self._stop.wait(0.5):
            try:
                self._feed(lambda now: self._core.tick(now))
            except Exception:
                log.exception("펌프 끄기 되풀이 중 오류")
            if self.confirmed and not said:
                log.info("펌프가 꺼진 것을 확인했습니다")
                said = True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flowrig.pump_off", description="펌프 끄기를 보낸다")
    parser.add_argument("--config", help="설정 파일 경로")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    try:
        target = read_target(find_config_path(args.config))
    except ConfigError:
        target = PumpMqttConfig()
    if target is None:
        return 0
    try:
        ok = send_off(target)
    except Exception as exc:  # 서비스가 끝나는 길을 막지 않는다
        print(f"펌프 끄기를 보내지 못했습니다: {exc}", file=sys.stderr)
        return 0
    print("펌프 꺼짐을 확인했습니다" if ok else "펌프 끄기를 보냈지만 확인하지 못했습니다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
