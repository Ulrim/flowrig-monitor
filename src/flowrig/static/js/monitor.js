// 모니터링 화면: 큰 숫자 카드와 실시간 그래프.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, QUANT = FR.QUANT, $ = FR.$;

  // 카드가 붉어지는 경보 코드
  const CARD_ALARMS = {
    p_in_bar: ["PIN_HIGH", "WIRE_BREAK_PT1", "OVER_RANGE_PT1", "COMM_PT1"],
    p_out_bar: ["WIRE_BREAK_PT2", "OVER_RANGE_PT2", "COMM_PT2"],
    dp_bar: ["DP_HIGH"],
    flow_lpm: ["FLOW_LOW", "WIRE_BREAK_FT1", "OVER_RANGE_FT1", "COMM_FT1"],
    temp_in_c: ["TEMP_COMM_TT1"],
    temp_tank_c: ["TEMP_COMM_TT2"],
    cond_us: ["WIRE_BREAK_CT1", "OVER_RANGE_CT1", "COMM_CT1"],
    total_l: [],
  };
  const BIG = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c"];
  const SMALL = ["temp_tank_c", "cond_us", "total_l"];
  const TOP_MAX = 5, SIDE_MAX = 4;
  const mon = { cards: {}, shape: "", chart: null, head: null };

  // 추가한 센서만 놓는다. 직접 입력한 센서는 위의 빈자리, 그다음 오른쪽 칸에 차례로 들어간다.
  function layoutCards() {
    const extras = FR.extras().map((e, i) => ({ key: `extra${i}`, name: e.name }));
    const top = [...BIG.filter(FR.has).map((key) => ({ key, name: QUANT[key].name })), ...extras].slice(0, TOP_MAX);
    const side = [...SMALL.filter(FR.has).map((key) => ({ key, name: QUANT[key].name })), ...extras.filter((e) => !top.some((t) => t.key === e.key))].slice(0, SIDE_MAX);
    const shape = JSON.stringify([top, side]);
    if (shape === mon.shape) return;
    mon.shape = shape;
    mon.cards = {};
    const make = ({ key, name }, big) => {
      const value = h("span", { class: "num" }, "--"), unit = h("span", { class: "unit" }), st = h("div", { class: "state" });
      // 단위는 이름 줄 오른쪽에 둔다: kgf/cm²처럼 긴 단위에서도 큰 숫자가 잘리지 않는다
      const card = big ? h("div", { class: "card panel" }, h("div", { class: "head" }, h("div", { class: "name" }, name), unit), h("div", { class: "value" }, value), st)
        : h("div", { class: "small panel" }, h("div", { class: "name" }, name), h("div", { class: "value" }, value, unit), st);
      mon.cards[key] = { card, value, unit, st };
      return card;
    };
    mon.top.replaceChildren(...top.map((c) => make(c, true)),
      top.length < TOP_MAX ? h("button", { class: "card panel addcard", onclick: () => FR.openSettings("install", "sensorlist") }, "+ 센서 추가") : "");
    mon.side.replaceChildren(...side.map((c) => make(c, false)));
    mon.side.hidden = !side.length;
  }

  FR.buildMonitor = function buildMonitor() {
    const page = $("#page-monitor");
    mon.top = h("div", { class: "cards" });
    mon.side = h("div", { class: "side" });
    mon.shape = "";
    layoutCards();
    const head = h("div", { class: "graphhead" });
    const plotBox = h("div", { class: "plot" });
    if (mon.chart) mon.chart.destroy();
    mon.chart = FR.makeChart(plotBox, "clock");
    mon.head = head;
    FR.monPump = FR.pumpRow(); // 펌프를 연결했을 때만 보인다
    page.replaceChildren(mon.top, FR.monPump, h("div", { class: "mon-lower" }, h("div", { class: "graphbox panel" }, head, plotBox), mon.side));
    FR.drawMonitorHead();
    FR.monPump.update();
  };

  FR.drawMonitorHead = function drawMonitorHead() {
    const pick = (sec) => () => { state.graphRange = sec; mon.chart.clearPick(); FR.drawMonitorHead(); FR.drawMonitorGraph(); };
    const range = h("div", { class: "seg" },
      h("button", { class: state.graphRange === 600 ? "on" : "", onclick: pick(600) }, "10분"),
      h("button", { class: state.graphRange === 3600 ? "on" : "", onclick: pick(3600) }, "1시간"));
    mon.head.replaceChildren(
      FR.kindControls(state.graphKind, (k) => { state.graphKind = k; mon.chart.clearPick(); FR.drawMonitorHead(); FR.drawMonitorGraph(); }),
      range, FR.legend(state.graphKind));
  };

  FR.drawMonitorGraph = function drawMonitorGraph() {
    if (state.page !== "monitor" || !mon.chart) return;
    const now = FR.deviceNow(); // 보는 기기의 시계가 아니라 장치의 시계
    mon.chart.draw(state.graphKind, state.buf, now - state.graphRange, now);
  };

  FR.updateMonitor = function updateMonitor() {
    const v = FR.values();
    const stale = FR.isStale();
    const alarms = state.live && !stale ? state.live.alarms : [];
    const active = new Set(alarms.map((a) => a.code));
    // 수온 높음은 두 센서 가운데 기준을 넘은 쪽 카드만 붉게 한다(둘 다 아니면 더 뜨거운 쪽)
    const hot = new Set();
    const tempHigh = alarms.find((a) => a.code === "TEMP_HIGH");
    if (tempHigh && v) {
      const temps = [["temp_in_c", v.temp_in_c], ["temp_tank_c", v.temp_tank_c]].filter(([, t]) => t !== null);
      for (const [k, t] of temps) if (tempHigh.threshold !== null && t >= tempHigh.threshold) hot.add(k);
      if (!hot.size && temps.length) hot.add(temps.sort((a, b) => b[1] - a[1])[0][0]);
    }
    layoutCards();
    FR.extras().forEach((e, i) => {
      const c = mon.cards[`extra${i}`];
      if (!c) return;
      c.value.textContent = v ? FR.autoFmt(e.value) : "--";
      c.unit.textContent = e.unit;
      c.card.classList.toggle("missing", !stale && e.value === null);
      c.card.classList.toggle("stale", stale);
      c.st.textContent = !stale && e.value === null ? "값 없음" : "";
    });
    for (const key of [...BIG, ...SMALL]) {
      const c = mon.cards[key];
      if (!c) continue;
      c.value.textContent = v ? FR.qtext(key, v[key]) : "--";
      c.value.classList.toggle("long", c.value.textContent.length > 5); // 물이 멈추면 차압이 "-0.001"처럼 길어질 수 있다
      c.unit.textContent = QUANT[key].unit();
      const why = FR.whyMissing(key);
      const high = hot.has(key);
      c.card.classList.toggle("alarm", high || CARD_ALARMS[key].some((code) => active.has(code)));
      c.card.classList.toggle("missing", !!why);
      c.card.classList.toggle("stale", stale);
      c.st.textContent = stale ? "" : why || (high ? "수온 높음" : "");
    }
  };

  // 지난 1시간의 값을 불러와 그래프 뒤쪽을 채운다
  FR.loadLiveHistory = async function loadLiveHistory() {
    try {
      const now = FR.deviceNow();
      const [coarse, fine] = await Promise.all([
        FR.api.get(`/api/samples?from=${(now - 3600).toFixed(0)}&to=${(now - 600).toFixed(0)}`),
        FR.api.get(`/api/samples?from=${(now - 600).toFixed(0)}`),
      ]);
      // 끊긴 구간(정전·재시작)을 선으로 잇지 않게, 조각마다 제 간격으로 빈 점을 넣는다
      const parts = [FR.withGaps(coarse, coarse.step), FR.withGaps(fine, fine.step)];
      const buf = FR.emptyBuf();
      const append = (src, i, limit) => {
        const lastT = buf.t.length ? buf.t[buf.t.length - 1] : null;
        if (lastT !== null && src.t[i] <= lastT) return;
        if (lastT !== null && src.t[i] - lastT > limit) {
          buf.t.push(lastT + 0.5);
          for (const k of FR.SERIES_KEYS) buf[k].push(null);
        }
        buf.t.push(src.t[i]);
        for (const k of FR.SERIES_KEYS) buf[k].push(src[k][i]);
      };
      const coarseLimit = Math.max(2.5, (coarse.step || 1) * 2.5);
      for (let i = 0; i < parts[0].t.length; i++) append(parts[0], i, Infinity);
      for (let i = 0; i < parts[1].t.length; i++) append(parts[1], i, i === 0 ? coarseLimit : Infinity);
      // 불러오는 사이에 들어온 실시간 값을 뒤에 붙인다
      const live = state.buf;
      for (let i = 0; i < live.t.length; i++) append(live, i, 2.5);
      state.buf = buf;
      FR.drawMonitorGraph();
    } catch (e) { /* 다음 연결 때 다시 불러온다 */ }
  };

  FR.pushLive = function pushLive(msg) {
    if (!msg.ts || !msg.values) return;
    const t = Date.parse(msg.ts) / 1000;
    if (!Number.isFinite(t)) return;
    let b = state.buf;
    const lastT = b.t.length ? b.t[b.t.length - 1] : null;
    if (lastT !== null && t <= lastT) {
      if (lastT - t < 5) return; // 같은 값이 다시 온 것
      // 장치 시계가 뒤로 갔다(시각을 맞췄다). 옛 시각의 점은 버리고 새로 쌓는다
      b = state.buf = FR.emptyBuf();
    } else if (lastT !== null && t - lastT > 2.5) {
      // 값이 2.5초 넘게 끊겼으면 선을 잇지 않도록 빈 점을 넣는다
      b.t.push(lastT + 1);
      for (const k of FR.SERIES_KEYS) b[k].push(null);
    }
    b.t.push(t);
    for (const k of FR.SERIES_KEYS) b[k].push(msg.values[k]);
    const cut = t - 3700;
    let drop = 0;
    while (drop < b.t.length && b.t[drop] < cut) drop++;
    if (drop > 300) {
      b.t.splice(0, drop);
      for (const k of FR.SERIES_KEYS) b[k].splice(0, drop);
    }
  };
})();
