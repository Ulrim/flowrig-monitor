"""외부 저장소의 SQL(cloud/schema.sql)을 진짜 PostgreSQL에서 확인한다.

PostgreSQL이 깔려 있지 않은 곳(라즈베리파이 등)에서는 통째로 건너뛴다.
인터넷으로는 아무것도 보내지 않는다.
"""

import json

import pytest

from flowrig.cloud import CloudSync, http_transport
from flowrig.storage import Storage
from tests.pg_backend import CLOUD_DIR, SCHEMA, FakeSupabase, LocalPostgres, PgUnavailable
from tests.test_storage import sample

MIGRATIONS = CLOUD_DIR / "migrations"
SECRET = "a" * 43
T0 = "2026-12-01T00:00:00+09:00"


@pytest.fixture(scope="module")
def server():
    try:
        pg = LocalPostgres()
    except PgUnavailable as exc:
        pytest.skip(f"PostgreSQL을 띄울 수 없어 건너뜁니다: {exc}")
    yield pg
    pg.close()


@pytest.fixture
def pg(server):
    server.reset()
    server.load()
    return server


def ok(result):
    status, body = result
    assert status == 200, body
    return body


def register(pg, secret=SECRET, name="수류 시험장치") -> str:
    return ok(pg.rpc("flowrig_register", {"p_secret": secret, "p_name": name}))


def a_test(test_id=1, status="running", **over) -> dict:
    return {
        "id": test_id,
        "name": f"필터{test_id}",
        "condition": "8 L/min",
        "note": None,
        "started_at": T0,
        "ended_at": None if status == "running" else "2026-12-01T01:00:00+09:00",
        "status": status,
        "summary": None if status == "running" else {"samples": 3, "dp_bar": {"max": 1.8}},
        **over,
    }


def a_sample(second: int, test_id=1, **over) -> dict:
    return {
        "ts": f"2026-12-01T00:{second // 60:02d}:{second % 60:02d}.123+09:00",
        "test_id": test_id,
        "p_in_bar": 2.5,
        "p_out_bar": 2.2,
        "dp_bar": 0.3,
        "flow_lpm": 8.0,
        "total_l": round(second * 0.13, 2),
        "temp_in_c": 22.1,
        "temp_tank_c": 22.4,
        "cond_us": None,
        "status": 0,
        "elapsed_s": float(second),
        **over,
    }


def push(pg, secret=SECRET, **payload):
    return ok(pg.rpc("flowrig_push", {"p_secret": secret, "p_payload": payload}))


def fill(
    pg, code: str, test_id: int, seconds: int, started: str = T0, status: str = "done"
) -> None:
    """긴 시험을 빠르게 만든다(1초에 한 건, 1000초마다 차압이 1.5 bar 튄다)."""
    pg.sql(
        f"""
        insert into public.tests (device_id, test_id, name, started_at, ended_at, status, summary,
                                  sample_count, raw_count)
        select id, {test_id}, '긴 시험', '{started}', case when '{status}' = 'running' then null
               else timestamptz '{started}' + interval '{seconds} seconds' end, '{status}',
               '{{"samples": {seconds}}}', {seconds}, {seconds}
        from public.devices where code = '{code}';
        insert into public.samples (device_id, ts, test_id, p_in_bar, p_out_bar, dp_bar, flow_lpm,
                                    total_l, temp_in_c, temp_tank_c, status)
        select d.id, timestamptz '{started}' + g * interval '1 second', {test_id}, 2.5, 2.2,
               0.3 + case when g % 1000 = 77 then 1.5 else 0 end, 8.0, g * 0.13, 22.1, 22.4, 0
        from public.devices d, generate_series(0, {seconds - 1}) g where d.code = '{code}';
        """
    )


def run_retention(pg, passes: int = 1) -> None:
    for _ in range(passes):
        pg.sql("update public.flowrig_settings set retention_at = null")
        push(pg)


def catalog(pg) -> str:
    """표의 열·제약과 함수 정의·권한을 글로 뽑는다(두 DB의 구조를 견주는 데 쓴다)."""
    return pg.sql(
        """
        select table_name || '.' || column_name || ' ' || data_type || ' ' || is_nullable
               || ' ' || coalesce(column_default, '')
        from information_schema.columns where table_schema = 'public' order by 1;
        select conrelid::regclass || ' ' || pg_get_constraintdef(oid) from pg_constraint
        where connamespace = 'public'::regnamespace order by 1;
        select indexdef from pg_indexes where schemaname = 'public' order by 1;
        select oid::regprocedure || ' ' || md5(prosrc) || ' ' || prosecdef || ' ' || proacl::text
        from pg_proc where pronamespace = 'public'::regnamespace order by 1;
        select relname || ' ' || relrowsecurity from pg_class
        where relnamespace = 'public'::regnamespace and relkind = 'r' order by 1;
        """
    )


