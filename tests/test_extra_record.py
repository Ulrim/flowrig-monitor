"""직접 입력한 센서의 값이 저장되고 요약과 CSV에 나오는지."""

import csv
import io
import sqlite3
from types import SimpleNamespace

from flowrig.collector import TEMP_FRESH_S, Collector, TemperaturePoller
from flowrig.config import assign_module
from flowrig.drivers.base import DriverError
from flowrig.exporting import summary_rows
from flowrig.storage import Storage
from tests.test_collector import FixedTemp, ScriptedAI
from tests.test_pump_api import V2
from tests.test_storage import sample, store  # noqa: F401

LEVEL = {"name": "수위", "unit": "cm", "min": 0, "max": 200}


def table(text):
    return list(csv.reader(io.StringIO(text)))


def test_values_are_stored_summarised_and_exported(store):  # noqa: F811
    t = store.start_test("시편")
    for i, v in enumerate((100.0, None, 110.0)):
        store.insert_sample(sample(i, extras={"수위(cm)": v, "=pH": 7.0}), t.id, i)
    store.stop_test(t.id)
    head, *rows = table(store.csv_text(t.id))
    assert head[-3:] == ["상태", "수위(cm)", "'=pH"]
    assert [r[-2:] for r in rows] == [["100.000", "7.000"], ["", "7.000"], ["110.000", "7.000"]]
    level, ph = store.get_test(t.id).summary["extras"]
    assert level == {"label": "수위(cm)", "avg": 105.0, "min": 100.0, "max": 110.0}
    assert ph["label"] == "=pH"


def test_a_test_without_own_sensors_looks_as_before(store):  # noqa: F811
    t = store.start_test("시편")
    store.insert_sample(sample(0), t.id, 0)
    store.stop_test(t.id)
    assert table(store.csv_text(t.id))[0][-1] == "상태"
    assert "extras" not in store.get_test(t.id).summary


def test_sensor_added_when_resumed_leaves_earlier_rows_empty(store):  # noqa: F811
    t = store.start_test("시편")
    store.insert_sample(sample(0), t.id, 0)
    store.insert_sample(sample(1, extras={"수위(cm)": 5.0}), t.id, 1)
    head, *rows = table(store.csv_text(t.id))
    assert head[-1] == "수위(cm)" and [r[-1] for r in rows] == ["", "5.000"]
    assert all(len(r) == len(head) for r in rows)


def test_sensor_that_never_answered_still_has_a_column(store, cfg3):  # noqa: F811
    t = store.start_test("시편")
    store.insert_sample(sample(0, extras={"수위(cm)": None}), t.id, 0)
    store.stop_test(t.id)
    head, row = table(store.csv_text(t.id))
    assert (head[-1], row[-1]) == ("수위(cm)", "")
    rows = summary_rows(SimpleNamespace(storage=store, config=cfg3, version_text="시험판"), t.id)
    assert ["수위(cm)", "", "", "", ""] in rows


def test_old_file_gets_the_column_and_keeps_its_rows(tmp_path):
    path = tmp_path / "flowrig.db"
    db = sqlite3.connect(path)
    db.executescript(V2)
    db.close()
    s = Storage(path)
    assert "수위" not in s.csv_text(7) and ",8.00," in s.csv_text(7)
    s.insert_sample(sample(5, extras={"수위(cm)": 9.0}), 7, 5)
    assert table(s.csv_text(7))[-1][-1] == "9.000"
    s.close()


def test_collected_sample_carries_the_values(cfg3, clock):
    cfg = assign_module(cfg3, 5, extra=LEVEL)
    cfg = assign_module(cfg, 6, extra=LEVEL)
    ai = ScriptedAI()
    ai.values |= {5: 30000 + 12 * 249, 6: 30000 + 4 * 249}
    c = Collector(cfg, ai, TemperaturePoller(cfg, FixedTemp(), clock=clock), clock=clock)
    got = c.run_cycle().extras
    assert list(got) == ["수위(cm)", "수위(cm) 6번"]  # 이름이 같으면 번호로 가른다
    assert abs(got["수위(cm)"] - 100) < 0.1 and abs(got["수위(cm) 6번"]) < 0.1
    ai.values[5] = DriverError("없음")
    assert c.run_cycle().extras["수위(cm)"] is None
    clock.now += TEMP_FRESH_S + 1
    assert Collector(cfg3, ai, c.temps, clock=clock).run_cycle().extras == {}
