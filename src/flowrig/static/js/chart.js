// 그래프: uPlot을 감싸서 그리기, 끊긴 구간 표시, 눌러서 값 읽기를 맡는다.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, QUANT = FR.QUANT;
  const CSS = getComputedStyle(document.documentElement);
  const color = (FR.color = (name) => CSS.getPropertyValue(name).trim());

  FR.KINDS = {
    pressure: {
      label: "압력·차압",
      series: [
        { key: "p_in_bar", label: "전단", color: "--c1" },
        { key: "p_out_bar", label: "후단", color: "--c2" },
        { key: "dp_bar", label: "차압(오른쪽)", color: "--c3", scale: "dp" },
      ],
      minPad: () => 0.03 * FR.P_FACTOR[FR.punit()],
      axis: () => FR.P_LABEL[FR.punit()],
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

  // 값이 끊긴 구간을 선으로 잇지 않도록 빈 점을 끼워 넣는다.
  // step: 점 사이의 정상 간격(초). 간격이 그 2.5배(최소 2.5초)를 넘으면 끊긴 것으로 본다.
  FR.withGaps = function withGaps(data, step, xKey = "t") {
    const s = step || 1;
    const limit = Math.max(2.5, s * 2.5);
    const x = data[xKey] || [];
    const out = FR.emptyBuf();
    for (let i = 0; i < x.length; i++) {
      if (i > 0 && x[i] - x[i - 1] > limit) {
        out.t.push(x[i - 1] + Math.min(s, 1));
        for (const k of FR.SERIES_KEYS) out[k].push(null);
      }
      out.t.push(x[i]);
      for (const k of FR.SERIES_KEYS) out[k].push(data[k] ? data[k][i] : null);
    }
    return out;
  };

  const tickDigits = (incr, max) => Math.max(0, Math.min(max, Math.ceil(-Math.log10(incr) - 1e-9)));

  // box 안에 그래프를 그린다. xKind: "clock"(장치 시각) | "elapsed"(시험 경과 시간)
  FR.makeChart = function makeChart(box, xKind = "clock") {
    let plot = null;
    let sig = "";
    let last = null; // 마지막으로 그린 것 { kindName, data }
    let pickT = null; // 눌러서 고른 때
    let pressing = false;
    const empty = h("div", { class: "empty" }, "표시할 값이 없습니다");
    const line = h("div", { class: "pickline", hidden: true });
    const readout = h("button", { class: "readout", hidden: true });
    readout.addEventListener("click", () => { pickT = null; renderPick(); });
    const xText = (t) => (xKind === "elapsed" ? `경과 ${FR.hms(t)}` : FR.clockText(t));

    function renderPick() {
      const off = () => { line.hidden = true; readout.hidden = true; };
      if (pickT === null || !plot || !last || !last.data.t.length) return off();
      const kind = FR.KINDS[last.kindName];
      const t = last.data.t;
      // 고른 때와 가장 가까운, 값이 있는 점
      let best = -1;
      for (let i = 0; i < t.length; i++) {
        if (!kind.series.some((s) => last.data[s.key][i] !== null && last.data[s.key][i] !== undefined)) continue;
        if (best < 0 || Math.abs(t[i] - pickT) < Math.abs(t[best] - pickT)) best = i;
        else if (t[i] > pickT) break;
      }
      if (best < 0) return off();
      const x = plot.valToPos(t[best], "x");
      if (x < -1 || x > plot.over.offsetWidth + 1) { pickT = null; return off(); }
      line.style.left = `${x}px`;
      line.hidden = false;
      readout.replaceChildren(
        h("b", {}, xText(t[best])),
        ...kind.series.map((s) => h("span", {}, h("i", { style: `background:${color(s.color)}` }), `${QUANT[s.key].short} `, h("b", {}, FR.qtext(s.key, last.data[s.key][best])))),
        h("span", { class: "muted" }, kind.axis()), h("span", { class: "x" }, "닫기"));
      readout.hidden = false;
    }
    function pickAt(clientX) {
      if (!plot || !last) return;
      const r = plot.over.getBoundingClientRect();
      const scale = r.width / plot.over.offsetWidth || 1; // 화면 전체가 줄어 있으면 그만큼 되돌린다
      const x = (clientX - r.left) / scale;
      if (x < 0 || x > plot.over.offsetWidth) return;
      pickT = plot.posToVal(x, "x");
      renderPick();
    }
    box.addEventListener("pointerdown", (ev) => {
      if (ev.target.closest(".readout")) return;
      pressing = true;
      pickAt(ev.clientX);
    });
    box.addEventListener("pointermove", (ev) => { if (pressing) pickAt(ev.clientX); });
    for (const name of ["pointerup", "pointercancel", "pointerleave"]) box.addEventListener(name, () => { pressing = false; });

    function draw(kindName, data, xmin, xmax) {
      const kind = FR.KINDS[kindName];
      const w = box.clientWidth, ht = box.clientHeight;
      if (w < 50 || ht < 50) return;
      const cols = [data.t, ...kind.series.map((s) => data[s.key].map(QUANT[s.key].conv))];
      let visible = false;
      for (let i = 0; i < data.t.length && !visible; i++) visible = data.t[i] >= xmin && data.t[i] <= xmax;
      empty.hidden = visible;
      last = { kindName, data };
      const newSig = [kindName, FR.punit(), w, ht].join("|");
      if (!plot || sig !== newSig) {
        if (plot) plot.destroy();
        sig = newSig;
        const padRange = (u, min, max) => {
          if (min === null || max === null) return [0, 1];
          const pad = Math.max((max - min) * 0.15, kind.minPad());
          return [min - pad, max + pad];
        };
        const font = "22px sans-serif";
        const axisBase = { stroke: color("--muted"), font, ticks: { stroke: color("--line") }, grid: { stroke: color("--line"), width: 1 } };
        const yValues = (maxDigits) => (u, splits, axisIdx, space, incr) => { const d = tickDigits(incr, maxDigits); return splits.map((v) => v.toFixed(d)); };
        const hasDp = kind.series.some((s) => s.scale === "dp");
        const opts = {
          width: w, height: ht, cursor: { show: false }, legend: { show: false }, padding: [14, hasDp ? 4 : 22, 0, 0],
          scales: { x: { time: true }, y: { range: padRange }, dp: { range: padRange } },
          axes: [
            { ...axisBase, size: 40, space: 150, values: (u, splits, axisIdx, space, incr) => splits.map((t) => (xKind === "elapsed" ? (incr < 60 ? FR.hms(t) : FR.hms(t).slice(0, 5)) : FR.clockText(t, incr < 60))) },
            { ...axisBase, size: 84, space: 44, values: yValues(3) },
            ...(hasDp ? [{ ...axisBase, scale: "dp", side: 1, size: 84, space: 44, grid: { show: false }, stroke: color("--c3"), values: yValues(4) }] : []),
          ],
          series: [{}, ...kind.series.map((s) => ({ stroke: color(s.color), width: 2.5, scale: s.scale || "y", spanGaps: false, points: { show: false } }))],
        };
        box.replaceChildren(empty, readout);
        plot = new uPlot(opts, cols, box);
        plot.over.append(line);
      } else {
        plot.setData(cols, false);
      }
      plot.setScale("x", { min: xmin, max: xmax });
      renderPick();
    }
    // 화면에서 떼어 낼 때 반드시 부른다. 안 부르면 캔버스와 이벤트가 남아 메모리가 샌다.
    function destroy() {
      if (plot) plot.destroy();
      plot = null;
      last = null;
      sig = "";
      box.replaceChildren();
    }
    return { draw, destroy, clearPick: () => { pickT = null; renderPick(); } };
  };

  FR.kindControls = function kindControls(current, onChange) {
    const seg = h("div", { class: "seg" });
    for (const [name, kind] of Object.entries(FR.KINDS)) {
      seg.append(h("button", { class: name === current ? "on" : "", onclick: () => onChange(name) }, kind.label));
    }
    return seg;
  };
  FR.legend = (kindName) => h("div", { class: "legend" },
    FR.KINDS[kindName].series.map((s) => h("span", {}, h("i", { style: `background:${color(s.color)}` }), s.label)),
    h("span", { class: "unit" }, FR.KINDS[kindName].axis()));
})();
