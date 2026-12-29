"""요청 걸러내기와 응답 머리말(헤더).

로그인이 없는 내부망 장치이므로, 다른 웹 페이지가 사용자의 브라우저를 시켜 이 장치를
조작하는 것(CSRF, DNS 리바인딩, WebSocket 가로채기)을 여기서 막는다.

- Host: 숫자 주소(IP), localhost, 이 장치의 이름(<이름>, <이름>.local), 설정에 적은 이름만 받는다.
- Origin: 값을 바꾸는 요청과 WebSocket은 Origin이 있으면 Host와 같아야 한다.
  Origin이 없는 요청(curl 등 브라우저가 아닌 것)은 그대로 받는다.
- 본문: 값을 바꾸는 요청의 본문은 JSON이어야 하고 크기에 상한이 있다.
- 응답: 보안 머리말과 캐시 머리말을 붙인다.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

MAX_BODY_BYTES = 256 * 1024
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# 화면은 자기 출처의 파일만 쓴다(외부 CDN 없음). uPlot과 화면 코드가 인라인 style을 쓴다
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self' ws: wss:; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
DOC_PATHS = ("/docs", "/redoc", "/openapi.json")  # 모의 모드에서만 열린다(외부 CDN을 쓴다)


def split_host(value: str) -> str:
    """Host 머리말에서 포트를 떼고 소문자 이름만 돌려준다. IPv6는 대괄호를 벗긴다."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def default_host_names() -> set[str]:
    """이 장치를 부르는 이름들. 시작할 때 한 번만 읽는다."""
    names = {"localhost"}
    try:
        name = socket.gethostname().strip().lower()
    except OSError:
        name = ""
    if name:
        short = name.split(".", 1)[0]
        names |= {name, short, f"{short}.local"}
    return names


class SecurityMiddleware:
    """순수 ASGI 미들웨어. HTTP와 WebSocket 모두에 적용된다."""

    def __init__(
        self,
        app: Any,
        allowed_hosts: Iterable[str] = (),
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        self.app = app
        self.names = default_host_names() | {h.strip().lower() for h in allowed_hosts if h.strip()}
        self.max_body_bytes = max_body_bytes

    # --- 판정 -------------------------------------------------------------------

    def host_allowed(self, host_header: str | None) -> bool:
        if not host_header:
            return False
        host = split_host(host_header)
        return is_ip_literal(host) or host in self.names

    @staticmethod
    def origin_matches(origin: str | None, host_header: str) -> bool:
        """Origin이 없으면 통과(브라우저가 아닌 요청). 있으면 Host와 같은 곳이어야 한다."""
        if origin is None:
            return True
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return False  # 'null' 등
        return parts.netloc.lower() == host_header.strip().lower()

    # --- ASGI -------------------------------------------------------------------

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get("host")
        is_ws = scope["type"] == "websocket"
        if not self.host_allowed(host):
            await self._refuse(
                is_ws, send, 400, "허용되지 않은 주소로 접속했습니다. 장치의 주소로 접속하세요."
            )
            return
        # 요청이 도착한 때. 오래 기다린 '펌프 켜기'를 버리는 데 쓴다
        scope["flowrig_received_at"] = time.monotonic()
        method = scope.get("method", "GET")
        mutating = not is_ws and method not in SAFE_METHODS
        if (is_ws or mutating) and not self.origin_matches(headers.get("origin"), host or ""):
            await self._refuse(is_ws, send, 403, "다른 웹 페이지에서 온 요청은 받지 않습니다.")
            return
        if is_ws:
            await self.app(scope, receive, send)
            return
        if mutating:
            try:
                declared = int(headers.get("content-length", "0") or 0)
            except ValueError:
                declared = 0
            if declared > self.max_body_bytes:
                await self._refuse(False, send, 413, "요청이 너무 큽니다.")
                return
            body = await self._read_body(receive)
            if body is None:
                await self._refuse(False, send, 413, "요청이 너무 큽니다.")
                return
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if body and content_type != "application/json":
                await self._refuse(False, send, 415, "요청 본문은 JSON 형식이어야 합니다.")
                return
            receive = _replay(body, receive)
        await self.app(scope, receive, self._with_headers(scope["path"], send))

    async def _read_body(self, receive: Any) -> bytes | None:
        """본문을 상한까지만 읽는다. 넘으면 None."""
        chunks, total = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break  # 연결이 끊겼다
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_body_bytes:
                return None
            chunks.append(chunk)
            if not message.get("more_body"):
                break
        return b"".join(chunks)

    @staticmethod
    async def _refuse(is_ws: bool, send: Any, status: int, detail: str) -> None:
        if is_ws:
            # 받아들이기 전에 닫는다(정책 위반 1008). 브라우저에는 연결 실패로 보인다
            await send({"type": "websocket.close", "code": 1008, "reason": detail})
            return
        body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _with_headers(path: str, send: Any) -> Any:
        is_api = path.startswith("/api/")
        is_page = path.endswith("/") or path.endswith(".html")
        is_doc = path.startswith(DOC_PATHS)

        async def wrapped(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}

                def add(name: bytes, value: str) -> None:
                    if name not in present:
                        headers.append((name, value.encode("latin-1")))

                add(b"x-content-type-options", "nosniff")
                add(b"referrer-policy", "no-referrer")
                add(b"x-frame-options", "DENY")
                if not is_doc:
                    add(b"content-security-policy", CONTENT_SECURITY_POLICY)
                # 화면 파일: 첫 문서는 늘 새로 받고, 나머지는 매번 서버에 물어본다(ETag로 304).
                # 그래야 프로그램을 갱신한 뒤 옛 화면 파일이 캐시에서 나오지 않는다
                add(b"cache-control", "no-store" if is_api or is_page else "no-cache")
                message = {**message, "headers": headers}
            await send(message)

        return wrapped


def _replay(body: bytes, receive: Any) -> Any:
    """이미 읽은 본문을 앱에 다시 내주는 receive."""
    sent = False

    async def replay() -> dict:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay
