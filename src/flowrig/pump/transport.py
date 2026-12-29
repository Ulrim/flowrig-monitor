"""MQTT 연결(paho-mqtt). 이 장치 안의 중계(mosquitto, 127.0.0.1)에만 붙는다.

통신 스레드(flowrig-pump-mqtt) 하나가 paho를 통째로 맡는다. 잇기·받기·보내기·콜백이 모두 그
스레드에서만 일어난다. publish()는 줄에 넣고 깨우기만 하므로 상태 잠금을 쥔 채 불러도 된다:
소켓도 paho의 잠금도 기다리지 않는다. paho는 보내다가 끊긴 것을 알면 그 자리에서 콜백을 부른다.
그래서 상태 잠금을 쥔 채 paho로 보내면, 콜백 안에서 그 잠금을 기다리는 통신 스레드와 서로를
영원히 기다릴 수 있다.

실제로 돌려 확인한 paho의 성질 때문에 지키는 것(위험 분석 H04·H05):
- 메시지는 줄에 넣은 차례대로 한 스레드가 하나씩 보낸다. 나중의 끄기를 앞선 켜기가 앞지르지 못한다.
- 켜기(still을 준 메시지)는 늦게 배달되면 안 된다. 보내기 직전에 '아직 유효한가'를 다시 묻고, 줄에서
  오래 기다렸거나 그사이 끊겼으면 버린다. QoS도 0이라 paho가 다시 보내지 않는다.
- 끊기면 줄을 비우고 paho도 새로 만든다. 밀린 것이 다시 이어진 뒤에 나가는 일이 없다(끄기는
  다시 이어지는 대로 controller가 새로 보낸다).
- 콜백에서 예외가 나면 통신 스레드가 죽는다. 그래서 콜백은 모두 감싸고, 연결은 '스레드가 살아서
  돌고 있는가'까지 함께 본다.
- 프로그램이 갑자기 죽으면 중계가 유언(last will)으로 끄기를 대신 보낸다. 같은 이름
  (client_id)으로 다시 붙으면 옛 유언이 새 연결의 첫 메시지보다 먼저 나간다.
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import select
import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)

KEEPALIVE_S = 10
RESTART_WAIT_S = 1.0
TURN_S = 1.0  # 아무 일이 없어도 이만큼마다 한 바퀴 돈다
STALL_S = 5.0  # 통신 스레드가 이만큼 돌지 못했으면 끊긴 것으로 본다
FRESH_S = 1.0  # 켜기가 줄에서 이보다 오래 기다렸으면 버린다
LAST_WAIT_S = 3.0  # 마지막 메시지를 중계가 받았다고 답하기를 기다리는 시간
MAX_PAYLOAD = 1024 * 1024  # 장치 목록이 커도 이 안에 든다

Still = Callable[[], bool]


class Transport(Protocol):
    """controller가 쓰는 통신로. 실제는 PahoTransport, 모의 모드는 simbreaker.LocalTransport."""

    def start(
        self,
        on_up: Callable[[], None],
        on_down: Callable[[], None],
        on_message: Callable[[str, bytes, bool], None],
    ) -> None: ...

    def publish(
        self, topic: str, payload: str, qos: int = 0, still: Still | None = None
    ) -> bool: ...

    def send_once(self, topic: str, payload: str) -> bool: ...

    def alive(self) -> bool: ...

    def close(self, last: tuple[str, str] | None = None) -> bool: ...


@dataclass
class _Out:
    """보내기를 기다리는 메시지 하나."""

    topic: str
    payload: str
    qos: int
    still: Still | None = None  # 보내기 직전에 묻는다. 거짓이면 버린다
    at: float = field(default_factory=time.monotonic)
    info: mqtt.MQTTMessageInfo | None = None
    handed: threading.Event = field(default_factory=threading.Event)

    def wait(self, timeout: float) -> bool:
        """중계가 받았다고 답할 때까지 기다린다(QoS 1)."""
        end = time.monotonic() + timeout
        if not self.handed.wait(timeout) or self.info is None:
            return False
        try:
            self.info.wait_for_publish(max(0.0, end - time.monotonic()))
            return self.info.is_published()
        except (ValueError, RuntimeError):
            return False


class PahoTransport:
    def __init__(
        self,
        host: str,
        port: int,
        client_id: str,
        topics: tuple[str, ...],
        will: tuple[str, str] | None = None,
        keepalive: int = KEEPALIVE_S,
    ) -> None:
        self._address = (host, port)
        self._client_id = client_id
        self._topics = topics
        self._will = will
        self._keepalive = keepalive
        self._client: mqtt.Client | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()  # 더 잇지 않는다
        self._quit = threading.Event()  # 연결을 닫고 끝낸다
        self._rude = False  # 닫을 때 정식으로 끊지 않는다(중계가 유언을 내보내게)
        self._out: deque[_Out] = deque()
        self._wake: tuple[socket.socket, socket.socket] | None = None
        self._beat = 0.0  # 통신 스레드가 마지막으로 한 바퀴 돈 때
        self._up = False
        self._said: str | None = None  # 같은 실패를 되풀이해 적지 않는다

    def _make(self) -> mqtt.Client:
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self._client_id,
            clean_session=True,
            protocol=mqtt.MQTTv311,
        )
        # 답을 기다리는 메시지 수를 제한하지 않는다. 제한에 걸리면 paho가 끄기(QoS 1)만 따로
        # 세워 두고 뒤의 것을 먼저 보낸다
        client.max_inflight_messages_set(0)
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

    # --- 콜백(통신 스레드) -----------------------------------------------------------

    def _connected(self, client: Any, userdata: Any, flags: Any, reason: Any, props: Any) -> None:
        if reason.is_failure:
            log.warning("펌프 통신 중계가 연결을 받지 않습니다: %s", reason)
            return
        if self._topics:
            client.subscribe([(t, 1) for t in self._topics])
        self._up = True
        self._said = None
        log.info("펌프 통신 중계에 연결했습니다 (%s:%d)", *self._address)
        self._on_up()

    def _disconnected(self, client: Any, userdata: Any, flags: Any, reason: Any, pr: Any) -> None:
        self._go_down(f"{reason}")

    def _go_down(self, why: str) -> None:
        was, self._up = self._up, False
        self._out.clear()  # 끊기기 전에 넣은 것을 다시 이어진 뒤에 보내지 않는다
        if was:
            if not self._quit.is_set():
                log.warning("펌프 통신 중계와 끊겼습니다: %s", why)
            self._on_down()

    def _message(self, client: Any, userdata: Any, msg: Any) -> None:
        if len(msg.payload) <= MAX_PAYLOAD:
            self._on_message(msg.topic, msg.payload, bool(msg.retain))

    # --- 통신 스레드 ----------------------------------------------------------------

    def start(
        self,
        on_up: Callable[[], None],
        on_down: Callable[[], None],
        on_message: Callable[[str, bytes, bool], None],
    ) -> None:
        self._on_up, self._on_down, self._on_message = on_up, on_down, on_message
        self._stop.clear()
        self._quit.clear()
        self._rude = False
        self._wake = socket.socketpair()
        for s in self._wake:
            s.setblocking(False)
        self._thread = threading.Thread(target=self._run, name="flowrig-pump-mqtt", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """연결이 어떤 까닭으로 끝나도 다시 연다."""
        wake = self._wake
        try:
            while not self._stop.is_set():
                client = self._client = self._make()
                why = "통신 순환이 끝남"
                try:
                    client.connect(*self._address, keepalive=self._keepalive)
                    self._beat = time.monotonic()
                    why = self._loop(client, wake[0]) or why
                except Exception as exc:
                    why = str(exc)
                    if why != self._said:
                        log.warning("펌프 통신 중계와 잇지 못했습니다: %s", exc)
                        self._said = why
                if (left := client.socket()) is not None:
                    left.close()  # 정식으로 끊지 않은 채 닫는다: 중계가 유언(끄기)을 내보낸다
                self._guard(self._go_down)(why)
                if self._stop.wait(RESTART_WAIT_S):
                    return
        finally:
            for s in wake:
                s.close()

    def _loop(self, client: mqtt.Client, wake: socket.socket) -> str | None:
        """이어져 있는 동안 돈다. 끊기면 돌아온다."""
        while (sock := client.socket()) is not None:
            now = time.monotonic()
            if now - self._beat > STALL_S:
                # 오래 멈춰 있었다. 그사이의 소식을 놓쳤을 수 있으므로 새로 이어 처음부터 듣는다
                return f"통신 스레드가 {now - self._beat:.0f}초 멈춰 있었음"
            self._beat = now
            self._hand_over(client)
            if self._quit.is_set() and client.socket() is not None:
                if not self._rude:
                    client.disconnect()
                return None
            if client.socket() is not sock:
                continue
            try:
                ready, writable, _ = select.select(
                    [sock, wake], [sock] if client.want_write() else [], [], TURN_S
                )
            except (OSError, ValueError):
                if client.socket() is sock:
                    raise
                continue
            if wake in ready:
                with contextlib.suppress(BlockingIOError):
                    wake.recv(4096)
            if sock in ready:
                client.loop_read()
            if sock in writable:
                client.loop_write()
            client.loop_misc()
        return None

    def _hand_over(self, client: mqtt.Client) -> None:
        """줄에 있는 것을 차례대로 보낸다. 소켓이 막혀 있으면 넘기지 않고 줄에 둔다.

        막힌 소켓 앞에서 paho에 미리 넘겨 두면, 낡은 켜기를 버릴 기회가 없어진다.
        """
        while self._up and not client.want_write():
            try:
                m = self._out.popleft()
            except IndexError:
                return
            if m.still is not None and (time.monotonic() - m.at > FRESH_S or not m.still()):
                log.warning("늦었거나 취소된 펌프 명령을 보내지 않고 버립니다")
                continue
            m.info = client.publish(m.topic, m.payload, qos=m.qos, retain=False)
            m.handed.set()

    # --- 바깥에서 부르는 것 -----------------------------------------------------------

    def _poke(self) -> None:
        if self._wake is not None:
            with contextlib.suppress(OSError):  # 가득 찼으면 이미 깨어날 참이다
                self._wake[1].send(b".")

    def _put(self, message: _Out) -> _Out:
        self._out.append(message)
        self._poke()
        return message

    def alive(self) -> bool:
        turning = time.monotonic() - self._beat <= STALL_S
        return self._up and turning and self._thread is not None and self._thread.is_alive()

    def publish(self, topic: str, payload: str, qos: int = 0, still: Still | None = None) -> bool:
        """보낼 줄에 넣는다(기다리지 않는다). 끊겨 있으면 쌓아 두지 않고 False.

        still은 늦으면 안 되는 메시지(켜기)에 준다. 보내기 직전에 물어 거짓이면 버린다.
        """
        if not self.alive():
            return False
        self._put(_Out(topic, payload, qos, still))
        return True

    def send_once(self, topic: str, payload: str) -> bool:
        """쓰던 연결과 상관없이 새 연결로 하나만 보낸다. 중계가 받았다고 답하면 True."""
        name = f"flowrig-once-{os.getpid()}-{secrets.token_hex(3)}"
        link = PahoTransport(*self._address, name, ())
        link.start(lambda: None, lambda: None, lambda *a: None)
        up = wait_until(link.alive, LAST_WAIT_S, 0.01)
        return link.close((topic, payload)) and up

    def close(self, last: tuple[str, str] | None = None) -> bool:
        """마지막 메시지(끄기)를 중계가 받은 것을 확인한 뒤 끊는다. 확인했으면 True."""
        self._stop.set()
        thread, ok = self._thread, last is None
        if thread is None:
            return ok
        if last is not None and self.alive():
            ok = self._put(_Out(last[0], last[1], 1)).wait(LAST_WAIT_S)
            if not ok:
                log.warning("마지막 끄기 명령을 중계가 받았는지 확인하지 못했습니다")
                self._rude = True
        self._quit.set()
        self._poke()
        if thread is not threading.current_thread():
            thread.join(timeout=5)
        self._thread = None
        return ok


def wait_until(check: Callable[[], bool], timeout: float, step: float = 0.05) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(step)
    return check()