# --- 구조·이행 --------------------------------------------------------------------


def test_schema_can_be_applied_again_and_again(pg):
    """schema.sql은 몇 번을 실행해도 같은 결과다(자료도 그대로)."""
    code = register(pg)
    push(pg, tests=[a_test()], samples=[a_sample(i) for i in range(5)])
    before = catalog(pg)
    pg.load()
    pg.load()
    assert catalog(pg) == before
    view = ok(pg.rpc("flowrig_view", {"p_code": code}))
    assert view["tests"][0]["sample_count"] == 5


def test_migration_from_the_deployed_schema_matches_a_fresh_install(server):
    """쓰고 있는 DB(0001)에 0002를 실행하면 새로 설치한 것과 구조가 같고, 옛 자료가 이어진다."""
    server.reset()
    server.load()
    fresh = catalog(server)

    for upgrade in (MIGRATIONS / "0002_retention_and_viewer.sql", SCHEMA):
        server.reset()
        server.load(MIGRATIONS / "0001_initial.sql")
        code = register(server)
        push(
            server,
            tests=[a_test()],
            samples=[a_sample(i, dp_bar=1.8 if i == 7 else 0.3) for i in range(90)],
            alarms=[],
            latest={"values": {"flow_lpm": 8.0}},
        )
        server.load(upgrade)
        server.load(upgrade)  # 두 번 실행해도 된다
        assert catalog(server) == fresh, upgrade.name
        # 옛 측정값으로 1분 묶음과 건수가 채워졌다
        test = ok(server.rpc("flowrig_view", {"p_code": code}))["tests"][0]
        assert test["sample_count"] == 90 and test["raw_count"] == 90
        assert (
            server.sql("select count(*), sum(n), max(dp_bar_max) from sample_buckets") == "2|90|1.8"
        )
        # 옛 장치(옛 자료 모양)와 옛 웹 화면(옛 인자)도 그대로 돈다
        push(server, samples=[a_sample(95) | {"elapsed_s": None}])
        old_view = ok(server.rpc("flowrig_view", {"p_code": code}))
        assert old_view["tests"] and "alarms" in old_view
        old_samples = ok(
            server.rpc(
                "flowrig_view_samples", {"p_code": code, "p_test_id": 1, "p_max_points": 1500}
            )
        )
        assert (
            len(old_samples["ts"]) == len(old_samples["dp_bar"]) == 91
            and old_samples["count"] == 91
        )


def test_function_text_is_identical_in_schema_and_migration():
    """함수 부분은 schema.sql과 0002가 글자 하나까지 같다(한쪽만 고치는 실수를 막는다)."""
    marker = "-- ===== 함수"
    schema = SCHEMA.read_text(encoding="utf-8")
    migration = (MIGRATIONS / "0002_retention_and_viewer.sql").read_text(encoding="utf-8")
    assert marker in schema and marker in migration
    assert schema[schema.index(marker) :] == migration[migration.index(marker) :]


# --- 등록·권한 --------------------------------------------------------------------


def test_registration_is_limited_and_repeatable(pg):
    """같은 비밀값은 같은 코드를 받고, 정해 둔 대수를 넘는 새 장치는 거절한다."""
    code = register(pg)
    assert len(code) == 8 and register(pg) == code
    status, body = pg.rpc("flowrig_register", {"p_secret": "b" * 43})
    assert status == 401 and body["message"] == "registration closed"
    assert pg.rpc("flowrig_register", {"p_secret": "short"})[0] == 400
    pg.sql("update public.flowrig_settings set max_devices = 2")
    assert register(pg, "b" * 43) != code


def test_anon_can_only_use_the_public_functions(pg):
    """장치·웹(anon)은 표를 직접 못 읽고, 관리자용·내부 함수도 못 부른다."""
    register(pg)
    for table in ("devices", "tests", "samples", "sample_buckets", "alarms", "flowrig_settings"):
        done = pg._run(f"set role anon; select * from public.{table} limit 1", check=False)
        assert done.returncode != 0 and b"permission denied" in done.stderr, table
    for function in (
        "flowrig_admin_devices",
        "flowrig_admin_usage",
        "flowrig_usage",
        "flowrig_new_code",
    ):
        assert pg.rpc(function, {})[0] == 404, function
    assert pg.rpc("flowrig_admin_retire", {"p_code": "x"})[0] == 404
    assert pg.rpc("flowrig_admin_delete", {"p_code": "x"})[0] == 404
    assert (
        pg.rpc("flowrig_retention", {"p_device": "00000000-0000-0000-0000-000000000000"})[0] == 404
    )
    # 인자가 다른 옛 함수가 남아 있지 않다(이름이 같은 함수가 둘이면 호출이 모호해진다)
    assert pg.sql("select count(*) from pg_proc where proname = 'flowrig_view'") == "1"
    assert pg.sql("select count(*) from pg_proc where proname = 'flowrig_view_samples'") == "1"


