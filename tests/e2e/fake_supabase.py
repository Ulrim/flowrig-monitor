"""Supabase 흉내 (개발·점검용).

cloud/schema.sql을 넣은 PostgreSQL 앞에서 `/rest/v1/rpc/<함수>` 요청을 받아 그대로 함수로 넘긴다.
실제 Supabase와 같은 SQL이 돌기 때문에 장치 → 저장소 → 웹 화면을 한 PC에서 끝까지 확인할 수 있다.

    python tests/e2e/fake_supabase.py --port 54330 --dsn "host=127.0.0.1 port=54329 user=postgres"
"""

import argparse
import json
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 함수별 인자: 이름 → SQL에서 꺼내는 식
FUNCTIONS = {
    "flowrig_register": {"p_secret": "->>'p_secret'", "p_name": "->>'p_name'"},
    "flowrig_push": {"p_secret": "->>'p_secret'", "p_payload": "->'p_payload'"},
    "flowrig_view": {"p_code": "->>'p_code'"},
    "flowrig_view_samples": {
        "p_code": "->>'p_code'",
        "p_test_id": "->>'p_test_id')::int",
        "p_max_points": "->>'p_max_points')::int",
    },
}


def call(dsn: str, function: str, args: dict) -> tuple[int, bytes]:
    spec = FUNCTIONS.get(function)
    if spec is None:
        return 404, b'{"message":"no such function"}'
    parts = []
    for name, expr in spec.items():
        if name in args:
            opening = "((" if expr.endswith(")::int") else "("
            parts.append(f"{name} => {opening}:'args'::jsonb){expr}")
    sql = f"set role anon; select to_jsonb(public.{function}({', '.join(parts)}));"
    done = subprocess.run(
        ["psql", dsn, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-v", f"args={json.dumps(args)}"],
        input=sql,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        message = done.stderr.strip().splitlines()[0].removeprefix("ERROR:").strip()
        return 400, json.dumps({"message": message}).encode()
    return 200, (done.stdout.strip() or "null").encode()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=54330)
    parser.add_argument("--dsn", default="host=127.0.0.1 port=54329 user=postgres")
    opts = parser.parse_args()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes = b"") -> None:
            self.send_response(status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "apikey, content-type, authorization")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self._send(204)

        def do_POST(self) -> None:
            prefix = "/rest/v1/rpc/"
            if not self.path.startswith(prefix) or not self.headers.get("apikey"):
                self._send(401, b'{"message":"no api key"}')
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0)
            self._send(*call(opts.dsn, self.path[len(prefix) :], json.loads(body or b"{}")))

        def log_message(self, *args) -> None:
            pass

    ThreadingHTTPServer(("127.0.0.1", opts.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
