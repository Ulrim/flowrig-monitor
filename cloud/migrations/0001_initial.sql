-- 0001: 처음 배포한 판(참고용). 새로 설치할 때는 cloud/schema.sql 을 쓴다.
-- flowrig 외부 저장소 (Supabase / PostgreSQL)
--
-- 장치와 웹 화면은 표를 직접 만지지 못한다(RLS 켬, 정책 없음). 아래 함수로만 드나든다.
--   장치 → flowrig_register(비밀값, 이름): 등록하고 연결 코드를 받는다
--          flowrig_push(비밀값, 자료): 현재값·시험·측정값·경보를 올린다
--   웹   → flowrig_view(코드): 현재값과 시험 목록 (읽기 전용)
--          flowrig_view_samples(코드, 시험번호): 시험의 측정값 (점이 많으면 추림)
-- 비밀값은 장치만 알고(쓰기), 연결 코드는 사람이 웹에 넣는다(읽기).
-- 주소와 공개용 키는 저장소에 공개되어 있으므로, 등록할 수 있는 장치 수를 flowrig_settings.max_devices로 막는다.
--   장치를 더 달 때:  update public.flowrig_settings set max_devices = 2;

create table if not exists public.devices (
  id uuid primary key default gen_random_uuid(),
  code text not null unique,
  secret_hash text not null unique,
  name text not null default '',
  created_at timestamptz not null default now(),
  last_seen_at timestamptz,
  latest jsonb
);

create table if not exists public.flowrig_settings (
  id boolean primary key default true check (id),
  max_devices int not null default 1
);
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

create table if not exists public.samples (
  device_id uuid not null references public.devices(id) on delete cascade,
  ts timestamptz not null,
  test_id integer not null,
  p_in_bar real, p_out_bar real, dp_bar real,
  flow_lpm real, total_l real,
  temp_in_c real, temp_tank_c real,
  cond_us real,
  status integer not null default 0,
  primary key (device_id, ts)
);
create index if not exists samples_test_idx on public.samples (device_id, test_id, ts);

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

alter table public.devices enable row level security;
alter table public.tests enable row level security;
alter table public.samples enable row level security;
alter table public.alarms enable row level security;
revoke all on public.devices, public.tests, public.samples, public.alarms from anon, authenticated;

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
  -- 새 장치는 정해 둔 대수까지만 받는다
  if (select count(*) from public.devices)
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

create or replace function public.flowrig_push(p_secret text, p_payload jsonb)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_device uuid;
  v_tests int := 0;
  v_samples int := 0;
  v_alarms int := 0;
begin
  select id into v_device from public.devices
  where secret_hash = public.flowrig_secret_hash(p_secret);
  if v_device is null then
    raise exception 'unknown device' using errcode = '28000';
  end if;
  if jsonb_array_length(coalesce(p_payload->'samples', '[]'::jsonb)) > 2000 then
    raise exception 'too many samples' using errcode = '22023';
  end if;

  update public.devices
  set last_seen_at = now(),
      latest = coalesce(p_payload->'latest', latest),
      name = coalesce(nullif(left(p_payload->>'name', 80), ''), name)
  where id = v_device;

  insert into public.tests as t
    (device_id, test_id, name, condition, note, started_at, ended_at, status, summary)
  select v_device, r.id, r.name, r.condition, r.note, r.started_at, r.ended_at, r.status, r.summary
  from jsonb_to_recordset(coalesce(p_payload->'tests', '[]'::jsonb)) as r(
    id int, name text, condition text, note text,
    started_at timestamptz, ended_at timestamptz, status text, summary jsonb)
  on conflict (device_id, test_id) do update set
    name = excluded.name, condition = excluded.condition, note = excluded.note,
    started_at = excluded.started_at, ended_at = excluded.ended_at,
    status = excluded.status, summary = excluded.summary;
  get diagnostics v_tests = row_count;

  insert into public.samples
    (device_id, ts, test_id, p_in_bar, p_out_bar, dp_bar, flow_lpm, total_l,
     temp_in_c, temp_tank_c, cond_us, status)
  select v_device, r.ts, r.test_id, r.p_in_bar, r.p_out_bar, r.dp_bar, r.flow_lpm, r.total_l,
         r.temp_in_c, r.temp_tank_c, r.cond_us, coalesce(r.status, 0)
  from jsonb_to_recordset(coalesce(p_payload->'samples', '[]'::jsonb)) as r(
    ts timestamptz, test_id int, p_in_bar real, p_out_bar real, dp_bar real,
    flow_lpm real, total_l real, temp_in_c real, temp_tank_c real, cond_us real, status int)
  on conflict (device_id, ts) do nothing;
  get diagnostics v_samples = row_count;

  insert into public.alarms as a
    (device_id, alarm_id, test_id, code, message, value, threshold, raised_at, cleared_at)
  select v_device, r.id, r.test_id, r.code, r.message, r.value, r.threshold, r.raised_at, r.cleared_at
  from jsonb_to_recordset(coalesce(p_payload->'alarms', '[]'::jsonb)) as r(
    id int, test_id int, code text, message text, value real, threshold real,
    raised_at timestamptz, cleared_at timestamptz)
  on conflict (device_id, alarm_id) do update set
    cleared_at = excluded.cleared_at, test_id = excluded.test_id;
  get diagnostics v_alarms = row_count;

  return jsonb_build_object('tests', v_tests, 'samples', v_samples, 'alarms', v_alarms);
