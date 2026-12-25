-- flowrig 외부 저장소 (Supabase / PostgreSQL)
--
-- 이 파일은 몇 번을 실행해도 같은 결과가 된다(빈 DB에도, 이미 쓰고 있는 DB에도 그대로 실행한다).
-- 이미 쓰고 있는 DB를 올릴 때는 cloud/migrations/ 의 번호 붙은 파일만 실행해도 된다.
-- 관리자가 할 일(등록 대수, 보존 기간, 장치 교체, 코드 바꾸기)은 cloud/README.md 에 있다.
--
-- 장치와 웹 화면은 표를 직접 만지지 못한다(RLS 켬, 정책 없음). 아래 함수로만 드나든다.
--   장치 → flowrig_register(비밀값, 이름): 등록하고 연결 코드를 받는다
--          flowrig_push(비밀값, 자료): 현재값·시험·측정값·경보를 올린다
--          flowrig_rotate_code(비밀값): 연결 코드를 새로 받는다(옛 코드는 그 자리에서 못 쓰게 된다)
--          flowrig_renew(비밀값, 이름): 장치의 저장 파일이 새로 만들어졌을 때. 옛 기록은 옛 코드에 남기고
--                                       새 기록 자리와 새 코드를 받는다
--   웹   → flowrig_view(코드): 현재값과 시험 목록 (읽기 전용)
--          flowrig_view_samples(코드, 시험번호): 그래프용 측정값 (구간마다 평균·최소·최대)
--          flowrig_view_alarms(코드, 시험번호): 그 시험의 경보 기록
--          flowrig_export_samples(코드, 시험번호): 내려받기용 측정값 (나눠서 받는다)
--   관리자(SQL 편집기에서만) → flowrig_admin_devices(), flowrig_admin_retire(코드),
--          flowrig_admin_delete(코드), flowrig_admin_usage()
-- 비밀값은 장치만 알고(쓰기), 연결 코드는 사람이 웹에 넣는다(읽기).
-- 주소와 공개용 키는 저장소에 공개되어 있으므로, 등록할 수 있는 장치 수를 flowrig_settings.max_devices로 막는다.
--   장치를 더 달 때:  update public.flowrig_settings set max_devices = 2;

create table if not exists public.devices (
  id uuid primary key default gen_random_uuid(),
  code text not null unique,
  secret_hash text unique,                 -- 물러난(retired) 장치는 비어 있다
  name text not null default '',
  created_at timestamptz not null default now(),
  last_seen_at timestamptz,
  latest jsonb,
  rev bigint not null default 0,           -- 시험·경보가 바뀔 때마다 1씩 는다(웹 화면이 바뀐 때만 목록을 다시 받는다)
  push_interval_s real,                    -- 장치가 알려 준 올리는 간격(초). 연결 끊김 판정에 쓴다
  retired_at timestamptz                   -- 관리자가 물린 때. 기록은 옛 코드로 계속 볼 수 있다
);
alter table public.devices alter column secret_hash drop not null;
alter table public.devices add column if not exists rev bigint not null default 0;
alter table public.devices add column if not exists push_interval_s real;
alter table public.devices add column if not exists retired_at timestamptz;

-- 설정(한 줄뿐). 값은 SQL 편집기에서 update 로 바꾼다
create table if not exists public.flowrig_settings (
  id boolean primary key default true check (id),
  max_devices int not null default 1
);
alter table public.flowrig_settings
  add column if not exists keep_full_days int not null default 90,     -- 끝난 지 이 날수가 지난 시험은 1분 단위만 남긴다
  add column if not exists keep_full_tests int not null default 20,    -- 최근 이 건수 밖의 시험은 1분 단위만 남긴다
  add column if not exists drop_after_days int not null default 0,     -- 0이 아니면, 끝난 지 이 날수가 지난 시험은 요약만 남긴다
  add column if not exists quota_mb int not null default 500,          -- 저장소 용량 한도(요금제에 맞춘다)
  add column if not exists bytes_per_sample int not null default 150,  -- 측정값 한 건이 차지하는 크기 어림(용량 계산용)
  add column if not exists retention_at timestamptz,                   -- 다음 정리 시각(함수가 쓴다)
  add column if not exists usage_bytes bigint,                         -- 마지막으로 잰 DB 크기(함수가 쓴다)
  add column if not exists usage_at timestamptz;
insert into public.flowrig_settings (id) values (true) on conflict do nothing;
alter table public.flowrig_settings enable row level security;

create table if not exists public.tests (
  device_id uuid not null references public.devices(id) on delete cascade,
  test_id integer not null,
  name text not null,
  condition text,
  note text,
  started_at timestamptz not null,
  ended_at timestamptz,
  status text not null,
  summary jsonb,
  primary key (device_id, test_id)
);
alter table public.tests
  add column if not exists sample_count bigint not null default 0,  -- 올라온 측정값 수(줄인 뒤에도 그대로)
  add column if not exists raw_count bigint not null default 0,     -- 지금 남아 있는 원본(1초 단위) 수
  add column if not exists thinned_at timestamptz,                  -- 원본을 지우고 1분 단위만 남긴 때
  add column if not exists dropped_at timestamptz;                  -- 1분 단위까지 지우고 요약만 남긴 때

create table if not exists public.samples (
  device_id uuid not null references public.devices(id) on delete cascade,
  ts timestamptz not null,
  test_id integer not null,
  p_in_bar real, p_out_bar real, dp_bar real,
  flow_lpm real, total_l real,
  temp_in_c real, temp_tank_c real,
  cond_us real,
  status integer not null default 0,
  elapsed_s real,                          -- 시험 시작부터의 경과(초). 장치가 멈추지 않는 시계로 잰 값
  primary key (device_id, test_id, ts)
);
alter table public.samples add column if not exists elapsed_s real;
-- 예전 판은 기본 키가 (device_id, ts)였고 색인이 하나 더 있었다. 한 번만 바꾼다(건수가 많으면 몇 초~몇 분 걸린다)
do $$
begin
  if (select array_length(conkey, 1) from pg_catalog.pg_constraint
      where conrelid = 'public.samples'::regclass and contype = 'p') = 2 then
    alter table public.samples drop constraint samples_pkey;
    alter table public.samples add primary key (device_id, test_id, ts);
  end if;
end
$$;
drop index if exists public.samples_test_idx;

-- 1분 묶음: 측정값이 올라올 때마다 함께 쌓는다. 긴 시험의 그래프와, 원본을 지운 뒤의 기록이 여기서 나온다.
-- 평균은 _sum / _n, 튄 값은 _min / _max 에 남는다.
create table if not exists public.sample_buckets (
  device_id uuid not null references public.devices(id) on delete cascade,
  test_id integer not null,
  ts timestamptz not null,                 -- 그 1분의 시작
  n integer not null,
  p_in_bar_n integer not null default 0, p_in_bar_sum double precision, p_in_bar_min real, p_in_bar_max real,
  p_out_bar_n integer not null default 0, p_out_bar_sum double precision, p_out_bar_min real, p_out_bar_max real,
  dp_bar_n integer not null default 0, dp_bar_sum double precision, dp_bar_min real, dp_bar_max real,
  flow_lpm_n integer not null default 0, flow_lpm_sum double precision, flow_lpm_min real, flow_lpm_max real,
  total_l_n integer not null default 0, total_l_sum double precision, total_l_min real, total_l_max real,
  temp_in_c_n integer not null default 0, temp_in_c_sum double precision, temp_in_c_min real, temp_in_c_max real,
  temp_tank_c_n integer not null default 0, temp_tank_c_sum double precision, temp_tank_c_min real, temp_tank_c_max real,
  cond_us_n integer not null default 0, cond_us_sum double precision, cond_us_min real, cond_us_max real,
  status integer not null default 0,       -- 그 1분 동안의 상태 비트를 모두 합친 것
  primary key (device_id, test_id, ts)
);

