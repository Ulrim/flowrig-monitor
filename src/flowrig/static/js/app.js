// 수류 시험장치 모니터링 화면. 빌드 없이 그대로 실행되는 스크립트.
(function () {
  "use strict";

  // ---------- 도우미 ----------
  const $ = (sel, root = document) => root.querySelector(sel);
  function h(tag, attrs, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== false && v !== null && v !== undefined) e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      e.append(c.nodeType ? c : document.createTextNode(String(c)));
    }
    return e;
  }
  const fmt = (v, digits) => (v === null || v === undefined || Number.isNaN(v) ? "--" : Number(v).toFixed(digits));
  const pad2 = (n) => String(n).padStart(2, "0");
  const hms = (sec) => {
    if (sec === null || sec === undefined) return "--:--:--";
    sec = Math.max(0, Math.round(sec));
    return `${pad2(Math.floor(sec / 3600))}:${pad2(Math.floor((sec % 3600) / 60))}:${pad2(sec % 60)}`;
  };
  const dateText = (iso) => {
    if (!iso) return "";
    const d = new Date(iso);
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  };
  const timeText = (iso) => {
    const d = new Date(iso);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  };

  async function request(method, url, body) {
    const opt = { method, headers: {} };
    if (body !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(url, opt);
    } catch (e) {
      throw new Error("프로그램과 연결되지 않습니다");
    }
    const data = await res.json().catch(() => null);
    if (!res.ok) {
      const detail = data && data.detail;
      const err = new Error(Array.isArray(detail) ? detail.map((d) => (typeof d === "string" ? d : d.msg)).join("\n") : detail || `오류 ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  }
  const api = {
    get: (u) => request("GET", u),
    post: (u, b) => request("POST", u, b === undefined ? {} : b),
    put: (u, b) => request("PUT", u, b),
    patch: (u, b) => request("PATCH", u, b),
  };

  let toastTimer = null;
  function toast(message, isError = false) {
    const t = $("#toast");
    t.textContent = message;
    t.className = isError ? "err" : "";
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, isError ? 6000 : 3500);
  }
  const fail = (e) => toast(e.message || String(e), true);

  // ---------- 단위 ----------
  const P_FACTOR = { bar: 1, "kgf/cm2": 1 / 0.980665, kPa: 100 };
  const P_LABEL = { bar: "bar", "kgf/cm2": "kgf/cm²", kPa: "kPa" };
  const P_DIGITS = { bar: 2, "kgf/cm2": 2, kPa: 1 };
  const DP_DIGITS = { bar: 3, "kgf/cm2": 3, kPa: 1 };
  const punit = () => (state.live && state.live.pressure_unit) || "kgf/cm2";
  const pconv = (bar) => (bar === null || bar === undefined ? null : bar * P_FACTOR[punit()]);

  // 화면에 보이는 양: 값 꺼내기, 단위, 자릿수
  const QUANT = {
    p_in_bar: { name: "전단 압력", unit: () => P_LABEL[punit()], digits: () => P_DIGITS[punit()], conv: pconv },
    p_out_bar: { name: "후단 압력", unit: () => P_LABEL[punit()], digits: () => P_DIGITS[punit()], conv: pconv },
    dp_bar: { name: "차압", unit: () => P_LABEL[punit()], digits: () => DP_DIGITS[punit()], conv: pconv },
    flow_lpm: { name: "유량", unit: () => "L/min", digits: () => 2, conv: (v) => v },
    temp_in_c: { name: "수온 (필터 입구)", unit: () => "℃", digits: () => 1, conv: (v) => v },
    temp_tank_c: { name: "수온 (저수조)", unit: () => "℃", digits: () => 1, conv: (v) => v },
    cond_us: { name: "전도도", unit: () => "µS/cm", digits: () => 0, conv: (v) => v },
    total_l: { name: "적산 유량", unit: () => "L", digits: () => 1, conv: (v) => v },
  };
  const qtext = (key, raw) => fmt(QUANT[key].conv(raw), QUANT[key].digits());

  // 카드가 붉어지는 경보 코드
  const CARD_ALARMS = {
    p_in_bar: ["PIN_HIGH", "WIRE_BREAK_PT1", "OVER_RANGE_PT1", "COMM_PT1"],
    p_out_bar: ["WIRE_BREAK_PT2", "OVER_RANGE_PT2", "COMM_PT2"],
    dp_bar: ["DP_HIGH"],
    flow_lpm: ["FLOW_LOW", "WIRE_BREAK_FT1", "OVER_RANGE_FT1", "COMM_FT1"],
    temp_in_c: ["TEMP_HIGH", "TEMP_COMM_TT1"],
    temp_tank_c: ["TEMP_HIGH", "TEMP_COMM_TT2"],
    cond_us: ["WIRE_BREAK_CT1", "OVER_RANGE_CT1", "COMM_CT1"],
    total_l: [],
  };
  // 전도도(CT1)는 설정에 있을 때만 보인다
  const hasCond = () => !!(state.live && state.live.channels && state.live.channels.CT1);
  const CARD_CHANNEL = { p_in_bar: "PT1", p_out_bar: "PT2", flow_lpm: "FT1", cond_us: "CT1" };
  const STATE_TEXT = { wire_break: "단선", over_range: "범위 초과", no_response: "무응답", ok: "" };
  const STATUS_TEXT = { running: "진행 중", done: "완료", aborted: "중단", interrupted: "중단됨" };

  // ---------- 상태 ----------
  const SERIES_KEYS = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us", "total_l"];
  const emptyBuf = () => Object.fromEntries([["t", []], ...SERIES_KEYS.map((k) => [k, []])]);
  const state = {
    page: "monitor",
    live: null,
    lastMsgAt: 0,
    connected: false,
    buf: emptyBuf(),
    graphKind: "pressure",
    graphRange: 600,
    form: { name: "", condition: "", note: "" },
    lastDone: null,
    promptedInterrupted: null,
    hist: { search: "", page: 0, total: 0, items: [], selId: null, detail: null, data: null, kind: "pressure" },
    settings: { pane: "channels", draft: null, cal: { channel: "PT1", m4: null, m20: null }, tempDraft: null },
  };
  const isStale = () => !state.connected || Date.now() - state.lastMsgAt > 3500;
  const values = () => (state.live && state.live.values && !isStale() ? state.live.values : null);

  // ---------- 그래프 ----------
  const CSS = getComputedStyle(document.documentElement);
  const color = (name) => CSS.getPropertyValue(name).trim();
  const KINDS = {
    pressure: {
      label: "압력·차압",
      series: [
        { key: "p_in_bar", label: "전단", color: "--c1" },
        { key: "p_out_bar", label: "후단", color: "--c2" },
        { key: "dp_bar", label: "차압 (오른쪽 눈금)", color: "--c3", scale: "dp" },
      ],
      minPad: () => 0.03 * P_FACTOR[punit()],
      axis: () => P_LABEL[punit()],
    },
    flow: { label: "유량", series: [{ key: "flow_lpm", label: "유량", color: "--c1" }], minPad: () => 0.3, axis: () => "L/min" },
    temp: {
      label: "수온",
      series: [
        { key: "temp_in_c", label: "필터 입구", color: "--c4" },
        { key: "temp_tank_c", label: "저수조", color: "--c5" },
      ],
      minPad: () => 0.5,
      axis: () => "℃",
    },
  };

  function makeChart(box) {
    let plot = null;
    let sig = "";
    const empty = h("div", { class: "empty" }, "표시할 값이 없습니다");
    function draw(kindName, data, xmin, xmax) {
      const kind = KINDS[kindName];
      const w = box.clientWidth, ht = box.clientHeight;
      if (w < 50 || ht < 50) return;
      const cols = [data.t, ...kind.series.map((s) => data[s.key].map(QUANT[s.key].conv))];
      const hasData = data.t.length > 0;
      empty.hidden = hasData;
      const newSig = [kindName, punit(), w, ht].join("|");
      if (!plot || sig !== newSig) {
        if (plot) plot.destroy();
        sig = newSig;
        const padRange = (u, min, max) => {
          if (min === null || max === null) return [0, 1];
          const pad = Math.max((max - min) * 0.15, kind.minPad());
          return [min - pad, max + pad];
        };
        const axisBase = { stroke: color("--muted"), font: "15px sans-serif", ticks: { stroke: color("--line") }, grid: { stroke: color("--line"), width: 1 } };
        const hasDp = kind.series.some((s) => s.scale === "dp");
        const opts = {
          width: w, height: ht, cursor: { show: false }, legend: { show: false }, padding: [10, hasDp ? 4 : 16, 0, 0],
          scales: { x: { time: true }, y: { range: padRange }, dp: { range: padRange } },
          axes: [
            { ...axisBase, space: 72, values: (u, splits) => splits.map((t) => {
              const d = new Date(t * 1000);
              return `${pad2(d.getHours())}:${pad2(d.getMinutes())}` + (d.getSeconds() ? `:${pad2(d.getSeconds())}` : "");
            }) },
            { ...axisBase, size: 62, label: kind.axis(), labelSize: 22, labelFont: "15px sans-serif" },
            ...(hasDp ? [{ ...axisBase, scale: "dp", side: 1, size: 62, grid: { show: false }, stroke: color("--c3") }] : []),
          ],
          series: [{}, ...kind.series.map((s) => ({ stroke: color(s.color), width: 2, scale: s.scale || "y", spanGaps: false, points: { show: false } }))],
        };
        box.replaceChildren(empty);
        plot = new uPlot(opts, cols, box);
      } else {
        plot.setData(cols, false);
      }
      plot.setScale("x", { min: xmin, max: xmax });
    }
    return { draw, reset: () => { sig = ""; } };
  }

  function kindControls(current, onChange) {
    const seg = h("div", { class: "seg" });
    for (const [name, kind] of Object.entries(KINDS)) {
      seg.append(h("button", { class: name === current ? "on" : "", onclick: () => onChange(name) }, kind.label));
    }
    return seg;
  }
  const legend = (kindName) => h("div", { class: "legend" }, KINDS[kindName].series.map((s) => h("span", {}, h("i", { style: `background:${color(s.color)}` }), s.label)));

  // ---------- 모니터링 ----------
  const BIG = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c"];
  const SMALL = ["temp_tank_c", "cond_us", "total_l"];
  const mon = { cards: {}, chart: null };

  function buildMonitor() {
    const page = $("#page-monitor");
    const cards = h("div", { class: "cards" });
    for (const key of BIG) {
      const value = h("span", { class: "num" }, "--");
      const unit = h("span", { class: "unit" });
      const st = h("div", { class: "state" });
      // 단위는 이름 줄 오른쪽에 둔다: kgf/cm²처럼 긴 단위에서도 큰 숫자가 잘리지 않는다
      const card = h("div", { class: "card panel" }, h("div", { class: "head" }, h("div", { class: "name" }, QUANT[key].name), unit), h("div", { class: "value" }, value), st);
      mon.cards[key] = { card, value, unit, st };
      cards.append(card);
    }
    const side = h("div", { class: "side" });
    for (const key of SMALL) {
      const value = h("span", { class: "num" }, "--");
      const unit = h("span", { class: "unit" });
      const card = h("div", { class: "small panel" }, h("div", { class: "name" }, QUANT[key].name), h("div", { class: "value" }, value, unit));
      mon.cards[key] = { card, value, unit, st: null };
      side.append(card);
    }
    const head = h("div", { class: "graphhead" });
    const plotBox = h("div", { class: "plot" });
    mon.chart = makeChart(plotBox);
    mon.head = head;
    page.replaceChildren(cards, h("div", { class: "mon-lower" }, h("div", { class: "graphbox panel" }, head, plotBox), side));
    drawMonitorHead();
  }

  function drawMonitorHead() {
    const range = h("div", { class: "seg" },
      h("button", { class: state.graphRange === 600 ? "on" : "", onclick: () => { state.graphRange = 600; drawMonitorHead(); drawMonitorGraph(); } }, "10분"),
      h("button", { class: state.graphRange === 3600 ? "on" : "", onclick: () => { state.graphRange = 3600; drawMonitorHead(); drawMonitorGraph(); } }, "1시간"));
    mon.head.replaceChildren(
      kindControls(state.graphKind, (k) => { state.graphKind = k; drawMonitorHead(); drawMonitorGraph(); }),
      range, legend(state.graphKind));
  }

  function drawMonitorGraph() {
    if (state.page !== "monitor") return;
    const now = Date.now() / 1000;
    mon.chart.draw(state.graphKind, state.buf, now - state.graphRange, now);
  }

  function updateMonitor() {
    const v = values();
    const active = new Set((state.live && !isStale() ? state.live.alarms : []).map((a) => a.code));
    for (const key of [...BIG, ...SMALL]) {
      const c = mon.cards[key];
      c.value.textContent = v ? qtext(key, v[key]) : "--";
      c.unit.textContent = QUANT[key].unit();
      if (key === "cond_us") c.card.hidden = !hasCond();
      c.card.classList.toggle("alarm", CARD_ALARMS[key].some((code) => active.has(code)));
      if (c.st) {
        const ch = CARD_CHANNEL[key];
        const chState = ch && state.live && state.live.channels && !isStale() ? (state.live.channels[ch] || {}).state : "ok";
        c.st.textContent = STATE_TEXT[chState] || "";
      }
    }
  }

  async function loadLiveHistory() {
    try {
      const now = Date.now() / 1000;
      const [coarse, fine] = await Promise.all([
        api.get(`/api/samples?from=${now - 3600}&to=${now - 600}`),
        api.get(`/api/samples?from=${now - 600}`),
      ]);
      const buf = emptyBuf();
      for (const part of [coarse, fine]) {
        for (let i = 0; i < part.t.length; i++) {
          buf.t.push(part.t[i]);
          for (const k of SERIES_KEYS) buf[k].push(part[k][i]);
        }
      }
      // 불러오는 사이에 들어온 실시간 값을 뒤에 붙인다
      const last = buf.t.length ? buf.t[buf.t.length - 1] : 0;
      for (let i = 0; i < state.buf.t.length; i++) {
        if (state.buf.t[i] > last) {
          buf.t.push(state.buf.t[i]);
          for (const k of SERIES_KEYS) buf[k].push(state.buf[k][i]);
        }
      }
      state.buf = buf;
      drawMonitorGraph();
    } catch (e) { /* 다음 연결 때 다시 불러온다 */ }
  }

  function pushLive(msg) {
    if (!msg.ts || !msg.values) return;
    const t = new Date(msg.ts).getTime() / 1000;
    const b = state.buf;
    if (b.t.length && t <= b.t[b.t.length - 1]) return;
    // 값이 2.5초 넘게 끊겼으면 선을 잇지 않도록 빈 점을 넣는다
    if (b.t.length && t - b.t[b.t.length - 1] > 2.5) {
      b.t.push(b.t[b.t.length - 1] + 1);
      for (const k of SERIES_KEYS) b[k].push(null);
    }
    b.t.push(t);
    for (const k of SERIES_KEYS) b[k].push(msg.values[k]);
    const cut = t - 3700;
    let drop = 0;
    while (drop < b.t.length && b.t[drop] < cut) drop++;
    if (drop > 300) {
      b.t.splice(0, drop);
      for (const k of SERIES_KEYS) b[k].splice(0, drop);
    }
  }

  // ---------- 시험 ----------
  const testView = { mode: null, refs: {} };
  const testMode = () => (state.live && state.live.test ? "running" : state.lastDone ? "summary" : "idle");

  function textField(label, getValue, setValue, opt = {}) {
    const btn = h("button", { class: "field" });
    const show = () => {
      const v = getValue();
      btn.textContent = v || opt.placeholder || "눌러서 입력";
      btn.classList.toggle("empty", !v);
    };
    btn.addEventListener("click", async () => {
      const out = await Keyboard.textInput({ label, value: getValue() || "", maxLength: opt.maxLength || 60 });
      if (out !== null) { await setValue(out); show(); }
    });
    show();
    return btn;
  }

  function summaryTable(summary) {
    const condUsed = hasCond() || !!(summary && summary.cond_us && summary.cond_us.avg != null);
    const rows = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us"].filter((k) => k !== "cond_us" || condUsed);
    return h("table", { class: "sumtable" },
      h("thead", {}, h("tr", {}, h("th", {}, "항목"), h("th", {}, "평균"), h("th", {}, "최소"), h("th", {}, "최대"))),
      h("tbody", {}, rows.map((k) => {
        const s = (summary && summary[k]) || {};
        return h("tr", {}, h("td", {}, `${QUANT[k].name} (${QUANT[k].unit()})`), h("td", {}, qtext(k, s.avg)), h("td", {}, qtext(k, s.min)), h("td", {}, qtext(k, s.max)));
      })));
  }
  const summaryLine = (t) => {
    const s = t.summary || {};
    return `시험 시간 ${hms(s.duration_s)} · 적산 유량 ${fmt(s.total_l, 1)} L · 측정 ${s.samples ?? "--"}건`;
  };

  function buildTest() {
    const page = $("#page-test");
    const mode = testMode();
    testView.mode = mode;
    testView.refs = {};
    if (mode === "idle") {
      const f = state.form;
      const start = h("button", { class: "btn primary big", onclick: startTest }, "시험 시작");
      const hint = h("div", { class: "note" });
      testView.refs = { start, hint };
      const set = (k) => (v) => { f[k] = v; updateTest(); };
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, "새 시험"),
          h("div", {}, h("div", { class: "label" }, "시편명 (필수)"), textField("시편명", () => f.name, set("name"), { placeholder: "눌러서 시편명 입력" })),
          h("div", {}, h("div", { class: "label" }, "시험 조건"), textField("시험 조건", () => f.condition, set("condition"), { placeholder: "예: 유량 8 L/min, 수온 25 ℃" })),
          h("div", {}, h("div", { class: "label" }, "메모"), textField("메모", () => f.note, set("note"), { placeholder: "눌러서 메모 입력", maxLength: 120 }))),
        h("div", { class: "testside panel" }, start, hint));
    } else if (mode === "running") {
      const t = state.live.test;
      const time = h("div", { class: "bigtime" }, "00:00:00");
      const stat = (key) => {
        const v = h("span", {}, "--");
        testView.refs[key] = v;
        return h("div", { class: "stat" }, h("div", { class: "label" }, QUANT[key].name), h("div", { class: "v" }, v, h("small", {}, QUANT[key].unit())));
      };
      testView.refs.time = time;
      testView.refs.id = t.id;
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, `시험 ${t.id}번 진행 중`),
          h("div", { class: "kv" },
            h("div", { class: "k" }, "시편명"), h("div", { class: "v" }, t.name),
            h("div", { class: "k" }, "시험 조건"), h("div", { class: "v" }, t.condition || "-"),
            h("div", { class: "k" }, "시작"), h("div", { class: "v" }, dateText(t.started_at)),
            h("div", { class: "k" }, "메모"),
            textField("메모", () => (state.live.test ? state.live.test.note : "") || "", async (v) => {
              try { const r = await api.patch(`/api/tests/${t.id}`, { note: v }); if (state.live.test) state.live.test.note = r.note; } catch (e) { fail(e); }
            }, { placeholder: "눌러서 메모 입력", maxLength: 120 })),
          h("div", { class: "stat-row", style: "margin-top:auto" }, stat("total_l"), stat("flow_lpm"), stat("dp_bar"), stat("temp_in_c"))),
        h("div", { class: "testside panel" },
          h("div", { class: "label" }, "경과 시간"), time,
          h("button", { class: "btn danger big", onclick: () => stopTest(t) }, "시험 종료")));
    } else {
      const t = state.lastDone;
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, `시험 ${t.id}번 종료 — ${t.name}`),
          h("div", { class: "muted" }, summaryLine(t)),
          summaryTable(t.summary)),
        h("div", { class: "testside panel" },
          h("button", { class: "btn primary big", onclick: () => { state.lastDone = null; buildTest(); updateTest(); } }, "새 시험"),
          h("button", { class: "btn", onclick: () => { state.hist.selId = t.id; showPage("history"); } }, "기록에서 보기")));
    }
  }

  function updateTest() {
    if (testMode() !== testView.mode || (testView.mode === "running" && testView.refs.id !== state.live.test.id)) buildTest();
    const r = testView.refs;
    if (testView.mode === "idle") {
      const blocked = state.live && state.live.interrupted;
      r.start.disabled = !state.form.name.trim() || !!blocked || isStale();
      r.hint.textContent = blocked ? "중단된 시험을 먼저 정리해야 합니다" : !state.form.name.trim() ? "시편명을 입력하면 시작할 수 있습니다" : "시작하면 적산 유량이 0부터 쌓입니다";
    } else if (testView.mode === "running") {
      const v = values();
      r.time.textContent = hms(state.live.test.elapsed_s);
      for (const k of ["total_l", "flow_lpm", "dp_bar", "temp_in_c"]) r[k].textContent = v ? qtext(k, v[k]) : "--";
    }
  }

  async function startTest() {
    const f = state.form;
    try {
      await api.post("/api/tests", { name: f.name, condition: f.condition || null, note: f.note || null });
      state.form = { name: "", condition: "", note: "" };
      state.lastDone = null;
      toast("시험을 시작했습니다");
    } catch (e) { fail(e); }
  }

  async function stopTest(t) {
    const ok = await Keyboard.confirmDialog({ message: `시험 ${t.id}번 「${t.name}」을 종료할까요?`, sub: "종료하면 요약을 계산하고 기록에 저장합니다.", ok: "시험 종료", cancel: "계속 진행", danger: true });
    if (!ok) return;
    try {
      state.lastDone = await api.post(`/api/tests/${t.id}/stop`);
      if (state.live) state.live.test = null;
      updateTop(); // 위쪽 '시험 중' 표시를 다음 수신을 기다리지 않고 바로 지운다
      buildTest();
      updateTest();
      loadHistory();
    } catch (e) { fail(e); }
  }

  async function promptInterrupted() {
    const t = state.live && state.live.interrupted;
    if (!t || state.promptedInterrupted === t.id || !$("#overlay").hidden) return;
    state.promptedInterrupted = t.id;
    const resume = await Keyboard.confirmDialog({
      message: `시험 ${t.id}번 「${t.name}」이 중단된 채 남아 있습니다.`,
      sub: "시험 중에 프로그램이나 전원이 꺼졌습니다.\n이어서 기록하면 적산 유량이 마지막 값에서 계속됩니다.",
      ok: "이어서 기록", cancel: "시험 종료",
    });
    try {
      if (resume) { await api.post(`/api/tests/${t.id}/resume`); toast("시험을 이어서 기록합니다"); }
      else { state.lastDone = await api.post(`/api/tests/${t.id}/stop`, { aborted: true }); toast("중단된 시험을 종료했습니다"); loadHistory(); }
    } catch (e) { state.promptedInterrupted = null; fail(e); }
  }

  // ---------- 기록 ----------
  const HIST_PAGE = 6;
  const histView = { chart: null };

  async function loadHistory() {
    const hs = state.hist;
    try {
      const r = await api.get(`/api/tests?limit=${HIST_PAGE}&offset=${hs.page * HIST_PAGE}&search=${encodeURIComponent(hs.search)}`);
      hs.total = r.total;
      hs.items = r.items;
      if (hs.selId === null && r.items.length) hs.selId = r.items[0].id;
      if (state.page === "history") { buildHistory(); await loadDetail(); }
    } catch (e) { if (state.page === "history") fail(e); }
  }

  async function loadDetail() {
    const hs = state.hist;
    if (hs.selId === null) { hs.detail = null; hs.data = null; buildHistory(); return; }
    try {
      const id = hs.selId;
      const [detail, data] = await Promise.all([api.get(`/api/tests/${id}`), api.get(`/api/samples?test_id=${id}`)]);
      if (hs.selId !== id) return;
      hs.detail = detail;
      hs.data = data;
      buildHistory();
    } catch (e) { fail(e); }
  }

  function buildHistory() {
    const hs = state.hist;
    const page = $("#page-history");
    const pages = Math.max(1, Math.ceil(hs.total / HIST_PAGE));
    const search = textField("시편명 검색", () => hs.search, async (v) => { hs.search = v; hs.page = 0; hs.selId = null; await loadHistory(); }, { placeholder: "시편명 검색 (눌러서 입력)" });
    const rows = h("div", { class: "hrows" }, hs.items.length ? hs.items.map((t) =>
      h("button", { class: "hrow" + (t.id === hs.selId ? " on" : ""), onclick: () => { hs.selId = t.id; hs.detail = null; buildHistory(); loadDetail(); } },
        h("div", { class: "n" }, h("span", {}, `${t.id}. ${t.name}`), h("span", { class: "badge " + t.status }, STATUS_TEXT[t.status] || t.status)),
        h("div", { class: "d" }, dateText(t.started_at)))) : h("div", { class: "muted", style: "padding:20px 8px" }, hs.search ? "찾는 시험이 없습니다" : "아직 시험 기록이 없습니다"));
    const pager = h("div", { class: "pager" },
      h("button", { class: "btn", disabled: hs.page <= 0, onclick: () => { hs.page--; hs.selId = null; loadHistory(); } }, "이전"),
      h("span", { class: "muted" }, `${hs.page + 1} / ${pages} 쪽 · 전체 ${hs.total}건`),
      h("button", { class: "btn", disabled: hs.page >= pages - 1, onclick: () => { hs.page++; hs.selId = null; loadHistory(); } }, "다음"));
    const list = h("div", { class: "hlist panel" }, search, rows, pager);

    const d = hs.detail;
    let detail;
    if (!d) {
      detail = h("div", { class: "hdetail panel" }, h("div", { class: "muted", style: "margin:auto" }, hs.selId === null ? "왼쪽에서 시험을 선택하세요" : "불러오는 중…"));
      histView.chart = null;
    } else {
      const plotBox = h("div", { class: "plot" });
      histView.chart = makeChart(plotBox);
      const edit = async (field, label, max) => {
        const out = await Keyboard.textInput({ label, value: d[field] || "", maxLength: max });
        if (out === null) return;
        try { await api.patch(`/api/tests/${d.id}`, { [field]: out }); await loadHistory(); } catch (e) { fail(e); }
      };
      const alarms = d.alarms.slice().reverse();
      detail = h("div", { class: "hdetail panel" },
        h("div", { class: "hhead" },
          h("div", { class: "t" },
            h("div", { class: "title" }, `${d.id}. ${d.name} `, h("span", { class: "badge " + d.status }, STATUS_TEXT[d.status] || d.status)),
            h("div", { class: "muted", style: "white-space:nowrap;overflow:hidden;text-overflow:ellipsis" }, `${dateText(d.started_at)} ~ ${d.ended_at ? dateText(d.ended_at).slice(11) : "진행 중"}${d.condition ? " · " + d.condition : ""}${d.note ? " · " + d.note : ""}`)),
          h("button", { class: "btn", onclick: () => edit("name", "시편명 수정", 60) }, "이름 수정"),
          h("button", { class: "btn", onclick: () => edit("note", "메모 수정", 120) }, "메모 수정"),
          h("button", { class: "btn primary", onclick: () => exportCsv(d) }, "CSV 내보내기")),
        h("div", { class: "graphhead" }, kindControls(hs.kind, (k) => { hs.kind = k; buildHistory(); }), legend(hs.kind)),
        plotBox,
        h("div", { class: "hbottom" },
          h("div", { style: "flex:1;min-width:0" }, h("div", { class: "muted", style: "margin-bottom:2px" }, d.summary ? summaryLine(d) : "진행 중인 시험입니다. 종료하면 요약이 계산됩니다."), summaryTable(d.summary)),
          h("div", { class: "halarms" },
            h("div", { class: "muted" }, `경보 내역 (${alarms.length}건)`),
            alarms.length ? alarms.slice(0, 7).map((a) => h("div", {}, `${timeText(a.raised_at)} ${a.message}`)) : h("div", {}, "경보 없음"),
            alarms.length > 7 ? h("div", { class: "muted" }, `외 ${alarms.length - 7}건 (CSV 상태 열 참고)`) : null)));
    }
    page.replaceChildren(list, detail);
    if (d && hs.data && histView.chart) {
      const t = hs.data.t;
      requestAnimationFrame(() => histView.chart && histView.chart.draw(hs.kind, hs.data, t.length ? t[0] : 0, t.length > 1 ? t[t.length - 1] : (t[0] || 0) + 60));
    }
  }

  async function exportCsv(t) {
    try {
      const targets = await api.get("/api/export/targets");
      if (targets.usb.length) {
        const r = await api.post(`/api/tests/${t.id}/export`);
        toast(`USB에 저장했습니다\n${r.path}`);
      } else {
        // 파일을 받아서 이름을 직접 붙여 저장한다 (한글 파일명이 브라우저에 따라 깨지지 않게)
        const res = await fetch(`/api/tests/${t.id}/csv`);
        if (!res.ok) throw new Error("CSV를 만들지 못했습니다");
        const m = /filename\*=UTF-8''([^;]+)/.exec(res.headers.get("Content-Disposition") || "");
        const url = URL.createObjectURL(await res.blob());
        const a = h("a", { href: url, download: m ? decodeURIComponent(m[1]) : `test_${t.id}.csv` });
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
        toast("USB가 꽂혀 있지 않아 내려받기로 저장합니다");
      }
    } catch (e) { fail(e); }
  }

  // ---------- 설정 ----------
  const PANES = [["channels", "채널·단위"], ["alarms", "경보 기준"], ["current", "전류 보정"], ["zero", "영점 맞춤"], ["comm", "통신 점검"], ["temp", "수온 센서"], ["wifi", "망 연결"], ["cloud", "외부 저장"], ["net", "다른 기기 접속"], ["update", "프로그램 갱신"]];
  let paneTimer = null;
  const CH_KEYS = ["PT1", "PT2", "FT1", "CT1"];
  const UNIT_TEXT = { "kgf/cm2": "kgf/cm²", "uS/cm": "µS/cm" };

  function numField(label, getValue, setValue, opt = {}) {
    const btn = h("button", { class: "field numfield" });
    const show = () => { btn.textContent = String(getValue()); };
    btn.addEventListener("click", async () => {
      const out = await Keyboard.numberInput({ label, value: getValue(), unit: opt.unit || "", min: opt.min ?? null, max: opt.max ?? null });
      if (out !== null) { setValue(out); show(); }
    });
    show();
    return btn;
  }

  async function loadConfig() {
    state.settings.draft = await api.get("/api/config");
    state.settings.tempDraft = null;
  }

  async function saveDraft(message) {
    const ok = await Keyboard.confirmDialog({ message: message || "바꾼 설정을 저장할까요?", sub: "저장하면 바로 적용됩니다.", ok: "저장" });
    if (!ok) return false;
    try {
      const r = await api.put("/api/config", state.settings.draft);
      state.settings.draft = r.config;
      toast(r.restart_required ? "저장했습니다. 일부 항목은 프로그램을 다시 시작해야 적용됩니다." : "저장했습니다");
      return true;
    } catch (e) { fail(e); return false; }
  }

  async function buildSettings() {
    clearInterval(paneTimer);
    paneTimer = null;
    const page = $("#page-settings");
    const st = state.settings;
    const menu = h("div", { class: "smenu" }, PANES.map(([id, label]) => h("button", { class: st.pane === id ? "on" : "", onclick: () => { st.pane = id; buildSettings(); } }, label)));
    const pane = h("div", { class: "spane panel" });
    page.replaceChildren(menu, pane);
    if (!st.draft) {
      try { await loadConfig(); } catch (e) { pane.append(h("div", { class: "muted" }, "설정을 불러오지 못했습니다")); return; }
    }
    if (state.page !== "settings") return;
    ({ channels: paneChannels, alarms: paneAlarms, current: paneCurrent, zero: paneZero, comm: paneComm, temp: paneTemp, net: paneNet, wifi: paneWifi, cloud: paneCloud, update: paneUpdate })[st.pane](pane);
  }

  const reloadButton = () => h("button", { class: "btn", onclick: async () => { state.settings.draft = null; await buildSettings(); toast("저장된 설정으로 되돌렸습니다"); } }, "되돌리기");

  function paneChannels(pane) {
    const c = state.settings.draft;
    const unitSeg = h("div", { class: "seg" });
    const drawSeg = () => unitSeg.replaceChildren(...Object.keys(P_LABEL).map((u) => h("button", { class: c.display.pressure_unit === u ? "on" : "", onclick: () => { c.display.pressure_unit = u; drawSeg(); } }, P_LABEL[u])));
    drawSeg();
    pane.append(
      h("div", { class: "title" }, "채널 범위·표시 단위"),
      h("table", { class: "settable" },
        h("thead", {}, h("tr", {}, h("th", {}, "채널"), h("th", {}, "국번"), h("th", {}, "4 mA일 때 값"), h("th", {}, "20 mA일 때 값"), h("th", {}, "단위"))),
        h("tbody", {}, CH_KEYS.filter((k) => c.channels[k]).map((k) => {
          const ch = c.channels[k];
          return h("tr", {}, h("td", {}, `${k} ${ch.name}`), h("td", {}, ch.unit_id),
            h("td", {}, numField(`${ch.name} — 4 mA일 때 값`, () => ch.min, (v) => { ch.min = v; }, { unit: UNIT_TEXT[ch.unit] || ch.unit })),
            h("td", {}, numField(`${ch.name} — 20 mA일 때 값`, () => ch.max, (v) => { ch.max = v; }, { unit: UNIT_TEXT[ch.unit] || ch.unit })),
            h("td", {}, UNIT_TEXT[ch.unit] || ch.unit));
        }))),
      h("div", { class: "setrow" }, h("span", {}, "압력 표시 단위"), unitSeg),
      h("div", { class: "note" }, "센서의 측정 범위에 맞춰 넣습니다. 압력 표시 단위는 화면, 경보 기준, CSV에 함께 적용됩니다."),
      h("div", { class: "foot" }, reloadButton(), h("button", { class: "btn primary", onclick: () => saveDraft("채널 범위와 표시 단위를 저장할까요?") }, "저장")));
  }

  function paneAlarms(pane) {
    const a = state.settings.draft.alarms;
    // 압력 기준은 bar로 저장하고, 화면에서는 표시 단위로 보여 주고 고친다
    const pu = state.settings.draft.display.pressure_unit;
    const pl = P_LABEL[pu], pf = P_FACTOR[pu];
    const r4 = (v) => Number(v.toPrecision(4));
    const rows = [
      ["temp_high_c", "수온 높음", "℃", 0, 100], ["flow_low_lpm", "유량 낮음 (시험 중)", "L/min", 0, 1000],
      ["dp_high_bar", "차압 높음", pl, 0.001, 10000, pf], ["p_in_high_bar", "전단 압력 높음", pl, 0.001, 10000, pf],
      ["wire_break_mA", "단선 판정 전류", "mA", 0, 4], ["over_range_mA", "범위 초과 판정 전류", "mA", 20, 25],
      ["module_timeout_s", "모듈 무응답 시간", "초", 1, 600], ["temp_timeout_s", "수온 센서 무응답 시간", "초", 1, 600],
    ];
    pane.append(
      h("div", { class: "title" }, "경보 기준"),
      h("div", { class: "grid2" }, rows.map(([key, label, unit, min, max, f = 1]) =>
        h("div", { class: "setrow" }, h("span", {}, `${label} (${unit})`), numField(label, () => r4(a[key] * f), (v) => { a[key] = f === 1 ? v : Number((v / f).toPrecision(7)); }, { unit, min, max })))),
      h("div", { class: "note" }, "펌프 허용 수온은 45 ℃입니다. 경보는 조건이 5초 이상 정상이면 풀립니다. 소리는 나지 않고 화면에만 표시됩니다."),
      h("div", { class: "foot" }, reloadButton(), h("button", { class: "btn primary", onclick: () => saveDraft("경보 기준을 저장할까요?") }, "저장")));
  }

  function paneCurrent(pane) {
    const st = state.settings;
    const cal = st.cal;
    const ch = st.draft.channels[cal.channel];
    const liveVal = h("span", { class: "num" }, "--");
    const seg = h("div", { class: "seg" }, CH_KEYS.filter((k) => st.draft.channels[k]).map((k) => h("button", { class: cal.channel === k ? "on" : "", onclick: () => { st.cal = { channel: k, m4: null, m20: null }; buildSettings(); } }, `${k} ${st.draft.channels[k].name}`)));
    const capture = async (which) => {
      try {
        const m = await api.get(`/api/calibration/measure?channel=${cal.channel}`);
        cal[which] = m.ma_measured;
        buildSettings();
      } catch (e) { fail(e); }
    };
    const save = async () => {
      const ok = await Keyboard.confirmDialog({ message: `${cal.channel} ${ch.name}의 전류 보정값을 저장할까요?`, sub: `4 mA 측정 ${fmt(cal.m4, 3)} mA · 20 mA 측정 ${fmt(cal.m20, 3)} mA`, ok: "저장" });
      if (!ok) return;
      try {
        const r = await api.post("/api/calibration/current", { channel: cal.channel, measured_at_4: cal.m4, measured_at_20: cal.m20 });
        st.cal = { channel: cal.channel, m4: null, m20: null };
        st.draft = null;
        await buildSettings();
        toast(`저장했습니다 (gain ${r.after.cal_gain}, offset ${r.after.cal_offset_mA} mA)`);
      } catch (e) { fail(e); }
    };
    const clear = async () => {
      const ok = await Keyboard.confirmDialog({ message: `${cal.channel} ${ch.name}의 전류 보정을 지울까요?`, sub: "gain 1, offset 0으로 되돌립니다.", ok: "지우기", danger: true });
      if (!ok) return;
      try {
        const fresh = await api.get("/api/config");
        fresh.channels[cal.channel].cal_gain = 1.0;
        fresh.channels[cal.channel].cal_offset_mA = 0.0;
        await api.put("/api/config", fresh);
        st.draft = null;
        await buildSettings();
        toast("보정을 지웠습니다");
      } catch (e) { fail(e); }
    };
    pane.append(
      h("div", { class: "title" }, "전류 2점 보정"),
      seg,
      h("div", { class: "setrow" }, h("span", {}, "지금 측정되는 전류 (보정 전, 최근 5초 평균)"), h("span", { style: "font-size:30px;font-weight:700" }, liveVal, h("span", { class: "muted", style: "font-size:18px" }, " mA"))),
      h("div", { class: "steps" },
        h("div", { class: "step" + (cal.m4 !== null ? " done" : "") }, h("span", { class: "no" }, "1"), h("span", { class: "txt" }, "센서 대신 기준 전류 4 mA를 넣고, 값이 안정되면 누르세요"), h("span", { class: "val" }, cal.m4 === null ? "" : fmt(cal.m4, 3)), h("button", { class: "btn", onclick: () => capture("m4") }, "4 mA 잡기")),
        h("div", { class: "step" + (cal.m20 !== null ? " done" : "") }, h("span", { class: "no" }, "2"), h("span", { class: "txt" }, "기준 전류 20 mA를 넣고, 값이 안정되면 누르세요"), h("span", { class: "val" }, cal.m20 === null ? "" : fmt(cal.m20, 3)), h("button", { class: "btn", onclick: () => capture("m20") }, "20 mA 잡기")),
        h("div", { class: "step" }, h("span", { class: "no" }, "3"), h("span", { class: "txt" }, "두 값을 잡았으면 보정값을 저장하세요"), h("button", { class: "btn primary", disabled: cal.m4 === null || cal.m20 === null, onclick: save }, "보정값 저장"))),
      h("div", { class: "foot" }, h("span", { class: "note" }, `현재 보정: gain ${ch.cal_gain}, offset ${ch.cal_offset_mA} mA`), h("button", { class: "btn", onclick: clear }, "보정 지우기")));
    const tick = async () => {
      try { liveVal.textContent = fmt((await api.get(`/api/calibration/measure?channel=${cal.channel}`)).ma_measured, 3); } catch (e) { liveVal.textContent = "--"; }
    };
    tick();
    paneTimer = setInterval(tick, 1000);
  }

  function paneZero(pane) {
    const st = state.settings;
    const refs = {};
    const stat = (key) => { refs[key] = h("span", {}, "--"); return h("div", { class: "stat" }, h("div", { class: "label" }, QUANT[key].name), h("div", { class: "v" }, refs[key], h("small", {}, QUANT[key].unit()))); };
    const result = h("div", { class: "note" });
    const run = async (force) => {
      try {
        const r = await api.post("/api/calibration/zero", { force });
        st.draft = null;
        await loadConfig();
        result.textContent = `맞추기 전 차압 ${fmt(r.dp_before_bar, 4)} bar → 0. 영점 보정값 PT1 ${r.zero_after.PT1}, PT2 ${r.zero_after.PT2}`;
        toast("영점을 맞췄습니다");
      } catch (e) {
        if (e.status === 409 && !force && e.message.includes("유량")) {
          const go = await Keyboard.confirmDialog({ message: e.message, sub: "펌프가 도는 중에 맞추면 필터의 실제 차압까지 지워집니다.\n그래도 진행할까요?", ok: "그래도 진행", danger: true });
          if (go) await run(true);
        } else fail(e);
      }
    };
    const start = async () => {
      const ok = await Keyboard.confirmDialog({ message: "영점을 맞출까요?", sub: "최근 10초 평균으로 전단·후단 압력의 영점을 조정해 차압이 0이 되게 합니다.\n펌프를 멈추고 유량이 0인 상태에서 하세요.", ok: "영점 맞춤" });
      if (ok) await run(false);
    };
    const clear = async () => {
      const ok = await Keyboard.confirmDialog({ message: "영점 보정값을 지울까요?", sub: "PT1·PT2의 영점 보정값을 0으로 되돌립니다.", ok: "지우기", danger: true });
      if (!ok) return;
      try {
        const fresh = await api.get("/api/config");
        fresh.channels.PT1.zero = 0;
        fresh.channels.PT2.zero = 0;
        await api.put("/api/config", fresh);
        st.draft = null;
        await loadConfig();
        result.textContent = "영점 보정값을 0으로 되돌렸습니다";
      } catch (e) { fail(e); }
    };
    pane.append(
      h("div", { class: "title" }, "영점 맞춤"),
      h("div", { class: "note" }, "펌프를 멈춰 물이 흐르지 않으면 전단과 후단의 압력이 같아야 합니다. 이때 두 센서의 차이를 0으로 맞춥니다."),
      h("div", { class: "stat-row" }, stat("p_in_bar"), stat("p_out_bar"), stat("dp_bar"), stat("flow_lpm")),
      result,
      h("div", { class: "foot" }, h("button", { class: "btn", onclick: clear }, "영점 지우기"), h("button", { class: "btn primary big", onclick: start }, "영점 맞춤")));
    const tick = () => { const v = values(); for (const k of Object.keys(refs)) refs[k].textContent = v ? qtext(k, v[k]) : "--"; };
    tick();
    paneTimer = setInterval(tick, 1000);
  }

  function paneComm(pane) {
    const body = h("tbody");
    const tbody = h("tbody");
    const info = h("div", { class: "note" });
    pane.append(
      h("div", { class: "title" }, "통신 점검"),
      h("table", { class: "settable" }, h("thead", {}, h("tr", {}, h("th", {}, "모듈"), h("th", {}, "국번"), h("th", {}, "전류 (mA)"), h("th", {}, "원시값"), h("th", {}, "응답 (ms)"), h("th", {}, "오류 횟수"), h("th", {}, "상태"))), body),
      h("table", { class: "settable" }, h("thead", {}, h("tr", {}, h("th", {}, "수온 센서"), h("th", {}, "고유번호"), h("th", {}, "수온 (℃)"), h("th", {}, "마지막 읽기"), h("th", {}, "상태"))), tbody),
      h("div", { class: "foot" }, info, h("span")));
    const tick = async () => {
      try {
        const d = await api.get("/api/diagnostics");
        body.replaceChildren(...d.modules.map((m) => h("tr", {}, h("td", {}, `${m.key} ${m.name}`), h("td", {}, m.unit_id), h("td", {}, fmt(m.ma, 3)), h("td", {}, fmt(m.raw, 0)), h("td", {}, fmt(m.last_response_ms, 1)), h("td", {}, m.error_count),
          h("td", {}, h("span", { class: "badge " + (m.state === "ok" ? "ok" : "bad") }, m.state === "ok" ? "정상" : STATE_TEXT[m.state] + (m.failing_s ? ` ${Math.round(m.failing_s)}초` : ""))))));
        const sensors = d.temperature_sensors.filter((s) => s.assigned);
        tbody.replaceChildren(...sensors.map((s) => h("tr", {}, h("td", {}, s.assigned === "TT1" ? "TT1 필터 입구" : "TT2 저수조"), h("td", {}, s.w1_id), h("td", {}, fmt(s.temp_c, 2)), h("td", {}, s.last_ok_age_s === null ? "-" : `${fmt(s.last_ok_age_s, 1)}초 전`),
          h("td", {}, h("span", { class: "badge " + (s.temp_c !== null ? "ok" : "bad") }, s.temp_c !== null ? "정상" : s.present ? "무응답" : "센서 없음")))));
        info.textContent = `통신 포트 ${d.serial_port} · 수집 ${d.timing.cycles}주기 · 주기 초과 ${d.timing.overruns}회 · 한 주기 최대 ${fmt(d.timing.max_cycle_ms, 0)} ms`;
      } catch (e) { info.textContent = "점검 값을 불러오지 못했습니다"; }
    };
    tick();
    paneTimer = setInterval(tick, 1000);
  }

  // 망 연결: 이더넷은 선을 꽂으면 자동, 와이파이는 골라서 비밀번호를 넣는다
  function paneWifi(pane) {
    const devBox = h("div", { class: "steps" });
    const list = h("div", { class: "wifilist" });
    const info = h("div", { class: "note" });
    const scanBtn = h("button", { class: "btn" }, "와이파이 찾기");
    const alive = () => state.page === "settings" && state.settings.pane === "wifi";
    const drawStatus = (st) => {
      if (!st.available) { devBox.replaceChildren(h("div", { class: "muted" }, "이 기기에서는 망 설정을 지원하지 않습니다. 라즈베리파이 본체에서 쓸 수 있습니다.")); scanBtn.disabled = true; return; }
      devBox.replaceChildren(...(st.devices.length ? st.devices : [{ type_text: "망 장치", connected: false, addresses: [] }]).map((d) => h("div", { class: "step" + (d.connected ? " done" : "") },
        h("div", { class: "no" }, d.connected ? "✓" : "–"),
        h("div", { class: "txt" }, d.type_text + (d.connected && d.type === "wifi" && d.name ? ` (${d.name})` : "")),
        h("div", { class: d.connected ? "" : "muted" }, d.connected ? (d.addresses[0] || "주소 받는 중") : d.type === "ethernet" ? "선이 꽂혀 있지 않음" : "연결 안 됨"))));
    };
    const loadStatus = async () => { try { const st = await api.get("/api/network"); if (alive()) drawStatus(st); } catch (e) { /* 다음 주기에 다시 */ } };
    const connect = async (n) => {
      let password = null;
      if (n.secured) {
        password = await Keyboard.textInput({ label: `${n.ssid} 비밀번호`, value: "", maxLength: 63, lang: "en" });
        if (password === null || password === undefined) return;
        if (password.length < 8) { toast("비밀번호는 8자 이상입니다", true); return; }
      } else if (!(await Keyboard.confirmDialog({ message: `${n.ssid}에 연결할까요?`, sub: "비밀번호가 없는 와이파이입니다.", ok: "연결" }))) return;
      info.textContent = `${n.ssid}에 연결하는 중… (최대 45초)`;
      try {
        drawStatus(await api.post("/api/network/wifi", { ssid: n.ssid, password }));
        toast(`${n.ssid}에 연결했습니다`);
        info.textContent = "";
        scan();
      } catch (e) { info.textContent = ""; fail(e); }
    };
    const scan = async () => {
      scanBtn.disabled = true;
      info.textContent = "주변 와이파이를 찾는 중…";
      try {
        const found = await api.get("/api/network/wifi");
        if (!alive()) return;
        list.replaceChildren(...found.slice(0, 5).map((n) => h("button", { class: "wifi" + (n.in_use ? " on" : ""), onclick: () => connect(n) },
          h("span", { class: "ssid" }, n.ssid), n.in_use ? h("span", { class: "badge ok" }, "연결됨") : "", h("span", { class: "muted" }, n.secured ? "비밀번호" : "열림"), h("span", { class: "num muted" }, `${n.signal}%`))));
        info.textContent = found.length ? "연결할 와이파이를 누르세요. 세기가 센 것부터 5개까지 보입니다." : "와이파이를 찾지 못했습니다.";
      } catch (e) { info.textContent = e.message; }
      scanBtn.disabled = false;
    };
    scanBtn.onclick = scan;
    pane.append(
      h("div", { class: "title" }, "망 연결"),
      h("div", { class: "note" }, "이더넷은 랜선을 꽂으면 자동으로 연결됩니다. 와이파이는 아래에서 골라 연결합니다. 한 번 연결하면 전원을 껐다 켜도 다시 연결됩니다."),
      devBox, list, h("div", { class: "foot" }, info, scanBtn));
    loadStatus();
    paneTimer = setInterval(loadStatus, 3000);
  }

  // 외부 저장: 인터넷 너머 DB로 올리기와 연결 코드
  async function paneCloud(pane) {
    const STATE = { off: ["꺼짐", ""], unconfigured: ["주소·키가 설정되지 않음", "bad"], connecting: ["연결 중", ""], ok: ["올리는 중 (정상)", "ok"], error: ["올리지 못함", "bad"] };
    const badge = h("span", { class: "badge" });
    const code = h("div", { class: "bigcode" }, "----");
    const codeNote = h("div", { class: "note" });
    const detail = h("div", { class: "note" });
    const seg = h("div", { class: "seg" });
    const alive = () => state.page === "settings" && state.settings.pane === "cloud";
    const setEnabled = async (on) => {
      const ok = await Keyboard.confirmDialog({
        message: on ? "외부 저장을 켤까요?" : "외부 저장을 끌까요?",
        sub: on ? "시험 기록과 측정값을 인터넷 너머의 저장소에도 올립니다.\n인터넷이 끊기면 모아 두었다가 다시 올립니다." : "장치 안에는 계속 저장됩니다. 이미 올린 자료는 지워지지 않습니다.",
        ok: on ? "켜기" : "끄기",
      });
      if (!ok) return;
      try { const cfg = await api.get("/api/config"); cfg.cloud.enabled = on; await api.put("/api/config", cfg); state.settings.draft = null; tick(); } catch (e) { fail(e); }
    };
    const tick = async () => {
      let c;
      try { c = await api.get("/api/cloud"); } catch (e) { return; }
      if (!alive()) return;
      const [text, cls] = STATE[c.state];
      badge.textContent = text;
      badge.className = "badge " + cls;
      seg.replaceChildren(h("button", { class: c.enabled ? "" : "on", onclick: () => c.enabled && setEnabled(false) }, "끔"), h("button", { class: c.enabled ? "on" : "", onclick: () => c.enabled || setEnabled(true) }, "켬"));
      code.textContent = c.code || "----";
      codeNote.textContent = c.code
        ? `외부에서 볼 때 웹 화면에 이 코드를 넣습니다.${c.viewer_url ? " 주소: " + c.viewer_url : ""}`
        : c.state === "unconfigured" ? "설정 파일의 cloud.url과 cloud.key를 넣어야 합니다 (관리자)." : "외부 저장소에 처음 연결되면 코드가 나옵니다.";
      const parts = [];
      if (c.last_ok_at) parts.push(`마지막으로 올린 시각 ${c.last_ok_at.slice(11, 19)}`);
      if (c.pending_samples !== null && c.pending_samples !== undefined) parts.push(`아직 못 올린 측정값 ${c.pending_samples}건`);
      if (c.last_error) parts.push(c.last_error);
      detail.textContent = parts.join(" · ");
    };
    pane.append(
      h("div", { class: "title" }, "외부 저장"),
      h("div", { class: "note" }, "시험 기록·시험 중 측정값·경보를 인터넷 너머의 저장소에도 올립니다. 장치 안의 저장은 그대로이고, 인터넷이 끊겨도 시험은 계속 기록됩니다."),
      h("div", { class: "setrow" }, h("span", {}, "외부 저장"), seg),
      h("div", { class: "setrow" }, h("span", {}, "지금 상태"), badge),
      h("div", { class: "label" }, "연결 코드"), code, codeNote,
      h("div", { class: "foot" }, detail, h("span")));
    await tick();
    if (alive()) paneTimer = setInterval(tick, 2000);
  }

  async function paneNet(pane) {
    let net;
    try { net = await api.get("/api/system/network"); } catch (e) { pane.append(h("div", { class: "muted" }, "접속 정보를 불러오지 못했습니다")); return; }
    if (state.page !== "settings" || state.settings.pane !== "net") return;
    const pending = net.lan_access !== net.active;
    const setLan = async (on) => {
      const ok = await Keyboard.confirmDialog({
        message: on ? "다른 기기의 접속을 허용할까요?" : "다른 기기의 접속을 막을까요?",
        sub: on ? "같은 망의 PC·휴대폰 브라우저에서 이 화면을 보고 조작할 수 있게 됩니다.\n로그인이 없으므로 믿을 수 있는 사내망에서만 켜세요." : "이 본체의 화면에서만 볼 수 있게 됩니다.",
        ok: on ? "허용" : "막기",
      });
      if (!ok) return;
      try {
        const cfg = await api.get("/api/config");
        cfg.server.lan_access = on;
        await api.put("/api/config", cfg);
        state.settings.draft = null;
        buildSettings();
      } catch (e) { fail(e); }
    };
    const restart = async () => {
      const ok = await Keyboard.confirmDialog({ message: "프로그램을 다시 시작할까요?", sub: "몇 초 동안 값이 기록되지 않습니다. 화면은 저절로 다시 연결됩니다.", ok: "다시 시작" });
      if (!ok) return;
      try { await api.post("/api/system/restart"); toast("다시 시작하는 중입니다"); setTimeout(() => { if (state.page === "settings") { state.settings.draft = null; buildSettings(); } }, 8000); } catch (e) { fail(e); }
    };
    pane.append(
      h("div", { class: "title" }, "다른 기기 접속"),
      h("div", { class: "note" }, "같은 망에 있는 PC나 휴대폰의 웹브라우저에서 이 화면을 그대로 볼 수 있습니다. 외부망(인터넷)에서는 접속할 수 없습니다."),
      h("div", { class: "setrow" }, h("span", {}, "다른 기기의 접속"),
        h("div", { class: "seg" }, h("button", { class: net.lan_access ? "" : "on", onclick: () => net.lan_access && setLan(false) }, "막음"), h("button", { class: net.lan_access ? "on" : "", onclick: () => net.lan_access || setLan(true) }, "허용"))),
      h("div", { class: "setrow" }, h("span", {}, "지금 상태"), h("span", { class: "badge " + (net.active ? "ok" : "") }, net.active ? "접속 허용 중" : "이 본체에서만 열림")));
    if (net.active || net.lan_access) {
      pane.append(h("div", { class: "label" }, pending ? "다시 시작한 뒤 브라우저 주소창에 넣을 주소" : "브라우저 주소창에 넣을 주소"),
        ...(net.addresses.length ? net.addresses.map((a) => h("div", { class: "netaddr num" }, a)) : [h("div", { class: "muted" }, "망에 연결되어 있지 않습니다. 랜선이나 와이파이를 확인하세요.")]));
    }
    pane.append(h("div", { class: "foot" },
      h("div", { class: "note" }, pending ? "바꾼 내용은 프로그램을 다시 시작해야 적용됩니다. 시험 중에는 다시 시작할 수 없습니다." : ""),
      pending ? h("button", { class: "btn primary", onclick: restart }, "지금 다시 시작") : h("span")));
  }

  // ---------- 설정 > 프로그램 갱신 ----------
  const UPDATE_RESULT = { up_to_date: ["최신", "ok"], updated: ["갱신함", "ok"], available: ["새 판 있음", "warn"], running: ["갱신 중", "warn"], failed: ["실패", "bad"], rolled_back: ["되돌림", "bad"] };
  async function paneUpdate(pane) {
    const mine = () => state.page === "settings" && state.settings.pane === "update";
    const verText = (u) => (u.commit ? `${u.commit.slice(0, 7)}${u.installed_at ? ` · ${u.installed_at.slice(0, 16).replace("T", " ")} 설치` : ""}` : "알 수 없음 (개발 실행)");
    const version = h("span", { class: "num" }, "--");
    const badge = h("span", { class: "badge" }, "--");
    const message = h("div", { class: "note" });
    const seg = h("div", { class: "seg" });
    const setAuto = async (on) => {
      const ok = await Keyboard.confirmDialog({
        message: on ? "자동 갱신을 켤까요?" : "자동 갱신을 끌까요?",
        sub: on ? "새 판이 나오면 스스로 설치합니다. 시험 중에는 설치하지 않습니다." : "새 판이 나와도 설치하지 않습니다. 이 화면의 「지금 갱신」으로만 설치합니다.",
        ok: on ? "켜기" : "끄기",
      });
      if (!ok) return;
      try {
        const cfg = await api.get("/api/config");
        cfg.update = { auto: on };
        await api.put("/api/config", cfg);
        state.settings.draft = null;
        tick();
      } catch (e) { fail(e); }
    };
    const runNow = async () => {
      const ok = await Keyboard.confirmDialog({ message: "지금 새 판을 확인하고 설치할까요?", sub: "새 판이 있으면 프로그램이 다시 시작됩니다. 1~2분 걸리고, 그동안 값이 기록되지 않습니다.", ok: "지금 갱신" });
      if (!ok) return;
      try { await api.post("/api/system/update"); toast("갱신을 시작했습니다"); } catch (e) { fail(e); }
    };
    const tick = async () => {
      let u;
      try { u = await api.get("/api/system/update"); } catch (e) { return; }
      if (!mine()) return;
      version.textContent = verText(u);
      const s = u.status;
      const [text, cls] = (s && UPDATE_RESULT[s.result]) || ["아직 확인 안 함", ""];
      badge.textContent = text;
      badge.className = "badge " + cls;
      message.textContent = s ? `${s.message} (${s.checked_at.slice(0, 16).replace("T", " ")} 확인)` : "켠 뒤 10분쯤 지나면 처음 확인합니다.";
      seg.replaceChildren(h("button", { class: u.auto ? "" : "on", onclick: () => u.auto && setAuto(false) }, "끔"), h("button", { class: u.auto ? "on" : "", onclick: () => u.auto || setAuto(true) }, "켬"));
    };
    pane.append(
      h("div", { class: "title" }, "프로그램 갱신"),
      h("div", { class: "note" }, "인터넷에 연결되어 있으면 6시간마다 새 판이 있는지 확인합니다. 시험 중에는 설치하지 않고, 설치한 뒤 프로그램이 응답하지 않으면 이전 판으로 되돌립니다. 설정과 데이터는 그대로 남습니다."),
      h("div", { class: "setrow" }, h("span", {}, "지금 판"), version),
      h("div", { class: "setrow" }, h("span", {}, "자동 갱신"), seg),
      h("div", { class: "setrow" }, h("span", {}, "마지막 확인"), badge),
      message,
      h("div", { class: "foot" }, h("span"), h("button", { class: "btn primary", onclick: runNow }, "지금 갱신")));
    await tick();
    if (mine()) paneTimer = setInterval(tick, 3000);
  }

  function paneTemp(pane) {
    const st = state.settings;
    const cfgTemp = st.draft.temperature;
    if (!st.tempDraft) st.tempDraft = { TT1: cfgTemp.TT1.w1_id, TT2: cfgTemp.TT2.w1_id };
    const draft = st.tempDraft;
    const body = h("tbody");
    const changed = () => draft.TT1 !== cfgTemp.TT1.w1_id || draft.TT2 !== cfgTemp.TT2.w1_id;
    const saveBtn = h("button", { class: "btn primary", onclick: async () => {
      st.draft.temperature.TT1.w1_id = draft.TT1;
      st.draft.temperature.TT2.w1_id = draft.TT2;
      if (await saveDraft("수온 센서 지정을 저장할까요?")) { st.tempDraft = null; buildSettings(); }
      else { st.draft = null; st.tempDraft = draft; await loadConfig(); st.tempDraft = draft; }
    } }, "저장");
    const assign = (tag, id) => {
      const other = tag === "TT1" ? "TT2" : "TT1";
      if (draft[other] === id) draft[other] = draft[tag]; // 서로 바꾼다
      draft[tag] = id;
      tick();
    };
    pane.append(
      h("div", { class: "title" }, "수온 센서 지정"),
      h("div", { class: "note" }, "센서를 손으로 쥐어 수온이 오르는 쪽을 보고 필터 입구와 저수조를 구분해 지정합니다."),
      h("table", { class: "settable" }, h("thead", {}, h("tr", {}, h("th", {}, "고유번호"), h("th", {}, "수온 (℃)"), h("th", {}, "지정"), h("th", {}, ""), h("th", {}, ""))), body),
      h("div", { class: "foot" }, h("button", { class: "btn", onclick: () => { st.tempDraft = null; buildSettings(); } }, "되돌리기"), saveBtn));
    const tick = async () => {
      try {
        const d = await api.get("/api/diagnostics");
        const ids = [...new Set([...d.temperature_sensors.map((s) => s.w1_id), draft.TT1, draft.TT2])].slice(0, 5);
        const byId = Object.fromEntries(d.temperature_sensors.map((s) => [s.w1_id, s]));
        body.replaceChildren(...ids.map((id) => {
          const s = byId[id] || { present: false, temp_c: null };
          const tag = draft.TT1 === id ? "TT1 필터 입구" : draft.TT2 === id ? "TT2 저수조" : "-";
          return h("tr", {}, h("td", {}, id, s.present ? "" : h("span", { class: "badge bad", style: "margin-left:8px" }, "센서 없음")), h("td", {}, fmt(s.temp_c, 2)), h("td", {}, tag),
            h("td", {}, h("button", { class: "btn", disabled: draft.TT1 === id, onclick: () => assign("TT1", id) }, "필터 입구로")),
            h("td", {}, h("button", { class: "btn", disabled: draft.TT2 === id, onclick: () => assign("TT2", id) }, "저수조로")));
        }));
        saveBtn.disabled = !changed();
      } catch (e) { /* 다음 주기에 다시 */ }
    };
    tick();
    paneTimer = setInterval(tick, 1500);
  }

  // ---------- 상단·화면 전환 ----------
  function updateTop() {
    const now = new Date();
    $("#clock").textContent = `${pad2(now.getHours())}:${pad2(now.getMinutes())}:${pad2(now.getSeconds())}`;
    const live = state.live;
    const stale = isStale();
    const comm = $("#comm");
    let cls = "bad", text = "화면 연결 끊김";
    if (!stale && live) {
      const chBad = live.channels && Object.values(live.channels).some((c) => c.state === "no_response");
      const tBad = live.values && (live.values.temp_in_c === null || live.values.temp_tank_c === null);
      cls = chBad || tBad ? "warn" : "ok";
      text = chBad || tBad ? "통신 이상" : "통신 정상";
    }
    comm.className = "comm " + cls;
    $("#comm-text").textContent = text;
    $("#sim-badge").hidden = !(live && live.mode === "sim");
    const tp = $("#test-pill");
    tp.hidden = !(live && live.test);
    if (live && live.test) tp.textContent = `시험 중 ${hms(live.test.elapsed_s)}`;
    const alarms = !stale && live ? live.alarms : [];
    $("#alarm-pill").hidden = alarms.length === 0;
    $("#alarm-pill").textContent = `경보 ${alarms.length}건`;
    const band = $("#alarm-band");
    const wasHidden = band.hidden;
    band.hidden = alarms.length === 0;
    band.textContent = alarms.map((a) => a.message).join("  ·  ");
    if (wasHidden !== band.hidden) requestAnimationFrame(drawMonitorGraph);
  }

  function showPage(name) {
    state.page = name;
    clearInterval(paneTimer);
    paneTimer = null;
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.page === name));
    document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + name));
    if (name === "monitor") { updateMonitor(); requestAnimationFrame(drawMonitorGraph); }
    if (name === "test") { buildTest(); updateTest(); }
    if (name === "history") { buildHistory(); loadHistory(); }
    if (name === "settings") { state.settings.draft = null; buildSettings(); }
  }

  function refresh() {
    updateTop();
    if (state.page === "monitor") { updateMonitor(); drawMonitorGraph(); }
    if (state.page === "test") updateTest();
    promptInterrupted();
  }

  // ---------- 실시간 연결 ----------
  function connect() {
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/live`);
    ws.onopen = () => { state.connected = true; loadLiveHistory(); };
    ws.onmessage = (ev) => {
      const prevUnit = state.live && state.live.pressure_unit;
      state.live = JSON.parse(ev.data);
      // 프로그램이 새 판으로 바뀌었으면 화면 파일도 새로 읽는다
      if (state.build !== undefined && state.live.build !== state.build) { location.reload(); return; }
      state.build = state.live.build;
      state.lastMsgAt = Date.now();
      pushLive(state.live);
      if (prevUnit && prevUnit !== state.live.pressure_unit) { if (state.page === "history") buildHistory(); if (state.page === "test") buildTest(); drawMonitorHead(); }
      refresh();
    };
    ws.onclose = () => { state.connected = false; refresh(); setTimeout(connect, 2000); };
    ws.onerror = () => ws.close();
  }

  // ---------- 시작 ----------
  document.addEventListener("contextmenu", (e) => e.preventDefault());
  document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showPage(t.dataset.page)));
  // 1280×720으로 짠 화면을 브라우저 크기에 맞춰 통째로 늘리거나 줄인다 (본체 화면에서는 1배)
  function fitScreen() {
    // 가로 1280은 그대로 두고, 세로는 화면 비율에 맞춰 720~800 사이에서 늘린다 (800×480 화면이면 768)
    const height = Math.max(720, Math.min(800, Math.round((1280 * window.innerHeight) / window.innerWidth)));
    document.body.style.height = height + "px";
    const s = Math.min(window.innerWidth / 1280, window.innerHeight / height);
    document.body.style.transform = `translate(-50%, -50%) scale(${s})`;
  }
  window.addEventListener("resize", fitScreen);
  fitScreen();
  buildMonitor();
  updateTop();
  setInterval(refresh, 1000);
  connect();
  window.flowrig = { state, showPage }; // 점검용
})();
