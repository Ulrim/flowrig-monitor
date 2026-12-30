"""수집 결과를 저장부로 넘기고, 시험 시작·종료를 수집부와 맞춘다."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from flowrig.collector import Collector, Sample
from flowrig.config import Config, sensor_names, sensor_texts
from flowrig.storage import ABORTED, DONE, NotFoundError, Storage, StorageError, Test

log = logging.getLogger(__name__)

PURGE_EVERY_S = 24 * 3600.0
BACKLOG_MAX = 600  # 저장이 안 될 때 들고 있는 주기 수(1초 주기면 10분). 넘치면 오래된 것부터 버린다
NOTE_MAX = 2000  # 메모의 가장 긴 길이
KV_TEST_SENSORS = "test_sensors"  # 시험을 시작한 때(이어서 기록하면 그때)의 센서 설정
CLOCK_JUMP_S = 30.0  # 벽시계가 멈추지 않는 시계와 이만큼 어긋나게 움직이면 '시계가 바뀜'으로 적는다


@dataclass(frozen=True)
class _Running:
    """진행 중인 시험. 통째로 바꿔 끼우므로 잠금 없이 읽어도 앞뒤가 맞는다."""

    test: Test
    from_epoch: int  # 이 번호 이상의 Sample부터 이 시험의 것이다
    # 시험 안의 경과 초 = base_s + (지금 - t0). 이어서 기록하면 마지막으로 기록된 경과 초에서
    # 계속한다(꺼져 있던 시간은 세지 않는다)
    base_s: float
    t0: float

    def elapsed(self, at: float) -> float:
        return self.base_s + max(0.0, at - self.t0)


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
        # 시험의 시작·이어서 하기·끝내기는 한 번에 하나만. 저장을 기다리는 동안에도 쥐고 있다
        # (다른 잠금과의 차례는 pump/controller.py 맨 위에 적어 두었다)
        self.changing = threading.RLock()
        self._lock = threading.Lock()  # 아래 값을 바꾸는 짧은 동안만. 저장 파일을 기다리지 않는다
        self._insert_lock = threading.Lock()  # 값 하나를 어느 시험에 넣을지 정하고 저장하는 동안
        self._run: _Running | None = None
        self._closing = False  # 끝내고 저장하는 중. 이때 들어오는 값은 대기 데이터다
        self._next_purge = clock()  # 시작하자마자 한 번 정리한다
        self._purge_thread: threading.Thread | None = None
        self._failing = False
        self._backlog: deque[tuple[Sample, int | None, float | None]] = deque()
        self._lost_total = 0  # 프로그램 시작 뒤 끝내 저장하지 못하고 버린 주기 수
        self._lost_in_test = 0  # 그중 현재 시험의 것
        self._last_stamp: tuple[float, float] | None = None  # (벽시계, 멈추지 않는 시계)
        self.interrupted: Test | None = storage.mark_interrupted()
        if self.interrupted:
            log.warning(
                "시험 %d번(%s)이 중단된 채 남아 있습니다. 이어서 기록하거나 종료해야 합니다.",
                self.interrupted.id,
                self.interrupted.name,
            )
            if self._test_sensors(self.interrupted.id) is None:
                self._save_sensors(self.interrupted.id)  # 옛 판에서 시작한 시험: 지금부터라도 본다
        collector.subscribe(self.on_sample)

    @property
    def current_test_id(self) -> int | None:
        """진행 중인 시험. 끝내는 중이면 저장될 때까지 아직 진행 중인 것으로 본다."""
        run = self._run
        return None if run is None else run.test.id

    @property
    def current_test(self) -> Test | None:
        """진행 중인 시험의 내용(저장 파일을 읽지 않는다)."""
        run = self._run
        return None if run is None else run.test

    def refresh(self, test: Test) -> None:
        """진행 중인 시험의 내용(이름, 메모, 펌프 목표)이 바뀌었다."""
        with self._lock:
            if self._run is not None and self._run.test.id == test.id:
                self._run = replace(self._run, test=test)

    def elapsed_s(self) -> float | None:
        """진행 중인 시험의 경과 초(벽시계와 무관). 시험 중이 아니면 None."""
        run = self._run
        return None if run is None else run.elapsed(self._clock())

    def status(self) -> dict[str, Any]:
        """저장 상태(화면·경보용): Storage.health()에 밀린 주기 수와 잃은 주기 수를 더한다."""
        return {
            **self.storage.health(),
            "backlog": len(self._backlog),
            "lost_samples": self._lost_total,
        }

    # --- 주기 처리 -------------------------------------------------------------

    def on_sample(self, sample: Sample) -> None:
        """수집 스레드에서 주기마다 불린다."""
        with self._insert_lock:
            with self._lock:
                run, test_id, elapsed = self._run, None, None
                if run is not None and self.owns(sample):
                    at = sample.mono if sample.mono is not None else self._clock()
                    test_id, elapsed = run.test.id, round(run.elapsed(at), 3)
            self._store(sample, test_id, elapsed)
        self._watch_clock(sample)
        if self._clock() >= self._next_purge:
            self._next_purge = self._clock() + PURGE_EVERY_S
            self._start_purge()

    def _store(self, sample: Sample, test_id: int | None, elapsed: float | None) -> None:
        """저장한다. 실패하면 들고 있다가 다음 주기에 순서대로 다시 넣는다."""
        self._backlog.append((sample, test_id, elapsed))
        try:
            if len(self._backlog) == 1:
                self.storage.insert_sample(sample, test_id, elapsed)
            else:
                self.storage.insert_samples(list(self._backlog))
        except Exception:
            if not self._failing:  # 주기마다 같은 로그를 찍지 않는다
                log.exception("측정값 저장 실패")
            self._failing = True
            while len(self._backlog) > BACKLOG_MAX:
                _, lost_test, _ = self._backlog.popleft()
                self._lost_total += 1
                if lost_test is not None and lost_test == self.current_test_id:
                    self._lost_in_test += 1
            return
        if self._failing:
            log.info("저장이 다시 됩니다 (밀린 %d주기를 넣었습니다)", len(self._backlog) - 1)
            self._failing = False
        self._backlog.clear()

    def _watch_clock(self, sample: Sample) -> None:
        """벽시계가 뛰면(인터넷 시각 맞춤, 손으로 맞춤) 기록에 남긴다. 측정에는 영향이 없다."""
        if sample.mono is None:
            return
        stamp = (sample.ts.timestamp(), sample.mono)
        last, self._last_stamp = self._last_stamp, stamp
        if last is None:
            return
        jump = (stamp[0] - last[0]) - (stamp[1] - last[1])
        if abs(jump) < CLOCK_JUMP_S:
            return
        direction = "앞으로" if jump > 0 else "뒤로"
        log.warning("시계가 %.0f초 %s 바뀌었습니다", abs(jump), direction)
        if jump > 0:
            self.storage.clock_suspect = False  # 과거에 머물던 시계가 맞춰졌다
        try:
            self.storage.add_event("clock_jump", f"시계가 {abs(jump):.0f}초 {direction} 바뀜")
        except Exception:
            log.exception("시계 변경 기록 실패")

    def _start_purge(self) -> None:
        """보관 정리는 오래 걸릴 수 있어 수집 스레드 밖에서 돈다."""
        if self._purge_thread is not None and self._purge_thread.is_alive():
            return
        self._purge_thread = threading.Thread(target=self._purge, name="flowrig-purge", daemon=True)
        self._purge_thread.start()

    def _purge(self) -> None:
        try:
            removed = self.storage.purge_idle(self._cfg.retention.idle_days)
            if removed:
                log.info("보관 기간이 지난 대기 데이터 %d건을 지웠습니다", removed)
        except Exception:
            log.exception("보관 정리 실패")

    def wait_idle(self, timeout: float | None = 10.0) -> None:
        """돌고 있는 보관 정리가 끝나기를 기다린다(종료할 때, 시험에서)."""
        thread = self._purge_thread
        if thread is not None:
            thread.join(timeout)

    # --- 시험 -----------------------------------------------------------------

    def _check_can_record(self) -> None:
        """기록이 남지 않을 것이 뻔하면 시험을 시작하지 않는다."""
        health = self.storage.health()
        if not health["ok"]:
            raise StorageError(
                "측정값을 저장하지 못하고 있어 시험을 시작할 수 없습니다. "
                "프로그램을 다시 시작해 보고, 계속되면 관리자에게 알려 주세요."
            )
        if health["low_space"]:
            free_mb = (health["free_bytes"] or 0) // (1024 * 1024)
            raise StorageError(
                f"저장 공간이 부족해 시험을 시작할 수 없습니다(남은 공간 {free_mb} MB). "
                "지난 시험을 내보낸 뒤 지워 공간을 마련하세요."
            )

    def check_start(self, name: str) -> None:
        """시험을 시작할 수 없는 까닭이 있으면 StorageError(펌프를 켜기 전에 미리 본다)."""
        self._check_can_record()
        if not (name or "").strip():
            raise StorageError("시편명을 입력해야 합니다")
        current = self.storage.open_test()
        if current is not None:
            state = (
                "진행 중입니다" if current.id == self.current_test_id else "중단된 채 남아 있습니다"
            )
            raise StorageError(f"시험 {current.id}번({current.name})이 {state}")

    def owns(self, sample: Sample) -> bool:
        """이 측정값이 지금 시험의 것인가(시험을 시작하기 전에 읽은 값이 아닌가)."""
        run = self._run
        return run is not None and not self._closing and sample.total_epoch >= run.from_epoch

    def start_test(self, name: str, condition: str | None = None, note: str | None = None) -> Test:
        """시험을 시작한다. 적산 유량은 0부터."""
        self._check_can_record()
        with self.changing:
            test = self.storage.start_test(name, condition, note)
            self._begin(test, 0.0, 0.0)
            self._save_sensors(test.id)
        return test

    def _begin(self, test: Test, total_l: float, elapsed_s: float) -> None:
        """이제부터 들어오는 값은 이 시험의 것이다."""
        with self._lock:
            epoch = self._collector.set_total(total_l)
            self._lost_in_test = 0
            self._run = _Running(test, epoch, elapsed_s, self._clock())

    def stop_test(
        self, test_id: int, aborted: bool = False, extra: dict[str, Any] | None = None
    ) -> Test:
        """진행 중이거나 중단된 시험을 끝내고 요약을 계산한다. extra는 요약에 함께 적을 항목.

        저장하지 못하면 예외를 내고, 진행 중이던 시험은 계속 기록한다. 다만 저장 파일에 이미
        끝난 것으로 적혀 있으면 끝낸 것이다(진행 중이라고 우기면 다시는 끝낼 수 없다).
        """
        extra = dict(extra or {})
        with self.changing:
            with self._lock:
                run = self._run if self.current_test_id == test_id else None
                if run is not None:
                    self._closing = True  # 이제부터 들어오는 값은 대기 데이터다
                    # 시험 시간은 종료를 누른 순간까지다(벽시계가 아니라 멈추지 않는 시계로 잰다).
                    # 중단된 시험을 바로 끝낼 때는 저장부가 마지막 측정값의 경과 초를 쓴다
                    extra["duration_s"] = round(run.elapsed(self._clock()), 1)
                    if self._lost_in_test:
                        extra["lost_samples"] = self._lost_in_test
            with self._insert_lock:
                pass  # 저장 중이던 값이 있으면 다 들어간 뒤에 요약을 낸다
            over = True  # 이 시험은 더 진행 중이 아니다
            try:
                test = self.storage.stop_test(test_id, ABORTED if aborted else DONE, extra)
            except BaseException:
                stored = None
                if run is not None:
                    over, stored = self._stored_end(test_id)
                if stored is None:
                    raise
                log.warning("시험 %d번은 이미 끝난 것으로 저장되어 있습니다", test_id)
                test = stored
            finally:
                if run is not None:
                    with self._lock:
                        self._closing = False
                        if over:
                            self._run = None
            with self._lock:
                if self.interrupted and self.interrupted.id == test_id:
                    self.interrupted = None
        return test

    def _stored_end(self, test_id: int) -> tuple[bool, Test | None]:
        """끝내기에 실패한 시험이 저장 파일에는 어떻게 되어 있나: (끝났거나 없는가, 끝난 시험)."""
        try:
            test = self.storage.get_test(test_id)
        except NotFoundError:
            return True, None
        except Exception:
            return False, None  # 읽지도 못한다. 끝났다는 증거가 없으므로 이어서 기록한다
        return (True, test) if test.status in (DONE, ABORTED) else (False, None)

    def resume_test(self, test_id: int) -> Test:
        """중단된 시험을 이어서 기록한다. 적산 유량과 경과 시간은 마지막 값에서 이어 간다."""
        self.storage.get_test(test_id)  # 없는 시험이면 여기서 알린다
        if not self.storage.health()["ok"]:
            self._check_can_record()
        with self.changing:
            elapsed = self.storage.test_elapsed_s(test_id)
            test, total_l = self.storage.resume_test(test_id)
            self._begin(test, total_l, elapsed)
            self.interrupted = None
            return self._note_sensor_changes(test, elapsed)

    def _save_sensors(self, test_id: int) -> None:
        """이 시험을 지금 어떤 센서 설정으로 재는지 적어 둔다."""
        try:
            data = {"test": test_id, "sensors": sensor_texts(self._cfg)}
            self.storage.kv_set(KV_TEST_SENSORS, json.dumps(data, ensure_ascii=False))
        except Exception:
            log.exception("시험의 센서 설정을 적어 두지 못했습니다")

    def _test_sensors(self, test_id: int) -> dict[str, str] | None:
        """적어 둔 센서 설정. 이 시험의 것이 없으면 None."""
        try:
            data = json.loads(self.storage.kv_get(KV_TEST_SENSORS) or "{}")
            return data["sensors"] if data.get("test") == test_id else None
        except Exception:
            log.exception("시험의 센서 설정을 읽지 못했습니다")
            return None

    def _note_sensor_changes(self, test: Test, elapsed: float) -> Test:
        """중단된 사이에 센서 설정이 바뀌었으면 메모에 적는다. 앞뒤 값이 다른 까닭이 남는다."""
        old, new = self._test_sensors(test.id), sensor_texts(self._cfg)
        if old is None or old == new:
            return test
        names = sensor_names(self._cfg)
        changed = ", ".join(
            f"{names.get(k, k)} {old.get(k, '없음')} → {new.get(k, '없음')}"
            for k in {**old, **new}
            if old.get(k) != new.get(k)
        )
        text = f"[이어서 기록] {elapsed:.0f}초부터 센서 설정이 다름: {changed}"
        room = NOTE_MAX - len(text) - 1  # 길이를 넘으면 화면에서 고쳐 저장할 수 없다
        note = f"{(test.note or '')[: max(room, 0)]}\n{text}".strip()[:NOTE_MAX]
        try:
            test = self.storage.update_test(test.id, note=note)
        except Exception:
            log.exception("바뀐 센서 설정을 시험의 메모에 적지 못했습니다")
            return test
        self.refresh(test)
        self._save_sensors(test.id)
        return test

    def delete_test(self, test_id: int) -> Test:
        """끝난 시험을 지운다. 진행 중이거나 중단된 시험은 거부한다."""
        if self.current_test_id == test_id:
            raise StorageError(f"시험 {test_id}번은 진행 중입니다. 먼저 종료한 뒤 지울 수 있습니다")
        return self.storage.delete_test(test_id)
