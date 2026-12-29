"""따로 띄우는 진짜 프로그램. 펌프의 기다리는 시간만 5분의 1로 줄인다.

python tests/pump_app.py --config 경로      (python -m flowrig 와 같다)
"""

import sys

from flowrig import main as app
from flowrig.pump.core import Timing
from flowrig.runtime import Runtime


class QuickRuntime(Runtime):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, pump_timing=Timing().scaled(0.2), **kwargs)
        self.config.pump.min_off_s = 0.5


if __name__ == "__main__":
    app.Runtime = QuickRuntime
    sys.exit(app.main())
