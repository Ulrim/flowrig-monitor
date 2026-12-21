"""수집 결과를 저장부로 넘기고, 시험 시작·종료를 수집부와 맞춘다."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from flowrig.collector import Collector, Sample
from flowrig.config import Config
from flowrig.storage import ABORTED, DONE, Storage, Test

log = logging.getLogger(__name__)

PURGE_EVERY_S = 24 * 3600.0


class Recorder:
    def __init__(
        self,
        config: Config,
        storage: Storage,
        collector: Collector,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = config
        self.storage = storage
        self._collector = collector
        self._clock = clock
        self._lock = threading.Lock()
        self._test_id: int | None = None
        self._from_epoch = 0  # 이 번호 이상의 Sample부터 현재 시험의 것이다
        self._next_purge = clock()  # 시작하자마자 한 번 정리한다
        self._failing = False
        self.interrupted: Test | None = storage.mark_interrupted()
        if self.interrupted:
            log.warning(
                "시험 %d번(%s)이 중단된 채 남아 있습니다. 이어서 기록하거나 종료해야 합니다.",
                self.interrupted.id,
                self.interrupted.name,
            )
        collector.subscribe(self.on_sample)

    @property
    def current_test_id(self) -> int | None:
        return self._test_id

    def on_sample(self, sample: Sample) -> None:
        """수집 스레드에서 주기마다 불린다."""
        with self._lock:
            in_test = self._test_id is not None and sample.total_epoch >= self._from_epoch
            test_id = self._test_id if in_test else None
        try:
            self.storage.insert_sample(sample, test_id)
            if self._failing:
                log.info("저장이 다시 됩니다")
                self._failing = False
        except Exception:
            if not self._failing:  # 주기마다 같은 로그를 찍지 않는다
                log.exception("측정값 저장 실패")
            self._failing = True
        if self._clock() >= self._next_purge:
            self._next_purge = self._clock() + PURGE_EVERY_S
            try:
                removed = self.storage.purge_idle(self._cfg.retention.idle_days)
                if removed:
                    log.info("보관 기간이 지난 대기 데이터 %d건을 지웠습니다", removed)
            except Exception:
                log.exception("보관 정리 실패")

    def start_test(self, name: str, condition: str | None = None, note: str | None = None) -> Test:
        """시험을 시작한다. 적산 유량은 0부터."""
        with self._lock:
            test = self.storage.start_test(name, condition, note)
            self._from_epoch = self._collector.set_total(0.0)
            self._test_id = test.id
        return test

    def stop_test(self, test_id: int, aborted: bool = False) -> Test:
        """진행 중이거나 중단된 시험을 끝내고 요약을 계산한다."""
        with self._lock:
            test = self.storage.stop_test(test_id, ABORTED if aborted else DONE)
            if self._test_id == test_id:
                self._test_id = None
            if self.interrupted and self.interrupted.id == test_id:
                self.interrupted = None
        return test

    def resume_test(self, test_id: int) -> Test:
        """중단된 시험을 이어서 기록한다. 적산 유량은 마지막 값에서 이어 간다."""
        with self._lock:
            test, total_l = self.storage.resume_test(test_id)
            self._from_epoch = self._collector.set_total(total_l)
            self._test_id = test.id
            self.interrupted = None
        return test
