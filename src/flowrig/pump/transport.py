"""MQTT 연결(paho-mqtt). 이 장치 안의 중계(mosquitto, 127.0.0.1)에만 붙는다.

실제로 돌려 확인한 paho의 성질 때문에 지키는 것(위험 분석 H04·H05):
- 끊긴 동안 QoS 1로 보낸 것은 버려지지 않고 쌓였다가 다시 이어지면 나간다. 그래서 켜기는
  QoS 0으로, 이어져 있을 때만 보낸다. 끄기는 늦게 가도 해가 없어 QoS 1을 쓴다.
- 콜백에서 예외가 나면 통신 스레드가 죽는데 is_connected()는 계속 True다. 그래서 콜백은 모두
  감싸고, 연결은 '스레드가 살아 있는가'까지 함께 본다.
- 프로그램이 갑자기 죽으면 중계가 유언(last will)으로 끄기를 대신 보낸다. 같은 이름
  (client_id)으로 다시 붙으면 옛 유언이 새 연결의 첫 메시지보다 먼저 나간다.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)

KEEPALIVE_S = 10
RESTART_WAIT_S = 1.0
MAX_PAYLOAD = 1024 * 1024  # 장치 목록이 커도 이 안에 든다


class Transport(Protocol):
    """controller가 쓰는 통신로. 실제는 PahoTransport, 모의 모드는 simbreaker.LocalTransport."""

    def start(
        self,
        on_up: Callable[[], None],
        on_down: Callable[[], None],
        on_message: Callable[[str, bytes, bool], None],
    ) -> None: ...

    def publish(self, topic: str, payload: str, qos: int = 0) -> bool: ...

    def alive(self) -> bool: ...

    def close(self, last: tuple[str, str] | None = None) -> None: ...


class PahoTransport:
    def __init__(
        self,
        host: str,
        port: int,
        client_id: str,
        topics: tuple[str, ...],
        will: tuple[str, str] | None = None,
        keepalive: int = KEEPALIVE_S,
        reconnect_delay_s: tuple[float, float] = (1, 10),
    ) -> None:
        self._address = (host, port)
        self._client_id = client_id
        self._topics = topics
        self._will = will
        self._keepalive = keepalive
        self._delays = reconnect_delay_s
        self._client: mqtt.Client | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._up = False
        self._said: str | None = None  # 같은 실패를 되풀이해 적지 않는다

    def _make(self) -> mqtt.Client:
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self._client_id,
            clean_session=True,
            protocol=mqtt.MQTTv311,
        )
        client.reconnect_delay_set(*self._delays)
        if self._will is not None:
            client.will_set(self._will[0], self._will[1], qos=1, retain=False)
        client.on_connect = self._guard(self._connected)
        client.on_disconnect = self._guard(self._disconnected)
        client.on_message = self._guard(self._message)
        return client

    @staticmethod
    def _guard(fn: Callable[..., None]) -> Callable[..., None]:
        def wrapped(*args: Any) -> None:
            try:
                fn(*args)
            except Exception:  # 예외가 새면 paho의 통신 스레드가 죽는다
                log.exception("펌프 통신 처리 중 오류")

        return wrapped

    def _connected(self, client: Any, userdata: Any, flags: Any, reason: Any, props: Any) -> None:
        if reason.is_failure:
            log.warning("펌프 통신 중계가 연결을 받지 않습니다: %s", reason)
            return
        client.subscribe([(t, 1) for t in self._topics])
        self._up = True
        self._said = None
        log.info("펌프 통신 중계에 연결했습니다 (%s:%d)", *self._address)
        self._on_up()

    def _disconnected(self, client: Any, userdata: Any, flags: Any, reason: Any, pr: Any) -> None:
        self._go_down(f"{reason}")

    def _go_down(self, why: str) -> None:
        was, self._up = self._up, False
        if was:
            log.warning("펌프 통신 중계와 끊겼습니다: %s", why)
            self._on_down()

    def _message(self, client: Any, userdata: Any, msg: Any) -> None:
        if len(msg.payload) <= MAX_PAYLOAD:
            self._on_message(msg.topic, msg.payload, bool(msg.retain))

    def start(
        self,
        on_up: Callable[[], None],
        on_down: Callable[[], None],
        on_message: Callable[[str, bytes, bool], None],
    ) -> None:
        self._on_up, self._on_down, self._on_message = on_up, on_down, on_message
        self._stop.clear()
        self._client = self._make()
        self._thread = threading.Thread(target=self._run, name="flowrig-pump-mqtt", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """paho의 순환이 어떤 까닭으로 끝나도 다시 연다."""
        while not self._stop.is_set():
            try:
                self._client.connect(*self._address, keepalive=self._keepalive)
                if self._stop.is_set():  # 잇는 사이에 닫으라고 했다
                    self._client.disconnect()
                self._client.loop_forever()
            except Exception as exc:
                if str(exc) != self._said:
                    log.warning("펌프 통신 중계에 연결하지 못했습니다: %s", exc)
                    self._said = str(exc)
            self._guard(self._go_down)("통신 순환이 끝남")
            if self._stop.wait(RESTART_WAIT_S):
                return
            self._client = self._make()  # 밀린 메시지를 남기지 않게 새로 만든다

    def alive(self) -> bool:
        return self._up and self._thread is not None and self._thread.is_alive()

    def publish(self, topic: str, payload: str, qos: int = 0) -> bool:
        """이어져 있을 때만 보낸다. 끊겨 있으면 쌓아 두지 않고 False."""
        client = self._client
        if client is None or not self.alive() or not client.is_connected():
            return False
        return client.publish(topic, payload, qos=qos, retain=False).rc == mqtt.MQTT_ERR_SUCCESS

    def close(self, last: tuple[str, str] | None = None) -> None:
        """마지막 메시지(끄기)를 중계가 받은 것을 확인한 뒤 끊는다."""
        self._stop.set()
        client, thread = self._client, self._thread
        if client is None:
            return
        try:
            if last is not None and self.alive() and client.is_connected():
                info = client.publish(last[0], last[1], qos=1, retain=False)
                info.wait_for_publish(3)
                if not info.is_published():
                    # 받았다는 답이 없다. 정식으로 끊지 않고 둔다: 프로그램이 끝나면 유언이 나간다
                    log.warning("마지막 끄기 명령을 중계가 받았는지 확인하지 못했습니다")
                    return
            client.disconnect()
        except (ValueError, RuntimeError, OSError) as exc:
            log.warning("펌프 통신을 닫는 중 오류: %s", exc)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._thread = None


def wait_until(check: Callable[[], bool], timeout: float, step: float = 0.05) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(step)
    return check()
