"""센서용 USB 변환기와 Zigbee 동글을 포트를 열지 않고 가려낸다.

동글 이름은 zigbee-herdsman의 adapterDiscovery에 적힌 실제 이름이다. 우리 동글로 확인한 것은 아니다.
"""

import pytest

from flowrig import serialports
from flowrig.config import ModbusAiConfig, SerialConfig
from flowrig.drivers.base import DriverError
from flowrig.drivers.modbus_ai import ModbusAnalogInput, find_ports, resolve_port

CP, CH_E = "10c4:ea60", "1a86:55d4"
DONGLES = [
    ("usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_b8b49abd27a6ed11-if00-port0", CP, "zstack"),
    ("usb-Silicon_Labs_Sonoff_Zigbee_3.0_USB_Dongle_Plus_0111-if00-port0", CP, "zstack"),
    ("usb-ITEAD_SONOFF_Zigbee_3.0_USB_Dongle_Plus_V2_20240122184111-if00", CH_E, "ember"),
    ("usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_186ff44314e2ed11-if00-port0", CH_E, "ember"),
    ("usb-Itead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_V2_a6ee897e4d1fef11-if00-port0", CP, "ember"),
    ("usb-SONOFF_SONOFF_Dongle_Max_MG24_08965d6b0674ef11-if00-port0", CP, "ember"),
    ("usb-SONOFF_SONOFF_Dongle_Plus_MG24_b023a583a66bef11-if00-port0", CP, "ember"),
    ("usb-SONOFF_SONOFF_Dongle_Lite_MG21_c82fc0a1a36bef11-if00-port0", CP, "ember"),
    ("usb-SONOFF_SONOFF_Dongle_Plus_CC2674P10_141ff85f6b12f011-if00-port0", CP, "zstack"),
    ("usb-SONOFF_SONOFF_Dongle_Max_CC2674P10_mp10-80B54EDBBD8C-if00", "303a:4001", "zstack"),
]
# 이름에 단서가 없는 CH9102: ZBDongle-E일 수도, RS485 컨버터일 수도 있다
UNNAMED = ("usb-1a86_USB_Single_Serial_54DD002111-if00", CH_E, "ember")
CONVERTERS = [
    ("usb-1a86_USB_Serial-if00-port0", "1a86:7523"),
    ("usb-1a86_USB2.0-Serial-if00-port0", "1a86:7523"),
    ("usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0", "0403:6001"),
    ("usb-FTDI_USB-RS485_Cable_FT1234-if00-port0", "0403:6001"),
    ("usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0", CP),
]


class Pi:
    """가짜 /dev와 /sys."""

    def __init__(self, root):
        self.dev, self.sys = root / "dev", root / "sys"
        (self.dev / "serial/by-id").mkdir(parents=True)
        (self.sys / "class/tty").mkdir(parents=True)
        self.count = 0

    def plug(self, name, usb_id, tty=None, maker="", product=""):
        """name이 None이면 by-id 이름 없이 꽂힌 것. 쓰게 될 경로를 돌려준다."""
        tty = tty or f"ttyUSB{self.count}"
        self.count += 1
        real = self.dev / tty
        real.touch()
        usb = self.sys / f"devices/usb1/1-{self.count}"
        node = usb / f"1-{self.count}:1.0/{tty}"
        node.mkdir(parents=True)
        vendor, _, item = usb_id.partition(":")
        for key, text in (
            ("idVendor", vendor),
            ("idProduct", item),
            ("manufacturer", maker),
            ("product", product),
        ):
            (usb / key).write_text(text + "\n")
        (self.sys / "class/tty" / tty).mkdir()
        (self.sys / "class/tty" / tty / "device").symlink_to(node)
        if name is None:
            return str(real)
        link = self.dev / "serial/by-id" / name
        link.symlink_to(real)
        return str(link)


@pytest.fixture
def pi(tmp_path, monkeypatch):
    fake = Pi(tmp_path)
    monkeypatch.setattr(serialports, "DEV_ROOT", fake.dev)
    monkeypatch.setattr(serialports, "SYS_ROOT", fake.sys)
    monkeypatch.setattr(serialports, "ZIGBEE_CONF", tmp_path / "zigbee.conf")
    monkeypatch.setattr(serialports, "ZIGBEE_STATUS", tmp_path / "status.json")
    fake.conf = tmp_path / "zigbee.conf"
    return fake


@pytest.mark.parametrize("name,usb_id,adapter", DONGLES)
def test_dongle_names(pi, name, usb_id, adapter):
    pi.plug(name, usb_id)
    (port,) = serialports.list_ports()
    assert (port.kind, port.adapter) == ("zigbee", adapter)
    assert find_ports() == []
    with pytest.raises(DriverError, match="센서용 USB 장치가 없습니다"):
        resolve_port("auto")