# --- 올리기 ----------------------------------------------------------------------


def test_push_ignores_duplicates_and_keeps_minute_buckets(pg):
    """다시 올라온 측정값은 세지 않는다. 1분 묶음에는 평균과 최소·최대가 남는다."""
    code = register(pg)
    samples = [a_sample(i, dp_bar=1.8 if i == 70 else 0.3) for i in range(120)]
    first = push(pg, tests=[a_test()], samples=samples[:80], interval_s=5)
    assert first["samples"] == 80 and first["tests"] == 1 and first["code"] == code
    assert first["schema"] == 2 and first["usage"]["quota_mb"] == 500 and first["usage"]["pct"] >= 0
    again = push(pg, samples=samples[60:])  # 20건은 이미 있다
    assert again["samples"] == 40
    assert pg.sql("select count(*) from public.samples") == "120"
    assert pg.sql("select sample_count, raw_count from public.tests") == "120|120"
    rows = pg.sql(
        "select n, dp_bar_n, round(dp_bar_sum::numeric, 2), dp_bar_min, dp_bar_max, cond_us_n,"
        " cond_us_sum is null from public.sample_buckets order by ts"
    ).splitlines()
    assert rows == ["60|60|18.00|0.3|0.3|0|t", "60|60|19.50|0.3|1.8|0|t"]
    assert pg.sql("select elapsed_s from public.samples order by ts limit 1") == "0"


def test_push_rejects_unknown_devices_and_oversized_payloads(pg):
    """모르는 비밀값과 지나치게 큰 자료는 받지 않는다."""
    register(pg)
    status, body = pg.rpc("flowrig_push", {"p_secret": "z" * 43, "p_payload": {}})
    assert status == 403 and body["message"] == "unknown device"
    too_many = [a_sample(i % 3600) for i in range(2001)]
    status, body = pg.rpc("flowrig_push", {"p_secret": SECRET, "p_payload": {"samples": too_many}})
    assert status == 400 and body["message"] == "too many samples"
    big = {"latest": {"x": "가" * 70000}}
    status, body = pg.rpc("flowrig_push", {"p_secret": SECRET, "p_payload": big})
    assert status == 400 and body["message"] == "payload too large"
    assert pg.sql("select count(*) from public.samples") == "0"


def test_push_trims_long_text_and_bad_numbers(pg):
    """긴 글은 잘라서, 숫자가 아닌 값(NaN)은 빈 값으로 받는다."""
    register(pg)
    push(
        pg,
        tests=[a_test(name="가" * 500, note="나" * 5000)],
        samples=[a_sample(0, p_in_bar="NaN")],
        alarms=[
            {
                "id": 1,
                "test_id": 1,
                "code": "DP_HIGH",
                "message": "다" * 900,
                "value": "NaN",
                "threshold": 1.0,
                "raised_at": T0,
                "cleared_at": None,
            }
        ],
    )
    assert pg.sql("select length(name), length(note) from public.tests") == "200|2000"
    assert pg.sql("select p_in_bar is null from public.samples") == "t"
    assert pg.sql("select length(message), value is null from public.alarms") == "500|t"


# --- 웹 화면용 조회 ----------------------------------------------------------------


