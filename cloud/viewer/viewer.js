// 외부에서 보는 화면 (읽기 전용). 연결 코드로 그 장치가 올린 값만 읽는다.
//
// 화면이 가질 수 있는 상태
//   코드 입력      : 연결 코드를 넣는 첫 화면
//   미리보기       : 저장소에 닿지 않고 예시 값으로 화면을 보여 준다 (?demo=1, ?demo=offline)
//   연결됨         : 장치가 값을 올리고 있다
//   장치 꺼짐      : 장치가 한동안 값을 올리지 않았다. 마지막 값을 흐리게 남기고 그렇다고 알린다
//   저장소 연결 끊김: 이 기기가 저장소에 닿지 못한다. 보이는 값이 몇 초 전 것인지 알린다
//
// 전송량을 아끼는 규칙
//   - 현재값은 5초마다 가볍게 읽는다(시험·경보 목록은 바뀐 때만 온다).
//   - 그래프는 처음 한 번 전체를 받고, 진행 중인 시험은 마지막 구간 이후만 이어 받는다.
//   - 화면이 가려져 있으면 읽지 않는다. 장치가 꺼져 있거나 실패가 이어지면 간격을 늘린다.
//
// 저장소가 옛 판이어도(새 함수가 없어도) 옛 방식으로 읽어 화면이 뜬다.
(function () {
  "use strict";

  const cfg = window.FLOWRIG_CLOUD || {};
  const $ = (id) => document.getElementById(id);

  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "onclick") node.onclick = v;
      else if (k === "class") node.className = v;
      else if (k === "color") node.style.background = v; // 인라인 style 속성은 쓰지 않는다(CSP)
      else node.setAttribute(k, v);
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return node;
  }

  // ---------- 단위·표기 ----------
  const BAR = { "kgf/cm2": 1 / 0.980665, bar: 1, kPa: 100 };
  const UNIT_TEXT = { "kgf/cm2": "kgf/cm²" };
  let deviceUnit = "bar"; // 장치 설정의 단위
  let userUnit = null; // 이 화면에서 사람이 고른 단위(고른 적이 있을 때만)
  const punit = () => userUnit || deviceUnit;
  const pdigits = () => (punit() === "kPa" ? 1 : 3);
  const Q = {
    p_in_bar: { name: "전단 압력", short: "전단", p: true },
    p_out_bar: { name: "후단 압력", short: "후단", p: true },
    dp_bar: { name: "차압", short: "차압", p: true },
    flow_lpm: { name: "유량", short: "유량", unit: "L/min", d: 2 },
    total_l: { name: "적산 유량", short: "적산", unit: "L", d: 1 },
    temp_in_c: { name: "수온 (필터 입구)", short: "필터 입구", unit: "℃", d: 1 },
    temp_tank_c: { name: "수온 (저수조)", short: "저수조", unit: "℃", d: 1 },
    cond_us: { name: "전도도", short: "전도도", unit: "µS/cm", d: 0 },
  };
  const KEYS = Object.keys(Q);
  const fmt = (v, d) => (v === null || v === undefined || Number.isNaN(Number(v)) ? "--" : Number(v).toFixed(d));
  const unitOf = (k) => (Q[k].p ? UNIT_TEXT[punit()] || punit() : Q[k].unit);
  const conv = (k, v) => (v === null || v === undefined ? null : Q[k].p ? v * BAR[punit()] : v);
  const digits = (k) => (Q[k].p ? pdigits() : Q[k].d);
  const qtext = (k, v) => fmt(conv(k, v), digits(k));
  const p2 = (n) => String(n).padStart(2, "0");

  // 날짜·시각. 올해가 아니면 연도를 붙인다. 시각은 이 기기(브라우저)의 시간대 기준이다
  function when(iso, withSeconds) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "--";
    const year = d.getFullYear() === new Date().getFullYear() ? "" : `${d.getFullYear()}/`;
    const sec = withSeconds ? `:${p2(d.getSeconds())}` : "";
    return `${year}${d.getMonth() + 1}/${d.getDate()} ${p2(d.getHours())}:${p2(d.getMinutes())}${sec}`;
  }
  const clock = (ms) => { const d = new Date(ms); return `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`; };
  function hms(s) {
    if (s === null || s === undefined) return "--";
    s = Math.max(0, Math.round(s));
    return `${p2(Math.floor(s / 3600))}:${p2(Math.floor((s % 3600) / 60))}:${p2(s % 60)}`;
  }
  // 지난 시간을 말로: 45초, 12분, 3시간 20분, 2일
  function ago(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 90) return `${s}초`;
    if (s < 5400) return `${Math.round(s / 60)}분`;
    if (s < 172800) { const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return m ? `${h}시간 ${m}분` : `${h}시간`; }
    return `${Math.round(s / 86400)}일`;
  }
  function zoneText() {
    const off = -new Date().getTimezoneOffset();
    const sign = off < 0 ? "-" : "+";
    const h = Math.floor(Math.abs(off) / 60), m = Math.abs(off) % 60;
    let name = "";
    try { name = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { /* 없어도 된다 */ }
    const utc = `UTC${sign}${h}${m ? ":" + p2(m) : ""}`;
    return name ? `${name === "Asia/Seoul" ? "한국 표준시" : name}, ${utc}` : utc;
  }

  // 그래프 한 점이 맡는 시간(초). 저장소의 flowrig_nice_bucket 과 같다
  const LADDER = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400];
  const niceBucket = (seconds) => LADDER.find((v) => v >= seconds) || 86400;
  function bucketText(s) {
    if (s < 60) return `${s}초`;
    if (s < 3600) return `${s / 60}분`;
    return `${s / 3600}시간`;
  }

  // ---------- 미리보기: 저장소에 닿지 않고 예시 값으로 화면을 채운다 ----------
  let demo = null; // null | "live" | "offline"
  const DEMO_START = Date.now();
  const wob = (t, period, amp) => Math.sin((t / period) * 2 * Math.PI) * amp;
  // 시험 시작 뒤 sec초의 예시 값: 필터가 막히며 차압이 서서히 오르고 수온이 조금씩 오른다.
  // 15분쯤에 차압이 몇 초 튄다(그래프의 최소~최대 띠와 경보 표시를 보여 주려는 것)
  function demoPoint(sec, total) {
    const spike = sec >= 900 && sec < 904 ? 0.9 : 0;
    const dp = 0.2 + 0.25 * (sec / total) + wob(sec, 37, 0.004) + spike;
    const pin = 2.5 + wob(sec, 53, 0.01);
    const flow = 8.0 - 0.6 * (sec / total) + wob(sec, 29, 0.05) - spike * 2;
    return {
      p_in_bar: pin, p_out_bar: pin - dp, dp_bar: dp, flow_lpm: flow, total_l: (7.9 * sec) / 60,
      temp_in_c: 22 + 3 * (sec / total) + wob(sec, 61, 0.05), temp_tank_c: 22.4 + 3 * (sec / total), cond_us: null,
    };
  }
  function demoStats(total, key) {
    let sum = 0, min = Infinity, max = -Infinity;
    for (let s = 0; s < total; s++) { const v = demoPoint(s, total)[key]; sum += v; min = Math.min(min, v); max = Math.max(max, v); }
    return { avg: sum / total, min, max };
  }
  const DEMO_TESTS = [
    { test_id: 3, name: "필터 C-3", condition: "유량 8 L/min", note: null, total: 7200, ago: null },
    { test_id: 2, name: "필터 B-1", condition: "유량 8 L/min", note: "재시험", total: 5400, ago: 26 * 3600 },
    { test_id: 1, name: "필터 A-1", condition: "유량 8 L/min", note: null, total: 3600, ago: 380 * 86400 },
  ];
  const DEMO_OFF_S = 12 * 60; // '장치 꺼짐' 미리보기: 12분 전에 멈췄다
  function demoClock() {
    const now = Date.now();
    const lastSeen = demo === "offline" ? DEMO_START - DEMO_OFF_S * 1000 : now - 2000;
    const elapsed = demo === "offline" ? 1500 : 1500 + (now - DEMO_START) / 1000; // 진행 중인 3번 시험의 경과
    const start3 = demo === "offline" ? lastSeen - 1500 * 1000 : now - elapsed * 1000;
    return { now, lastSeen, elapsed, start3 };
  }
  function demoRange(t) {
    const c = demoClock();
    const upto = Math.floor(t.ago === null ? c.elapsed : t.total);
    const startMs = t.ago === null ? c.start3 : c.now - t.ago * 1000;
    return { upto, startMs: Math.floor(startMs / 1000) * 1000 };
  }
  function demoAlarms() {
    const iso = (ms) => new Date(ms).toISOString();
    const out = [];
    for (const t of DEMO_TESTS) {
      const { upto, startMs } = demoRange(t);
      if (upto < 905) continue;
      out.push({ alarm_id: t.test_id, test_id: t.test_id, code: "DP_HIGH", message: "차압이 높습니다", value: 1.21, threshold: 1.0, raised_at: iso(startMs + 901000), cleared_at: iso(startMs + 912000) });
    }
    return out.sort((a, b) => b.alarm_id - a.alarm_id);
  }
  function demoRpc(name, args) {
    const c = demoClock();
    const iso = (ms) => new Date(ms).toISOString();
    if (name === "flowrig_view") {
      const online = demo !== "offline";
      const live = demoPoint(c.elapsed, DEMO_TESTS[0].total);
      const out = {
        schema: 2, name: "예시 장치", server_time: iso(c.now), last_seen_at: iso(c.lastSeen), online, retired: false, rev: 1,
        usage: { pct: 12, db_mb: 60, quota_mb: 500 },
        latest: { mode: "real", pressure_unit: "kgf/cm2", alarms: [], channels: { PT1: {}, PT2: {}, FT1: {} }, test: { id: 3, name: DEMO_TESTS[0].name, elapsed_s: c.elapsed }, values: live },
      };
      if (args.p_known_rev === 1) return out;
      out.tests = DEMO_TESTS.map((t) => {
        const { upto, startMs } = demoRange(t);
        const base = { test_id: t.test_id, name: t.name, condition: t.condition, note: t.note, started_at: iso(startMs), sample_count: upto, raw_count: upto, thinned_at: null, dropped_at: null };
        if (t.ago === null) return { ...base, status: "running", stale: !online, ended_at: null, summary: null };
        const summary = { duration_s: t.total, total_l: (7.9 * t.total) / 60, samples: t.total };
        for (const k of ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c"]) summary[k] = demoStats(t.total, k);
        return { ...base, status: "done", stale: false, ended_at: iso(startMs + t.total * 1000), summary };
      });
      out.tests_total = out.tests.length;
      out.alarms = demoAlarms();
      return out;
    }
    const t = DEMO_TESTS.find((x) => x.test_id === args.p_test_id);
    if (!t) return name === "flowrig_view_alarms" ? [] : null;
    const { upto, startMs } = demoRange(t);
    if (name === "flowrig_view_alarms") return demoAlarms().filter((a) => a.test_id === t.test_id).reverse();
    if (name === "flowrig_export_samples") {
      const step = args.p_raw ? 1 : 60;
      const first = args.p_after === null || args.p_after === undefined ? 0 : Math.floor((args.p_after * 1000 - startMs) / 1000 / step) * step + step;
      const rows = [];
      for (let s = first; s < upto && rows.length < args.p_limit; s += step) {
        const ts = (startMs + s * 1000) / 1000;
        if (args.p_raw) { const p = demoPoint(s, t.total); rows.push([ts, ...KEYS.map((k) => p[k]), 0, s]); continue; }
        const row = [ts, Math.min(60, upto - s)];
        for (const k of KEYS) {
          let sum = 0, min = Infinity, max = -Infinity, n = 0;
          for (let i = s; i < Math.min(s + 60, upto); i++) { const v = demoPoint(i, t.total)[k]; if (v === null) continue; sum += v; min = Math.min(min, v); max = Math.max(max, v); n++; }
          row.push(n ? sum / n : null, n ? min : null, n ? max : null);
        }
        rows.push([...row, 0]);
      }
      const columns = args.p_raw ? ["ts", ...KEYS, "status", "elapsed_s"] : ["ts", "n", ...KEYS.flatMap((k) => [k, k + "_min", k + "_max"]), "status"];
      return { resolution: args.p_raw ? "raw" : "minute", columns, rows, more: rows.length === args.p_limit, last: rows.length ? rows[rows.length - 1][0] : null, started_at: iso(startMs) };
    }
    // flowrig_view_samples
    const bucket = args.p_bucket_s || niceBucket(upto / (args.p_max_points || 800));
    const out = { schema: 2, count: upto, bucket_s: bucket, resolution: bucket < 60 ? "raw" : "minute", after: args.p_after || null, thinned: false, dropped: false, ts: [] };
    for (const k of KEYS) { out[k] = []; if (bucket > 1 && k !== "total_l" && k !== "cond_us") { out[k + "_min"] = []; out[k + "_max"] = []; } }
    // 구간은 저장소처럼 벽시계 기준으로 자른다(이어 받을 때 같은 구간이 나오도록)
    const startS = startMs / 1000;
    const firstBucket = args.p_after ? Date.parse(args.p_after) / 1000 : Math.floor(startS / bucket) * bucket;
    for (let b = firstBucket; b < startS + upto; b += bucket) {
      const acc = {};
      for (let s = Math.max(0, b - startS); s < Math.min(upto, b - startS + bucket); s++) {
        const p = demoPoint(s, t.total);
        for (const k of KEYS) {
          if (p[k] === null) continue;
          const a = acc[k] || (acc[k] = { sum: 0, n: 0, min: Infinity, max: -Infinity });
          a.sum += p[k]; a.n++; a.min = Math.min(a.min, p[k]); a.max = Math.max(a.max, p[k]);
        }
      }
      out.ts.push(iso(b * 1000));
      for (const k of KEYS) {
        const a = acc[k];
        out[k].push(a ? a.sum / a.n : null);
        if (out[k + "_min"]) { out[k + "_min"].push(a ? a.min : null); out[k + "_max"].push(a ? a.max : null); }
      }
    }
    return out;
  }

  // ---------- 저장소 호출 ----------
  // 실패는 종류를 갈라 사람이 읽는 글로 바꾼다. kind: network | timeout | auth | missing | paused | rejected
  class RpcError extends Error {
    constructor(kind, message) { super(message); this.kind = kind; }
  }
  const RPC_TEXT = {
    network: "저장소에 연결하지 못했습니다. 이 기기의 인터넷 연결을 확인하세요.",
    timeout: "저장소의 응답이 늦습니다. 잠시 뒤 다시 시도합니다.",
    auth: "이 화면의 저장소 열쇠가 맞지 않습니다. 관리자에게 알려 주세요.",
    missing: "저장소가 이 화면보다 옛 판입니다. 관리자에게 알려 주세요.",
    paused: "저장소가 쉬고 있거나 점검 중입니다. 잠시 뒤 다시 시도합니다.",
  };
  const RPC_TIMEOUT_MS = 15000;
  async function rpc(name, args) {
    if (demo) return demoRpc(name, args);
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), RPC_TIMEOUT_MS);
    let res;
    try {
      res = await fetch(`${cfg.url.replace(/\/$/, "")}/rest/v1/rpc/${name}`, {
        method: "POST", headers: { apikey: cfg.key, "Content-Type": "application/json" },
        body: JSON.stringify(args), signal: ctl.signal, cache: "no-store",
      });
    } catch (e) {
      const kind = ctl.signal.aborted ? "timeout" : "network";
      throw new RpcError(kind, RPC_TEXT[kind]);
    } finally { clearTimeout(timer); }
    if (res.ok) {
      try { return await res.json(); } catch (e) { throw new RpcError("paused", RPC_TEXT.paused); }
    }
    const s = res.status;
    if (s === 404) throw new RpcError("missing", RPC_TEXT.missing);
    if (s === 401 || s === 403) throw new RpcError("auth", RPC_TEXT.auth);
    if (s === 408 || s === 504) throw new RpcError("timeout", RPC_TEXT.timeout);
    if (s === 429 || s >= 500) throw new RpcError("paused", RPC_TEXT.paused);
    throw new RpcError("rejected", `저장소가 요청을 받지 않았습니다 (오류 번호 ${s}). 관리자에게 알려 주세요.`);
  }

  // ---------- 상태 ----------
  const POLL_MS = 5000; // 장치가 올리는 간격과 같다
  const LEGACY_POLL_MS = 10000; // 옛 판 저장소는 매번 목록까지 주므로 덜 자주 읽는다
  const OFFLINE_STEPS_MS = [10000, 20000, 30000, 60000]; // 장치가 꺼져 있으면 점점 천천히
  const FAIL_STEPS_MS = [5000, 10000, 20000, 40000, 60000]; // 저장소에 닿지 못하면 점점 천천히
  const FULL_RELOAD_MS = 5 * 60 * 1000; // 그래프 전체를 다시 받는 간격(진행 중인 시험)
  const LEGACY_CHART_MS = 60 * 1000;
  const TESTS_PAGE = 30;

  let code = null;
  let view = null; // 마지막으로 받은 화면 자료(시험·경보 목록은 바뀐 때만 갈아 끼운다)
  let legacy = false; // 저장소가 옛 판이다(가벼운 조회·이어 받기·내려받기 함수가 없다)
  let testsLimit = TESTS_PAGE;
  let lastOkAt = 0; // 저장소에서 마지막으로 값을 받은 때(이 기기의 시계)
  let failures = 0; // 잇달아 실패한 횟수
  let failText = "";
  let offlineStreak = 0;
  let pollTimer = null;
  let polling = false;
  let session = 0; // 코드를 바꾸면 올라간다(늦게 온 옛 응답을 버린다)

  let selected = null;
  let kind = "pressure";
  let series = null; // 선택한 시험의 그래프 자료
  let seriesAt = 0;
  let testAlarms = null;
  let alarmsRev = null;
  let plot = null;
  let plotKey = "";
  let csvJob = null;
  let pinTs = null; // 손가락으로 짚은 때(초). 손을 떼도 그 자리의 값을 계속 보여 준다

  const normalize = (s) => (s || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  const pretty = (c) => (c && c.length === 8 ? `${c.slice(0, 4)}-${c.slice(4)}` : c || "");
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* 저장하지 못해도 된다 */ } },
    del(k) { try { localStorage.removeItem(k); } catch (e) { /* 없음 */ } },
  };

  // ---------- 코드 입력 화면 ----------
  function showEnter(message) {
    session++;
    clearTimeout(pollTimer);
    stopCsv();
    $("boot").hidden = true;
    $("main").hidden = true;
    $("enter").hidden = false;
    $("enter-error").hidden = !message;
    $("enter-error").textContent = message || "";
    $("code-input").value = code ? pretty(code) : "";
    $("code-go").disabled = false;
    $("forget-row").hidden = !store.get("flowrig_code");
    $("code-input").focus();
  }

  function enterMain() {
    $("boot").hidden = true;
    $("enter").hidden = true;
    $("main").hidden = false;
    $("demo-bar").hidden = !demo;
    $("change").textContent = demo ? "코드 넣기" : "코드 바꾸기";
    selected = null; series = null; testAlarms = null; view = null;
    failures = 0; offlineStreak = 0; testsLimit = TESTS_PAGE;
    $("detail").hidden = true;
  }

  function openDemo(mode) {
    session++;
    demo = mode === "offline" ? "offline" : "live";
    code = ""; legacy = false;
    history.replaceState(null, "", `?demo=${demo === "offline" ? "offline" : "1"}`);
    enterMain();
    applyView(demoRpc("flowrig_view", {}));
    schedule(POLL_MS);
  }

  async function open(newCode) {
    demo = null;
    code = normalize(newCode);
    if (code.length !== 8) return showEnter("연결 코드는 8자입니다. 장치 화면에 나온 코드를 그대로 넣으세요.");
    if (!cfg.url || !cfg.key) return showEnter("이 화면에 저장소 주소가 설정되지 않았습니다. 관리자에게 알려 주세요.");
    const mine = ++session;
    $("code-go").disabled = true;
    let data;
    try { data = await fetchView(true); } catch (e) { if (mine === session) showEnter(e.message); return; }
    if (mine !== session) return;
    if (!data) return showEnter("그 코드의 장치를 찾지 못했습니다. 코드를 다시 확인하세요. 장치에서 코드를 새로 받았다면 새 코드를 넣어야 합니다.");
    store.set("flowrig_code", code);
    history.replaceState(null, "", `?code=${pretty(code)}`);
    enterMain();
    applyView(data);
    schedule(nextDelay());
  }

  // ---------- 주기적으로 읽기 ----------
  async function fetchView(full) {
    if (!legacy) {
      try {
        return await rpc("flowrig_view", { p_code: code, p_known_rev: full || !view ? null : view.rev, p_tests_limit: testsLimit });
      } catch (e) {
        if (e.kind !== "missing") throw e;
        legacy = true; // 옛 판 저장소: 인자 하나짜리 함수로 읽는다
      }
    }
    return rpc("flowrig_view", { p_code: code });
  }

  function nextDelay() {
    if (failures) return FAIL_STEPS_MS[Math.min(failures, FAIL_STEPS_MS.length) - 1];
    if (view && !isOnline()) return OFFLINE_STEPS_MS[Math.min(offlineStreak, OFFLINE_STEPS_MS.length) - 1];
    return legacy ? LEGACY_POLL_MS : POLL_MS;
  }

  function schedule(ms) {
    clearTimeout(pollTimer);
    if (document.hidden) return; // 가려진 화면은 읽지 않는다. 다시 보이면 바로 읽는다
    pollTimer = setTimeout(poll, ms);
  }

  async function poll(full) {
    if (polling || $("main").hidden) return;
    polling = true;
    const mine = session;
    try {
      const data = await fetchView(full === true);
      if (mine !== session) return;
      if (!data) {
        // 장치가 저장소에서 지워졌거나 코드가 바뀌었다
        store.del("flowrig_code");
        history.replaceState(null, "", location.pathname);
        showEnter("이 코드로는 더 볼 수 없습니다. 장치에서 연결 코드를 새로 받았거나 장치가 지워졌습니다. 장치 화면의 새 코드를 넣으세요.");
        return;
      }
      failures = 0;
      applyView(data);
      await refreshDetail();
    } catch (e) {
      if (mine !== session) return;
      failures++;
      failText = e.message || RPC_TEXT.network;
      drawStatus();
    } finally {
      polling = false;
      if (mine === session && !$("main").hidden) schedule(nextDelay());
    }
  }

  const isOnline = () => !!view && view.online === true;

  function applyView(data) {
    const prev = view;
    lastOkAt = Date.now();
    // 가벼운 응답에는 시험·경보 목록이 없다. 가지고 있던 것을 그대로 쓴다
    view = { ...data };
    if (!("tests" in data) && prev) { view.tests = prev.tests; view.alarms = prev.alarms; view.tests_total = prev.tests_total; }
    view.tests = view.tests || [];
    view.alarms = view.alarms || [];
    if (typeof data.online !== "boolean") {
      // 옛 판 저장소는 끊김 여부를 알려 주지 않는다. 마지막 수신 시각으로 판단한다
      const age = data.last_seen_at ? (new Date(data.server_time) - new Date(data.last_seen_at)) / 1000 : null;
      view.online = age !== null && age < 60;
    }
    offlineStreak = view.online ? 0 : offlineStreak + 1;
    const latest = view.latest || {};
    deviceUnit = BAR[latest.pressure_unit] ? latest.pressure_unit : "bar";
    draw();
  }

  // ---------- 그리기: 머리말·알림·지금 값·목록 ----------
  function offlineSeconds() {
    if (!view || !view.last_seen_at) return null;
    // 저장소 시계 기준의 나이에, 마지막으로 받은 뒤 흐른 시간을 더한다
    return (new Date(view.server_time) - new Date(view.last_seen_at)) / 1000 + (Date.now() - lastOkAt) / 1000;
  }

  function drawStatus() {
    if (!view) return;
    const online = isOnline();
    const lost = failures >= 2; // 한 번의 실패는 넘어간다(잠깐 끊긴 것일 수 있다)
    const badge = $("online");
    if (lost) { badge.textContent = "저장소 연결 끊김"; badge.className = "badge bad"; }
    else if (view.retired) { badge.textContent = "예전 기록"; badge.className = "badge"; }
    else if (online) { badge.textContent = "연결됨"; badge.className = "badge ok"; }
    else { badge.textContent = "장치 꺼짐"; badge.className = "badge bad"; }
    const latest = view.latest || {};
    const sim = latest.mode === "sim" ? " · 모의 모드" : "";
    $("seen").textContent = view.last_seen_at ? `장치의 마지막 수신 ${when(view.last_seen_at)}${sim}` : "아직 받은 값이 없습니다";

    const box = $("notice");
    const off = offlineSeconds();
    let cls = "", head = "", body = "";
    if (lost) {
      cls = "bad";
      head = `저장소 연결 끊김 — 아래는 ${ago((Date.now() - lastOkAt) / 1000)} 전에 받은 값입니다.`;
      body = `${failText} 이어지면 스스로 다시 읽습니다.`;
    } else if (view.retired) {
      cls = "old";
      head = "이 코드는 예전 기록을 보는 코드입니다.";
      body = "장치가 새 연결 코드로 다시 연결되었습니다. 지금 값은 장치 화면의 설정 > 외부 저장에 나오는 새 코드로 보세요.";
    } else if (!view.last_seen_at) {
      cls = "warn";
      head = "장치가 아직 값을 올리지 않았습니다.";
      body = "장치의 전원과 인터넷 연결을 확인하세요.";
    } else if (!online) {
      cls = "warn";
      head = `장치 꺼짐 — 장치가 ${ago(off)}째 값을 올리지 않습니다.`;
      body = `장치의 전원과 인터넷 연결을 확인하세요. 아래는 마지막으로 받은 값입니다 (${when(view.last_seen_at)}).`;
    }
    box.hidden = !head;
    box.className = "notice " + cls;
    if (head) box.replaceChildren(head, el("small", {}, body));
    $("cards").classList.toggle("stale", lost || !online);

    const usage = view.usage && typeof view.usage.pct === "number" ? ` 저장소 사용량 ${view.usage.pct}%.` : "";
    $("foot").textContent = `읽기 전용 화면입니다. 값은 ${legacy ? 10 : 5}초마다 다시 읽습니다(화면이 가려져 있으면 쉽니다). 마지막으로 읽은 때 ${clock(lastOkAt)}. 시각은 이 기기의 시간대(${zoneText()}) 기준입니다.${usage}`;
  }

  function draw() {
    const latest = view.latest || {};
    const online = isOnline();
    $("dev-name").textContent = demo ? `${view.name} · 미리보기` : `${view.name || "수류 시험장치"} · ${pretty(code)}`;
    drawStatus();

    // 활성 경보: 장치가 꺼져 있으면 '마지막으로 받은 것'이라고 밝히고 남겨 둔다
    const active = latest.alarms || [];
    const abox = $("alarms");
    abox.hidden = !active.length || !!view.retired;
    abox.className = "notice " + (online ? "bad" : "old");
    if (active.length) {
      const text = active.map((a) => a.message).join("  ·  ");
      abox.replaceChildren(online ? `경보: ${text}` : `마지막으로 받은 경보: ${text}`,
        online ? null : el("small", {}, "장치가 꺼져 있어 지금도 그런지는 알 수 없습니다."));
    }

    const t = latest.test;
    const rbox = $("running");
    rbox.hidden = !t || !!view.retired;
    rbox.className = "panel" + (online ? "" : " warn");
    if (t) {
      if (online) rbox.replaceChildren(el("b", {}, `시험 ${t.id}번 진행 중`), ` — ${t.name} · 경과 ${hms(t.elapsed_s)}`);
      else rbox.replaceChildren(el("b", {}, `시험 ${t.id}번 — 장치 응답 없음`), ` · ${t.name} · 마지막으로 받았을 때 경과 ${hms(t.elapsed_s)}`);
    }

    drawUnits();
    const values = latest.values || {};
    const keys = KEYS.filter((k) => k !== "cond_us" || (latest.channels && latest.channels.CT1));
    $("cards").replaceChildren(...keys.map((k) => el("div", { class: "card" },
      el("div", { class: "l" }, Q[k].name),
      el("div", {}, el("span", { class: "v num" }, qtext(k, values[k])), el("span", { class: "u" }, unitOf(k))))));

    drawTests();
    drawRecentAlarms();
    if (selected !== null) drawDetail();
  }

  function drawUnits() {
    $("units").replaceChildren(...Object.keys(BAR).map((u) => el("button", {
      class: u === punit() ? "on" : "", type: "button",
      onclick: () => { userUnit = u; store.set("flowrig_unit", u); plotKey = ""; draw(); drawChart(); },
    }, UNIT_TEXT[u] || u)));
  }

  // 시험의 상태를 글과 색으로. 장치가 꺼진 동안의 '진행 중'은 그렇게 말하지 않는다
  function statusOf(t) {
    if (t.status === "running") return (t.stale === true || !isOnline()) ? ["장치 응답 없음", "warn"] : ["진행 중", "ok"];
    if (t.status === "done") return ["완료", ""];
    if (t.status === "aborted") return ["중단", "warn"];
    if (t.status === "interrupted") return ["중단됨 · 이어서 기록 대기", "warn"];
    return [t.status, ""];
  }

  function drawTests() {
    const rows = view.tests.map((x) => {
      const [text, cls] = statusOf(x);
      return el("button", { class: "row" + (x.test_id === selected ? " on" : ""), type: "button", onclick: () => select(x.test_id) },
        el("span", { class: "muted num" }, `#${x.test_id}`), el("span", { class: "n" }, x.name),
        el("span", { class: "badge " + cls }, text), el("span", { class: "muted num t" }, when(x.started_at)));
    });
    $("tests").replaceChildren(...(rows.length ? rows : [el("div", { class: "row plain muted" }, "아직 올라온 시험이 없습니다")]));
    const total = view.tests_total || view.tests.length;
    $("more-tests").hidden = legacy || total <= view.tests.length;
    $("more-tests").textContent = `지난 시험 더 보기 (${view.tests.length} / ${total})`;
  }

  function alarmValue(a) {
    if (a.value === null || a.value === undefined) return "";
    const base = a.threshold === null || a.threshold === undefined ? "" : ` / 기준 ${Number(a.threshold).toFixed(2)}`;
    return `${Number(a.value).toFixed(2)}${base}`;
  }

  function drawRecentAlarms() {
    const list = view.alarms.slice(0, 10);
    const rows = list.map((a) => el("div", { class: "row plain" },
      el("span", { class: "muted num t" }, when(a.raised_at)),
      el("span", { class: "n" }, a.message, a.test_id ? el("span", { class: "muted" }, ` · 시험 #${a.test_id}`) : null),
      el("span", { class: "badge " + (a.cleared_at ? "" : "bad") }, a.cleared_at ? `해제 ${when(a.cleared_at)}` : "해제 안 됨")));
    $("recent-alarms").replaceChildren(...(rows.length ? rows : [el("div", { class: "row plain muted" }, "올라온 경보가 없습니다")]));
  }

  // ---------- 시험 상세 ----------
  const KINDS = {
    pressure: { label: "압력", series: [["p_in_bar", "#4da3ff"], ["p_out_bar", "#3ecf8e"]] },
    dp: { label: "차압", series: [["dp_bar", "#ffb020"]] },
    flow: { label: "유량", series: [["flow_lpm", "#4da3ff"]] },
    temp: { label: "수온", series: [["temp_in_c", "#ff7a59"], ["temp_tank_c", "#b48cff"]] },
  };
  const currentTest = () => (view ? view.tests.find((x) => x.test_id === selected) : null);

  async function select(id) {
    stopCsv();
    selected = id; series = null; testAlarms = null; alarmsRev = null; plotKey = ""; pinTs = null;
    draw();
    drawChart();
    $("detail").scrollIntoView({ behavior: "smooth", block: "nearest" });
    await refreshDetail(true);
  }

  function closeDetail() {
    stopCsv();
    selected = null; series = null;
    if (plot) { plot.destroy(); plot = null; plotKey = ""; }
    $("detail").hidden = true;
    drawTests();
  }

  function periodText(t) {
    const [text] = statusOf(t);
    const end = t.ended_at ? when(t.ended_at) : t.status === "running" ? text : "중단됨";
    return `${when(t.started_at)} ~ ${end}`;
  }

  function drawDetail() {
    const t = currentTest();
    $("detail").hidden = !t;
    if (!t) return;
    const s = t.summary || {};
    $("d-title").textContent = `#${t.test_id} ${t.name}`;
    $("d-sub").textContent = [periodText(t), t.condition, t.note,
      t.summary ? `시험 시간 ${hms(s.duration_s)} · 적산 유량 ${fmt(s.total_l, 1)} L` : null].filter(Boolean).join(" · ");
    $("d-kinds").replaceChildren(...Object.entries(KINDS).map(([k, v]) => el("button", {
      class: k === kind ? "on" : "", type: "button", onclick: () => { kind = k; drawDetail(); drawChart(); },
    }, v.label)));
    $("d-legend").replaceChildren(...KINDS[kind].series.map(([k, color]) => el("span", {}, el("i", { color }), `${Q[k].name} (${unitOf(k)})`)));

    const keys = KEYS.filter((k) => k !== "total_l" && (k !== "cond_us" || (s.cond_us && s.cond_us.avg !== null && s.cond_us.avg !== undefined)));
    $("d-nosummary").hidden = !!t.summary;
    $("d-nosummary").textContent = t.status === "running" ? "시험이 끝나면 요약이 나옵니다." : "이 시험은 요약이 올라오지 않았습니다.";
    $("d-summary").hidden = !t.summary;
    $("d-summary").replaceChildren(
      el("tr", {}, el("th", {}, "항목"), el("th", {}, "평균"), el("th", {}, "최소"), el("th", {}, "최대")),
      ...keys.map((k) => { const q = s[k] || {}; return el("tr", {}, el("td", {}, `${Q[k].name} (${unitOf(k)})`), el("td", {}, qtext(k, q.avg)), el("td", {}, qtext(k, q.min)), el("td", {}, qtext(k, q.max))); }));
    drawTestAlarms();
    drawCsvButtons();
  }

  function drawTestAlarms() {
    const list = testAlarms || [];
    $("d-alarms").hidden = !list.length;
    $("d-alarms-note").textContent = testAlarms === null ? "불러오는 중…"
      : !list.length ? (legacy ? "최근 경보 100건 안에는 이 시험의 경보가 없습니다." : "이 시험에서 난 경보가 없습니다.")
        : legacy ? "최근 경보 100건 안에서 찾은 것입니다." : "그래프의 빨간 세로선이 경보가 난 때입니다.";
    $("d-alarms").replaceChildren(...list.map((a) => el("div", { class: "row plain" },
      el("span", { class: "muted num t" }, when(a.raised_at, true)),
      el("span", { class: "n" }, a.message, alarmValue(a) ? el("span", { class: "muted" }, ` · 값 ${alarmValue(a)}`) : null),
      el("span", { class: "badge " + (a.cleared_at ? "" : "bad") }, a.cleared_at ? `해제 ${when(a.cleared_at, true)}` : "해제 안 됨"))));
  }

  // 선택한 시험의 그래프·경보를 필요한 만큼만 다시 읽는다
  async function refreshDetail(first) {
    const t = currentTest();
    if (!t) return;
    const id = selected, mine = session;
    const same = () => id === selected && mine === session;
    // 경보: 처음 한 번, 그 뒤로는 목록이 바뀐 때(rev)만
    if (testAlarms === null || alarmsRev !== view.rev) {
      const rev = view.rev;
      try {
        const list = legacy ? view.alarms.filter((a) => a.test_id === id).reverse()
          : await rpc("flowrig_view_alarms", { p_code: code, p_test_id: id });
        if (same()) { testAlarms = list || []; alarmsRev = rev; drawTestAlarms(); if (plot) plot.redraw(false); }
      } catch (e) { if (same() && testAlarms === null) { testAlarms = []; drawTestAlarms(); } }
    }
    // 그래프: 진행 중이고 장치가 살아 있을 때만 이어 받는다. 끝났거나 장치가 꺼지면 마지막으로 한 번만 받는다
    const live = t.status === "running" && isOnline() && t.stale !== true;
    const state = `${t.status}:${live}`;
    let mode = null;
    if (first || !series || series.testId !== id) mode = "full";
    else if (series.state !== state) mode = "full"; // 시험이 끝났거나 장치가 끊겼다: 마지막 모습을 받아 둔다
    else if (live && legacy) mode = Date.now() - seriesAt >= LEGACY_CHART_MS ? "full" : null;
    else if (live) mode = Date.now() - seriesAt >= FULL_RELOAD_MS || series.ts.length > 2 * series.maxPoints ? "full" : "more";
    if (!mode) return;
    try {
      const got = await loadSeries(id, mode === "more" ? series : null);
      if (!same()) return;
      got.state = state;
      series = got;
      drawChart();
    } catch (e) {
      if (same() && !series) $("d-note").textContent = `그래프를 불러오지 못했습니다. ${e.message}`;
    }
  }

  function chartPoints() {
    const w = $("d-chart").clientWidth || 600;
    return Math.max(300, Math.min(800, Math.round(w)));
  }

  // 저장소 응답(열마다 배열)을 그래프 자료로. prev가 있으면 마지막 구간 이후만 받아 잇는다
  async function loadSeries(id, prev) {
    const maxPoints = prev ? prev.maxPoints : chartPoints();
    let got;
    if (legacy) {
      got = await rpc("flowrig_view_samples", { p_code: code, p_test_id: id, p_max_points: 1500 });
    } else {
      const args = { p_code: code, p_test_id: id, p_max_points: maxPoints };
      if (prev && prev.ts.length) { args.p_after = new Date(prev.ts[prev.ts.length - 1] * 1000).toISOString(); args.p_bucket_s = prev.bucket; }
      got = await rpc("flowrig_view_samples", args);
    }
    if (!got) throw new Error("이 시험의 측정값을 찾지 못했습니다.");
    const next = {
      testId: id, maxPoints, bucket: got.bucket_s || null, resolution: got.resolution || null, count: got.count || 0,
      thinned: !!got.thinned, dropped: !!got.dropped, ts: (got.ts || []).map((x) => Date.parse(x) / 1000), cols: {},
    };
    const names = KEYS.flatMap((k) => [k, k + "_min", k + "_max"]);
    for (const n of names) if (Array.isArray(got[n])) next.cols[n] = got[n];
    seriesAt = prev ? seriesAt : Date.now();
    if (!prev || !got.after || !next.ts.length) return next.ts.length || !prev ? next : { ...prev, count: next.count };
    // 이어 붙이기: 다시 온 마지막 구간부터 갈아 끼운다
    let cut = prev.ts.length;
    while (cut > 0 && prev.ts[cut - 1] >= next.ts[0]) cut--;
    const merged = { ...next, ts: prev.ts.slice(0, cut).concat(next.ts), cols: {} };
    for (const n of Object.keys(prev.cols)) {
      const add = next.cols[n] || next.ts.map(() => null);
      merged.cols[n] = prev.cols[n].slice(0, cut).concat(add);
    }
    return merged;
  }

  // x축 눈금: 하루를 넘는 시험은 날짜를 함께 적는다
  function xTicks(u, splits) {
    const span = u.scales.x.max - u.scales.x.min;
    const step = splits.length > 1 ? splits[1] - splits[0] : span;
    let lastDay = "";
    return splits.map((v) => {
      const d = new Date(v * 1000);
      const day = `${d.getMonth() + 1}/${d.getDate()}`;
      const time = `${p2(d.getHours())}:${p2(d.getMinutes())}`;
      if (span <= 86400 && step < 86400) return step < 60 ? `${time}:${p2(d.getSeconds())}` : time;
      if (step >= 86400) return day;
      const label = day === lastDay ? time : `${time}\n${day}`;
      lastDay = day;
      return label;
    });
  }

  function drawChart() {
    const box = $("d-chart");
    const t = currentTest();
    if (!t || !series || !series.ts.length) {
      if (plot) { plot.destroy(); plot = null; plotKey = ""; }
      $("d-read").hidden = true;
      $("d-legend").hidden = true;
      $("d-note").textContent = !series ? "불러오는 중…"
        : series.dropped ? "오래된 시험이라 외부 저장소에는 요약만 남아 있습니다. 측정값 원본은 장치에서 볼 수 있습니다."
          : "올라온 측정값이 없습니다.";
      return;
    }
    $("d-read").hidden = false;
    $("d-legend").hidden = false;
    const def = KINDS[kind];
    const data = [series.ts];
    const opts = [{}];
    const bands = [];
    def.series.forEach(([k, color]) => {
      const col = series.cols[k] || series.ts.map(() => null);
      data.push(col.map((v) => conv(k, v)));
      opts.push({ label: Q[k].name, stroke: color, width: 2, spanGaps: false, points: { show: false } });
      const lo = series.cols[k + "_min"], hi = series.cols[k + "_max"];
      if (lo && hi) {
        // 구간의 최소~최대를 옅은 띠로 그린다(잠깐 튄 값이 묻히지 않는다)
        data.push(hi.map((v) => conv(k, v)), lo.map((v) => conv(k, v)));
        opts.push({ stroke: color + "aa", width: 1, points: { show: false } }, { stroke: color + "aa", width: 1, points: { show: false } });
        bands.push({ series: [data.length - 2, data.length - 1], fill: color + "33" });
      }
    });
    const key = `${selected}|${kind}|${punit()}|${opts.length}`;
    if (plot && plotKey === key) {
      plot.setData(data); // 그래프를 새로 만들지 않는다(보던 자리의 값 표시가 유지된다)
    } else {
      if (plot) plot.destroy();
      const axis = { stroke: "#93a1b0", grid: { stroke: "#2c3846" }, ticks: { stroke: "#2c3846" } };
      const long = series.ts[series.ts.length - 1] - series.ts[0] > 86400;
      plot = new uPlot({
        width: box.clientWidth, height: 300, series: opts, bands,
        legend: { show: false },
        cursor: { drag: { x: false, y: false }, y: false, points: { size: 8 } },
        axes: [{ ...axis, values: xTicks, space: long ? 70 : 60, size: long ? 52 : 36 }, { ...axis, size: 56, values: (u, splits) => splits.map((v) => fmt(v, v !== 0 && Math.abs(v) < 10 ? 2 : 1)) }],
        hooks: { setCursor: [drawReadout], draw: [drawAlarmMarks] },
      }, data, box);
      plotKey = key;
      // 휴대전화: 손가락을 댄 자리의 값을 읽는다
      const touch = (e) => {
        const p = e.touches[0];
        if (!p || !series) return;
        const r = plot.over.getBoundingClientRect();
        const i = plot.posToIdx(p.clientX - r.left);
        pinTs = series.ts[i] === undefined ? null : series.ts[i];
        drawReadout(plot);
        plot.redraw(false);
      };
      plot.over.addEventListener("touchstart", touch, { passive: true });
      plot.over.addEventListener("touchmove", touch, { passive: true });
    }
    drawReadout(plot);
    const n = series.count;
    const parts = [`측정값 ${n.toLocaleString("ko-KR")}건`];
    if (series.bucket && series.bucket > 1) parts.push(`그래프의 한 점은 ${bucketText(series.bucket)} 평균이고, 옅은 띠는 그 사이의 최소~최대입니다`);
    else if (!series.bucket && n > series.ts.length) parts.push(`그 가운데 ${series.ts.length}건을 골라 그렸습니다`);
    if (series.thinned) parts.push("오래된 시험이라 외부 저장소에는 1분 단위로 줄여 보관하고 있습니다(원본은 장치에 있습니다)");
    $("d-note").textContent = parts.join(". ") + ".";
  }

  // 손가락·마우스가 가리키는 때의 값을 그래프 아래 한 줄에 적는다. 가리키지 않으면 마지막 값
  function drawReadout(u) {
    if (!series || !series.ts.length || !u) return;
    let i = u.cursor.idx;
    if (i === null || i === undefined) i = pinTs === null ? -1 : series.ts.indexOf(pinTs);
    const hovering = i >= 0 && i < series.ts.length;
    if (!hovering) i = series.ts.length - 1;
    const parts = [el("span", { class: "when" }, `${hovering ? "" : "마지막 값 · "}${when(new Date(series.ts[i] * 1000).toISOString(), true)}`)];
    for (const [k, color] of KINDS[kind].series) {
      const v = series.cols[k] ? series.cols[k][i] : null;
      const hi = series.cols[k + "_max"] ? series.cols[k + "_max"][i] : null;
      const lo = series.cols[k + "_min"] ? series.cols[k + "_min"][i] : null;
      const range = hi !== null && lo !== null && hi !== undefined && lo !== undefined && qtext(k, lo) !== qtext(k, hi) ? ` (${qtext(k, lo)}~${qtext(k, hi)})` : "";
      parts.push(el("span", {}, el("i", { color, class: "dot" }), `${Q[k].short} `, el("b", {}, qtext(k, v)), ` ${unitOf(k)}${range}`));
    }
    $("d-read").replaceChildren(...parts);
  }

  // 경보가 난 때를 빨간 세로선으로 표시한다
  function drawAlarmMarks(u) {
    const ctx = u.ctx;
    const dpr = devicePixelRatio || 1;
    if (pinTs !== null && pinTs >= u.scales.x.min && pinTs <= u.scales.x.max) {
      // 손가락으로 짚은 자리
      const px = Math.round(u.valToPos(pinTs, "x", true));
      ctx.save();
      ctx.strokeStyle = "#e6edf3";
      ctx.lineWidth = dpr;
      ctx.beginPath(); ctx.moveTo(px, u.bbox.top); ctx.lineTo(px, u.bbox.top + u.bbox.height); ctx.stroke();
      ctx.restore();
    }
    if (!testAlarms || !testAlarms.length) return;
    ctx.save();
    ctx.strokeStyle = "#ff5a5f";
    ctx.lineWidth = Math.max(1, devicePixelRatio || 1);
    ctx.setLineDash([4 * (devicePixelRatio || 1), 4 * (devicePixelRatio || 1)]);
    for (const a of testAlarms) {
      const x = Date.parse(a.raised_at) / 1000;
      if (!(x >= u.scales.x.min && x <= u.scales.x.max)) continue;
      const px = Math.round(u.valToPos(x, "x", true));
      ctx.beginPath(); ctx.moveTo(px, u.bbox.top); ctx.lineTo(px, u.bbox.top + u.bbox.height); ctx.stroke();
    }
    ctx.restore();
  }

  // ---------- CSV 내려받기 ----------
  const STATUS_CH = ["PT1", "PT2", "FT1", "CT1"];
  function statusText(bits) {
    // 장치의 CSV와 같은 글(비트 배치는 장치의 convert.py와 같다)
    const parts = [];
    STATUS_CH.forEach((key, i) => {
      if (bits & (1 << i)) parts.push(`${key} 단선`);
      if (bits & (1 << (4 + i))) parts.push(`${key} 범위 초과`);
      if (bits & (1 << (8 + i))) parts.push(`${key} 무응답`);
    });
    ["TT1", "TT2"].forEach((key, j) => { if (bits & (1 << (12 + j))) parts.push(`${key} 무응답`); });
    return parts.length ? parts.join("; ") : "정상";
  }
  const csvCell = (v) => { const s = String(v === null || v === undefined ? "" : v); return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
  const csvLine = (cells) => cells.map(csvCell).join(",") + "\r\n";
  const csvNum = (k, v) => (v === null || v === undefined ? "" : conv(k, v).toFixed(Q[k].p ? pdigits() : Math.max(Q[k].d, 2)));
  function csvTime(sec) {
    const d = new Date(sec * 1000);
    return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`;
  }
  function csvName(t, suffix) {
    const d = new Date(t.started_at);
    const name = (t.name || "").replace(/[\\/:*?"<>|\x00-\x1f\s]+/g, "_").replace(/^[._]+|[._]+$/g, "") || "시험";
    return `${String(t.test_id).padStart(4, "0")}_${name}_${d.getFullYear()}${p2(d.getMonth() + 1)}${p2(d.getDate())}_${p2(d.getHours())}${p2(d.getMinutes())}${suffix}.csv`;
  }
  function saveFile(name, chunks) {
    const url = URL.createObjectURL(new Blob(["\ufeff", ...chunks], { type: "text/csv;charset=utf-8" })); // BOM: 엑셀에서 한글이 깨지지 않게
    const a = el("a", { href: url, download: name });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }

  function stopCsv() { if (csvJob) { csvJob.cancelled = true; csvJob = null; } }

  function drawCsvButtons() {
    const t = currentTest();
    if (!t) return;
    const count = t.sample_count || 0;
    const hasRaw = !legacy && (t.raw_count || 0) > 0 && (t.raw_count || 0) >= count;
    const dropped = !!t.dropped_at;
    const busy = !!csvJob;
    $("csv-minute").hidden = dropped;
    $("csv-raw").hidden = legacy || dropped || !hasRaw;
    $("csv-minute").textContent = busy && csvJob.kind === "minute" ? `받는 중… ${csvJob.pct}% (누르면 그만둡니다)` : legacy ? "CSV 내려받기 (그래프에 그린 점)" : "CSV 내려받기 (1분 단위)";
    $("csv-raw").textContent = busy && csvJob.kind === "raw" ? `받는 중… ${csvJob.pct}% (누르면 그만둡니다)` : "CSV 내려받기 (원본)";
    $("csv-minute").disabled = busy && csvJob.kind !== "minute";
    $("csv-raw").disabled = busy && csvJob.kind !== "raw";
    if (!busy) {
      $("csv-note").textContent = dropped ? "" : t.status === "running" ? "진행 중인 시험은 지금까지 올라온 값만 담깁니다."
        : !hasRaw && !legacy && count ? "원본은 장치에서 받을 수 있습니다(USB 내보내기)." : "";
    }
  }

  async function downloadCsv(raw) {
    const t = currentTest();
    if (!t) return;
    if (csvJob) { stopCsv(); $("csv-note").textContent = "내려받기를 그만두었습니다."; drawCsvButtons(); return; }
    const total = t.sample_count || 0;
    if (raw && total > 100000) {
      const mb = Math.round((total * 75) / 1048576);
      if (!window.confirm(`원본은 ${total.toLocaleString("ko-KR")}건(약 ${mb} MB)입니다. 받는 데 몇 분 걸릴 수 있습니다. 계속할까요?\n\n보통은 '1분 단위'로 충분합니다.`)) return;
    }
    const job = { kind: raw ? "raw" : "minute", pct: 0, cancelled: false };
    csvJob = job;
    drawCsvButtons();
    $("csv-note").textContent = "";
    const u = UNIT_TEXT[punit()] || punit();
    const chunks = [];
    try {
      if (legacy) {
        // 옛 판 저장소: 그래프에 쓰는 점만 받을 수 있다
        const got = await rpc("flowrig_view_samples", { p_code: code, p_test_id: t.test_id, p_max_points: 5000 });
        const start = Date.parse(t.started_at) / 1000;
        chunks.push(csvLine(["시각", "경과(초)", `전단 압력(${u})`, `후단 압력(${u})`, `차압(${u})`, "유량(L/min)", "적산 유량(L)", "수온-필터 입구(℃)", "수온-저수조(℃)"]));
        (got.ts || []).forEach((iso, i) => {
          const sec = Date.parse(iso) / 1000;
          chunks.push(csvLine([csvTime(sec), Math.max(0, Math.round(sec - start)), ...KEYS.slice(0, 7).map((k) => csvNum(k, got[k][i]))]));
        });
      } else {
        let after = null, done = 0, cond = false, resolution = null, header = false;
        const lines = [];
        const start = Date.parse(t.started_at) / 1000;
        for (;;) {
          const page = await rpc("flowrig_export_samples", { p_code: code, p_test_id: t.test_id, p_after: after, p_limit: 5000, p_raw: raw });
          if (job.cancelled) return;
          if (!page) throw new Error("이 시험의 측정값을 찾지 못했습니다.");
          if (resolution && page.resolution !== resolution) throw new Error("받는 사이에 저장소가 이 시험을 정리했습니다. 다시 눌러 주세요.");
          resolution = page.resolution;
          const col = Object.fromEntries(page.columns.map((c, i) => [c, i]));
          for (const r of page.rows) {
            if (r[col.cond_us] !== null) cond = true;
            lines.push(r);
          }
          done += resolution === "raw" ? page.rows.length : page.rows.reduce((a, r) => a + r[col.n], 0);
          job.pct = total ? Math.min(99, Math.round((100 * done) / total)) : 0;
          drawCsvButtons();
          after = page.last;
          if (!page.more || !page.rows.length) {
            // 다 받았다. 전도도를 재지 않은 시험이면 그 열을 통째로 뺀다(장치의 CSV와 같다)
            const keys = KEYS.filter((k) => cond || k !== "cond_us");
            const label = { p_in_bar: `전단 압력(${u})`, p_out_bar: `후단 압력(${u})`, dp_bar: `차압(${u})`, flow_lpm: "유량(L/min)", total_l: "적산 유량(L)", temp_in_c: "수온-필터 입구(℃)", temp_tank_c: "수온-저수조(℃)", cond_us: "전도도(µS/cm)" };
            if (resolution === "raw") {
              chunks.push(csvLine(["시각", "경과(초)", ...keys.map((k) => label[k]), "상태"]));
              for (const r of lines) {
                const e = col.elapsed_s !== undefined && r[col.elapsed_s] !== null ? r[col.elapsed_s] : r[col.ts] - start;
                chunks.push(csvLine([csvTime(r[col.ts]), Math.max(0, Math.round(e)), ...keys.map((k) => csvNum(k, r[col[k]])), statusText(r[col.status])]));
              }
            } else {
              const head = ["시각(1분의 시작)", "경과(초)", "측정 건수"];
              for (const k of keys) { if (k === "total_l") head.push(label[k]); else head.push(`${label[k]} 평균`, `${label[k]} 최소`, `${label[k]} 최대`); }
              chunks.push(csvLine([...head, "상태"]));
              for (const r of lines) {
                const cells = [csvTime(r[col.ts]), Math.max(0, Math.round(r[col.ts] - start)), r[col.n]];
                for (const k of keys) { if (k === "total_l") cells.push(csvNum(k, r[col.total_l_max])); else cells.push(csvNum(k, r[col[k]]), csvNum(k, r[col[k + "_min"]]), csvNum(k, r[col[k + "_max"]])); }
                chunks.push(csvLine([...cells, statusText(r[col.status])]));
              }
            }
            header = true;
            break;
          }
        }
        if (!header) return;
        raw = resolution === "raw";
      }
      if (job.cancelled) return;
      saveFile(csvName(t, legacy ? "_그래프" : raw ? "" : "_1분"), chunks);
      $("csv-note").textContent = `내려받았습니다 (${(chunks.length - 1).toLocaleString("ko-KR")}줄). 시각은 이 기기의 시간대 기준입니다.`;
    } catch (e) {
      if (!job.cancelled) $("csv-note").textContent = `내려받지 못했습니다. ${e.message}`;
    } finally {
      if (csvJob === job) csvJob = null;
      drawCsvButtons();
    }
  }

  // ---------- 시작 ----------
  function start() {
    $("code-form").addEventListener("submit", (e) => { e.preventDefault(); open($("code-input").value); });
    $("change").onclick = () => { if (demo) { demo = null; code = null; history.replaceState(null, "", location.pathname); } showEnter(); };
    $("demo").onclick = () => openDemo("live");
    $("forget").onclick = () => { store.del("flowrig_code"); code = null; history.replaceState(null, "", location.pathname); showEnter(); };
    $("d-close").onclick = closeDetail;
    $("more-tests").onclick = () => { testsLimit += TESTS_PAGE; $("more-tests").textContent = "불러오는 중…"; clearTimeout(pollTimer); poll(true); };
    $("csv-minute").onclick = () => downloadCsv(false);
    $("csv-raw").onclick = () => downloadCsv(true);
    window.addEventListener("resize", () => { if (plot) plot.setSize({ width: $("d-chart").clientWidth, height: 300 }); });
    // 가려진 동안은 읽지 않고, 다시 보이면 바로 읽는다. 인터넷이 돌아왔을 때도 바로 읽는다
    document.addEventListener("visibilitychange", () => { if (document.hidden) clearTimeout(pollTimer); else if (!$("main").hidden) { clearTimeout(pollTimer); poll(); } });
    window.addEventListener("online", () => { if (!$("main").hidden && !document.hidden) { clearTimeout(pollTimer); poll(); } });
    // 읽지 못하는 동안에도 '몇 초 전 값'과 '몇 분째'가 흐르게 한다(저장소는 부르지 않는다)
    setInterval(() => { if (!$("main").hidden && !document.hidden && view && (failures >= 2 || !isOnline())) drawStatus(); }, 1000);

    const saved = store.get("flowrig_unit");
    if (saved && BAR[saved]) userUnit = saved;
    const params = new URLSearchParams(location.search);
    const first = params.get("code") || store.get("flowrig_code");
    if (params.get("demo")) openDemo(params.get("demo"));
    else if (first) { $("boot-text").textContent = "장치의 값을 읽고 있습니다…"; open(first); }
    else showEnter();
  }

  try {
    if (typeof uPlot === "undefined") throw new Error("그래프 부품(uPlot)을 읽지 못했습니다.");
    start();
  } catch (e) {
    // 여기서 멈추면 빈 화면이 된다. 무슨 일인지 글로 남긴다
    $("boot").hidden = false;
    $("boot").classList.remove("late");
    $("boot-text").textContent = `화면을 시작하지 못했습니다. 새로 고쳐도 같으면 관리자에게 알려 주세요. (${e && e.message ? e.message : e})`;
  }
})();
