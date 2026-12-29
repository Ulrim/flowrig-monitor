"""드라이버 공통 형식.

수집부는 이 형식만 알고, 실제 장치인지 모의 장치인지는 모른다.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class DriverError(Exception):
    """장치가 응답하지 않거나 값을 읽지 못했을 때."""


class AnalogInputDriver(ABC):
    """4-20 mA 입력 모듈. 환산 전 원시값을 돌려준다."""

    @abstractmethod
    def read_raw(self, unit_id: int) -> int:
        """국번 unit_id 모듈의 원시값을 한 번 읽는다. 실패하면 DriverError."""

    def probe(self, unit_id: int) -> tuple[int | None, bytes]:
        """점검용으로 한 번 불러 (원시값, 받은 바이트)를 돌려준다.

        대답이 없으면 (None, b""), 깨진 대답이면 (None, 받은 것). 통신 포트 자체를 쓸 수
        없으면 DriverError.
        """
        try:
            return self.read_raw(unit_id), b""
        except DriverError:
            return None, b""

    def set_address(self, unit_id: int, new_id: int) -> None:
        """모듈 번호를 바꾼다. 모듈 전원을 껐다 켜야 적용된다."""
        raise DriverError("모의 모드에서는 모듈 번호를 바꿀 수 없습니다")

    def close(self) -> None:  # noqa: B027 - 닫을 것이 없는 드라이버는 그대로 둔다
        pass


class TemperatureDriver(ABC):
    """수온 센서."""

    @abstractmethod
    def read_celsius(self, w1_id: str) -> float:
        """센서 고유번호 w1_id의 수온(℃)을 읽는다. 실패하면 DriverError."""

    @abstractmethod
    def list_sensors(self) -> list[str]:
        """연결된 센서의 고유번호 목록."""

    def close(self) -> None:  # noqa: B027
        pass