def test_view_is_light_when_nothing_changed(pg):
    """웹 화면이 아는 rev와 같으면 시험·경보 목록은 빼고 현재값만 준다."""
    code = register(pg)
    push(pg, tests=[a_test(i, "done") for i in range(1, 41)], latest={"values": {"flow_lpm": 8.0}})
    full = ok(pg.rpc("flowrig_view", {"p_code": code}))
    assert full["schema"] == 2 and full["online"] is True and full["retired"] is False
    assert (
        len(full["tests"]) == 30 and full["tests_total"] == 40 and full["tests"][0]["test_id"] == 40
    )
    more = ok(pg.rpc("flowrig_view", {"p_code": code, "p_tests_limit": 60}))
    assert len(more["tests"]) == 40

    light = ok(pg.rpc("flowrig_view", {"p_code": code, "p_known_rev": full["rev"]}))
    assert "tests" not in light and "alarms" not in light
    assert light["latest"] == {"values": {"flow_lpm": 8.0}} and light["rev"] == full["rev"]
    assert len(json.dumps(light)) < 600

    push(pg, latest={"values": {"flow_lpm": 7.5}})  # 현재값만 바뀌면 rev는 그대로
    assert ok(pg.rpc("flowrig_view", {"p_code": code}))["rev"] == full["rev"]
    push(pg, tests=[a_test(41)])
    changed = ok(pg.rpc("flowrig_view", {"p_code": code, "p_known_rev": full["rev"]}))
    assert changed["rev"] == full["rev"] + 1 and changed["tests"][0]["test_id"] == 41

    assert ok(pg.rpc("flowrig_view", {"p_code": "ZZZZ-9999"})) is None
    spaced = f"{code[:4].lower()}-{code[4:]}"
    assert ok(pg.rpc("flowrig_view", {"p_code": spaced}))["name"] == "수류 시험장치"


def test_view_marks_running_tests_stale_when_the_device_goes_quiet(pg):
    """장치가 올리기를 멈추면 끊김으로 알리고, '진행 중' 시험에 믿을 수 없다는 표시를 붙인다."""
    code = register(pg)
    push(pg, tests=[a_test(1, "done"), a_test(2)], interval_s=5)
    view = ok(pg.rpc("flowrig_view", {"p_code": code}))
    assert view["online"] is True and [t["stale"] for t in view["tests"]] == [False, False]

    pg.sql("update public.devices set last_seen_at = now() - interval '59 seconds'")
    assert ok(pg.rpc("flowrig_view", {"p_code": code}))["online"] is True
    pg.sql("update public.devices set last_seen_at = now() - interval '61 seconds'")
    view = ok(pg.rpc("flowrig_view", {"p_code": code}))
    assert view["online"] is False
    assert [(t["test_id"], t["status"], t["stale"]) for t in view["tests"]] == [
        (2, "running", True),
        (1, "done", False),
    ]
    # 올리는 간격이 긴 장치는 그만큼 더 기다려 준다
    pg.sql(
        "update public.devices set push_interval_s = 300,"
        " last_seen_at = now() - interval '10 minutes'"
    )
    assert ok(pg.rpc("flowrig_view", {"p_code": code}))["online"] is True
    pg.sql("update public.devices set last_seen_at = now() - interval '16 minutes'")
    assert ok(pg.rpc("flowrig_view", {"p_code": code}))["online"] is False


def test_view_samples_keeps_spikes_in_long_tests(pg):
    """7일 시험도 점 수는 적게, 튄 값(최대)은 그대로 준다. 1분 묶음에서 읽어 빠르다."""
    code = register(pg)
    fill(pg, code, 1, 3 * 86400)
    pg.load()  # 옛 자료에 1분 묶음을 채운다(이행과 같은 길)
    out = ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": 1}))
    assert out["resolution"] == "minute" and out["bucket_s"] == 600 and out["count"] == 3 * 86400
    assert 400 <= len(out["ts"]) <= 800
    assert max(out["dp_bar_max"]) == 1.8 and min(out["dp_bar_min"]) == 0.3
    assert 0.3 < max(out["dp_bar"]) < 0.4  # 평균선에는 튐이 묻힌다. 그래서 최대를 따로 준다
    for key in (
        "p_in_bar",
        "flow_lpm",
        "temp_in_c",
        "total_l",
        "cond_us",
        "p_in_bar_min",
        "flow_lpm_max",
    ):
        assert len(out[key]) == len(out["ts"]), key
    assert out["ts"] == sorted(out["ts"])