create table if not exists public.alarms (
  device_id uuid not null references public.devices(id) on delete cascade,
  alarm_id integer not null,
  test_id integer,
  code text not null,
  message text not null,
  value real,
  threshold real,
  raised_at timestamptz not null,
  cleared_at timestamptz,
  primary key (device_id, alarm_id)
);
create index if not exists alarms_test_idx on public.alarms (device_id, test_id, alarm_id);

alter table public.devices enable row level security;
alter table public.tests enable row level security;
alter table public.samples enable row level security;
alter table public.sample_buckets enable row level security;
alter table public.alarms enable row level security;
revoke all on public.devices, public.tests, public.samples, public.sample_buckets, public.alarms,
  public.flowrig_settings from anon, authenticated;

-- 예전 판에서 올라온 측정값에는 1분 묶음과 건수가 없다. 묶음 표가 비어 있을 때 한 번만 채운다
do $$
begin
  if not exists (select 1 from public.sample_buckets limit 1)
     and exists (select 1 from public.samples limit 1) then
    insert into public.sample_buckets (device_id, test_id, ts, n, p_in_bar_n, p_in_bar_sum, p_in_bar_min, p_in_bar_max, p_out_bar_n, p_out_bar_sum, p_out_bar_min, p_out_bar_max, dp_bar_n, dp_bar_sum, dp_bar_min, dp_bar_max, flow_lpm_n, flow_lpm_sum, flow_lpm_min, flow_lpm_max, total_l_n, total_l_sum, total_l_min, total_l_max, temp_in_c_n, temp_in_c_sum, temp_in_c_min, temp_in_c_max, temp_tank_c_n, temp_tank_c_sum, temp_tank_c_min, temp_tank_c_max, cond_us_n, cond_us_sum, cond_us_min, cond_us_max, status)
    select device_id, test_id, to_timestamp(floor(extract(epoch from ts) / 60) * 60), count(*)::int,
           count(p_in_bar)::int, sum(p_in_bar::double precision), min(p_in_bar), max(p_in_bar),
           count(p_out_bar)::int, sum(p_out_bar::double precision), min(p_out_bar), max(p_out_bar),
           count(dp_bar)::int, sum(dp_bar::double precision), min(dp_bar), max(dp_bar),
           count(flow_lpm)::int, sum(flow_lpm::double precision), min(flow_lpm), max(flow_lpm),
           count(total_l)::int, sum(total_l::double precision), min(total_l), max(total_l),
           count(temp_in_c)::int, sum(temp_in_c::double precision), min(temp_in_c), max(temp_in_c),
           count(temp_tank_c)::int, sum(temp_tank_c::double precision), min(temp_tank_c), max(temp_tank_c),
           count(cond_us)::int, sum(cond_us::double precision), min(cond_us), max(cond_us),
           bit_or(status)
    from public.samples group by 1, 2, 3;
    update public.tests t set sample_count = c.n, raw_count = c.n
    from (select device_id, test_id, count(*) as n from public.samples group by 1, 2) c
    where t.device_id = c.device_id and t.test_id = c.test_id;
  end if;
end
$$;

-- ===== 함수 (여기부터 끝까지는 schema.sql 과 migrations/0002 가 글자 하나까지 같다) =====

-- 인자가 바뀐 옛 함수는 지운다(이름이 같은 함수가 둘이면 어느 것을 부를지 모호해진다)
drop function if exists public.flowrig_view(text);
drop function if exists public.flowrig_view_samples(text, int, int);

create or replace function public.flowrig_secret_hash(p_secret text) returns text
language sql immutable set search_path = '' as $$
  select encode(sha256(convert_to(p_secret, 'UTF8')), 'hex')
$$;

-- 헷갈리는 글자(0 O 1 I)를 뺀 32자 가운데 8자
create or replace function public.flowrig_new_code() returns text
language plpgsql volatile set search_path = '' as $$
declare
  alphabet constant text := 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  raw bytea := uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid());
  picks constant int[] := array[0, 1, 2, 3, 4, 5, 16, 17];  -- 무작위 비트만 있는 자리
  code text := '';
  i int;
begin
  foreach i in array picks loop
    code := code || substr(alphabet, (get_byte(raw, i) % 32) + 1, 1);
  end loop;
  return code;
end
$$;

create or replace function public.flowrig_register(p_secret text, p_name text default '')
returns text language plpgsql security definer set search_path = '' as $$
declare
  v_hash text;
  v_code text;
begin
  if p_secret is null or length(p_secret) < 32 or length(p_secret) > 200 then
    raise exception 'bad secret' using errcode = '22023';
  end if;
  v_hash := public.flowrig_secret_hash(p_secret);
  select code into v_code from public.devices where secret_hash = v_hash;
  if v_code is not null then
    update public.devices set name = left(coalesce(p_name, ''), 80) where secret_hash = v_hash;
    return v_code;
  end if;
  -- 새 장치는 정해 둔 대수까지만 받는다(물러난 장치는 세지 않는다)
  if (select count(*) from public.devices where retired_at is null)
     >= coalesce((select max_devices from public.flowrig_settings), 1) then
    raise exception 'registration closed' using errcode = '42501';
  end if;
  loop
    v_code := public.flowrig_new_code();
    begin
      insert into public.devices (code, secret_hash, name)
      values (v_code, v_hash, left(coalesce(p_name, ''), 80));
      return v_code;
    exception when unique_violation then
      -- 코드가 겹쳤다(드문 일). 다시 뽑는다
      if exists (select 1 from public.devices where secret_hash = v_hash) then
        return (select code from public.devices where secret_hash = v_hash);
      end if;
    end;
  end loop;
end
$$;

-- 연결 코드를 새로 뽑는다. 장치와 기록은 그대로이고, 옛 코드로는 더 볼 수 없다
create or replace function public.flowrig_rotate_code(p_secret text)
returns text language plpgsql security definer set search_path = '' as $$
declare
  v_id uuid;
  v_code text;
begin
  select id into v_id from public.devices
  where secret_hash = public.flowrig_secret_hash(p_secret) and retired_at is null;
  if v_id is null then
    raise exception 'unknown device' using errcode = '28000';
  end if;
  loop
    v_code := public.flowrig_new_code();
    begin
      update public.devices set code = v_code where id = v_id;
      return v_code;
    exception when unique_violation then
      null;  -- 코드가 겹쳤다. 다시 뽑는다
    end;
  end loop;
end
$$;

-- 장치의 저장 파일이 새로 만들어졌다(시험 번호가 1번부터 다시 시작한다). 옛 기록과 섞이지 않게
-- 지금까지의 기록은 옛 코드에 그대로 남기고(읽기 전용), 같은 비밀값으로 새 자리와 새 코드를 준다.
create or replace function public.flowrig_renew(p_secret text, p_name text default '')
returns text language plpgsql security definer set search_path = '' as $$
declare
  v_hash text := public.flowrig_secret_hash(p_secret);
  v_old public.devices;
  v_code text;
