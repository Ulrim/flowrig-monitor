"""통신선에 연결된 변환 모듈을 찾고, 응답이 없는 까닭을 짚는다.

1번부터 차례로 불러 보고 대답한 번호와 값을 모은다. 대답이 '없는 것'과 '깨진 것'을 나눠 본다:
한 번호를 쓰는 모듈이 둘이면 대답이 겹쳐 깨진다.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from flowrig.config import Config
from flowrig.convert import calibrate_ma, raw_to_ma
from flowrig.drivers.base import AnalogInputDriver, DriverError

log = logging.getLogger(__name__)

QUICK_LAST = 10
FULL_LAST = 247
TRIES = 3  # 대답한 번호를 불러 보는 횟수
SILENT_TRIES = 2  # 쓰기로 한 번호가 조용할 때 불러 보는 횟수
LOST_S = 600  # 이 안에 대답한 적이 있는 번호가 조용해지면 '끊겼다'고 알린다
PAUSE_S = 0.03  # 사이사이 수집이 통신선을 쓰게 비켜 준다


def _expected(config: Config) -> dict[int, tuple[str, str]]:
    """쓰기로 한 번호 → (센서 태그, 이름). 모듈로 읽는 수온도 들어간다."""
    out = {config.channels[k].unit_id: (k, config.channels[k].name) for k in config.channel_keys}
    for key, module in config.temperature_modules.items():
        out[module.unit_id] = (key, config.temperature[key].name)
    for extra in config.extra_sensors:
        out[extra.unit_id] = (f"X{extra.unit_id}", extra.name)
    return out


def _item(level: str, title: str, *steps: str) -> dict[str, Any]:
    return {"level": level, "title": title, "steps": list(steps)}


def diagnose(
    modules: list[dict[str, Any]], config: Config, last: int, lost: list[int] | None = None
) -> list[dict[str, Any]]:
    """찾은 결과로 무엇이 문제인지와 확인할 것을 급한 차례로 돌려준다.

    lost는 조금 전까지 대답하다가 지금은 조용하거나 깨진 번호들이다.
    """
    found = {m["unit_id"]: m for m in modules if m["good"]}
    broken = [m["unit_id"] for m in modules if m["broken"]]
    expected = {unit: name for unit, (_, name) in _expected(config).items()}
    # 유량계의 출력에 물린 모듈
    from_meter = {config.channels[k].unit_id for k in config.channel_keys if k == "FT1"}
    from_meter |= {m.unit_id for m in config.temperature_modules.values()}
    missing = [u for u in expected if u not in found]
    strangers = [u for u in found if u not in expected]
    items: list[dict[str, Any]] = []

    if lost:
        numbers = ", ".join(f"{u}번" for u in lost)
        items.append(
            _item(
                "bad",
                f"조금 전까지 대답하던 {numbers}이 끊겼습니다",
                "모듈을 더 꽂은 뒤 끊겼다면 그 모듈의 플러그를 빼 보세요. 다시 나오면 그 모듈의 "
                "A선과 B선이 바뀌었거나 번호가 겹친 것입니다",
                "어느 모듈을 더 꽂아도 끊기면 통신선 부하 문제입니다. 모듈의 종단 저항(120Ω)과 "
                "24V 전압을 확인하세요",
            )
        )
    if broken:
        numbers = ", ".join(f"{u}번" for u in broken)
        items.append(
            _item(
                "bad",
                f"{numbers}을 부르면 깨진 대답이 옵니다. 같은 번호의 모듈이 둘 이상일 수 있습니다",
                "모듈을 하나만 남기고 나머지의 초록 플러그(4칸)를 뽑은 뒤 하나씩 확인하세요",
                "하나만 꽂아도 깨지면 A/B선이 헐겁지 않은지 확인하세요",
            )
        )
    if not found and not broken:
        items.append(
            _item(
                "bad",
                "USB 변환기는 정상인데, 대답하는 모듈이 하나도 없습니다",
                "모듈의 +/−에 24V가 들어오는지 확인하세요(센서와 따로 연결해야 합니다)",
                "변환기 쪽의 A선과 B선을 서로 바꿔 꽂아 보세요",
                "모듈을 하나만 꽂고 다시 찾아 보세요",
            )
        )
        return items
    silent = sorted(u for u in missing if u not in broken)
    if silent:
        names = ", ".join(f"{u}번({expected[u]})" for u in silent)
        which = expected[silent[0]] if len(silent) == 1 else "안 나오는"
        title = f"{names}으로 대답하는 모듈이 없습니다"
        if strangers:
            numbers = ", ".join(f"{u}번" for u in strangers)
            items.append(
                _item(
                    "bad",
                    f"{title}. 대신 {numbers} 모듈이 있습니다",
                    f"{which} 모듈의 번호가 다르게 되어 있을 수 있습니다. "
                    "그 모듈만 꽂고 아래에서 번호를 바꾸세요",
                )
            )
        else:
            numbers = ", ".join(f"{u}번" for u in sorted(found))
            steps = [
                f"{which} 모듈을 하나만 꽂아 보세요. 다른 번호로 나오면 아래에서 번호를 바꾸고, "
                "그래도 안 나오면 그 모듈의 24V나 A/B선 문제입니다"
            ]
            if found:
                steps.insert(
                    0,
                    f"지금 꽂은 모듈이 {len(found)}개보다 많으면, 남는 모듈의 번호가 "
                    f"{numbers}과 겹쳤을 수 있습니다",
                )
            items.append(_item("bad", title, *steps))
    noisy = [u for u, m in sorted(found.items()) if m.get("noisy")]
    if noisy:
        numbers = ", ".join(f"{u}번" for u in noisy)
        items.append(
            _item(
                "warn",
                f"{numbers}의 대답에 잡음이 섞여 있습니다. 값은 걸러서 읽고 있습니다",
                "A/B선을 짧게 하고, 모터·220V 선과 떨어뜨리세요",
            )
        )
    for unit, m in sorted(found.items()):
        name = expected.get(unit)
        if m["good"] < m["tries"]:
            items.append(
                _item(
                    "warn",
                    f"{unit}번은 {m['tries']}번 불러 {m['good']}번만 대답했습니다",
                    "A/B선이 헐겁거나 번호가 같은 모듈이 있을 수 있습니다",
                )
            )
        if name and m["ma"] < config.alarms.wire_break_mA:
            items.append(
                _item(
                    "warn",
                    f"{unit}번({name})은 통신은 되지만 센서에서 전류가 오지 않습니다",
                    "센서에 24V가 들어오는지, 신호선이 모듈의 1CH +에, 24V의 −가 1CH −에 "
                    "연결됐는지 확인하세요",
                    *(
                        ["유량계의 출력이 전류 출력(4~20 mA)으로 설정됐는지 확인하세요"]
                        if unit in from_meter
                        else []
                    ),
                )
            )
    if strangers and not missing:
        numbers = ", ".join(f"{u}번" for u in strangers)
        items.append(
            _item(
                "warn",
                f"쓰지 않는 {numbers} 모듈이 연결되어 있습니다",
                "「모듈 1~10번」에서 그 번호를 눌러 어떤 센서인지(수온 등) 정하세요",
            )
        )
    if not items:
        items.append(_item("ok", "모든 모듈이 제 번호로 대답하고, 센서 전류도 정상입니다"))
    return items


class ModuleScanner:
    """모듈 찾기를 따로 도는 스레드에서 한 번에 하나만 한다."""

    def __init__(
        self,
        ai: AnalogInputDriver,
        config: Callable[[], Config],
        busy: Callable[[], bool] = lambda: False,
    ) -> None:
        self._ai = ai
        self._config = config
        self._busy = busy  # 시험 중이거나 펌프가 켜져 있는가. 그동안 통신선은 측정이 쓴다
        self._lock = threading.Lock()
        self._running = False
        self._at = 0
        self._last = QUICK_LAST
        self._result: dict[str, Any] | None = None
        self._serial = 0
        self._heard: dict[int, float] = {}  # 번호 → 마지막으로 제대로 대답한 시각
        self._cancel = threading.Event()
        self._idle = threading.Event()
        self._idle.set()

    def start(self, last: int = QUICK_LAST) -> None:
        with self._lock:
            if self._running and last <= self._last:
                return
            widen = self._running
        if widen:  # 더 넓게 찾으라고 했으면 돌고 있던 찾기를 그만두고 새로 시작한다
            self._cancel.set()
            self._idle.wait(5)
        with self._lock:
            if self._running:
                return
            self._running, self._at, self._last = True, 0, last
            self._cancel.clear()
            self._idle.clear()
        threading.Thread(
            target=self._run, args=(last,), name="flowrig-modscan", daemon=True
        ).start()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "at": self._at,
                "last": self._last,
                "result": self._result,
            }

    def _run(self, last: int) -> None:
        result: dict[str, Any] = {"scanned_to": last, "modules": [], "error": None}
        try:
            result["modules"] = self.scan(last)
            result["findings"] = diagnose(
                result["modules"], self._config(), last, self._lost(result["modules"], last)
            )
        except DriverError as exc:
            result["error"] = str(exc)
            result["findings"] = [
                _item("bad", str(exc), "USB 통신 변환기를 뺐다가 다른 USB 단자에 꽂아 보세요")
            ]
        except Exception:
            log.exception("모듈 찾기 오류")
            result["error"] = "모듈을 찾는 중 오류가 났습니다"
            result["findings"] = [_item("bad", result["error"], "잠시 뒤 다시 찾아 보세요")]
        with self._lock:
            if not self._cancel.is_set():  # 그만둔 찾기는 반쪽 결과라 버린다
                self._serial += 1
                result["serial"] = self._serial  # 화면이 새 결과인지 알아보는 번호
                self._result = result
            self._running = False
            self._idle.set()

    def _lost(self, modules: list[dict[str, Any]], last: int) -> list[int]:
        now = time.monotonic()
        good = {m["unit_id"] for m in modules if m["good"]}
        lost = [u for u, at in self._heard.items() if u <= last and u not in good]
        lost = sorted(u for u in lost if now - self._heard[u] < LOST_S)
        self._heard.update(dict.fromkeys(good, now))
        return lost

    def scan(self, last: int) -> list[dict[str, Any]]:
        cfg = self._config()
        by_unit = _expected(cfg)
        modules = []
        for unit in range(1, last + 1):
            if self._busy():  # 찾는 사이에 시험이나 펌프가 시작됐다
                self._cancel.set()
            if self._cancel.is_set():
                break
            with self._lock:
                self._at = unit
            tries, good, raw, answers, noisy = 0, 0, None, [], False
            size = 5 + 2 * cfg.modbus_ai.count
            while tries < TRIES:
                value, answer = self._ai.probe(unit)
                tries += 1
                if value is not None:
                    good, raw = good + 1, value
                    noisy = noisy or len(answer) > size
                elif answer:
                    answers.append(answer.hex(" "))
                elif not good and tries >= (SILENT_TRIES if unit in by_unit else 1):
                    break  # 안 쓰는 번호는 한 번만 조용해도 없는 것으로 본다
                time.sleep(PAUSE_S)
            if not good and not answers and unit not in by_unit:
                continue
            key, name = by_unit.get(unit, (None, None))
            ch = cfg.channels.get(key) if key else None
            ma = None
            if raw is not None:
                ma = raw_to_ma(raw, cfg.modbus_ai)
                ma = calibrate_ma(ma, ch) if ch else ma
            modules.append(
                {
                    "unit_id": unit,
                    "key": key,
                    "name": name,
                    "raw": raw,
                    "ma": ma,
                    "tries": tries,
                    "good": good,
                    "broken": sorted(set(answers)),
                    "noisy": noisy,
                }
            )
        return modules

    def change_number(self, current: int, new: int) -> None:
        """하나만 꽂힌 모듈의 번호를 바꾼다. 둘 이상 대답하면 거절한다."""
        self._cancel.set()  # 돌고 있던 찾기는 그만두고 이 일을 먼저 한다
        self._idle.wait(5)
        with self._lock:
            if self._running:
                raise DriverError("모듈을 찾는 중입니다. 끝난 뒤 다시 하세요")
            self._running, self._at, self._last = True, 0, QUICK_LAST
            self._cancel.clear()
            self._idle.clear()
        try:
            seen = [m for m in self.scan(QUICK_LAST) if m["good"] or m["broken"]]
            if self._cancel.is_set():  # 다 불러 보지 못했으면 다른 모듈이 있는지 모른다
                raise DriverError(
                    "모듈을 확인하는 사이에 다른 일이 시작되어 번호를 바꾸지 않았습니다"
                )
            others = [m["unit_id"] for m in seen if m["unit_id"] != current]
            if others or any(m["broken"] for m in seen):
                raise DriverError(
                    "모듈이 둘 이상 연결되어 있습니다. 바꿀 모듈만 남기고 초록 플러그를 뽑으세요"
                )
            if self._ai.probe(current)[0] is None:
                raise DriverError(f"{current}번 모듈이 대답하지 않습니다")
            self._ai.set_address(current, new)
            self._heard.pop(current, None)  # 번호가 바뀐 것이지 끊긴 것이 아니다
            log.info("모듈 번호를 바꿨습니다: %d → %d (전원을 껐다 켜면 적용)", current, new)
        finally:
            with self._lock:
                self._running = False
                self._idle.set()
