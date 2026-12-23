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
    # 시험은 계산하기 쉬운 1초 주기·5회 평균으로 돌린다 (예시 설정은 0.5초·3회)
    data["sample_interval_s"] = 1.0
    data["modbus_ai"]["reads_per_sample"] = 5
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