begin
  select * into v_old from public.devices where secret_hash = v_hash and retired_at is null;
  if not found then
    raise exception 'unknown device' using errcode = '28000';
  end if;
  update public.devices set secret_hash = null, retired_at = now() where id = v_old.id;
  loop
    v_code := public.flowrig_new_code();
    begin
      insert into public.devices (code, secret_hash, name)
      values (v_code, v_hash, coalesce(nullif(left(p_name, 80), ''), v_old.name));
      return v_code;
    exception when unique_violation then
      null;  -- 코드가 겹쳤다. 다시 뽑는다
    end;
  end loop;
end
$$;

create or replace function public.flowrig_usage() returns jsonb
language sql stable security definer set search_path = '' as $$
  select case when s.usage_bytes is null then null else jsonb_build_object(
    'db_mb', round(s.usage_bytes / 1048576.0),
    'quota_mb', s.quota_mb,
    'pct', round(100.0 * s.usage_bytes / (greatest(s.quota_mb, 1) * 1048576.0)),
    'at', s.usage_at) end
  from public.flowrig_settings s
$$;

-- 보존 정책을 조금씩 적용한다(한 번에 시험 하나의 6시간치까지만: 올리기를 오래 붙잡지 않는다).
-- 할 일이 더 남았으면 true.
--   1) 끝난 시험 가운데 오래됐거나(keep_full_days) 최근 건수 밖이거나(keep_full_tests) 용량이 모자라면
--      원본(1초 단위)을 지우고 1분 묶음만 남긴다. 진행 중인 시험과 가장 최근 시험은 건드리지 않는다.
--   2) drop_after_days가 0이 아니면 그보다 오래된 시험은 1분 묶음도 지운다(시험 정보와 요약은 남는다).
create or replace function public.flowrig_retention(p_device uuid)
returns boolean language plpgsql security definer set search_path = '' as $$
declare
  v_set public.flowrig_settings;
  v_latest int;
  v_cut int;
  v_over boolean;
  v_test int;
  v_from timestamptz;
  v_to timestamptz;
  v_n bigint;
begin
  select * into v_set from public.flowrig_settings;
  select max(test_id) into v_latest from public.tests where device_id = p_device;
  select test_id into v_cut from public.tests where device_id = p_device
  order by test_id desc offset greatest(v_set.keep_full_tests, 1) limit 1;
  v_over := (select coalesce(sum(raw_count), 0) from public.tests) * v_set.bytes_per_sample
            > v_set.quota_mb::numeric * 1048576 * 0.7;

  select t.test_id into v_test from public.tests t
  where t.device_id = p_device and t.raw_count > 0 and t.status <> 'running' and t.test_id <> v_latest
    and (v_over
         or t.test_id <= v_cut
         or coalesce(t.ended_at, t.started_at) < now() - make_interval(days => v_set.keep_full_days)
         or (v_set.drop_after_days > 0
             and coalesce(t.ended_at, t.started_at) < now() - make_interval(days => v_set.drop_after_days)))
  order by t.test_id limit 1;
  if v_test is not null then
    select min(ts) into v_from from public.samples where device_id = p_device and test_id = v_test;
    if v_from is not null then
      v_to := to_timestamp(floor(extract(epoch from v_from) / 60) * 60) + interval '6 hours';
      -- 1분 묶음이 빠진 구간이 있으면 지우기 전에 만들어 둔다
      insert into public.sample_buckets (device_id, test_id, ts, n, p_in_bar_n, p_in_bar_sum, p_in_bar_min, p_in_bar_max, p_out_bar_n, p_out_bar_sum, p_out_bar_min, p_out_bar_max, dp_bar_n, dp_bar_sum, dp_bar_min, dp_bar_max, flow_lpm_n, flow_lpm_sum, flow_lpm_min, flow_lpm_max, total_l_n, total_l_sum, total_l_min, total_l_max, temp_in_c_n, temp_in_c_sum, temp_in_c_min, temp_in_c_max, temp_tank_c_n, temp_tank_c_sum, temp_tank_c_min, temp_tank_c_max, cond_us_n, cond_us_sum, cond_us_min, cond_us_max, status)
      select p_device, v_test, to_timestamp(floor(extract(epoch from ts) / 60) * 60), count(*)::int,
           count(p_in_bar)::int, sum(p_in_bar::double precision), min(p_in_bar), max(p_in_bar),
           count(p_out_bar)::int, sum(p_out_bar::double precision), min(p_out_bar), max(p_out_bar),
           count(dp_bar)::int, sum(dp_bar::double precision), min(dp_bar), max(dp_bar),
           count(flow_lpm)::int, sum(flow_lpm::double precision), min(flow_lpm), max(flow_lpm),
           count(total_l)::int, sum(total_l::double precision), min(total_l), max(total_l),
           count(temp_in_c)::int, sum(temp_in_c::double precision), min(temp_in_c), max(temp_in_c),
           count(temp_tank_c)::int, sum(temp_tank_c::double precision), min(temp_tank_c), max(temp_tank_c),
           count(cond_us)::int, sum(cond_us::double precision), min(cond_us), max(cond_us),
           bit_or(status)
      from public.samples where device_id = p_device and test_id = v_test and ts < v_to
      group by 3
      on conflict (device_id, test_id, ts) do nothing;
      delete from public.samples where device_id = p_device and test_id = v_test and ts < v_to;
      get diagnostics v_n = row_count;
    end if;
    if exists (select 1 from public.samples where device_id = p_device and test_id = v_test) then
      update public.tests set raw_count = greatest(raw_count - coalesce(v_n, 0), 1)
      where device_id = p_device and test_id = v_test;
    else
      update public.tests set raw_count = 0, thinned_at = now()
      where device_id = p_device and test_id = v_test;
    end if;
    return true;
  end if;

  if v_set.drop_after_days > 0 then
    select t.test_id into v_test from public.tests t
    where t.device_id = p_device and t.dropped_at is null and t.raw_count = 0
      and t.status <> 'running' and t.test_id <> v_latest
      and coalesce(t.ended_at, t.started_at) < now() - make_interval(days => v_set.drop_after_days)
    order by t.test_id limit 1;
    if v_test is not null then
      delete from public.sample_buckets where device_id = p_device and test_id = v_test;
      update public.tests set dropped_at = now() where device_id = p_device and test_id = v_test;
      return true;
    end if;
  end if;
  return false;
end
$$;

create or replace function public.flowrig_push(p_secret text, p_payload jsonb)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_device uuid;
  v_code text;
  v_tests int := 0;
  v_samples int := 0;
  v_alarms int := 0;
  v_busy boolean;
