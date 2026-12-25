from datetime import datetime, timedelta
from pathlib import Path

import pytest

from flowrig.config import Config, load_config, parse_config

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"
CT1 = {"name": "전도도", "unit_id": 4, "min": 0, "max": 1000, "unit": "uS/cm"}


@pytest.fixture
def cfg(tmp_path) -> Config:
    """전도도(CT1)까지 있는 설정. 예시 설정에는 CT1이 없어 여기서 더한다."""
    data = load_config(EXAMPLE).model_dump(mode="json", by_alias=True)
    data["channels"]["CT1"] = CT1
    config = parse_config(data)
    config.data_dir = tmp_path / "data"
    return config


@pytest.fixture
def cfg3(tmp_path) -> Config:
    """예시 설정 그대로: 전도도 없이 PT1, PT2, FT1만."""
    config = load_config(EXAMPLE)
    config.data_dir = tmp_path / "data"
    return config


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


class FakeWall:
    """벽시계 흉내. now를 앞뒤로 옮겨 시계가 뛰는 상황(인터넷 시각 맞춤 등)을 만든다."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 9, 30, 0).astimezone()

    def jump(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def wall(monkeypatch) -> FakeWall:
    """수집부·저장부가 보는 벽시계(datetime.now)를 바꿔 끼운다."""
    fake = FakeWall()

    class _Datetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake.now.astimezone(tz) if tz else fake.now.replace(tzinfo=None)

    import flowrig.collector
    import flowrig.storage

    monkeypatch.setattr(flowrig.collector, "datetime", _Datetime)
    monkeypatch.setattr(flowrig.storage, "datetime", _Datetime)
    return fake


@pytest.fixture(autouse=True)
def _allow_test_client_host(monkeypatch):
    """TestClient는 Host를 'testserver'로 보낸다. 시험에서만 이 이름을 장치 이름으로 쳐 준다."""
    import flowrig.security as security

    names = security.default_host_names

    monkeypatch.setattr(security, "default_host_names", lambda: names() | {"testserver"})


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """시험이 실제 인터넷 저장소에 닿지 못하게 한다(이 컴퓨터 안의 주소만 허용).

    설정의 cloud.url이 비어 있으면 내장 주소를 쓰므로, 시험에서 인터넷 저장을 켜기만 해도
    실제 저장소에 가짜 장치가 등록된 적이 있다.
    """
    import urllib.error
    import urllib.request
    from urllib.parse import urlparse

    real = urllib.request.urlopen

    def guarded(request, *args, **kwargs):
        url = request if isinstance(request, str) else request.full_url
        if urlparse(url).hostname not in ("127.0.0.1", "localhost", "::1"):
            raise urllib.error.URLError(f"시험에서는 바깥 주소에 연결하지 않는다: {url}")
        return real(request, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", guarded)
