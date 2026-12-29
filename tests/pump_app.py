"""따로 띄우는 진짜 프로그램. 펌프의 기다리는 시간만 5분의 1로 줄인다.

python tests/pump_app.py --config 경로      (python -m flowrig 와 같다)

FLOWRIG_TEST_JAM=파일을 주면 그 파일이 생기는 때 상태 잠금을 쥔 채 놓지 않는다(있어서는 안 되는
고장을 일부러 만든다). 이때는 잠금을 포기하는 시간도 3초로 줄인다.
"""

import os
import sys
import threading
import time
from dataclasses import replace

from flowrig import main as app
from flowrig.pump.core import Timing
from flowrig.runtime import Runtime

DEAD_CLOUD = "http://127.0.0.1:9"
JAM = os.environ.get("FLOWRIG_TEST_JAM")


class QuickRuntime(Runtime):
    def __init__(self, *args, **kwargs) -> None:
        args[0].cloud.url = DEAD_CLOUD  # 설정을 어떻게 고치며 시험해도 실제 저장소로 나가지 않게
        timing = Timing().scaled(0.2)
        super().__init__(
            *args, pump_timing=replace(timing, lock_dead_s=3.0) if JAM else timing, **kwargs
        )
        self.config.pump.min_off_s = 0.5
        if JAM:
            threading.Thread(target=self._jam, daemon=True).start()

    def _jam(self) -> None:
        while not os.path.exists(JAM):
            time.sleep(0.05)
        with self.pump._lock:
            time.sleep(3600)


if __name__ == "__main__":
    app.Runtime = QuickRuntime
    sys.exit(app.main())