begin
  select id, code into v_device, v_code from public.devices
  where secret_hash = public.flowrig_secret_hash(p_secret) and retired_at is null;
  if v_device is null then
    raise exception 'unknown device' using errcode = '28000';
  end if;
  -- 정상 장치가 보내는 것보다 넉넉한 한도. 넘으면 받지 않는다
  if jsonb_array_length(coalesce(p_payload->'samples', '[]'::jsonb)) > 2000 then
    raise exception 'too many samples' using errcode = '22023';
  end if;
  if jsonb_array_length(coalesce(p_payload->'tests', '[]'::jsonb)) > 2000
     or jsonb_array_length(coalesce(p_payload->'alarms', '[]'::jsonb)) > 5000
     or octet_length(coalesce(p_payload->'latest', 'null'::jsonb)::text) > 65536
     or octet_length(p_payload::text) > 4194304 then
    raise exception 'payload too large' using errcode = '22023';
  end if;

  insert into public.tests as t
    (device_id, test_id, name, condition, note, started_at, ended_at, status, summary)
  select v_device, r.id, coalesce(left(r.name, 200), ''), left(r.condition, 500), left(r.note, 2000),
         r.started_at, r.ended_at, left(r.status, 20),
         case when octet_length(r.summary::text) <= 16384 then r.summary end
  from jsonb_to_recordset(coalesce(p_payload->'tests', '[]'::jsonb)) as r(
    id int, name text, condition text, note text,
    started_at timestamptz, ended_at timestamptz, status text, summary jsonb)
  on conflict (device_id, test_id) do update set
    name = excluded.name, condition = excluded.condition, note = excluded.note,
    started_at = excluded.started_at, ended_at = excluded.ended_at,
    status = excluded.status, summary = excluded.summary;
  get diagnostics v_tests = row_count;

  -- 새로 들어간 측정값만 1분 묶음과 건수에 더한다(다시 올라온 것은 세지 않는다)
  with ins as (
    insert into public.samples
      (device_id, ts, test_id, p_in_bar, p_out_bar, dp_bar, flow_lpm, total_l, temp_in_c, temp_tank_c, cond_us, status, elapsed_s)
    select v_device, r.ts, r.test_id, nullif(r.p_in_bar, 'NaN'::real), nullif(r.p_out_bar, 'NaN'::real), nullif(r.dp_bar, 'NaN'::real), nullif(r.flow_lpm, 'NaN'::real), nullif(r.total_l, 'NaN'::real), nullif(r.temp_in_c, 'NaN'::real), nullif(r.temp_tank_c, 'NaN'::real), nullif(r.cond_us, 'NaN'::real), coalesce(r.status, 0),
           nullif(r.elapsed_s, 'NaN'::real)
    from jsonb_to_recordset(coalesce(p_payload->'samples', '[]'::jsonb)) as r(
      ts timestamptz, test_id int, p_in_bar real, p_out_bar real, dp_bar real, flow_lpm real, total_l real, temp_in_c real, temp_tank_c real, cond_us real, status int, elapsed_s real)
    on conflict (device_id, test_id, ts) do nothing
    returning test_id, ts, p_in_bar, p_out_bar, dp_bar, flow_lpm, total_l, temp_in_c, temp_tank_c, cond_us, status
  ), agg as (
    select test_id, to_timestamp(floor(extract(epoch from ts) / 60) * 60) as b, count(*)::int as n,
           count(p_in_bar)::int, sum(p_in_bar::double precision), min(p_in_bar), max(p_in_bar),
           count(p_out_bar)::int, sum(p_out_bar::double precision), min(p_out_bar), max(p_out_bar),
           count(dp_bar)::int, sum(dp_bar::double precision), min(dp_bar), max(dp_bar),
           count(flow_lpm)::int, sum(flow_lpm::double precision), min(flow_lpm), max(flow_lpm),
           count(total_l)::int, sum(total_l::double precision), min(total_l), max(total_l),
           count(temp_in_c)::int, sum(temp_in_c::double precision), min(temp_in_c), max(temp_in_c),
           count(temp_tank_c)::int, sum(temp_tank_c::double precision), min(temp_tank_c), max(temp_tank_c),
           count(cond_us)::int, sum(cond_us::double precision), min(cond_us), max(cond_us),
           bit_or(status) as status
    from ins group by 1, 2
  ), up as (
    insert into public.sample_buckets as k (device_id, test_id, ts, n, p_in_bar_n, p_in_bar_sum, p_in_bar_min, p_in_bar_max, p_out_bar_n, p_out_bar_sum, p_out_bar_min, p_out_bar_max, dp_bar_n, dp_bar_sum, dp_bar_min, dp_bar_max, flow_lpm_n, flow_lpm_sum, flow_lpm_min, flow_lpm_max, total_l_n, total_l_sum, total_l_min, total_l_max, temp_in_c_n, temp_in_c_sum, temp_in_c_min, temp_in_c_max, temp_tank_c_n, temp_tank_c_sum, temp_tank_c_min, temp_tank_c_max, cond_us_n, cond_us_sum, cond_us_min, cond_us_max, status)
    select v_device, agg.* from agg
    on conflict (device_id, test_id, ts) do update set
    n = k.n + excluded.n,
    p_in_bar_n = k.p_in_bar_n + excluded.p_in_bar_n,
    p_in_bar_sum = case when k.p_in_bar_sum is null then excluded.p_in_bar_sum when excluded.p_in_bar_sum is null then k.p_in_bar_sum else k.p_in_bar_sum + excluded.p_in_bar_sum end,
    p_in_bar_min = least(k.p_in_bar_min, excluded.p_in_bar_min),
    p_in_bar_max = greatest(k.p_in_bar_max, excluded.p_in_bar_max),
    p_out_bar_n = k.p_out_bar_n + excluded.p_out_bar_n,
    p_out_bar_sum = case when k.p_out_bar_sum is null then excluded.p_out_bar_sum when excluded.p_out_bar_sum is null then k.p_out_bar_sum else k.p_out_bar_sum + excluded.p_out_bar_sum end,
    p_out_bar_min = least(k.p_out_bar_min, excluded.p_out_bar_min),
    p_out_bar_max = greatest(k.p_out_bar_max, excluded.p_out_bar_max),
    dp_bar_n = k.dp_bar_n + excluded.dp_bar_n,
    dp_bar_sum = case when k.dp_bar_sum is null then excluded.dp_bar_sum when excluded.dp_bar_sum is null then k.dp_bar_sum else k.dp_bar_sum + excluded.dp_bar_sum end,
    dp_bar_min = least(k.dp_bar_min, excluded.dp_bar_min),
    dp_bar_max = greatest(k.dp_bar_max, excluded.dp_bar_max),
    flow_lpm_n = k.flow_lpm_n + excluded.flow_lpm_n,
    flow_lpm_sum = case when k.flow_lpm_sum is null then excluded.flow_lpm_sum when excluded.flow_lpm_sum is null then k.flow_lpm_sum else k.flow_lpm_sum + excluded.flow_lpm_sum end,
    flow_lpm_min = least(k.flow_lpm_min, excluded.flow_lpm_min),
    flow_lpm_max = greatest(k.flow_lpm_max, excluded.flow_lpm_max),
    total_l_n = k.total_l_n + excluded.total_l_n,
    total_l_sum = case when k.total_l_sum is null then excluded.total_l_sum when excluded.total_l_sum is null then k.total_l_sum else k.total_l_sum + excluded.total_l_sum end,
    total_l_min = least(k.total_l_min, excluded.total_l_min),
    total_l_max = greatest(k.total_l_max, excluded.total_l_max),
    temp_in_c_n = k.temp_in_c_n + excluded.temp_in_c_n,
    temp_in_c_sum = case when k.temp_in_c_sum is null then excluded.temp_in_c_sum when excluded.temp_in_c_sum is null then k.temp_in_c_sum else k.temp_in_c_sum + excluded.temp_in_c_sum end,
    temp_in_c_min = least(k.temp_in_c_min, excluded.temp_in_c_min),
    temp_in_c_max = greatest(k.temp_in_c_max, excluded.temp_in_c_max),
    temp_tank_c_n = k.temp_tank_c_n + excluded.temp_tank_c_n,
    temp_tank_c_sum = case when k.temp_tank_c_sum is null then excluded.temp_tank_c_sum when excluded.temp_tank_c_sum is null then k.temp_tank_c_sum else k.temp_tank_c_sum + excluded.temp_tank_c_sum end,
    temp_tank_c_min = least(k.temp_tank_c_min, excluded.temp_tank_c_min),
    temp_tank_c_max = greatest(k.temp_tank_c_max, excluded.temp_tank_c_max),
    cond_us_n = k.cond_us_n + excluded.cond_us_n,
    cond_us_sum = case when k.cond_us_sum is null then excluded.cond_us_sum when excluded.cond_us_sum is null then k.cond_us_sum else k.cond_us_sum + excluded.cond_us_sum end,
    cond_us_min = least(k.cond_us_min, excluded.cond_us_min),
    cond_us_max = greatest(k.cond_us_max, excluded.cond_us_max),
    status = k.status | excluded.status
  ), cnt as (
    update public.tests t set sample_count = t.sample_count + c.n, raw_count = t.raw_count + c.n
    from (select test_id, count(*) as n from ins group by 1) c
    where t.device_id = v_device and t.test_id = c.test_id
  )
  select count(*) into v_samples from ins;

  insert into public.alarms as a
    (device_id, alarm_id, test_id, code, message, value, threshold, raised_at, cleared_at)
  select v_device, r.id, r.test_id, left(r.code, 50), left(r.message, 500),
         nullif(r.value, 'NaN'::real), nullif(r.threshold, 'NaN'::real), r.raised_at, r.cleared_at
  from jsonb_to_recordset(coalesce(p_payload->'alarms', '[]'::jsonb)) as r(
    id int, test_id int, code text, message text, value real, threshold real,
    raised_at timestamptz, cleared_at timestamptz)
  on conflict (device_id, alarm_id) do update set
    cleared_at = excluded.cleared_at, test_id = excluded.test_id;
  get diagnostics v_alarms = row_count;

  update public.devices
  set last_seen_at = now(),
      latest = coalesce(p_payload->'latest', latest),
      name = coalesce(nullif(left(p_payload->>'name', 80), ''), name),
      push_interval_s = coalesce((p_payload->>'interval_s')::real, push_interval_s),
      rev = rev + case when v_tests + v_alarms > 0 then 1 else 0 end
  where id = v_device;

  -- 가끔(할 일이 있으면 20초, 없으면 10분마다) 보존 정책을 적용하고 사용량을 잰다.
  -- 여기서 문제가 생겨도 올리기는 성공으로 끝낸다
  if (select retention_at is null or retention_at <= now() from public.flowrig_settings) then
    begin
      v_busy := public.flowrig_retention(v_device);
      update public.flowrig_settings
      set retention_at = now() + case when v_busy then interval '20 seconds' else interval '10 minutes' end,
          usage_bytes = pg_catalog.pg_database_size(pg_catalog.current_database()),
          usage_at = now();
    exception when others then
      update public.flowrig_settings set retention_at = now() + interval '10 minutes';
    end;
  end if;

  return jsonb_build_object('schema', 2, 'tests', v_tests, 'samples', v_samples, 'alarms', v_alarms,
                            'code', v_code, 'usage', public.flowrig_usage());
