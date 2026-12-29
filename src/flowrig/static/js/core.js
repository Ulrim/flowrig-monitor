// 수류 시험장치 모니터링 화면 — 공통 도우미, 서버 요청, 상태, 단위.
// 빌드 없이 그대로 실행되는 스크립트다. index.html에 적힌 순서대로 읽힌다.
(function () {
  "use strict";
  const FR = (window.FR = {});

  // ---------- 화면 조각 만들기 ----------
  FR.$ = (sel, root = document) => root.querySelector(sel);
  FR.h = function h(tag, attrs, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== false && v !== null && v !== undefined) e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat(3)) {
      if (c === null || c === undefined || c === false) continue;
      e.append(c.nodeType ? c : document.createTextNode(String(c)));
    }
    return e;
  };
  const h = FR.h;
  // append/replaceChildren에 null·false·배열을 넘겨도 되게 한다("null"이라는 글자가 화면에 찍히는 실수를 막는다)
  for (const name of ["append", "replaceChildren"]) {
    const original = Element.prototype[name];
    Element.prototype[name] = function (...kids) {
      return original.apply(this, kids.flat(3).filter((c) => c !== null && c !== undefined && c !== false));
    };
  }

  // ---------- 글자 다듬기 ----------
  FR.fmt = (v, digits) => (v === null || v === undefined || Number.isNaN(v) ? "--" : Number(v).toFixed(digits).replace(/^-(?=[0.]+$)/, "")); // "-0.00"은 "0.00"으로
  const pad2 = (FR.pad2 = (n) => String(n).padStart(2, "0"));
  FR.hms = (sec) => {
    if (sec === null || sec === undefined) return "--:--:--";
    sec = Math.max(0, Math.round(sec));
    return `${pad2(Math.floor(sec / 3600))}:${pad2(Math.floor((sec % 3600) / 60))}:${pad2(sec % 60)}`;
  };
  // 서버가 주는 시각 문자열(2026-12-25T14:03:12.123+09:00)은 장치의 시계 그대로다.
  // 보는 기기의 시간대와 무관하게 장치 시각으로 보여 주려고 글자를 잘라 쓴다.
  FR.dateText = (iso) => (iso ? `${iso.slice(0, 10)} ${iso.slice(11, 16)}` : "");
  FR.timeText = (iso) => (iso ? iso.slice(11, 19) : "");
  FR.dayTimeText = (iso) => (iso ? `${iso.slice(5, 7)}/${iso.slice(8, 10)} ${iso.slice(11, 16)}` : "");
  FR.bytesText = (n) => {
    if (n === null || n === undefined) return "--";
    if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`;
    if (n >= 1024 ** 2) return `${Math.round(n / 1024 ** 2)} MB`;
    return `${Math.max(1, Math.round(n / 1024))} KB`;
  };
  FR.spanText = (sec) => {
    if (sec === null || sec === undefined) return "--";
    const d = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600), mm = Math.floor((sec % 3600) / 60);
    return d ? `${d}일 ${hh}시간` : hh ? `${hh}시간 ${mm}분` : `${mm}분`;
  };

  // ---------- 상태 ----------
  FR.SERIES_KEYS = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us", "total_l"];
  FR.emptyBuf = () => Object.fromEntries([["t", []], ...FR.SERIES_KEYS.map((k) => [k, []])]);
  const savedForm = (() => { try { return JSON.parse(sessionStorage.getItem("flowrig.form")) || null; } catch (e) { return null; } })();
  const emptyForm = (FR.EMPTY_FORM = { name: "", condition: "", note: "", minutes: 0, liters: 0 });
  const state = (FR.state = {
    page: "monitor",
    live: null,
    lastMsgAt: 0, // 마지막 값을 받은 때(이 기기의 흐르는 시계)
    connected: false,
    downSince: null, // 연결이 끊긴 때
    clockOffset: null, // 장치 시계 - 이 기기 시계(초)
    devOffsetMin: -new Date().getTimezoneOffset(), // 장치 시간대(분)
    buf: FR.emptyBuf(),
    graphKind: "pressure",
    graphRange: 600,
    form: { ...emptyForm, ...savedForm },
    lastDone: null,
    promptedInterrupted: null,
    finished: null, // 목표에 닿아 저절로 끝난 시험 { id, text }
    pendingReload: false,
    hist: { search: "", page: 0, total: 0, items: [], selId: null, detail: null, data: null, kind: "pressure", view: "graph", alarmPage: 0 },
    settings: { section: "alarms", pane: null, cal: { channel: "PT1", m4: null, m20: null } },
  });
  FR.saveForm = () => { try { sessionStorage.setItem("flowrig.form", JSON.stringify(state.form)); } catch (e) { /* 저장 못 해도 동작에는 지장 없다 */ } };
  // 이 화면이 장치 본체의 화면인가(키오스크는 127.0.0.1로 연다)
  FR.isLocal = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
  FR.isStale = () => !state.connected || performance.now() - state.lastMsgAt > 3500;
  FR.values = () => (state.live && state.live.values && !FR.isStale() ? state.live.values : null);
  // 장치의 지금 시각(유닉스 초). 보는 기기의 시계가 틀려도 그래프가 비지 않게 장치 시계를 기준으로 삼는다.
  FR.deviceNow = () => Date.now() / 1000 + (state.clockOffset || 0);
  // 장치 시각으로 시:분(:초)
  FR.clockText = (epoch, withSec = true) => {
    const d = new Date((epoch + state.devOffsetMin * 60) * 1000);
    return `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}` + (withSec ? `:${pad2(d.getUTCSeconds())}` : "");
  };

  // ---------- 알림 ----------
  // 내용을 가리지 않게 위쪽에 띄운다. 오류는 눌러서 닫을 때까지 남는다.
  let toastTimer = null;
  FR.toast = function toast(message, isError = false) {
    const t = FR.$("#toast");
    t.replaceChildren(h("span", {}, message), isError ? h("span", { class: "x" }, "눌러서 닫기") : null);
    t.className = isError ? "err" : "";
    t.hidden = false;
    clearTimeout(toastTimer);
    if (!isError) toastTimer = setTimeout(() => { t.hidden = true; }, 4000);
  };
  FR.fail = (e) => { if (!(e && e.cancelled)) FR.toast((e && e.message) || String(e), true); };
  document.addEventListener("DOMContentLoaded", () => FR.$("#toast").addEventListener("click", () => { FR.$("#toast").hidden = true; }));

  // ---------- 서버 요청 ----------
  let unlockToken = null;
  FR.forgetUnlock = () => { unlockToken = null; };
  // 설정 잠금이 켜져 있으면 번호를 받아 연다. 열리면 true.
  FR.askUnlock = async function askUnlock() {
    for (let i = 0; i < 3; i++) {
      const pin = await Keyboard.pinInput({ label: "설정 잠금 번호", sub: "설정이 잠겨 있습니다. 잠금 번호를 넣으면 5분 동안 열립니다." });
      if (pin === null) return false;
      try {
        const r = await request("POST", "/api/system/lock/unlock", { pin }, false);
        unlockToken = r.token;
        return true;
      } catch (e) {
        FR.toast(e.message, true);
        if (e.code !== "wrong_pin") return false;
      }
    }
    return false;
  };
  async function request(method, url, body, retry = true) {
    const opt = { method, headers: {} };
    if (unlockToken) opt.headers["X-Flowrig-Unlock"] = unlockToken;
    if (body !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(url, opt);
    } catch (e) {
      throw new Error("프로그램과 연결되지 않습니다. 잠시 뒤 다시 해 보세요.");
    }
    const data = await res.json().catch(() => null);
    if (!res.ok) {
      if (res.status === 423 && retry) {
        unlockToken = null;
        if (await FR.askUnlock()) return request(method, url, body, false);
        const stop = new Error("설정이 잠겨 있어 바꾸지 않았습니다");
        stop.cancelled = true;
        stop.code = "locked";
        throw stop;
      }
      const detail = data && data.detail;
      const err = new Error(Array.isArray(detail) ? detail.map((d) => (typeof d === "string" ? d : d.msg)).join("\n") : detail || `요청을 처리하지 못했습니다 (${res.status})`);
      err.status = res.status;
      err.code = data && data.code;
      err.data = data || {};
      throw err;
    }
    return data;
  }
  FR.api = {
    get: (u) => request("GET", u),
    post: (u, b) => request("POST", u, b === undefined ? {} : b),
    put: (u, b) => request("PUT", u, b),
    patch: (u, b) => request("PATCH", u, b),
    del: (u) => request("DELETE", u),
  };

  // 실행하는 동안 버튼을 잠가 두 번 눌리지 않게 한다
  FR.once = (fn) => async function (ev) {
    const btn = ev && ev.currentTarget;
    if (btn && btn.dataset.busy) return;
    if (btn) { btn.dataset.busy = "1"; btn.classList.add("busy"); }
    try { await fn(ev); } finally { if (btn) { delete btn.dataset.busy; btn.classList.remove("busy"); } }
  };

  // ---------- 단위 ----------
  const P_FACTOR = (FR.P_FACTOR = { bar: 1, "kgf/cm2": 1 / 0.980665, kPa: 100 });
  const P_LABEL = (FR.P_LABEL = { bar: "bar", "kgf/cm2": "kgf/cm²", kPa: "kPa" });
  const P_DIGITS = { bar: 2, "kgf/cm2": 2, kPa: 1 };
  const DP_DIGITS = { bar: 3, "kgf/cm2": 3, kPa: 1 };
  FR.UNIT_TEXT = { "kgf/cm2": "kgf/cm²", "uS/cm": "µS/cm" };
  const punit = (FR.punit = () => (state.live && state.live.pressure_unit) || "kgf/cm2");
  const pconv = (bar) => (bar === null || bar === undefined ? null : bar * P_FACTOR[punit()]);
  const same = (v) => v;

  // 화면에 보이는 양: 이름, 단위, 자릿수, 표시 단위로 바꾸기
  const QUANT = (FR.QUANT = {
    p_in_bar: { name: "전단 압력", short: "전단", unit: () => P_LABEL[punit()], digits: () => P_DIGITS[punit()], conv: pconv },
    p_out_bar: { name: "후단 압력", short: "후단", unit: () => P_LABEL[punit()], digits: () => P_DIGITS[punit()], conv: pconv },
    dp_bar: { name: "차압", short: "차압", unit: () => P_LABEL[punit()], digits: () => DP_DIGITS[punit()], conv: pconv },
    flow_lpm: { name: "유량", short: "유량", unit: () => "L/min", digits: () => 2, conv: same },
    temp_in_c: { name: "수온 (필터 입구)", short: "필터 입구", unit: () => "℃", digits: () => 1, conv: same },
    temp_tank_c: { name: "수온 (저수조)", short: "저수조", unit: () => "℃", digits: () => 1, conv: same },
    cond_us: { name: "전도도", short: "전도도", unit: () => "µS/cm", digits: () => 0, conv: same },
    total_l: { name: "적산 유량", short: "적산", unit: () => "L", digits: () => 1, conv: same },
  });
  FR.qtext = (key, raw) => FR.fmt(QUANT[key].conv(raw), QUANT[key].digits());
  FR.autoFmt = (v) => FR.fmt(v, v === null || v === undefined ? 0 : Math.abs(v) >= 100 ? 0 : Math.abs(v) >= 10 ? 1 : 2);
  // 화면의 양마다 있어야 하는 센서. 추가하지 않은 센서의 양은 화면에 내지 않는다
  const NEEDS = { p_in_bar: ["PT1"], p_out_bar: ["PT2"], dp_bar: ["PT1", "PT2"], flow_lpm: ["FT1"], total_l: ["FT1"], temp_in_c: ["TT1"], temp_tank_c: ["TT2"] };
  FR.has = (key) => (key === "cond_us" ? FR.hasCond() : !(state.live && state.live.unused_sensors || []).some((k) => NEEDS[key].includes(k)));
  FR.extras = () => (state.live && state.live.extras) || []; // 직접 입력한 센서: { name, unit, value }
  // 전도도(CT1)는 설정에 있을 때만 보인다
  FR.hasCond = () => !!(state.live && state.live.channels && state.live.channels.CT1);
  FR.STATE_TEXT = { wire_break: "센서 단선", over_range: "범위 초과", no_response: "응답 없음", ok: "" };
  // 목록 한 줄에 들어가도록 짧게: '중단'은 작업자가 멈춘 것, '전원 꺼짐'은 시험 중에 꺼진 것
  FR.STATUS_TEXT = { running: "진행 중", done: "완료", aborted: "직접 중단", interrupted: "전원 꺼짐" };

  // 값이 '--'인 까닭(없으면 빈 글자). 카드와 점검 화면이 함께 쓴다.
  const CHANNEL_OF = { p_in_bar: "PT1", p_out_bar: "PT2", flow_lpm: "FT1", cond_us: "CT1" };
  FR.whyMissing = function whyMissing(key) {
    const live = state.live;
    if (!live || FR.isStale()) return "";
    const ch = live.channels || {};
    const st = (k) => (ch[k] ? ch[k].state : "ok");
    if (CHANNEL_OF[key]) return FR.STATE_TEXT[st(CHANNEL_OF[key])] || "";
    const v = live.values || {};
    if (key === "dp_bar") return v.dp_bar === null && (st("PT1") !== "ok" || st("PT2") !== "ok") ? "압력 센서 이상" : "";
    if (key === "temp_in_c" || key === "temp_tank_c") return v[key] === null ? "센서 응답 없음" : "";
    return "";
  };
  // 지금 값을 믿기 어려운 센서의 수(경보가 뜨기 전에도 바로 센다)
  FR.sensorTrouble = function sensorTrouble() {
    const live = state.live;
    if (!live || !live.channels) return 0;
    let n = Object.values(live.channels).filter((c) => c.state !== "ok").length;
    const v = live.values || {};
    for (const k of ["temp_in_c", "temp_tank_c"]) if (FR.has(k) && v[k] === null) n++;
    n += FR.extras().filter((e) => e.value === null).length;
    return n;
  };

  // 바꾼 것이 저장되지 않은 설정 화면이 있으면 물어본다. 계속 가도 되면 true.
  // 설정 화면이 FR.leaveGuard를 채워 둔다.
  FR.leaveGuard = null;
  FR.canLeave = async () => (FR.leaveGuard ? FR.leaveGuard() : true);
})();