def test_view_samples_incremental_fetch_for_a_running_test(pg):
    """진행 중인 시험은 마지막으로 받은 구간부터만 다시 받는다(같은 구간 길이로)."""
    code = register(pg)
    push(
        pg,
        tests=[a_test()],
        samples=[a_sample(i, dp_bar=1.8 if i == 100 else 0.3) for i in range(1200)],
    )
    out = ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": 1, "p_max_points": 300}))
    assert out["resolution"] == "raw" and out["bucket_s"] == 5 and out["after"] is None
    assert len(out["ts"]) == 240 and max(out["dp_bar_max"]) == 1.8

    push(pg, samples=[a_sample(i) for i in range(1200, 1212)])
    args = {"p_code": code, "p_test_id": 1, "p_after": out["ts"][-1], "p_bucket_s": out["bucket_s"]}
    more = ok(pg.rpc("flowrig_view_samples", args))
    assert more["bucket_s"] == 5 and more["after"] is not None and more["count"] == 1212
    assert len(more["ts"]) == 4 and more["ts"][0] == out["ts"][-1]  # 마지막 구간은 다시 준다
    assert len(json.dumps(more)) < 1500

    # 한 구간에 한 건뿐이면 최소·최대를 보내지 않는다
    one = ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": 1, "p_max_points": 5000}))
    assert one["bucket_s"] == 1 and "dp_bar_min" not in one and len(one["ts"]) == 1212
    # 터무니없이 잘게 달라고 해도 5000점을 넘기지 않는다
    args = {"p_code": code, "p_test_id": 1, "p_after": T0, "p_bucket_s": 1, "p_max_points": 10}
    capped = ok(pg.rpc("flowrig_view_samples", args))
    assert len(capped["ts"]) <= 5000
    assert ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": 99}))["ts"] == []
    assert ok(pg.rpc("flowrig_view_samples", {"p_code": "ZZZZ9999", "p_test_id": 1})) is None


def test_view_alarms_of_one_test(pg):
    """시험 한 건의 경보 기록을 오래된 것부터 준다."""
    code = register(pg)
    alarms = [
        {
            "id": i,
            "test_id": 1 if i != 3 else 2,
            "code": "DP_HIGH",
            "message": f"차압 높음 {i}",
            "value": 1.2,
            "threshold": 1.0,
            "raised_at": T0,
            "cleared_at": None,
        }
        for i in range(1, 6)
    ]
    push(pg, tests=[a_test(1), a_test(2, "done")], alarms=alarms)
    out = ok(pg.rpc("flowrig_view_alarms", {"p_code": code, "p_test_id": 1}))
    assert [a["alarm_id"] for a in out] == [1, 2, 4, 5] and out[0]["message"] == "차압 높음 1"
    push(pg, alarms=[alarms[0] | {"cleared_at": "2026-12-01T00:05:00+09:00"}])
    assert ok(pg.rpc("flowrig_view_alarms", {"p_code": code, "p_test_id": 1}))[0]["cleared_at"]
    assert ok(pg.rpc("flowrig_view_alarms", {"p_code": "ZZZZ9999", "p_test_id": 1})) is None


def test_export_pages_through_raw_and_minute_rows(pg):
    """내려받기는 나눠 받는다. 원본이 있으면 원본을, 아니면 1분 묶음을 준다."""
    code = register(pg)
    push(pg, tests=[a_test()], samples=[a_sample(i) for i in range(130)])
    rows, after = [], None
    for _ in range(10):
        args = {"p_code": code, "p_test_id": 1, "p_after": after, "p_limit": 50, "p_raw": True}
        page = ok(pg.rpc("flowrig_export_samples", args))
        assert page["resolution"] == "raw" and page["columns"][0] == "ts"
        rows += page["rows"]
        after = page["last"]
        if not page["more"]:
            break
    assert len(rows) == 130 and len({r[0] for r in rows}) == 130
    assert rows == sorted(rows, key=lambda r: r[0])
    row = dict(zip(page["columns"], rows[5], strict=True))
    assert row["dp_bar"] == 0.3 and row["elapsed_s"] == 5 and row["status"] == 0

    minute = ok(pg.rpc("flowrig_export_samples", {"p_code": code, "p_test_id": 1}))
    assert minute["resolution"] == "minute" and minute["more"] is False and len(minute["rows"]) == 3
    first = dict(zip(minute["columns"], minute["rows"][0], strict=True))
    assert first["n"] == 60 and first["dp_bar"] == 0.3 and first["dp_bar_max"] == 0.3
    assert ok(pg.rpc("flowrig_export_samples", {"p_code": "ZZZZ9999", "p_test_id": 1})) is None


# --- 보존 정책 --------------------------------------------------------------------


