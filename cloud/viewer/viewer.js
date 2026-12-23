// 외부에서 보는 화면 (읽기 전용). 연결 코드로 그 장치가 올린 값만 읽는다.
(function () {
  "use strict";
  const cfg = window.FLOWRIG_CLOUD || {};
  const $ = (id) => document.getElementById(id);
  const el = (tag, attrs, ...kids) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) { if (k === "onclick") node.onclick = v; else if (k === "class") node.className = v; else node.setAttribute(k, v); }
    for (const kid of kids.flat()) node.append(kid instanceof Node ? kid : document.createTextNode(kid === null || kid === undefined ? "" : String(kid)));
    return node;
  };
  const fmt = (v, d) => (v === null || v === undefined || Number.isNaN(v) ? "--" : Number(v).toFixed(d));
  const BAR = { bar: 1, "kgf/cm2": 1 / 0.980665, kPa: 100 };
  const UNIT_TEXT = { "kgf/cm2": "kgf/cm²" };
  let punit = "bar";
  const pdigits = () => (punit === "kPa" ? 1 : 3);
  const Q = {
    p_in_bar: { name: "전단 압력", p: true }, p_out_bar: { name: "후단 압력", p: true }, dp_bar: { name: "차압", p: true },
    flow_lpm: { name: "유량", unit: "L/min", d: 2 }, total_l: { name: "적산 유량", unit: "L", d: 1 },
    temp_in_c: { name: "수온 (필터 입구)", unit: "℃", d: 1 }, temp_tank_c: { name: "수온 (저수조)", unit: "℃", d: 1 }, cond_us: { name: "전도도", unit: "µS/cm", d: 0 },
  };
  const unitOf = (k) => (Q[k].p ? UNIT_TEXT[punit] || punit : Q[k].unit);
  const conv = (k, v) => (v === null || v === undefined ? null : Q[k].p ? v * BAR[punit] : v);
  const qtext = (k, v) => fmt(conv(k, v), Q[k].p ? pdigits() : Q[k].d);
  const when = (iso) => (iso ? new Date(iso).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }) : "--");
  const hms = (s) => { if (s === null || s === undefined) return "--"; s = Math.round(s); const p = (n) => String(n).padStart(2, "0"); return `${p(Math.floor(s / 3600))}:${p(Math.floor((s % 3600) / 60))}:${p(s % 60)}`; };
  const STATUS = { running: ["진행 중", "ok"], done: ["완료", ""], aborted: ["중단", "warn"], interrupted: ["중단됨", "warn"] };

  async function rpc(name, args) {
    let res;
    try {
      res = await fetch(`${cfg.url.replace(/\/$/, "")}/rest/v1/rpc/${name}`, { method: "POST", headers: { apikey: cfg.key, "Content-Type": "application/json" }, body: JSON.stringify(args) });
    } catch (e) { throw new Error("저장소에 연결하지 못했습니다. 인터넷을 확인하세요."); }
    if (!res.ok) throw new Error(`저장소 오류 (${res.status})`);
    return res.json();
  }

  let code = null, view = null, selected = null, kind = "pressure", samples = null, plot = null, timer = null;
  const normalize = (s) => (s || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  const pretty = (c) => (c.length === 8 ? `${c.slice(0, 4)}-${c.slice(4)}` : c);

  function showEnter(message) {
    clearInterval(timer);
    $("main").hidden = true;
    $("enter").hidden = false;
    $("enter-error").hidden = !message;
    $("enter-error").textContent = message || "";
    $("code-input").value = code ? pretty(code) : "";
    $("code-input").focus();
  }

  async function open(newCode) {
    code = normalize(newCode);
    if (code.length !== 8) return showEnter("연결 코드는 8자입니다.");
    if (!cfg.url || !cfg.key) return showEnter("이 화면에 저장소 주소가 설정되지 않았습니다 (config.js).");
    let data;
    try { data = await rpc("flowrig_view", { p_code: code }); } catch (e) { return showEnter(e.message); }
    if (!data) return showEnter("그 코드의 장치를 찾지 못했습니다. 코드를 다시 확인하세요.");
    try { localStorage.setItem("flowrig_code", code); } catch (e) { /* 저장하지 못해도 된다 */ }
    history.replaceState(null, "", `?code=${pretty(code)}`);
    $("enter").hidden = true;
    $("main").hidden = false;
    selected = null; samples = null;
    draw(data);
    clearInterval(timer);
    timer = setInterval(refresh, 5000);
  }

  async function refresh() {
    try {
      const data = await rpc("flowrig_view", { p_code: code });
      if (data) draw(data);
      if (selected) { const t = view.tests.find((x) => x.test_id === selected); if (t && t.status === "running") loadSamples(); }
    } catch (e) { $("online").textContent = "저장소 연결 끊김"; $("online").className = "badge bad"; }
  }

  function draw(data) {
    view = data;
    const latest = data.latest || {};
    punit = BAR[latest.pressure_unit] ? latest.pressure_unit : "bar";
    $("dev-name").textContent = `${data.name || "수류 시험장치"} · ${pretty(code)}`;
    const age = data.last_seen_at ? (new Date(data.server_time) - new Date(data.last_seen_at)) / 1000 : null;
    const online = age !== null && age < 60;
    $("online").textContent = online ? "연결됨" : "장치 연결 끊김";
    $("online").className = "badge " + (online ? "ok" : "bad");
    $("seen").textContent = data.last_seen_at ? `마지막 수신 ${when(data.last_seen_at)}${latest.mode === "sim" ? " · 모의 모드" : ""}` : "아직 받은 값이 없습니다";
    const alarms = online ? latest.alarms || [] : [];
    $("alarms").hidden = !alarms.length;
    $("alarms").textContent = alarms.map((a) => a.message).join("  ·  ");
    const t = online ? latest.test : null;
    $("running").hidden = !t;
    if (t) $("running").replaceChildren(el("b", {}, `시험 ${t.id}번 진행 중`), ` — ${t.name} · 경과 ${hms(t.elapsed_s)}`);
    const values = latest.values || {};
    $("cards").replaceChildren(...Object.keys(Q).filter((k) => k !== "cond_us" || (latest.channels && latest.channels.CT1)).map((k) => el("div", { class: "card" }, el("div", { class: "l" }, Q[k].name),
      el("div", {}, el("span", { class: "v num" }, online ? qtext(k, values[k]) : "--"), el("span", { class: "u" }, unitOf(k))))));
    $("tests").replaceChildren(...(data.tests.length ? data.tests.map((x) => {
      const [text, cls] = STATUS[x.status] || [x.status, ""];
      return el("button", { class: "row" + (x.test_id === selected ? " on" : ""), onclick: () => select(x.test_id) },
        el("span", { class: "muted num" }, `#${x.test_id}`), el("span", { class: "n" }, x.name), el("span", { class: "badge " + cls }, text), el("span", { class: "muted num" }, when(x.started_at)));
    }) : [el("div", { class: "row muted" }, "아직 올라온 시험이 없습니다")]));
    if (selected) drawDetail();
  }

  async function select(id) {
    selected = id; samples = null;
    draw(view);
    await loadSamples();
    $("detail").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function loadSamples() {
    const id = selected;
    try { const s = await rpc("flowrig_view_samples", { p_code: code, p_test_id: id, p_max_points: 1500 }); if (id === selected) { samples = s; drawChart(); } } catch (e) { $("d-note").textContent = e.message; }
  }

  const KINDS = {
    pressure: { label: "압력·차압", series: [["p_in_bar", "#4da3ff"], ["p_out_bar", "#3ecf8e"], ["dp_bar", "#ffb020"]] },
    flow: { label: "유량", series: [["flow_lpm", "#4da3ff"]] },
    temp: { label: "수온", series: [["temp_in_c", "#ff7a59"], ["temp_tank_c", "#b48cff"]] },
  };

  function drawDetail() {
    const t = view.tests.find((x) => x.test_id === selected);
    $("detail").hidden = !t;
    if (!t) return;
    const s = t.summary || {};
    $("d-title").textContent = `#${t.test_id} ${t.name}`;
    $("d-sub").textContent = [`${when(t.started_at)} ~ ${t.ended_at ? when(t.ended_at) : "진행 중"}`, t.condition, t.note, t.summary ? `시험 시간 ${hms(s.duration_s)} · 적산 유량 ${fmt(s.total_l, 1)} L` : null].filter(Boolean).join(" · ");
    $("d-kinds").replaceChildren(...Object.entries(KINDS).map(([k, v]) => el("button", { class: k === kind ? "on" : "", onclick: () => { kind = k; drawDetail(); drawChart(); } }, v.label)));
    const rows = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us"].filter((k) => k !== "cond_us" || (t.summary && t.summary.cond_us && t.summary.cond_us.avg != null));
    $("d-summary").hidden = !t.summary;
    $("d-summary").replaceChildren(el("tr", {}, el("th", {}, "항목"), el("th", {}, "평균"), el("th", {}, "최소"), el("th", {}, "최대")),
      ...rows.map((k) => { const q = s[k] || {}; return el("tr", {}, el("td", {}, `${Q[k].name} (${unitOf(k)})`), el("td", {}, qtext(k, q.avg)), el("td", {}, qtext(k, q.min)), el("td", {}, qtext(k, q.max))); }));
  }

  function drawChart() {
    const box = $("d-chart");
    if (plot) { plot.destroy(); plot = null; }
    if (!samples || !samples.ts.length) { $("d-note").textContent = samples ? "올라온 측정값이 없습니다" : "불러오는 중…"; return; }
    const def = KINDS[kind];
    const data = [samples.ts.map((x) => Date.parse(x) / 1000), ...def.series.map(([k]) => samples[k].map((v) => conv(k, v)))];
    const axis = { stroke: "#93a1b0", grid: { stroke: "#2c3846" }, ticks: { stroke: "#2c3846" } };
    plot = new uPlot({
      width: box.clientWidth, height: 300, cursor: { drag: { x: false, y: false } },
      series: [{ label: "시각", value: (u, v) => (v === null ? "--" : new Date(v * 1000).toLocaleTimeString("ko-KR", { hour12: false })) }, ...def.series.map(([k, color]) => ({ label: `${Q[k].name} (${unitOf(k)})`, stroke: color, width: 2, spanGaps: false, value: (u, v) => fmt(v, Q[k].p ? pdigits() : Q[k].d) }))],
      axes: [axis, axis],
    }, data, box);
    $("d-note").textContent = samples.count > samples.ts.length ? `측정값 ${samples.count}건 가운데 ${samples.ts.length}건을 골라 그렸습니다.` : `측정값 ${samples.count}건`;
  }

  $("code-form").addEventListener("submit", (e) => { e.preventDefault(); open($("code-input").value); });
  $("change").onclick = () => showEnter();
  $("d-close").onclick = () => { selected = null; $("detail").hidden = true; draw(view); };
  window.addEventListener("resize", () => { if (plot) plot.setSize({ width: $("d-chart").clientWidth, height: 300 }); });
  let saved = null;
  try { saved = localStorage.getItem("flowrig_code"); } catch (e) { /* 없음 */ }
  const start = new URLSearchParams(location.search).get("code") || saved;
  if (start) open(start); else showEnter();
})();
