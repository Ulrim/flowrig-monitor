import pytest

from flowrig.drivers.base import DriverError
from flowrig.drivers.w1_temp import W1Temperature

W1_SLAVE_OK = "72 01 4b 46 7f ff 0e 10 57 : crc=57 YES\n72 01 4b 46 7f ff 0e 10 57 t=23125\n"
W1_SLAVE_BAD = "ff ff ff ff ff ff ff ff ff : crc=c9 NO\nff ff ff ff ff ff ff ff ff t=-62\n"


def sensor(tmp_path, w1_id, **files):
    d = tmp_path / w1_id
    d.mkdir()
    for name, text in files.items():
        (d / name).write_text(text)
    return d


def test_reads_temperature_file(tmp_path):
    sensor(tmp_path, "28-000000000001", temperature="23125\n", w1_slave=W1_SLAVE_BAD)
    assert W1Temperature(tmp_path).read_celsius("28-000000000001") == pytest.approx(23.125)


def test_falls_back_to_w1_slave(tmp_path):
    sensor(tmp_path, "28-000000000001", w1_slave=W1_SLAVE_OK)
    assert W1Temperature(tmp_path).read_celsius("28-000000000001") == pytest.approx(23.125)


def test_negative_temperature(tmp_path):
    sensor(tmp_path, "28-000000000001", temperature="-1500\n")
    assert W1Temperature(tmp_path).read_celsius("28-000000000001") == pytest.approx(-1.5)


@pytest.mark.parametrize(
    "files",
    [
        {},  # 파일 없음
        {"w1_slave": W1_SLAVE_BAD},  # CRC 불량
        {"w1_slave": ""},
        {"temperature": ""},  # 깨진 값은 빈 파일로 나온다
        {"temperature": "85000\n"},  # 변환 전 값
    ],
)
def test_bad_readings_raise(tmp_path, files):
    sensor(tmp_path, "28-000000000001", **files)
    with pytest.raises(DriverError):
        W1Temperature(tmp_path).read_celsius("28-000000000001")


def test_missing_sensor_raises(tmp_path):
    with pytest.raises(DriverError):
        W1Temperature(tmp_path).read_celsius("28-00000000dead")


def test_list_sensors(tmp_path):
    sensor(tmp_path, "28-00000000000b")
    sensor(tmp_path, "28-00000000000a")
    sensor(tmp_path, "w1_bus_master1")
    assert W1Temperature(tmp_path).list_sensors() == ["28-00000000000a", "28-00000000000b"]
    assert W1Temperature(tmp_path / "none").list_sensors() == []
