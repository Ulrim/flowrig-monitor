from pathlib import Path

import pytest

from flowrig.config import Config, load_config

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"


@pytest.fixture
def cfg(tmp_path) -> Config:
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
