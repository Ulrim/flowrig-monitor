"""Supabase 흉내 + 웹 화면 (개발·점검용).

잠깐 쓰고 버리는 PostgreSQL을 띄워 cloud/schema.sql을 넣고, 한 포트에서
  - `/rest/v1/rpc/<함수>` : 실제 Supabase와 같은 SQL 함수 호출
  - `/`                   : cloud/viewer 의 웹 화면(이 서버를 저장소로 쓰게 맞춰서)
를 내준다. 장치 → 저장소 → 웹 화면을 한 PC에서 끝까지 확인할 수 있다.
인터넷으로는 아무것도 보내지 않는다.

    python tests/e2e/fake_supabase.py --port 54330
    # 장치: 설정의 cloud.url 을 http://127.0.0.1:54330 으로, cloud.key 는 아무 글자나
    # 웹 화면: 브라우저에서 http://127.0.0.1:54330/ 을 열고 장치 화면의 연결 코드를 넣는다
    # 화면 자동 확인: node tests/e2e/viewer_flow.js http://127.0.0.1:54330

--schema 로 다른 SQL 파일(예: cloud/migrations/0001_initial.sql)을 넣으면
옛 판 저장소에서의 동작을 볼 수 있다.
PostgreSQL(initdb, postgres, psql)이 깔려 있어야 한다.
"""

import argparse
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.pg_backend import CLOUD_DIR, SCHEMA, FakeSupabase, LocalPostgres, PgUnavailable  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Supabase 흉내 + 웹 화면 (개발·점검용)")
    parser.add_argument("--port", type=int, default=54330)
    parser.add_argument("--schema", type=Path, default=SCHEMA, help="넣을 SQL 파일")
    opts = parser.parse_args()
    # 뒤에서 돌릴 때는 kill(SIGTERM)로 끝낸다. 그때도 PostgreSQL을 함께 내린다
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        pg = LocalPostgres()
    except PgUnavailable as exc:
        print(f"PostgreSQL을 띄울 수 없습니다: {exc}", file=sys.stderr)
        return 1
    try:
        pg.reset()
        pg.load(opts.schema)
        fake = FakeSupabase(pg, opts.port, static_dir=CLOUD_DIR / "viewer", control=True)
        print(f"저장소 흉내와 웹 화면: {fake.url}  (끝내려면 Ctrl+C)", flush=True)
        try:
            while True:
                time.sleep(3600)
        finally:
            fake.close()
    except KeyboardInterrupt:
        pass
    finally:
        pg.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