end
$$;

create or replace function public.flowrig_device_by_code(p_code text) returns uuid
language sql stable security definer set search_path = '' as $$
  select id from public.devices
  where code = upper(regexp_replace(coalesce(p_code, ''), '[^A-Za-z0-9]', '', 'g'))
$$;

-- 현재값과 시험 목록. 웹 화면은 몇 초마다 부르므로 가볍게 답한다:
-- p_known_rev가 지금 rev와 같으면 시험·경보 목록은 빼고 현재값만 준다.
create or replace function public.flowrig_view(
  p_code text, p_known_rev bigint default null, p_tests_limit int default 30)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  v_device public.devices;
  v_age double precision;
  v_online boolean;
  v_limit int := least(greatest(coalesce(p_tests_limit, 30), 1), 500);
  v_out jsonb;
begin
  select * into v_device from public.devices where id = public.flowrig_device_by_code(p_code);
  if not found then
    return null;
  end if;
  v_age := extract(epoch from now() - v_device.last_seen_at);
  -- 올리는 간격의 3배(적어도 60초) 동안 소식이 없으면 끊긴 것으로 본다
  v_online := v_device.retired_at is null and v_age is not null
              and v_age < greatest(60, 3 * coalesce(v_device.push_interval_s, 5) + 15);
  v_out := jsonb_build_object(
    'schema', 2,
    'name', v_device.name,
    'server_time', now(),
    'last_seen_at', v_device.last_seen_at,
    'online', v_online,
    'retired', v_device.retired_at is not null,
    'rev', v_device.rev,
    'latest', v_device.latest,
    'usage', public.flowrig_usage());
  if p_known_rev is not distinct from v_device.rev then
    return v_out;
  end if;
  return v_out || jsonb_build_object(
    'tests_total', (select count(*) from public.tests where device_id = v_device.id),
    -- 장치가 끊긴 동안의 '진행 중'은 믿을 수 없다. stale 표시를 붙인다
    'tests', coalesce((
      select jsonb_agg(to_jsonb(t) - 'device_id'
                       || jsonb_build_object('stale', t.status = 'running' and not v_online)
                       order by t.test_id desc)
      from (select * from public.tests where device_id = v_device.id
            order by test_id desc limit v_limit) t), '[]'::jsonb),
    'alarms', coalesce((
      select jsonb_agg(to_jsonb(a) - 'device_id' order by a.alarm_id desc)
      from (select * from public.alarms where device_id = v_device.id
            order by alarm_id desc limit 100) a), '[]'::jsonb));
end
$$;

create or replace function public.flowrig_view_alarms(p_code text, p_test_id int, p_limit int default 300)
returns jsonb language sql stable security definer set search_path = '' as $$
  select case when d.id is null then null else coalesce((
    select jsonb_agg(to_jsonb(a) - 'device_id' order by a.alarm_id)
    from (select * from public.alarms where device_id = d.id and test_id = p_test_id
          order by alarm_id limit least(greatest(coalesce(p_limit, 300), 1), 1000)) a), '[]'::jsonb) end
  from (select public.flowrig_device_by_code(p_code) as id) d
$$;

-- 그래프 한 점이 맡는 시간(초): 보기 좋은 값 가운데 p_seconds 이상인 가장 작은 것
create or replace function public.flowrig_nice_bucket(p_seconds double precision) returns int
language sql immutable set search_path = '' as $$
  select coalesce(min(v), 86400)
  from unnest(array[1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400]) v
  where v >= p_seconds
$$;