def test_retention_thins_old_tests_in_small_steps(pg):
    """오래된 시험은 원본을 조금씩 지우고 1분 묶음만 남긴다. 요약·튄 값·최근 시험은 그대로다."""
    code = register(pg)
    fill(pg, code, 1, 50000, started="2026-01-01T00:00:00+09:00")  # 오래전에 끝난 시험
    fill(pg, code, 2, 600, started="2026-01-10T00:00:00+09:00")  # 가장 최근 시험(오래됐어도 둔다)
    run_retention(pg)
    # 한 번에 6시간치까지만 지운다(올리기를 오래 붙잡지 않는다)
    assert (
        pg.sql("select raw_count, thinned_at is null from public.tests where test_id = 1")
        == "28400|t"
    )
    assert (
        pg.sql("select extract(epoch from retention_at - now()) < 30 from public.flowrig_settings")
        == "t"
    )
    run_retention(pg, 3)
    assert pg.sql("select count(*) from public.samples where test_id = 1") == "0"
    test1, test2 = pg.sql(
        "select sample_count, raw_count, thinned_at is not null, summary->>'samples'"
        " from public.tests order by test_id"
    ).splitlines()
    assert test1 == "50000|0|t|50000"
    assert test2 == "600|600|f|600"  # 가장 최근 시험은 원본 그대로
    assert (
        pg.sql("select extract(epoch from retention_at - now()) > 300 from public.flowrig_settings")
        == "t"
    )

    out = ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": 1}))
    assert out["thinned"] is True and out["resolution"] == "minute" and out["count"] == 50000
    assert max(out["dp_bar_max"]) == 1.8 and len(out["ts"]) > 400
    page = ok(pg.rpc("flowrig_export_samples", {"p_code": code, "p_test_id": 1, "p_raw": True}))
    assert page["resolution"] == "minute" and len(page["rows"]) == 834  # 원본이 없으면 1분 묶음
    assert sum(r[1] for r in page["rows"]) == 50000


def test_retention_keeps_recent_and_running_tests(pg):
    """기간 안이고 최근 건수 안인 시험, 진행 중인 시험은 건드리지 않는다."""
    code = register(pg)
    pg.sql("update public.flowrig_settings set keep_full_tests = 2")
    recent = pg.sql("select to_char(now() - interval '3 days', 'YYYY-MM-DD\"T\"HH24:MI:SSOF')")
    for test_id in (1, 2, 3):
        fill(pg, code, test_id, 300, started=recent)
    fill(pg, code, 4, 300, started=recent, status="running")
    run_retention(pg, 3)
    # 최근 2건(3, 4번) 밖인 1, 2번만 줄었다
    assert pg.sql("select test_id, raw_count from public.tests order by 1").splitlines() == [
        "1|0",
        "2|0",
        "3|300",
        "4|300",
    ]


def test_retention_frees_space_when_the_quota_is_nearly_used(pg):
    """용량이 모자라면 기간 안의 시험이라도 오래된 것부터 원본을 줄인다."""
    code = register(pg)
    recent = pg.sql("select to_char(now() - interval '1 day', 'YYYY-MM-DD\"T\"HH24:MI:SSOF')")
    for test_id in (1, 2, 3):
        fill(pg, code, test_id, 2000, started=recent)
    run_retention(pg)
    assert pg.sql("select sum(raw_count) from public.tests") == "6000"
    pg.sql(
        "update public.flowrig_settings set quota_mb = 1, bytes_per_sample = 150"
    )  # 4893건이 70%
    run_retention(pg, 3)
    assert pg.sql("select test_id, raw_count from public.tests order by 1").splitlines() == [
        "1|0",
        "2|2000",
        "3|2000",
    ]


def test_retention_can_drop_very_old_tests_but_keeps_the_summary(pg):
    """drop_after_days를 정하면 그보다 오래된 시험은 그래프 자료까지 지우고 요약만 남긴다."""
    code = register(pg)
    fill(pg, code, 1, 500, started="2026-01-01T00:00:00+09:00")
    fill(pg, code, 2, 500, started="2026-01-02T00:00:00+09:00")
    pg.load()  # 1분 묶음을 채운다
    run_retention(pg, 3)
    assert pg.sql("select count(*) > 0 from public.sample_buckets where test_id = 1") == "t"
    assert (
        pg.sql("select dropped_at is null from public.tests where test_id = 1") == "t"
    )  # 기본은 안 지운다
    pg.sql("update public.flowrig_settings set drop_after_days = 120")
    run_retention(pg, 3)
    assert pg.sql("select count(*) from public.sample_buckets where test_id = 1") == "0"
    view = ok(pg.rpc("flowrig_view", {"p_code": code}))
    dropped = next(t for t in view["tests"] if t["test_id"] == 1)
    assert (
        dropped["dropped_at"]
        and dropped["summary"] == {"samples": 500}
        and dropped["sample_count"] == 500
    )
    out = ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": 1}))
    assert out["dropped"] is True and out["ts"] == []
    assert pg.sql("select count(*) from public.sample_buckets where test_id = 2") != "0"


# --- 코드 바꾸기·장치 교체 ----------------------------------------------------------