@pytest.mark.parametrize("name,usb_id", CONVERTERS)
@pytest.mark.parametrize("dongle", [*DONGLES, UNNAMED], ids=lambda d: d[0][4:30])
@pytest.mark.parametrize("dongle_first", [True, False])
def test_converter_is_found_next_to_the_dongle(pi, name, usb_id, dongle, dongle_first):
    if dongle_first:
        pi.plug(dongle[0], dongle[1])
        want = pi.plug(name, usb_id)
    else:
        want = pi.plug(name, usb_id)
        pi.plug(dongle[0], dongle[1])
    assert resolve_port("auto") == want


def test_unnamed_chip_alone_is_the_sensor_converter_without_a_pump(pi):
    """펌프를 쓰지 않는 장치의 CH9102 컨버터가 갱신 뒤에도 그대로 쓰여야 한다."""
    port = pi.plug(*UNNAMED[:2])
    assert resolve_port("auto") == port
    assert resolve_port(port) == port


def test_unnamed_chip_alone_is_not_opened_when_the_pump_parts_are_installed(pi):
    port = pi.plug(*UNNAMED[:2])
    pi.conf.write_text("# 비어 있음\n")
    with pytest.raises(DriverError, match="센서용 USB 장치가 없습니다"):
        resolve_port("auto")
    assert resolve_port(port) == port  # 사람이 직접 적으면 센서용이다
    serialports.choose_dongle(port, "ember")  # 동글이라고 정했으면 직접 적어도 열지 않는다
    with pytest.raises(DriverError, match="Zigbee 동글입니다"):
        resolve_port(port)


@pytest.mark.parametrize("dongle", DONGLES, ids=lambda d: d[0][4:30])
@pytest.mark.parametrize("parts", [True, False])
def test_unnamed_chip_next_to_a_clear_dongle_is_the_sensor_converter(pi, dongle, parts):
    if parts:
        pi.conf.write_text("")
    pi.plug(*dongle[:2])
    want = pi.plug(*UNNAMED[:2])
    assert resolve_port("auto") == want


def test_two_unnamed_chips_are_settled_by_the_chosen_dongle(pi):
    pi.conf.write_text("")
    dongle = pi.plug(*UNNAMED[:2])
    want = pi.plug("usb-1a86_USB_Single_Serial_99-if00", CH_E)
    with pytest.raises(DriverError):
        resolve_port("auto")
    serialports.choose_dongle(dongle, "ember")
    assert resolve_port("auto") == want


def test_without_by_id_names_the_usb_strings_decide(pi):
    pi.plug(None, CP, maker="ITEAD", product="Sonoff Zigbee 3.0 USB Dongle Plus V2")
    want = pi.plug(None, "1a86:7523", product="USB Serial")
    assert resolve_port("auto") == want


def test_two_converters_still_have_to_be_chosen(pi):
    for name, usb_id in CONVERTERS[1:3]:
        pi.plug(name, usb_id)
    pi.plug(DONGLES[0][0], DONGLES[0][1])
    with pytest.raises(DriverError, match="여러 개"):
        resolve_port("auto")


def test_dongle_known_only_by_the_saved_port(pi):
    """이름으로 알 수 없는 동글이라도 펌프 통신이 쓰기로 했으면 센서용으로 열지 않는다."""
    dongle = pi.plug("usb-Silicon_Labs_CP2102N_a215650c-if00-port0", CP)
    want = pi.plug(*CONVERTERS[0])
    with pytest.raises(DriverError, match="여러 개"):
        resolve_port("auto")
    serialports.ZIGBEE_CONF.write_text("# 비어 있음\n")
    serialports.choose_dongle(dongle, "ember")
    assert f"PORT={dongle}\nADAPTER=ember" in serialports.ZIGBEE_CONF.read_text()
    assert resolve_port("auto") == want
    with pytest.raises(DriverError, match="Zigbee 동글입니다"):
        resolve_port(dongle)


def test_explicit_port_wins_unless_it_is_the_dongle(pi):
    dongle = pi.plug(DONGLES[0][0], DONGLES[0][1])
    other = pi.plug(*CONVERTERS[0])
    assert resolve_port(other) == other
    for path in (dongle, str(pi.dev / "ttyUSB0")):  # 다른 이름으로 적어도 같은 장치다
        with pytest.raises(DriverError, match="Zigbee 동글입니다"):
            resolve_port(path)


def test_choosing_something_not_plugged_in_is_refused(pi):
    with pytest.raises(ValueError):
        serialports.choose_dongle("/dev/ttyUSB9", "ember")
    port = pi.plug(DONGLES[0][0], DONGLES[0][1])
    with pytest.raises(ValueError):
        serialports.choose_dongle(port, "deconz")


def test_the_dongle_is_never_opened(pi):
    """동글만 꽂혀 있어도, 둘 다 꽂혀 있어도 여는 것은 센서용뿐이다."""
    opened = []

    def factory(serial):
        opened.append(serial.port)
        raise OSError("시험")

    pi.plug(DONGLES[0][0], DONGLES[0][1])
    driver = ModbusAnalogInput(SerialConfig(port="auto"), ModbusAiConfig(), factory)
    with pytest.raises(DriverError):
        driver.read_raw(1)
    assert opened == []
    want = pi.plug(*CONVERTERS[0])
    with pytest.raises((DriverError, OSError)):
        driver.read_raw(1)
    assert opened == [want]
