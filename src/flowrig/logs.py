"""로그를 쓰느라 프로그램이 멈추지 않게 한다.

로그를 받는 쪽(journald)이 멈추면 쓰는 쪽도 멈춘다. 그러면 화면, 측정, 펌프 끄기까지 함께 멈춘다.
그래서 줄에 넣기만 하고, 쓰는 일은 스레드 하나(flowrig-log)가 차례대로 한다. 줄이 가득 차면 기다리지
않고 버리고, 다시 쓸 수 있게 되면 몇 줄을 버렸는지 적는다.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections.abc import Callable

FORMAT = "%(asctime)s %(levelname)s %(message)s"
QUEUE_MAX = 2000
FLUSH_S = 2.0  # 끝낼 때 남은 로그를 기다리는 시간


def _to_stderr(data: bytes) -> None:
    # sys.stderr를 거치지 않는다: 그 잠금을 쥔 채 막히면 프로그램이 끝나지도 못한다
    while data:
        data = data[os.write(2, data) :]


class LogQueue(logging.Handler):
    def __init__(self, write: Callable[[bytes], None] = _to_stderr, size: int = QUEUE_MAX) -> None:
        super().__init__()
        self._lines: queue.Queue[str] = queue.Queue(size)
        self._write = write
        self._lost = 0  # 지금까지 버린 줄 수
        threading.Thread(target=self._drain, name="flowrig-log", daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._lines.put_nowait(self.format(record))
        except queue.Full:
            self._lost += 1
        except Exception:
            self.handleError(record)

    def _drain(self) -> None:
        told = 0
        while True:
            line = self._lines.get()
            try:
                self._write((line + "\n").encode("utf-8", "replace"))
                if (lost := self._lost) > told and self._lines.empty():
                    self._write(f"로그가 밀려 {lost - told}줄을 버렸습니다\n".encode())
                    told = lost
            except OSError:
                pass  # 적을 곳이 없다
            finally:
                self._lines.task_done()

    def flush(self) -> None:
        """남은 줄이 다 나가기를 잠시만 기다린다(막혀 있으면 두고 간다)."""
        end, lines = time.monotonic() + FLUSH_S, self._lines
        with lines.all_tasks_done:
            while lines.unfinished_tasks and (left := end - time.monotonic()) > 0:
                lines.all_tasks_done.wait(left)


def setup_logging() -> None:
    """이미 로그를 받는 것이 있으면(시험 도구 등) 그대로 둔다."""
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format=FORMAT, handlers=[LogQueue()])


def flush_logs() -> None:
    """프로그램이 갑자기 끝나기 전에(os._exit, 다시 실행, 신호) 부른다."""
    for handler in logging.getLogger().handlers:
        handler.flush()