def test_rotate_code_cuts_off_the_old_code(pg):
    """장치가 코드를 새로 받으면 옛 코드로는 더 볼 수 없다. 기록은 그대로다."""
    code = register(pg)
    push(pg, tests=[a_test()], samples=[a_sample(0)])
    new = ok(pg.rpc("flowrig_rotate_code", {"p_secret": SECRET}))
    assert new != code and len(new) == 8
    assert ok(pg.rpc("flowrig_view", {"p_code": code})) is None
    assert ok(pg.rpc("flowrig_view", {"p_code": new}))["tests"][0]["sample_count"] == 1
    assert push(pg)["code"] == new
    status, body = pg.rpc("flowrig_rotate_code", {"p_secret": "z" * 43})
    assert status == 403 and body["message"] == "unknown device"


def test_admin_can_retire_a_device_to_free_the_slot(pg):
    """관리자가 장치를 물리면 자리가 비고 옛 기록은 옛 코드로 남는다. 새 장치가 새로 등록된다."""
    code = register(pg)
    push(pg, tests=[a_test()], samples=[a_sample(0)])
    assert pg.rpc("flowrig_register", {"p_secret": "b" * 43})[0] == 401  # 자리가 없다
    assert "물렸습니다" in pg.sql(f"select public.flowrig_admin_retire('{code[:4]}-{code[4:]}')")
    assert pg.rpc("flowrig_push", {"p_secret": SECRET, "p_payload": {}})[0] == 403  # 옛 비밀값은 끝
    new = register(pg, "b" * 43)
    assert new != code
    old = ok(pg.rpc("flowrig_view", {"p_code": code}))
    assert (
        old["retired"] is True and old["online"] is False and old["tests"][0]["sample_count"] == 1
    )
    assert ok(pg.rpc("flowrig_view", {"p_code": new}))["tests"] == []
    listing = pg.sql("select code, state, tests, samples from public.flowrig_admin_devices()")
    assert listing.splitlines() == [f"{code}|물러남|1|1", f"{new}|꺼짐|0|0"]
    assert "한도" in pg.sql("select * from public.flowrig_admin_usage()")

    assert "지웠습니다" in pg.sql(f"select public.flowrig_admin_delete('{code}')")
    assert ok(pg.rpc("flowrig_view", {"p_code": code})) is None
    assert pg.sql("select count(*) from public.samples") == "0"
    done = pg._run("select public.flowrig_admin_retire('ZZZZ9999')", check=False)
    assert done.returncode != 0 and "없거나" in done.stderr.decode()


def test_renew_moves_the_device_to_a_new_place(pg):
    """저장 파일이 새로 만들어졌을 때: 옛 기록은 옛 코드에 남기고 새 자리를 받는다."""
    code = register(pg)
    push(pg, tests=[a_test(name="옛 시험")], samples=[a_sample(0)])
    new = ok(pg.rpc("flowrig_renew", {"p_secret": SECRET}))
    assert new != code
    push(pg, tests=[a_test(name="새 시험")], samples=[a_sample(0)])  # 같은 번호, 같은 시각
    assert ok(pg.rpc("flowrig_view", {"p_code": code}))["tests"][0]["name"] == "옛 시험"
    fresh = ok(pg.rpc("flowrig_view", {"p_code": new}))
    assert fresh["tests"][0]["name"] == "새 시험" and fresh["name"] == "수류 시험장치"
    assert pg.sql("select count(*) from public.samples") == "2"
    assert pg.rpc("flowrig_renew", {"p_secret": "z" * 43})[0] == 403


# --- 장치 프로그램에서 저장소까지 -----------------------------------------------------


@pytest.fixture
def supabase(pg):
    fake = FakeSupabase(pg)
    yield fake
    fake.close()


def device(cfg, supabase):
    cfg.cloud.enabled = True
    cfg.cloud.url = supabase.url
    cfg.cloud.key = "pk"
    store = Storage(cfg.db_path)
    sync = CloudSync(cfg, store, lambda: {"values": {"flow_lpm": 8.0}}, transport=http_transport)
    return sync, store


