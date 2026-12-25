"""설정 잠금: 4~6자리 번호로 설정 변경을 막는다(기본은 꺼짐).

로그인이 아니라 '실수 방지용 잠금'이다. 번호는 설정 파일에 암호화한 값(pin_hash)으로만
남기고, 번호를 맞게 넣으면 잠깐 쓰는 열쇠(token)를 내준다. 설정을 바꾸는 요청은 그 열쇠를
X-Flowrig-Unlock 머리말에 실어 보낸다.

번호를 잊었을 때: 설정 파일(/etc/flowrig/config.yaml)의 security.pin_hash 를 "" 로 고치고
프로그램을 다시 시작한다(또는 tools/reset_pin.py).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections.abc import Callable

PIN_RE = re.compile(r"^\d{4,6}$")
ITERATIONS = 100_000
TOKEN_TTL_S = 300.0  # 5분 뒤 다시 잠긴다
MAX_ATTEMPTS = 5  # 이만큼 잇달아 틀리면 잠시 받지 않는다
LOCKOUT_S = 30.0
HEADER = "X-Flowrig-Unlock"


class LockError(Exception):
    def __init__(self, message: str, code: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s


def check_pin_format(pin: str) -> str:
    if not isinstance(pin, str) or not PIN_RE.match(pin):
        raise LockError("잠금 번호는 숫자 4~6자리여야 합니다.", "bad_pin")
    return pin


def hash_pin(pin: str, salt: bytes | None = None) -> str:
    """'pbkdf2_sha256$반복수$salt$hash' 꼴의 문자열."""
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, digest = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac(
            "sha256", pin.encode("utf-8"), bytes.fromhex(salt), int(iterations)
        )
        return hmac.compare_digest(calc.hex(), digest)
    except (ValueError, TypeError):
        return False


class SettingsLock:
    """열쇠(token) 발급과 확인. 저장된 pin_hash는 부를 때마다 get_hash()로 읽는다."""

    def __init__(
        self, get_hash: Callable[[], str], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._get_hash = get_hash
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, float] = {}
        self._failures = 0
        self._blocked_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self._get_hash())

    def unlock(self, pin: str) -> tuple[str, float]:
        """번호가 맞으면 (열쇠, 유효 시간 초)를 돌려준다."""
        stored = self._get_hash()
        if not stored:
            raise LockError("설정 잠금이 꺼져 있습니다.", "not_enabled")
        with self._lock:
            now = self._clock()
            if now < self._blocked_until:
                wait = self._blocked_until - now
                raise LockError(
                    f"번호를 여러 번 틀렸습니다. {wait:.0f}초 뒤에 다시 시도하세요.",
                    "too_many",
                    retry_after_s=wait,
                )
            if not verify_pin(str(pin), stored):
                self._failures += 1
                if self._failures >= MAX_ATTEMPTS:
                    self._failures = 0
                    self._blocked_until = now + LOCKOUT_S
                raise LockError("잠금 번호가 맞지 않습니다.", "wrong_pin")
            self._failures = 0
            self._tokens = {t: exp for t, exp in self._tokens.items() if exp > now}
            token = secrets.token_urlsafe(24)
            self._tokens[token] = now + TOKEN_TTL_S
        return token, TOKEN_TTL_S

    def is_unlocked(self, token: str | None) -> bool:
        """잠금이 꺼져 있거나, 아직 유효한 열쇠를 가져왔으면 True."""
        if not self.enabled:
            return True
        if not token:
            return False
        with self._lock:
            expires = self._tokens.get(token)
            return expires is not None and expires > self._clock()

    def lock_now(self) -> None:
        """내준 열쇠를 모두 버린다(번호를 바꿨을 때, '지금 잠그기')."""
        with self._lock:
            self._tokens.clear()
