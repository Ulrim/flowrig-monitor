import pytest

from flowrig.network import Network, NetworkError

SHOW = """GENERAL.DEVICE:eth0
GENERAL.TYPE:ethernet
GENERAL.STATE:100 (connected)
GENERAL.CONNECTION:Wired connection 1
IP4.ADDRESS[1]:192.168.0.21/24

GENERAL.DEVICE:wlan0
GENERAL.TYPE:wifi
GENERAL.STATE:30 (disconnected)
GENERAL.CONNECTION:

GENERAL.DEVICE:lo
GENERAL.TYPE:loopback
GENERAL.STATE:100 (connected (externally))
GENERAL.CONNECTION:lo
IP4.ADDRESS[1]:127.0.0.1/8
"""
WIFI = """ :Lab\\:5G:48:WPA2
*:Factory:71:WPA2
 :Factory:90:WPA2
 :Guest:35:
 ::20:WPA2
"""


class FakeNmcli:
    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(args)
        for key, value in self.outputs.items():
            if key in args:
                return value
        return 0, ""


def test_status_lists_ethernet_and_wifi_only():
    net = Network(FakeNmcli({"show": (0, SHOW)}), available=True)
    devices = net.status()["devices"]
    assert [(d["type_text"], d["connected"], d["addresses"]) for d in devices] == [
        ("이더넷", True, ["192.168.0.21"]),
        ("와이파이", False, []),
    ]


def test_scan_dedupes_and_orders():
    net = Network(FakeNmcli({"list": (0, WIFI)}), available=True)
    found = net.scan()
    assert [(n["ssid"], n["signal"], n["secured"], n["in_use"]) for n in found] == [
        ("Factory", 71, True, True),  # 연결된 것이 맨 위
        ("Lab:5G", 48, True, False),  # 이름 속의 ':'
        ("Guest", 35, False, False),
    ]


def test_connect_passes_arguments_without_shell_and_translates_errors():
    nmcli = FakeNmcli({})
    net = Network(nmcli, available=True)
    net.connect("Lab; rm -rf /", "pass word 1")
    assert nmcli.calls[-1] == [
        "device",
        "wifi",
        "connect",
        "Lab; rm -rf /",
        "password",
        "pass word 1",
    ]
    net.connect("Guest")
    assert nmcli.calls[-1] == ["device", "wifi", "connect", "Guest"]

    bad = Network(
        FakeNmcli({"connect": (4, "Error: Secrets were required, but not provided.")}), True
    )
    with pytest.raises(NetworkError, match="비밀번호가 맞지 않습니다"):
        bad.connect("Factory", "wrongpass")
    with pytest.raises(NetworkError, match="8~63자"):
        net.connect("Factory", "short")


def test_unavailable_is_reported_not_raised():
    net = Network(available=False)
    assert net.status() == {"available": False, "devices": []}
    with pytest.raises(NetworkError, match="지원하지 않습니다"):
        net.scan()
