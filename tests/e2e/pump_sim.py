"""펌프 화면 점검(pump_flow.js)용 모의 프로그램. 진짜 프로그램에서 기다리는 시간만 줄인다.

python tests/e2e/pump_sim.py --config 경로      (python -m flowrig 와 같다)
"""

import sys
from dataclasses import replace

from flowrig import main as app
from flowrig.pump.core import Timing
from flowrig.runtime import Runtime

SCALE = 0.3
# 전력은 줄이지 않은 간격(10초)으로 재므로 '새 값'으로 보는 시간도 그대로 둔다
TIMING = replace(Timing().scaled(SCALE), power_fresh_s=Timing().power_fresh_s)


class QuickRuntime(Runtime):
    def __init__(self, *args, **kwargs) -> None:
        args[0].cloud.url = "http://127.0.0.1:9"  # 화면을 어떻게 눌러도 실제 저장소로 나가지 않게
        super().__init__(*args, pump_timing=TIMING, **kwargs)
        self.pump_setup._scale = SCALE
        if self.sim_breaker is not None:
            self.sim_breaker.time_scale = SCALE


if __name__ == "__main__":
    app.Runtime = QuickRuntime
    sys.exit(app.main())