end
$$;

create or replace function public.flowrig_device_by_code(p_code text) returns uuid
language sql stable security definer set search_path = '' as $$
  select id from public.devices
  where code = upper(regexp_replace(coalesce(p_code, ''), '[^A-Za-z0-9]', '', 'g'))
$$;

create or replace function public.flowrig_view(p_code text)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  v_device uuid := public.flowrig_device_by_code(p_code);
begin
  if v_device is null then
    return null;
  end if;
  return (
    select jsonb_build_object(
      'name', d.name,
      'server_time', now(),
      'last_seen_at', d.last_seen_at,
      'latest', d.latest,
      'tests', coalesce((
        select jsonb_agg(to_jsonb(t) - 'device_id' order by t.test_id desc)
        from (select * from public.tests where device_id = v_device
              order by test_id desc limit 200) t), '[]'::jsonb),
      'alarms', coalesce((
        select jsonb_agg(to_jsonb(a) - 'device_id' order by a.alarm_id desc)
        from (select * from public.alarms where device_id = v_device
              order by alarm_id desc limit 100) a), '[]'::jsonb))
    from public.devices d where d.id = v_device);
end
$$;

create or replace function public.flowrig_view_samples(
  p_code text, p_test_id int, p_max_points int default 1500)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  v_device uuid := public.flowrig_device_by_code(p_code);
  v_max int := least(greatest(coalesce(p_max_points, 1500), 10), 5000);
begin
  if v_device is null then
    return null;
  end if;
  return (
    with s as (
      select *, row_number() over (order by ts) as rn, count(*) over () as n
      from public.samples where device_id = v_device and test_id = p_test_id
    ), k as (
      select * from s where (rn - 1) % greatest(1, ceil(n::numeric / v_max)::int) = 0 or rn = n
    )
    select jsonb_build_object(
      'count', coalesce(max(n), 0),
      'ts', coalesce(jsonb_agg(ts order by ts), '[]'::jsonb),
      'p_in_bar', coalesce(jsonb_agg(p_in_bar order by ts), '[]'::jsonb),
      'p_out_bar', coalesce(jsonb_agg(p_out_bar order by ts), '[]'::jsonb),
      'dp_bar', coalesce(jsonb_agg(dp_bar order by ts), '[]'::jsonb),
      'flow_lpm', coalesce(jsonb_agg(flow_lpm order by ts), '[]'::jsonb),
      'total_l', coalesce(jsonb_agg(total_l order by ts), '[]'::jsonb),
      'temp_in_c', coalesce(jsonb_agg(temp_in_c order by ts), '[]'::jsonb),
      'temp_tank_c', coalesce(jsonb_agg(temp_tank_c order by ts), '[]'::jsonb),
      'cond_us', coalesce(jsonb_agg(cond_us order by ts), '[]'::jsonb))
    from k);
end
$$;

revoke all on function public.flowrig_secret_hash(text) from public, anon, authenticated;
revoke all on function public.flowrig_new_code() from public, anon, authenticated;
revoke all on function public.flowrig_device_by_code(text) from public, anon, authenticated;
revoke all on function public.flowrig_register(text, text) from public;
revoke all on function public.flowrig_push(text, jsonb) from public;
revoke all on function public.flowrig_view(text) from public;
revoke all on function public.flowrig_view_samples(text, int, int) from public;
grant execute on function public.flowrig_register(text, text) to anon, authenticated;
grant execute on function public.flowrig_push(text, jsonb) to anon, authenticated;
grant execute on function public.flowrig_view(text) to anon, authenticated;
grant execute on function public.flowrig_view_samples(text, int, int) to anon, authenticated;