def test_device_uploads_through_http_and_the_viewer_can_read_it(cfg, pg, supabase):
    """장치 프로그램 → HTTP → SQL → 웹 화면용 조회까지 한 번에 확인한다."""
    sync, store = device(cfg, supabase)
    t = store.start_test("필터A", "8 L/min")
    for i in range(30):
        store.insert_sample(sample(i, dp_bar=1.8 if i == 10 else 0.2), t.id, float(i))
    alarm_id = store.raise_alarm("DP_HIGH", "차압 높음", 1.8, 1.0, t.id)
    assert sync.sync_once() is True, sync.last_error
    status = sync.status()
    assert status["state"] == "ok" and status["usage"]["quota_mb"] == 500
    code = sync.code

    view = ok(pg.rpc("flowrig_view", {"p_code": code}))
    assert view["online"] is True and view["latest"] == {"values": {"flow_lpm": 8.0}}
    assert view["tests"][0]["name"] == "필터A" and view["tests"][0]["sample_count"] == 30
    assert view["alarms"][0]["alarm_id"] == alarm_id
    out = ok(pg.rpc("flowrig_view_samples", {"p_code": code, "p_test_id": t.id}))
    assert len(out["ts"]) == 30 and max(out["dp_bar"]) == 1.8
    page = ok(pg.rpc("flowrig_export_samples", {"p_code": code, "p_test_id": t.id, "p_raw": True}))
    assert [r[-1] for r in page["rows"]][:3] == [0, 1, 2]  # 경과 시간도 올라갔다

    new = sync.rotate_code()
    assert ok(pg.rpc("flowrig_view", {"p_code": code})) is None
    assert ok(pg.rpc("flowrig_view", {"p_code": new}))["tests"][0]["sample_count"] == 30
    store.close()


def test_replaced_sd_card_recovers_after_the_admin_retires_the_old_device(cfg, pg, supabase):
    """SD카드를 새로 구우면 등록이 막힌다(한국어 안내). 관리자가 옛 장치를 물리면 이어진다."""
    sync, store = device(cfg, supabase)
    store.insert_sample(sample(0), store.start_test("옛 시험").id)
    assert sync.sync_once() is True
    old_code = sync.code
    store.close()
    for path in cfg.data_dir.iterdir():  # 새 SD카드: 저장 파일도 등록 정보도 없다
        path.unlink()

    sync2, store2 = device(cfg, supabase)
    store2.insert_sample(sample(5), store2.start_test("새 시험").id)
    assert sync2.sync_once() is False
    status = sync2.status()
    assert status["error_kind"] == "closed" and status["code"] is None
    assert (
        "등록할 자리가 없습니다" in status["last_error"]
        and "registration" not in status["last_error"]
    )

    pg.sql(f"select public.flowrig_admin_retire('{old_code}')")
    assert sync2.sync_once() is True
    assert sync2.code != old_code
    assert ok(pg.rpc("flowrig_view", {"p_code": old_code}))["tests"][0]["name"] == "옛 시험"
    assert ok(pg.rpc("flowrig_view", {"p_code": sync2.code}))["tests"][0]["name"] == "새 시험"
    store2.close()


def test_device_recreated_database_does_not_mix_with_old_tests(cfg, pg, supabase):
    """저장 파일만 새로 만들어졌을 때: 옛 1번 시험과 새 1번 시험이 섞이지 않는다."""
    sync, store = device(cfg, supabase)
    store.insert_sample(sample(0), store.start_test("옛 시험").id)
    sync.sync_once()
    old_code = sync.code
    store.close()
    for path in cfg.data_dir.glob("flowrig.db*"):
        path.unlink()

    sync2, store2 = device(cfg, supabase)
    store2.insert_sample(sample(0), store2.start_test("새 시험").id)
    assert sync2.sync_once() is True, sync2.last_error
    assert sync2.code != old_code
    assert ok(pg.rpc("flowrig_view", {"p_code": old_code}))["tests"][0]["name"] == "옛 시험"
    assert ok(pg.rpc("flowrig_view", {"p_code": sync2.code}))["tests"][0]["name"] == "새 시험"
    store2.close()


def test_device_explains_cloud_failures_in_korean(cfg, pg, supabase):
    """키가 틀렸을 때, 저장소가 가득 찼을 때, 쉬고 있을 때 장치가 보여 주는 글."""
    sync, store = device(cfg, supabase)
    assert sync.sync_once() is True
    cases = [
        ((401, {"message": "Invalid API key"}), "auth", "열쇠가 맞지 않습니다"),
        (
            (400, {"message": "cannot execute UPDATE in a read-only transaction"}),
            "full",
            "가득 찼습니다",
        ),
        ((540, {"message": "Project paused"}), "paused", "쉬고 있거나"),
    ]
    for fail, kind, text in cases:
        supabase.fail = fail
        assert sync.sync_once() is False
        status = sync.status()
        assert status["error_kind"] == kind and text in status["last_error"]
        assert fail[1]["message"] not in status["last_error"]
    supabase.fail = None
    assert sync.sync_once() is True and sync.status()["last_error"] is None
    store.close()