-- 그래프용 측정값. 시간을 같은 길이의 구간으로 나눠 구간마다 평균·최소·최대를 준다(튄 값이 사라지지 않는다).
--   p_max_points: 점 수의 목표. 구간 길이(bucket_s)는 시험 길이에 맞춰 함수가 고른다.
--   p_after + p_bucket_s: 진행 중인 시험을 이어 받을 때. 그 시각 이후 구간만, 같은 구간 길이로 준다.
-- 구간이 1분 이상이면 1분 묶음 표에서 읽는다(7일 시험도 1만 줄).
create or replace function public.flowrig_view_samples(
  p_code text, p_test_id int, p_max_points int default 800,
  p_after timestamptz default null, p_bucket_s int default null)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  v_device uuid := public.flowrig_device_by_code(p_code);
  v_max int := least(greatest(coalesce(p_max_points, 800), 10), 5000);
  v_test public.tests;
  v_from timestamptz;
  v_to timestamptz;
  v_after timestamptz := p_after;
  v_auto int;
  v_bucket int;
  v_raw boolean;
  v_out jsonb;
begin
  if v_device is null then
    return null;
  end if;
  select * into v_test from public.tests where device_id = v_device and test_id = p_test_id;
  select min(ts), max(ts) + interval '60 seconds' into v_from, v_to
  from public.sample_buckets where device_id = v_device and test_id = p_test_id;
  if v_from is null then
    select min(ts), max(ts) into v_from, v_to
    from public.samples where device_id = v_device and test_id = p_test_id;
  end if;
  v_auto := public.flowrig_nice_bucket(coalesce(extract(epoch from v_to - v_from), 0) / v_max);
  v_bucket := case when p_bucket_s is null then v_auto else least(greatest(p_bucket_s, 1), 86400) end;
  -- 이어 받기가 너무 길어지면(오래 가려 둔 화면 등) 처음부터 다시 준다
  if extract(epoch from v_to - coalesce(v_after, v_from)) / v_bucket > 5000 then
    v_bucket := v_auto;
    v_after := null;
  end if;
  v_raw := v_bucket < 60 and coalesce(v_test.raw_count, 1) > 0
           and coalesce(v_test.raw_count, 1) >= coalesce(v_test.sample_count, 0);
  if v_raw then
    select jsonb_build_object(
        'ts', coalesce(jsonb_agg(g.b order by g.b), '[]'::jsonb),
        'p_in_bar', coalesce(jsonb_agg(g.p_in_bar order by g.b), '[]'::jsonb),
        'p_out_bar', coalesce(jsonb_agg(g.p_out_bar order by g.b), '[]'::jsonb),
        'dp_bar', coalesce(jsonb_agg(g.dp_bar order by g.b), '[]'::jsonb),
        'flow_lpm', coalesce(jsonb_agg(g.flow_lpm order by g.b), '[]'::jsonb),
        'total_l', coalesce(jsonb_agg(g.total_l order by g.b), '[]'::jsonb),
        'temp_in_c', coalesce(jsonb_agg(g.temp_in_c order by g.b), '[]'::jsonb),
        'temp_tank_c', coalesce(jsonb_agg(g.temp_tank_c order by g.b), '[]'::jsonb),
        'cond_us', coalesce(jsonb_agg(g.cond_us order by g.b), '[]'::jsonb),
        'p_in_bar_min', coalesce(jsonb_agg(g.p_in_bar_min order by g.b), '[]'::jsonb),
        'p_in_bar_max', coalesce(jsonb_agg(g.p_in_bar_max order by g.b), '[]'::jsonb),
        'p_out_bar_min', coalesce(jsonb_agg(g.p_out_bar_min order by g.b), '[]'::jsonb),
        'p_out_bar_max', coalesce(jsonb_agg(g.p_out_bar_max order by g.b), '[]'::jsonb),
        'dp_bar_min', coalesce(jsonb_agg(g.dp_bar_min order by g.b), '[]'::jsonb),
        'dp_bar_max', coalesce(jsonb_agg(g.dp_bar_max order by g.b), '[]'::jsonb),
        'flow_lpm_min', coalesce(jsonb_agg(g.flow_lpm_min order by g.b), '[]'::jsonb),
        'flow_lpm_max', coalesce(jsonb_agg(g.flow_lpm_max order by g.b), '[]'::jsonb),
        'temp_in_c_min', coalesce(jsonb_agg(g.temp_in_c_min order by g.b), '[]'::jsonb),
        'temp_in_c_max', coalesce(jsonb_agg(g.temp_in_c_max order by g.b), '[]'::jsonb),
        'temp_tank_c_min', coalesce(jsonb_agg(g.temp_tank_c_min order by g.b), '[]'::jsonb),
        'temp_tank_c_max', coalesce(jsonb_agg(g.temp_tank_c_max order by g.b), '[]'::jsonb))
    into v_out
    from (
      select to_timestamp(floor(extract(epoch from ts) / v_bucket) * v_bucket) as b,
               round(avg(p_in_bar)::numeric, 4)::real as p_in_bar, min(p_in_bar) as p_in_bar_min, max(p_in_bar) as p_in_bar_max,
               round(avg(p_out_bar)::numeric, 4)::real as p_out_bar, min(p_out_bar) as p_out_bar_min, max(p_out_bar) as p_out_bar_max,
               round(avg(dp_bar)::numeric, 4)::real as dp_bar, min(dp_bar) as dp_bar_min, max(dp_bar) as dp_bar_max,
               round(avg(flow_lpm)::numeric, 4)::real as flow_lpm, min(flow_lpm) as flow_lpm_min, max(flow_lpm) as flow_lpm_max,
               round(avg(total_l)::numeric, 4)::real as total_l, min(total_l) as total_l_min, max(total_l) as total_l_max,
               round(avg(temp_in_c)::numeric, 4)::real as temp_in_c, min(temp_in_c) as temp_in_c_min, max(temp_in_c) as temp_in_c_max,
               round(avg(temp_tank_c)::numeric, 4)::real as temp_tank_c, min(temp_tank_c) as temp_tank_c_min, max(temp_tank_c) as temp_tank_c_max,
               round(avg(cond_us)::numeric, 4)::real as cond_us, min(cond_us) as cond_us_min, max(cond_us) as cond_us_max
      from public.samples
      where device_id = v_device and test_id = p_test_id and (v_after is null or ts >= v_after)
      group by 1 order by 1 limit 5000) g;
  else
    v_bucket := greatest(60, (ceil(v_bucket / 60.0) * 60)::int);
    select jsonb_build_object(
        'ts', coalesce(jsonb_agg(g.b order by g.b), '[]'::jsonb),
        'p_in_bar', coalesce(jsonb_agg(g.p_in_bar order by g.b), '[]'::jsonb),
        'p_out_bar', coalesce(jsonb_agg(g.p_out_bar order by g.b), '[]'::jsonb),
        'dp_bar', coalesce(jsonb_agg(g.dp_bar order by g.b), '[]'::jsonb),
        'flow_lpm', coalesce(jsonb_agg(g.flow_lpm order by g.b), '[]'::jsonb),
        'total_l', coalesce(jsonb_agg(g.total_l order by g.b), '[]'::jsonb),
        'temp_in_c', coalesce(jsonb_agg(g.temp_in_c order by g.b), '[]'::jsonb),
        'temp_tank_c', coalesce(jsonb_agg(g.temp_tank_c order by g.b), '[]'::jsonb),
        'cond_us', coalesce(jsonb_agg(g.cond_us order by g.b), '[]'::jsonb),
        'p_in_bar_min', coalesce(jsonb_agg(g.p_in_bar_min order by g.b), '[]'::jsonb),
        'p_in_bar_max', coalesce(jsonb_agg(g.p_in_bar_max order by g.b), '[]'::jsonb),
        'p_out_bar_min', coalesce(jsonb_agg(g.p_out_bar_min order by g.b), '[]'::jsonb),
        'p_out_bar_max', coalesce(jsonb_agg(g.p_out_bar_max order by g.b), '[]'::jsonb),
        'dp_bar_min', coalesce(jsonb_agg(g.dp_bar_min order by g.b), '[]'::jsonb),
        'dp_bar_max', coalesce(jsonb_agg(g.dp_bar_max order by g.b), '[]'::jsonb),
        'flow_lpm_min', coalesce(jsonb_agg(g.flow_lpm_min order by g.b), '[]'::jsonb),
        'flow_lpm_max', coalesce(jsonb_agg(g.flow_lpm_max order by g.b), '[]'::jsonb),
        'temp_in_c_min', coalesce(jsonb_agg(g.temp_in_c_min order by g.b), '[]'::jsonb),
        'temp_in_c_max', coalesce(jsonb_agg(g.temp_in_c_max order by g.b), '[]'::jsonb),
        'temp_tank_c_min', coalesce(jsonb_agg(g.temp_tank_c_min order by g.b), '[]'::jsonb),
        'temp_tank_c_max', coalesce(jsonb_agg(g.temp_tank_c_max order by g.b), '[]'::jsonb))
    into v_out
    from (
      select to_timestamp(floor(extract(epoch from ts) / v_bucket) * v_bucket) as b,
               round((sum(p_in_bar_sum) / nullif(sum(p_in_bar_n), 0))::numeric, 4)::real as p_in_bar, min(p_in_bar_min) as p_in_bar_min, max(p_in_bar_max) as p_in_bar_max,
               round((sum(p_out_bar_sum) / nullif(sum(p_out_bar_n), 0))::numeric, 4)::real as p_out_bar, min(p_out_bar_min) as p_out_bar_min, max(p_out_bar_max) as p_out_bar_max,
               round((sum(dp_bar_sum) / nullif(sum(dp_bar_n), 0))::numeric, 4)::real as dp_bar, min(dp_bar_min) as dp_bar_min, max(dp_bar_max) as dp_bar_max,
               round((sum(flow_lpm_sum) / nullif(sum(flow_lpm_n), 0))::numeric, 4)::real as flow_lpm, min(flow_lpm_min) as flow_lpm_min, max(flow_lpm_max) as flow_lpm_max,
               round((sum(total_l_sum) / nullif(sum(total_l_n), 0))::numeric, 4)::real as total_l, min(total_l_min) as total_l_min, max(total_l_max) as total_l_max,
               round((sum(temp_in_c_sum) / nullif(sum(temp_in_c_n), 0))::numeric, 4)::real as temp_in_c, min(temp_in_c_min) as temp_in_c_min, max(temp_in_c_max) as temp_in_c_max,
               round((sum(temp_tank_c_sum) / nullif(sum(temp_tank_c_n), 0))::numeric, 4)::real as temp_tank_c, min(temp_tank_c_min) as temp_tank_c_min, max(temp_tank_c_max) as temp_tank_c_max,
               round((sum(cond_us_sum) / nullif(sum(cond_us_n), 0))::numeric, 4)::real as cond_us, min(cond_us_min) as cond_us_min, max(cond_us_max) as cond_us_max
      from public.sample_buckets
      where device_id = v_device and test_id = p_test_id and (v_after is null or ts >= v_after)
      group by 1 order by 1 limit 5000) g;
  end if;
  if v_bucket = 1 then
    -- 한 구간에 한 건뿐이면 최소·최대가 평균과 같다. 보내지 않는다
    v_out := v_out - array['p_in_bar_min', 'p_in_bar_max', 'p_out_bar_min', 'p_out_bar_max', 'dp_bar_min', 'dp_bar_max', 'flow_lpm_min', 'flow_lpm_max', 'temp_in_c_min', 'temp_in_c_max', 'temp_tank_c_min', 'temp_tank_c_max'];
  end if;
  return v_out || jsonb_build_object(
    'schema', 2,
    'count', coalesce(v_test.sample_count, 0),
    'bucket_s', v_bucket,
    'resolution', case when v_raw then 'raw' else 'minute' end,
    'after', v_after,
    'thinned', v_test.thinned_at is not null,
    'dropped', v_test.dropped_at is not null);
