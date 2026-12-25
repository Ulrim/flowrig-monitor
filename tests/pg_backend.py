"""시험용 외부 저장소: 잠깐 쓰고 버리는 PostgreSQL과 Supabase(PostgREST) 흉내.

cloud/schema.sql을 진짜 PostgreSQL에 올리고 `/rest/v1/rpc/<함수>` 요청을 그 함수 호출로 바꿔 준다.
실제 Supabase와 같은 SQL이 돌기 때문에 장치 → 저장소 → 웹 화면을 한 PC에서 끝까지 확인할 수 있다.
PostgreSQL이 깔려 있지 않으면(라즈베리파이 등) 쓸 수 없고, 그때 시험은 건너뛴다.

새 의존성 없이 psql 명령만 쓴다. 인터넷으로는 아무것도 보내지 않는다.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

CLOUD_DIR = Path(__file__).parent.parent / "cloud"
SCHEMA = CLOUD_DIR / "schema.sql"
_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
# PostgREST가 SQLSTATE를 HTTP 상태로 바꾸는 규칙(자주 나오는 것만)
_STATUS_BY_PREFIX = (
    ("42501", 401),
    ("28", 403),
    ("23", 409),
    ("25006", 405),
    ("53", 503),
    ("22", 400),
)


class PgUnavailable(Exception):
    """PostgreSQL을 띄울 수 없다(깔려 있지 않거나 권한이 없다)."""


def _find(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for path in sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"), reverse=True):
        return str(path)
    return None


def _as_user() -> list[str]:
    """PostgreSQL 서버는 root로 돌지 않는다. root이면 사용자 이름공간 안에서 돌린다."""
    if os.geteuid() != 0:
        return []
    unshare = shutil.which("unshare")
    prefix = [unshare, "-U", "--map-user=1000", "--map-group=1000"] if unshare else []
    if not prefix or subprocess.run([*prefix, "true"], capture_output=True, check=False).returncode:
        raise PgUnavailable("root로는 PostgreSQL을 띄울 수 없습니다")
    return prefix


class LocalPostgres:
    """임시 폴더에 만든 PostgreSQL. 유닉스 소켓으로만 듣는다(포트를 쓰지 않는다)."""

    def __init__(self) -> None:
        initdb, postgres, psql = _find("initdb"), _find("postgres"), _find("psql")
        if not (initdb and postgres and psql):
            raise PgUnavailable("PostgreSQL이 깔려 있지 않습니다")
        self._psql = psql
        prefix = _as_user()
        self.dir = Path(tempfile.mkdtemp(prefix="frpg"))
        if len(str(self.dir)) > 80:  # 소켓 경로 길이 제한
            shutil.rmtree(self.dir, ignore_errors=True)
            raise PgUnavailable("임시 폴더 경로가 너무 깁니다")
        data = self.dir / "data"
        self._proc: subprocess.Popen[bytes] | None = None
        try:
            done = subprocess.run(
                [*prefix, initdb, "-D", str(data), "-U", "postgres", "-A", "trust", "-E", "UTF8"],
                capture_output=True,
                check=False,
            )
            if done.returncode:
                raise PgUnavailable(done.stderr.decode("utf-8", "replace")[-300:])
            self._log = open(self.dir / "pg.log", "wb")  # noqa: SIM115 (서버가 끝날 때 닫는다)
            self._proc = subprocess.Popen(
                [
                    *prefix,
                    postgres,
                    "-D",
                    str(data),
                    "-k",
                    str(self.dir),
                    "-c",
                    "listen_addresses=",
                    "-c",
                    "fsync=off",
                ],
                stdout=self._log,
                stderr=subprocess.STDOUT,
            )
            for _ in range(200):
                if self._run("select 1", check=False).returncode == 0:
                    break
                if self._proc.poll() is not None:
                    raise PgUnavailable("PostgreSQL이 시작하지 못했습니다")
                time.sleep(0.05)
            else:
                raise PgUnavailable("PostgreSQL이 시작하지 못했습니다")
            # Supabase에만 있는 역할을 미리 만든다
            self.sql("create role anon nologin; create role authenticated nologin;")
        except BaseException:
            self.close()
            raise

    def _run(self, sql: str, check: bool = True, variables: dict[str, str] | None = None):
        cmd = [
            self._psql,
            "-h",
            str(self.dir),
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-X",
            "-q",
            "-At",
        ]
        cmd += ["-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose"]
        for key, value in (variables or {}).items():
            cmd += ["-v", f"{key}={value}"]
        done = subprocess.run(cmd, input=sql.encode("utf-8"), capture_output=True, check=False)
        if check and done.returncode:
            raise RuntimeError(done.stderr.decode("utf-8", "replace"))
        return done

    def sql(self, sql: str, variables: dict[str, str] | None = None) -> str:
        """관리자(postgres)로 SQL을 실행하고 결과 글자를 돌려준다."""
        return self._run(sql, variables=variables).stdout.decode("utf-8").strip()

    def load(self, path: Path = SCHEMA) -> None:
        self.sql(path.read_text(encoding="utf-8"))

    def reset(self) -> None:
        """표와 함수를 모두 지운다(다음 시험을 빈 DB에서 시작한다)."""
        self.sql(
            "drop schema public cascade; create schema public;"
            "grant usage on schema public to anon, authenticated;"
        )

    def rpc(self, function: str, args: dict[str, Any], role: str = "anon") -> tuple[int, Any]:
        """PostgREST처럼 함수를 부른다. (HTTP 상태, 응답 본문)을 돌려준다."""
        if not _NAME.match(function) or not all(_NAME.match(k) for k in args):
            return 404, {"code": "PGRST202", "message": "no such function"}
        # 인자 이름이 모두 맞는 함수를 찾는다(PostgREST도 이름으로 고른다)
        found = self.sql(
            "select coalesce(json_agg(json_build_object('names', p.proargnames, 'types',"
            " (select json_agg(t::regtype::text) from unnest(p.proargtypes) t))), '[]')"
            " from pg_proc p where p.pronamespace = 'public'::regnamespace"
            f" and p.proname = '{function}' and has_function_privilege('{role}', p.oid, 'execute')"
        )
        match = None
        for cand in json.loads(found):
            types = dict(zip(cand["names"] or [], cand["types"] or [], strict=False))
            if all(k in types for k in args):
                match = types
        if match is None:
            return 404, {
                "code": "PGRST202",
                "message": f"Could not find the function public.{function} in the schema cache",
            }
        # 자료는 명령줄이 아니라 SQL 글 안에 실어 보낸다(큰 자료도 된다). 꼬리표는 매번 새로 만든다
        tag = f"$a{secrets.token_hex(8)}$"
        parts = []
        for name in args:
            kind = match[name]
            getter = f"a.j->'{name}'" if kind == "jsonb" else f"(a.j->>'{name}')::{kind}"
            parts.append(f"{name} => {getter}")
        done = self._run(
            f"set role {role}; set statement_timeout = '8s';"
            f" select to_jsonb(public.{function}({', '.join(parts)}))"
            f" from (select {tag}{json.dumps(args, ensure_ascii=False)}{tag}::jsonb as j) a;",
            check=False,
        )
        if done.returncode:
            err = done.stderr.decode("utf-8", "replace")
            m = re.search(r"ERROR:\s+([0-9A-Z]{5}):\s*(.*)", err)
            state, message = (m.group(1), m.group(2)) if m else ("XX000", err.strip()[:200])
            status = next(
                (s for p, s in _STATUS_BY_PREFIX if state.startswith(p)),
                400 if state[0] == "P" else 500,
            )
            return status, {"code": state, "details": None, "hint": None, "message": message}
        return 200, json.loads(done.stdout.decode("utf-8").strip() or "null")

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)  # 빠른 종료
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            self._log.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class FakeSupabase:
    """`/rest/v1/rpc/<함수>` 를 받아 LocalPostgres로 넘기는 작은 웹 서버.

    fail 에 (상태, 본문)을 넣어 두면 그 응답만 돌려준다(키가 틀렸을 때, 저장소가 쉴 때 흉내).
    static_dir 을 주면 그 폴더(웹 화면)도 함께 내준다. 이때 config.js 는 이 서버를 가리키게 바꾸고,
    vercel.json 의 머리말(CSP 등)을 그대로 붙인다(연결 허용 주소만 이 서버로 바꾼다).
    control=True 이면 시험 도구가 쓰는 주소가 열린다: POST /_test/sql (본문 = SQL),
    POST /_test/fail (본문 = {"status": 503, "body": {...}} 또는 null).
    """

    def __init__(
        self,
        pg: LocalPostgres,
        port: int = 0,
        static_dir: Path | None = None,
        control: bool = False,
    ) -> None:
        self.pg = pg
        self.fail: tuple[int, dict[str, Any]] | None = None
        self.calls: list[tuple[str, int, int]] = []  # (함수, 상태, 응답 크기)
        outer = self
        extra_headers: list[tuple[str, str]] = []
        if static_dir is not None and (static_dir / "vercel.json").exists():
            rules = json.loads((static_dir / "vercel.json").read_text(encoding="utf-8"))
            for header in rules["headers"][0]["headers"]:
                value = header["value"].replace(
                    "connect-src https://*.supabase.co", "connect-src 'self'"
                )
                extra_headers.append((header["key"], value))
        types = {
            ".html": "text/html",
            ".js": "text/javascript",
            ".css": "text/css",
            ".json": "application/json",
        }

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body: bytes = b"", kind: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header(
                    "Access-Control-Allow-Headers", "apikey, content-type, authorization"
                )
                self.send_header("Content-Type", f"{kind}; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                if kind != "application/json":
                    for key, value in extra_headers:
                        self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self) -> None:
                self._send(204)

            def do_GET(self) -> None:
                name = self.path.split("?")[0].lstrip("/") or "index.html"
                if static_dir is None or ".." in name:
                    self._send(404, b"{}")
                    return
                if name == "config.js":
                    text = f'window.FLOWRIG_CLOUD = {{ url: "{outer.url}", key: "local-test" }};'
                    self._send(200, text.encode(), "text/javascript")
                    return
                path = static_dir / name
                if not path.is_file():
                    self._send(404, b"{}")
                    return
                kind = types.get(path.suffix, "application/octet-stream")
                self._send(200, path.read_bytes(), kind)

            def do_POST(self) -> None:
                prefix = "/rest/v1/rpc/"
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0)
                if control and self.path.startswith("/_test/"):
                    try:
                        if self.path == "/_test/sql":
                            out = {"result": outer.pg.sql(raw.decode("utf-8"))}
                        else:
                            spec = json.loads(raw or b"null")
                            outer.fail = (spec["status"], spec.get("body", {})) if spec else None
                            out = {"ok": True}
                        self._send(200, json.dumps(out, ensure_ascii=False).encode("utf-8"))
                    except Exception as exc:
                        self._send(500, json.dumps({"message": str(exc)[:500]}).encode("utf-8"))
                    return
                function = self.path[len(prefix) :] if self.path.startswith(prefix) else ""
                if outer.fail is not None:
                    status, body = outer.fail
                elif not function or not self.headers.get("apikey"):
                    status, body = 401, {"message": "No API key found in request"}
                else:
                    try:
                        status, body = outer.pg.rpc(function, json.loads(raw or b"{}"))
                    except Exception as exc:  # 시험 도구의 오류도 응답으로 보여 준다
                        status, body = 500, {"message": f"fake supabase: {exc}"[:300]}
                out = json.dumps(body, ensure_ascii=False).encode("utf-8")
                outer.calls.append((function, status, len(out)))
                self._send(status, out)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