end
$$;

-- 내려받기용 측정값. 한 번에 p_limit줄(최대 5000)씩, 마지막으로 받은 시각(last)을 p_after로 넘겨 이어 받는다.
--   p_raw = true 이고 원본이 남아 있으면 원본(1초 단위), 아니면 1분 묶음(평균·최소·최대).
-- 줄 = [시각(유닉스 초), …]; 열 이름은 columns.
create or replace function public.flowrig_export_samples(
  p_code text, p_test_id int, p_after double precision default null,
  p_limit int default 5000, p_raw boolean default false)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  v_device uuid := public.flowrig_device_by_code(p_code);
  v_limit int := least(greatest(coalesce(p_limit, 5000), 1), 5000);
  v_after timestamptz := to_timestamp(p_after);
  v_test public.tests;
  v_raw boolean;
  v_rows jsonb;
  v_n int;
  v_last timestamptz;
begin
  if v_device is null then
    return null;
  end if;
  select * into v_test from public.tests where device_id = v_device and test_id = p_test_id;
  v_raw := coalesce(p_raw, false) and coalesce(v_test.raw_count, 0) > 0
           and v_test.raw_count >= v_test.sample_count;
  if v_raw then
    select coalesce(jsonb_agg(jsonb_build_array(
             round(extract(epoch from s.ts)::numeric, 3), s.p_in_bar, s.p_out_bar, s.dp_bar, s.flow_lpm, s.total_l, s.temp_in_c, s.temp_tank_c, s.cond_us, s.status, s.elapsed_s) order by s.ts), '[]'::jsonb),
           count(*), max(s.ts)
    into v_rows, v_n, v_last
    from (select * from public.samples
          where device_id = v_device and test_id = p_test_id and (v_after is null or ts > v_after)
          order by ts limit v_limit) s;
  else
    select coalesce(jsonb_agg(jsonb_build_array(
             round(extract(epoch from k.ts)::numeric, 3), k.n,
          round((k.p_in_bar_sum / nullif(k.p_in_bar_n, 0))::numeric, 4)::real, k.p_in_bar_min, k.p_in_bar_max,
          round((k.p_out_bar_sum / nullif(k.p_out_bar_n, 0))::numeric, 4)::real, k.p_out_bar_min, k.p_out_bar_max,
          round((k.dp_bar_sum / nullif(k.dp_bar_n, 0))::numeric, 4)::real, k.dp_bar_min, k.dp_bar_max,
          round((k.flow_lpm_sum / nullif(k.flow_lpm_n, 0))::numeric, 4)::real, k.flow_lpm_min, k.flow_lpm_max,
          round((k.total_l_sum / nullif(k.total_l_n, 0))::numeric, 4)::real, k.total_l_min, k.total_l_max,
          round((k.temp_in_c_sum / nullif(k.temp_in_c_n, 0))::numeric, 4)::real, k.temp_in_c_min, k.temp_in_c_max,
          round((k.temp_tank_c_sum / nullif(k.temp_tank_c_n, 0))::numeric, 4)::real, k.temp_tank_c_min, k.temp_tank_c_max,
          round((k.cond_us_sum / nullif(k.cond_us_n, 0))::numeric, 4)::real, k.cond_us_min, k.cond_us_max,
             k.status) order by k.ts), '[]'::jsonb),
           count(*), max(k.ts)
    into v_rows, v_n, v_last
    from (select * from public.sample_buckets
          where device_id = v_device and test_id = p_test_id and (v_after is null or ts > v_after)
          order by ts limit v_limit) k;
  end if;
  return jsonb_build_object(
    'resolution', case when v_raw then 'raw' else 'minute' end,
    'columns', case when v_raw
      then jsonb_build_array('ts', 'p_in_bar', 'p_out_bar', 'dp_bar', 'flow_lpm', 'total_l', 'temp_in_c', 'temp_tank_c', 'cond_us', 'status', 'elapsed_s')
      else jsonb_build_array('ts', 'n', 'p_in_bar', 'p_in_bar_min', 'p_in_bar_max', 'p_out_bar', 'p_out_bar_min', 'p_out_bar_max', 'dp_bar', 'dp_bar_min', 'dp_bar_max', 'flow_lpm', 'flow_lpm_min', 'flow_lpm_max', 'total_l', 'total_l_min', 'total_l_max', 'temp_in_c', 'temp_in_c_min', 'temp_in_c_max', 'temp_tank_c', 'temp_tank_c_min', 'temp_tank_c_max', 'cond_us', 'cond_us_min', 'cond_us_max', 'status') end,
    'rows', v_rows,
    'more', v_n = v_limit,
    'last', round(extract(epoch from v_last)::numeric, 6),
    'started_at', v_test.started_at);
end
$$;

-- ----- 관리자용 (SQL 편집기에서만 부른다. 장치와 웹 화면에는 권한이 없다) -----

-- 등록된 장치 목록:  select * from public.flowrig_admin_devices();
create or replace function public.flowrig_admin_devices()
returns table (code text, name text, state text, created_at timestamptz, last_seen_at timestamptz,
               tests bigint, samples bigint, raw_samples bigint)
language sql stable set search_path = '' as $$
  select d.code, d.name,
         case when d.retired_at is not null then '물러남'
              when d.last_seen_at > now() - interval '2 minutes' then '연결됨' else '꺼짐' end,
         d.created_at, d.last_seen_at,
         (select count(*) from public.tests t where t.device_id = d.id),
         (select coalesce(sum(t.sample_count), 0)::bigint from public.tests t where t.device_id = d.id),
         (select coalesce(sum(t.raw_count), 0)::bigint from public.tests t where t.device_id = d.id)
  from public.devices d order by d.created_at
$$;

-- 장치를 물린다(SD카드를 새로 구웠거나 장치를 바꿨을 때, 비밀값이 새어 나갔을 때):
--   select public.flowrig_admin_retire('ABCD-2345');
-- 그 장치의 비밀값은 더 못 쓰게 되고 등록 자리가 하나 빈다. 지금까지의 기록은 지워지지 않고
-- 옛 코드로 계속 볼 수 있다. 새 장치(또는 같은 장치)는 다음 올리기 때 스스로 새로 등록해 새 코드를 받는다.
create or replace function public.flowrig_admin_retire(p_code text)
returns text language plpgsql set search_path = '' as $$
declare
  v_id uuid := public.flowrig_device_by_code(p_code);
begin
  update public.devices set secret_hash = null, retired_at = now()
  where id = v_id and retired_at is null;
  if not found then
    raise exception '그 코드의 장치가 없거나 이미 물러났습니다';
  end if;
  return '장치를 물렸습니다. 등록 자리가 하나 비었고, 옛 기록은 같은 코드로 계속 볼 수 있습니다.';
end
$$;

-- 장치와 그 장치가 올린 기록을 모두 지운다(되돌릴 수 없다. 장치 안의 기록은 그대로다):
--   select public.flowrig_admin_delete('ABCD-2345');
create or replace function public.flowrig_admin_delete(p_code text)
returns text language plpgsql set search_path = '' as $$
declare
  v_id uuid := public.flowrig_device_by_code(p_code);
begin
  delete from public.devices where id = v_id;
  if not found then
    raise exception '그 코드의 장치가 없습니다';
  end if;
  return '장치와 그 기록을 모두 지웠습니다.';
end
$$;

-- 용량:  select * from public.flowrig_admin_usage();
create or replace function public.flowrig_admin_usage()
returns table (item text, mb numeric)
language sql stable set search_path = '' as $$
  select '전체 DB', round(pg_catalog.pg_database_size(pg_catalog.current_database()) / 1048576.0, 1)
  union all select '측정값 원본(samples)', round(pg_catalog.pg_total_relation_size('public.samples') / 1048576.0, 1)
  union all select '1분 묶음(sample_buckets)', round(pg_catalog.pg_total_relation_size('public.sample_buckets') / 1048576.0, 1)
  union all select '한도(quota_mb)', (select quota_mb::numeric from public.flowrig_settings)
$$;

-- 권한: 새로 만든 함수는 누구나 부를 수 있는 것이 기본이므로 모두 걷고, 필요한 것만 준다
revoke all on function public.flowrig_secret_hash(text) from public, anon, authenticated;
revoke all on function public.flowrig_new_code() from public, anon, authenticated;
revoke all on function public.flowrig_device_by_code(text) from public, anon, authenticated;
revoke all on function public.flowrig_usage() from public, anon, authenticated;
revoke all on function public.flowrig_retention(uuid) from public, anon, authenticated;
revoke all on function public.flowrig_nice_bucket(double precision) from public, anon, authenticated;
revoke all on function public.flowrig_admin_devices() from public, anon, authenticated;
revoke all on function public.flowrig_admin_retire(text) from public, anon, authenticated;
revoke all on function public.flowrig_admin_delete(text) from public, anon, authenticated;
revoke all on function public.flowrig_admin_usage() from public, anon, authenticated;
revoke all on function public.flowrig_register(text, text) from public;
revoke all on function public.flowrig_rotate_code(text) from public;
revoke all on function public.flowrig_renew(text, text) from public;
revoke all on function public.flowrig_push(text, jsonb) from public;
revoke all on function public.flowrig_view(text, bigint, int) from public;
revoke all on function public.flowrig_view_alarms(text, int, int) from public;
revoke all on function public.flowrig_view_samples(text, int, int, timestamptz, int) from public;
revoke all on function public.flowrig_export_samples(text, int, double precision, int, boolean) from public;
grant execute on function public.flowrig_register(text, text) to anon, authenticated;
grant execute on function public.flowrig_rotate_code(text) to anon, authenticated;
grant execute on function public.flowrig_renew(text, text) to anon, authenticated;
grant execute on function public.flowrig_push(text, jsonb) to anon, authenticated;
grant execute on function public.flowrig_view(text, bigint, int) to anon, authenticated;
grant execute on function public.flowrig_view_alarms(text, int, int) to anon, authenticated;
grant execute on function public.flowrig_view_samples(text, int, int, timestamptz, int) to anon, authenticated;
grant execute on function public.flowrig_export_samples(text, int, double precision, int, boolean) to anon, authenticated;
