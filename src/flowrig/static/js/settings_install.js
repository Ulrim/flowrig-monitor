// 설정 > 설치·점검: 센서 범위, 영점 맞춤, 수온 센서 지정, 통신 점검, 전류 보정.
// 장치를 처음 설치하거나 센서를 바꿨을 때 쓰는 화면이다. '처음 설정' 안내도 이 칸들을 그대로 쓴다.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, api = FR.api, PANES = FR.PANES, QUANT = FR.QUANT;
  const CH_KEYS = ["PT1", "PT2", "FT1", "CT1"];
  const usedCh = (cfg) => CH_KEYS.filter((k) => cfg.channels[k] && !(cfg.unused_sensors || []).includes(k));
  const unitText = (u) => FR.UNIT_TEXT[u] || u;
  const testRunning = () => !!(state.live && state.live.test);

  PANES.setup = {
    title: "처음 설정", desc: "설치한 뒤 한 번, 차례대로 확인합니다",
    build(ctx) {
      const done = state.live && state.live.setup_done;
      ctx.body.append(
        h("div", { class: "statusline " + (done ? "ok" : "bad") }, done ? "처음 설정을 마쳤습니다. 센서를 바꿨다면 다시 해 보세요." : "처음 설정을 아직 마치지 않았습니다."),
        h("div", { class: "helpline" }, "시계 → 센서 연결 → 센서 범위 → 수온 센서 → 영점의 차례로, 화면의 안내를 따라 하나씩 확인합니다. 5분쯤 걸립니다. 중간에 그만두어도 그때까지 저장한 것은 남습니다."),
        h("div", { class: "btnrow" }, h("button", { class: "btn tall primary", onclick: () => FR.openSetup() }, done ? "처음 설정 다시 하기" : "처음 설정 시작")));
    },
  };

  // ---------- 센서 범위 ----------
  PANES.ranges = {
    title: "센서 범위", desc: "4 mA·20 mA일 때의 값",
    async build(ctx) {
      const cfg = await api.get("/api/config");
      if (!ctx.alive()) return;
      const keys = usedCh(cfg);
      const d = FR.makeDraft(ctx, cfg, {
        ask: "센서 범위를 저장할까요?",
        read: (c) => Object.fromEntries(keys.map((k) => [k, { min: c.channels[k].min, max: c.channels[k].max }])),
        write: (c, draft) => { for (const k of keys) Object.assign(c.channels[k], draft[k]); },
        changes: (orig, draft) => keys.flatMap((k) => [["min", "4 mA일 때"], ["max", "20 mA일 때"]].filter(([f]) => orig[k][f] !== draft[k][f])
          .map(([f, label]) => `${cfg.channels[k].name} ${label}: ${orig[k][f]} → ${draft[k][f]} ${unitText(cfg.channels[k].unit)}`)),
      });
      const cell = (k, f, label) => FR.numField(`${cfg.channels[k].name} — ${label} 값`, () => d.draft[k][f], (v) => { d.draft[k][f] = v; }, { unit: unitText(cfg.channels[k].unit), onChange: d.touch, changed: () => d.draft[k][f] !== d.orig[k][f] });
      ctx.body.append(
        h("table", { class: "settable" },
          h("thead", {}, h("tr", {}, h("th", {}, "센서"), h("th", {}, "모듈 번호"), h("th", {}, "4 mA일 때 값"), h("th", {}, "20 mA일 때 값"), h("th", {}, "단위"))),
          h("tbody", {}, keys.map((k) => h("tr", {}, h("td", {}, `${k} ${cfg.channels[k].name}`), h("td", {}, cfg.channels[k].unit_id),
            h("td", {}, cell(k, "min", "4 mA일 때")), h("td", {}, cell(k, "max", "20 mA일 때")), h("td", {}, unitText(cfg.channels[k].unit)))))),
        h("div", { class: "note" }, "센서의 측정 범위와 같아야 값이 맞습니다. 압력 센서(TPS20)는 0 ~ 10 kgf/cm²입니다. 유량은 유량계에 설정해 둔 4 mA·20 mA 때의 유량을 그대로 넣으세요."),
        testRunning() ? h("div", { class: "note warn" }, "시험 중에는 바꿀 수 없습니다. 시험을 종료한 뒤 고치세요.") : null);
    },
  };

  // ---------- 영점 맞춤 ----------
  PANES.zero = {
    title: "영점 맞춤", desc: "펌프를 멈추고 두 압력의 차이를 0으로",
    build(ctx) {
      const refs = {}, units = {};
      const stat = (key) => { refs[key] = h("span", {}, "--"); units[key] = h("small", {}); return h("div", { class: "stat" }, h("div", { class: "label" }, QUANT[key].name, units[key]), h("div", { class: "v" }, refs[key])); };
      const result = h("div", { class: "statusline" });
      const FORCE = { flow_unknown: "펌프가 멈춘 것을 직접 확인했습니까?", flow_not_zero: "펌프가 도는 중에 맞추면 필터의 실제 차압까지 지워집니다.", pump_unknown: "차단기 손잡이가 내려가 있고 펌프가 멈춘 것을 직접 보았습니까?", dp_too_large: "센서 사이의 차이가 원래 이만큼이라면 진행해도 됩니다." };
      const run = async (force) => {
        try {
          const r = await api.post("/api/calibration/zero", { force });
          const cfg = await api.get("/api/config").catch(() => null);
          const u = (k) => (cfg && cfg.channels[k] ? ` ${unitText(cfg.channels[k].unit)}` : "");
          const signed = (v) => (v >= 0 ? "+" : "") + Number(v).toFixed(4);
          // 맞추기 전 차압은 화면의 표시 단위로, 보정값은 센서에 설정된 단위로 보여 준다
          result.textContent = `맞췄습니다. 맞추기 전 차압 ${FR.qtext("dp_bar", r.dp_before_bar)} ${QUANT.dp_bar.unit()} → 0  (보정값: 전단 ${signed(r.zero_after.PT1)}${u("PT1")}, 후단 ${signed(r.zero_after.PT2)}${u("PT2")})`;
          result.className = "statusline ok";
          FR.toast("영점을 맞췄습니다");
        } catch (e) {
          if (FORCE[e.code] && !force) {
            const go = await Keyboard.confirmDialog({ message: e.message, sub: `${FORCE[e.code]}\n그래도 진행할까요?`, ok: "그래도 진행", danger: true });
            if (go) await run(true);
          } else FR.fail(e);
        }
      };
      const start = async () => {
        const ok = await Keyboard.confirmDialog({ message: "영점을 맞출까요?", sub: "최근 10초의 평균으로 전단·후단 압력을 조정해 차압이 0이 되게 합니다.\n펌프를 멈추고 유량이 0인 상태에서 하세요.", ok: "영점 맞춤" });
        if (ok) await run(false);
      };
      const clear = async () => {
        const ok = await Keyboard.confirmDialog({ message: "영점 보정값을 지울까요?", sub: "전단·후단 압력의 영점 보정값을 0으로 되돌립니다.", ok: "지우기", danger: true });
        if (!ok) return;
        try {
          const fresh = await api.get("/api/config");
          fresh.channels.PT1.zero = 0;
          fresh.channels.PT2.zero = 0;
          await api.put("/api/config", fresh);
          result.textContent = "영점 보정값을 0으로 되돌렸습니다";
          result.className = "statusline";
        } catch (e) { FR.fail(e); }
      };
      const startBtn = h("button", { class: "btn primary", onclick: FR.once(start) }, "영점 맞춤");
      const clearBtn = h("button", { class: "btn", onclick: FR.once(clear) }, "영점 지우기");
      ctx.actions.append(clearBtn, startBtn);
      const warn = h("div", { class: "note warn" });
      ctx.body.append(
        h("div", { class: "note" }, "펌프를 멈춰 물이 흐르지 않으면 필터 앞(전단)과 뒤(후단)의 압력이 같아야 합니다. 이때 두 센서의 차이를 0으로 맞춥니다."),
        h("div", { class: "stat-row" }, stat("p_in_bar"), stat("p_out_bar"), stat("dp_bar"), stat("flow_lpm")),
        result, warn);
      ctx.every(() => {
        const v = FR.values();
        for (const k of Object.keys(refs)) { refs[k].textContent = v ? FR.qtext(k, v[k]) : "--"; units[k].textContent = QUANT[k].unit(); }
        const busy = testRunning();
        const p = FR.pump(), far = !!p && !FR.isLocal;
        const running = !!p && ["on", "turning_on", "turning_off"].includes(p.state);
        startBtn.disabled = clearBtn.disabled = busy || running;
        startBtn.hidden = clearBtn.hidden = far;
        warn.textContent = far ? FR.FAR_NOTE : running ? "펌프가 켜져 있는 동안에는 영점을 맞출 수 없습니다. 펌프를 끄고 멈춘 뒤 하세요." : busy ? "시험 중에는 영점을 맞출 수 없습니다." : v && v.flow_lpm > 0.3 ? "지금 물이 흐르고 있습니다. 펌프를 멈춘 뒤 맞추세요." : "";
      }, 1000);
    },
  };

  // ---------- 수온 센서 지정 ----------
  PANES.temp = {
    title: "수온 센서 지정", desc: "어느 센서가 필터 입구·저수조인지",
    async build(ctx) {
      const cfg = await api.get("/api/config");
      if (!ctx.alive()) return;
      const d = FR.makeDraft(ctx, cfg, {
        ask: "수온 센서 지정을 저장할까요?",
        read: (c) => { const m = c.temperature.TT1.module; return { TT1: c.temperature.TT1.w1_id, TT2: c.temperature.TT2.w1_id, meter: !!m, unit: m ? m.unit_id : 4, min: m ? m.min : 0, max: m ? m.max : 50 }; },
        write: (c, draft) => {
          c.temperature.TT1.w1_id = draft.TT1;
          c.temperature.TT2.w1_id = draft.TT2;
          c.temperature.TT1.module = draft.meter ? { unit_id: draft.unit, min: draft.min, max: draft.max } : null;
        },
        changes: (orig, draft) => [
          ...(orig.meter !== draft.meter ? [`필터 입구 수온: ${draft.meter ? `유량계(${draft.unit}번 모듈)` : "수온 센서"}에서 읽기`] : []),
          ...(draft.meter ? [["min", "4 mA일 때"], ["max", "20 mA일 때"]].filter(([f]) => orig[f] !== draft[f]).map(([f, label]) => `${label}: ${orig[f]} → ${draft[f]} ℃`) : []),
          ...[["TT1", "필터 입구"], ["TT2", "저수조"]].filter(([k]) => orig[k] !== draft[k]).map(([k, label]) => `${label}: ${orig[k]} → ${draft[k]}`)],
      });
      const draft = d.draft, unused = cfg.unused_sensors || [];
      // 지금 이 화면의 DS18B20으로 읽지 않는 센서(빼 두었거나 모듈로 읽는다)
      const idle = { TT1: unused.includes("TT1"), TT2: unused.includes("TT2") || !!cfg.temperature.TT2.module };
      // 유량계 수온에 쓸 번호를 이미 쓰고 있는 센서
      const holder = d.orig.meter ? null : [...usedCh(cfg).map((k) => cfg.channels[k]), ...(cfg.extra_sensors || []), ...(!unused.includes("TT2") && cfg.temperature.TT2.module ? [{ ...cfg.temperature.TT2.module, name: cfg.temperature.TT2.name }] : [])].find((c) => c.unit_id === draft.unit);
      const useMeter = (v) => {
        if (v && holder) { FR.toast(`${draft.unit}번 모듈은 ${holder.name} 센서가 쓰고 있습니다. 「센서」에서 수온 (필터 입구)의 모듈 번호를 정하세요.`, true); return; }
        draft.meter = v; d.touch(); drawSource(); draw();
      };
      // 필터 입구 수온을 어디서 읽는가: 따로 단 센서(DS18B20) 또는 유량계의 출력(변환 모듈)
      const source = h("div", { class: "seg" }), range = h("div", { class: "setrow" }), note = h("div", { class: "note" });
      const field = (f, label) => FR.numField(`유량계 수온 — ${label} 값`, () => draft[f], (v) => { draft[f] = v; }, { unit: "℃", onChange: d.touch, changed: () => draft[f] !== d.orig[f] });
      const drawSource = () => {
        source.replaceChildren(...[[true, `유량계 (${draft.unit}번 모듈)`], [false, "수온 센서"]].map(([v, label]) => h("button", { class: (draft.meter === v ? "on" : "") + (draft.meter === v && v !== d.orig.meter ? " changed" : ""), onclick: () => useMeter(v) }, label)));
        range.hidden = !draft.meter;
        note.textContent = draft.meter ? "수온은 유량계에 넣은 값과 같게 적으세요. 아래에서는 저수조 센서만 지정합니다." : "센서를 손으로 쥐면 그 센서의 수온이 오릅니다. 오르는 쪽을 보고 필터 입구와 저수조를 구분해 지정하세요.";
      };
      const body = h("tbody");
      let last = null;
      const draw = () => {
        if (!last) return;
        const meter = draft.meter;
        const now = h("span", { class: "num" }), m = last.modules.find((x) => x.key === "TT1");
        now.textContent = !d.orig.meter ? "저장 뒤 표시" : m && m.temp_c !== null ? `지금 ${FR.fmt(m.temp_c, 1)} ℃` : m && m.state !== "no_response" ? FR.STATE_TEXT[m.state] : "응답 없음";
        range.replaceChildren(h("span", {}, "4 mA일 때"), field("min", "4 mA일 때"), h("span", {}, "20 mA일 때"), field("max", "20 mA일 때"), h("span", { class: "grow" }), now);
        const ids = [...new Set([...last.temperature_sensors.filter((s) => s.present).map((s) => s.w1_id), ...(meter ? [] : [draft.TT1]), draft.TT2])].slice(0, meter ? 3 : 4);
        const byId = Object.fromEntries(last.temperature_sensors.map((s) => [s.w1_id, s]));
        // 아직 저장하지 않은 지정에서는 서버가 그 센서의 값을 주지 않는다. 그럴 때는 '저장 뒤 표시'라고 알린다
        body.replaceChildren(...ids.map((id) => {
          const s = byId[id] || { present: false, temp_c: null };
          const tag = !meter && draft.TT1 === id ? "필터 입구" : draft.TT2 === id ? "저수조" : "쓰지 않음";
          return h("tr", {}, h("td", {}, id, s.present ? "" : h("span", { class: "badge bad gap" }, "연결 안 됨")),
            h("td", {}, s.temp_c !== null ? `${FR.fmt(s.temp_c, 1)} ℃` : s.present && !s.assigned && !idle[id === draft.TT2 ? "TT2" : "TT1"] ? "저장 뒤 표시" : "--"),
            h("td", { class: tag === "쓰지 않음" ? "muted" : "" }, tag),
            meter ? null : h("td", {}, h("button", { class: "btn", disabled: draft.TT1 === id, onclick: () => assign("TT1", id) }, "필터 입구로")),
            h("td", {}, h("button", { class: "btn", disabled: draft.TT2 === id, onclick: () => assign("TT2", id) }, "저수조로")));
        }));
      };
      const assign = (tag, id) => {
        const other = tag === "TT1" ? "TT2" : "TT1";
        if (draft[other] === id) draft[other] = draft[tag]; // 서로 바꾼다
        draft[tag] = id;
        d.touch();
        draw();
      };
      ctx.body.append(
        h("div", { class: "setrow" }, h("div", { class: "grow" }, "필터 입구 수온을 읽는 곳"), source), range, note,
        h("table", { class: "settable" }, h("thead", {}, h("tr", {}, h("th", {}, "센서 고유번호"), h("th", {}, "수온"), h("th", {}, "지정"), h("th", {}, ""))), body),
        [["TT1", "필터 입구"], ["TT2", "저수조"]].filter(([k]) => idle[k]).map(([, label]) => h("div", { class: "note" }, `${label} 수온은 지금 이 센서로 읽지 않습니다. 「센서」에서 바꿀 수 있습니다.`)),
        testRunning() ? h("div", { class: "note warn" }, "시험 중에는 바꿀 수 없습니다. 시험을 종료한 뒤 고치세요.") : null);
      drawSource();
      ctx.every(async () => { try { const r = await api.get("/api/diagnostics"); if (ctx.alive()) { last = r; draw(); } } catch (e) { /* 다음 주기에 다시 */ } }, 1500);
    },
  };

  // ---------- 통신 점검 ----------
  // 모듈 찾기: 1번부터 불러 대답하는 모듈을 보여 주고, 응답이 없는 까닭과 확인할 것을 알려 준다.
  // 열어 두면 되풀이해서 찾으므로, 플러그를 꽂거나 뽑으면 잠시 뒤 표가 바뀐다.
  // 전류가 전혀 없으면 원시값이 0이라 계산값은 -120 mA가 된다. 있을 수 없는 값이므로 0으로 보여 준다
  const shownMa = (ma) => (ma === null ? null : Math.max(0, ma));
  // 모듈 1~10번: 번호마다 들어오는 값을 보여 주고, 누르면 어떤 센서인지 정한다
  const UNIT_TEXT = { "kgf/cm2": "kgf/cm²", "uS/cm": "µS/cm" };
  function moduleGrid(ctx) {
    const COUNT = 10;
    const line = h("div", { class: "note" }, "모듈을 찾고 있습니다…");
    const cards = Array.from({ length: COUNT }, (_, i) => {
      const n = i + 1, name = h("span", { class: "mn" }), value = h("span", { class: "mv" }), ma = h("span", { class: "ma" });
      const root = h("button", { class: "mod", onclick: () => pick(n) }, h("b", {}, `${n}번`), h("span", { class: "mt" }, name, ma), value);
      return { n, root, name, value, ma };
    });
    let live = [], found = null, busy = "", open = false;
    const digits = (v) => (Math.abs(v) >= 100 ? 0 : Math.abs(v) >= 10 ? 1 : 2);
    const draw = () => {
      let answers = 0;
      for (const c of cards) {
        const m = live.find((x) => x.unit_id === c.n), s = found && found.modules.find((x) => x.unit_id === c.n);
        let cls = "", name, value, ma = "";
        if (m) {
          name = m.name;
          if (m.state === "ok") { value = `${FR.fmt(m.value, digits(m.value))} ${UNIT_TEXT[m.unit] || m.unit}`; cls = "ok"; answers += 1; }
          else if (m.state === "no_response") { value = s && s.broken.length ? "깨진 대답" : "응답 없음"; cls = "bad"; }
          else { value = m.state === "wire_break" ? "전류 없음" : FR.STATE_TEXT[m.state]; cls = "warn"; answers += 1; }
          if (m.ma !== null) ma = `${FR.fmt(shownMa(m.ma), 2)} mA`;
        } else if (s && s.good) { name = "센서를 고르세요"; value = "연결됨"; ma = `${FR.fmt(shownMa(s.ma), 2)} mA`; cls = "new"; answers += 1; }
        else if (s && s.broken.length) { name = "번호가 겹쳤을 수 있음"; value = "깨진 대답"; cls = "bad"; }
        else { name = "비어 있음"; value = ""; }
        c.root.className = "mod " + cls;
        c.name.textContent = name; c.value.textContent = value; c.ma.textContent = ma;
      }
      line.textContent = busy || (found && found.error ? "USB 통신 변환기를 쓸 수 없습니다. 「문제 진단」을 보세요." : `대답하는 모듈 ${answers}개. 번호를 누르면 어떤 센서인지 정할 수 있습니다.`);
    };
    const save = async (body) => {
      try { if (await FR.assignModule(body)) { FR.toast("저장했습니다"); await refresh(); } } catch (e) { FR.fail(e); }
    };
    const custom = async (n, old) => {
      const name = await Keyboard.textInput({ label: `${n}번 센서의 이름`, value: old ? old.name : "", maxLength: 20 });
      if (!name) return null;
      const unit = await Keyboard.textInput({ label: `${name}의 단위 (없으면 비워 두세요)`, value: old ? old.unit : "", maxLength: 12, lang: "en" });
      if (unit === null) return null;
      const range = await FR.askRange(name, unit, old || { min: 0, max: 100 });
      return range && { unit_id: n, extra: { name, unit, ...range } };
    };
    const pick = async (n) => {
      if (open) return;
      open = true;
      try {
        const cfg = await api.get("/api/config");
        const extra = (cfg.extra_sensors || []).find((e) => e.unit_id === n);
        const off = cfg.unused_sensors || [], all = CH_KEYS.filter((k) => cfg.channels[k]);
        const at = Object.fromEntries([...all.map((k) => [k, cfg.channels[k].unit_id]), ...["TT1", "TT2"].map((k) => [k, cfg.temperature[k].module ? cfg.temperature[k].module.unit_id : null])].map(([k, n]) => [k, off.includes(k) ? null : n]));
        const names = Object.fromEntries([...all.map((k) => [k, cfg.channels[k].name]), ...["TT1", "TT2"].map((k) => [k, cfg.temperature[k].name])]);
        const body = await new Promise((resolve) => {
          let close = null;
          const done = (v) => { close(); resolve(v); };
          const option = (on, label, sub, value) => h("button", { class: "btn opt" + (on ? " on" : ""), onclick: () => done(value) }, label, sub ? h("small", {}, sub) : null);
          const d = h("div", { class: "dialog picker" }, h("div", { class: "msg" }, `${n}번 모듈에 연결한 센서`),
            h("div", { class: "opts" }, ...Object.keys(at).map((k) => option(at[k] === n, names[k], at[k] && at[k] !== n ? `지금 ${at[k]}번` : "", { unit_id: n, key: k })),
              option(!!extra, extra ? extra.name : "직접 입력", extra ? "고치기" : "이름·단위·범위", "custom"), option(false, "쓰지 않음", "", { unit_id: n })),
            h("div", { class: "btns" }, h("button", { class: "btn", onclick: () => done(null) }, "취소")));
          close = Keyboard.openLayer(d);
        });
        const wanted = body === "custom" ? await custom(n, extra) : body;
        const from = wanted && wanted.key ? at[wanted.key] : null, other = extra ? extra.name : names[Object.keys(at).find((k) => at[k] === n)];
        if (from && from !== n && other && !(await Keyboard.confirmDialog({ message: "두 센서의 번호를 서로 바꿀까요?", lines: [`${names[wanted.key]}: ${from}번 → ${n}번`, `${other}: ${n}번 → ${from}번`], ok: "서로 바꾸기" }))) return;
        if (wanted && ctx.alive()) await save(wanted);
      } catch (e) { FR.fail(e); } finally { open = false; }
    };
    const refresh = async () => {
      const d = await api.get("/api/diagnostics");
      if (!ctx.alive()) return;
      live = d.modules;
      draw();
    };
    ctx.body.append(line, h("div", { class: "mods" }, ...cards.map((c) => c.root)));
    draw();
    ctx.every(async () => {
      if (open) return;
      try {
        const s = await api.get("/api/modules/scan");
        if (!ctx.alive()) return;
        if (s.result) found = s.result;
        await refresh();
        if (!s.running && ctx.alive() && !open) {
          try { await api.post("/api/modules/scan", {}); busy = ""; } catch (e) { busy = `${e.message} 정해 둔 센서의 값만 보여 줍니다.`; found = null; }
        }
      } catch (e) { /* 다음 주기에 다시 */ }
    }, 1000);
  }
  function moduleFinder(ctx) {
    const line = h("div", { class: "statusline" }, "모듈을 찾고 있습니다…");
    const rows = h("tbody"), findings = h("div", { class: "findings" }), change = h("div", { class: "btnrow" });
    const full = h("button", { class: "btn", onclick: () => begin(true) }, "247번까지 찾기");
    let shown = 0, stopped = false, waiting = null, cfg = null, hold = false;
    const begin = async (all) => {
      try { await api.post("/api/modules/scan", { full: !!all }); stopped = false; } catch (e) {
        stopped = true;
        line.className = "statusline bad";
        line.textContent = e.message;
      }
    };
    const targets = () => {
      const m = cfg.temperature.TT1.module;
      return [...CH_KEYS.filter((k) => cfg.channels[k]).map((k) => ({ unit_id: cfg.channels[k].unit_id, name: cfg.channels[k].name, short: cfg.channels[k].name })),
        { unit_id: m ? m.unit_id : 4, name: "유량계 수온", short: "수온" }].filter((t, i, all) => all.findIndex((x) => x.unit_id === t.unit_id) === i);
    };
    const setNumber = async (current, ch) => {
      hold = true;
      const ok = await Keyboard.confirmDialog({ message: `이 모듈을 ${ch.unit_id}번(${ch.name})으로 바꿀까요?`, sub: "다른 모듈의 초록 플러그(4칸)는 모두 뽑혀 있어야 합니다. 함께 꽂혀 있으면 같이 바뀔 수 있습니다.", ok: "바꾸기" });
      hold = false;
      if (!ok || !ctx.alive()) return;
      hold = true;
      line.className = "statusline";
      line.textContent = "다른 모듈이 없는지 확인하고 번호를 쓰는 중입니다…";
      change.replaceChildren();
      try {
        await api.post("/api/modules/number", { current, new: ch.unit_id });
        waiting = { number: ch.unit_id, name: ch.name };
        if (ctx.alive()) await Keyboard.alertDialog({ message: `${ch.unit_id}번으로 썼습니다`, sub: "이제 이 모듈의 초록 플러그를 뽑았다가 5초 뒤 다시 꽂으세요.\n전원이 끊겼다 들어와야 새 번호가 적용됩니다." });
      } catch (e) { FR.fail(e); }
      hold = false;
    };
    // 번호를 바꾼 뒤에는 수집이 새 번호에서 값을 읽을 때까지 기다린다
    const waitLine = (ma) => {
      if (ma !== undefined) waiting.ma = ma;
      const got = waiting.ma !== undefined;
      line.className = "statusline " + (got ? "ok" : "bad");
      line.textContent = got ? `✔ ${waiting.number}번(${waiting.name})에서 값이 들어옵니다: ${FR.fmt(shownMa(waiting.ma), 2)} mA` : `${waiting.number}번을 기다립니다. 초록 플러그를 뽑았다가 5초 뒤 다시 꽂으세요`;
    };
    const draw = (r) => {
      const answered = r.modules.filter((m) => m.good);
      const list = r.modules.filter((m) => m.good || m.broken.length || m.key).slice(0, 10);
      rows.replaceChildren(...list.map((m) => {
        const [cls, text] = m.good ? (m.good < m.tries ? ["warn", "가끔 끊김"] : ["ok", "응답"]) : m.broken.length ? ["bad", "깨짐"] : ["bad", "응답 없음"];
        return h("tr", {}, h("td", {}, `${m.unit_id}번`), h("td", {}, m.name || "쓰지 않음"), h("td", {}, FR.fmt(shownMa(m.ma), 2)), h("td", {}, FR.fmt(m.raw, 0)), h("td", {}, h("span", { class: "badge " + cls }, text)));
      }));
      // 가장 급한 것만 할 일까지 보여 준다. 고치면 다음 것이 올라온다
      const top = r.findings.slice(0, 3), rest = r.findings.length - top.length;
      findings.replaceChildren(...top.map((f, i) => h("div", { class: "finding " + f.level }, h("div", { class: "ft" }, f.title), i === 0 ? f.steps.map((s) => h("div", { class: "fs" }, s)) : null)),
        ...(rest > 0 ? [h("div", { class: "note" }, `이 밖에 ${rest}건이 더 있습니다. 위의 것부터 해결하세요.`)] : []));
      line.className = "statusline " + (answered.length ? "ok" : "bad");
      if (waiting) waitLine();
      else line.textContent = r.error ? "USB 통신 변환기를 쓸 수 없습니다" : answered.length ? `모듈 ${answered.length}개가 대답합니다: ${answered.map((m) => m.unit_id + "번").join(", ")}` : `${r.scanned_to}번까지 불렀지만 대답하는 모듈이 없습니다`;
      const alone = answered.length === 1 && !r.modules.some((m) => m.broken.length) ? answered[0] : null;
      if (!FR.isLocal) change.replaceChildren(h("div", { class: "note" }, "모듈 번호는 장치 본체의 화면에서만 바꿀 수 있습니다."));
      else if (!alone || !cfg) change.replaceChildren(h("div", { class: "note" }, "모듈 번호를 바꾸려면 그 모듈의 초록 플러그만 꽂으세요."));
      else change.replaceChildren(h("div", { class: "note" }, `${alone.unit_id}번 모듈의 번호 바꾸기`), ...targets().filter((t) => t.unit_id !== alone.unit_id).map((t) =>
        h("button", { class: "btn", onclick: () => setNumber(alone.unit_id, t) }, `${t.unit_id}번 ${t.short}`)));
    };
    ctx.body.append(h("div", { class: "finder" },
      h("div", { class: "fcol" }, line, h("table", { class: "settable dense" }, h("thead", {}, h("tr", {}, h("th", {}, "번호"), h("th", {}, "센서"), h("th", {}, "전류 (mA)"), h("th", {}, "원시값"), h("th", {}, "상태"))), rows)),
      h("div", { class: "fcol" }, findings)), h("div", { class: "frow" }, change, full));
    api.get("/api/config").then((c) => { cfg = c; }).catch(() => {});
    begin(false);
    ctx.every(async () => {
      if (hold) return;
      let s;
      try { s = await api.get("/api/modules/scan"); } catch (e) { return; }
      if (!ctx.alive() || stopped) return;
      if (waiting) {
        const d = await api.get("/api/diagnostics").catch(() => null);
        if (!ctx.alive()) return;
        const m = d && d.modules.find((x) => x.unit_id === waiting.number && x.state !== "no_response");
        if (m) waitLine(m.ma);
      }
      full.disabled = s.running && s.last > 10;
      full.textContent = s.running && s.last > 10 ? `${s.at} / ${s.last}` : "247번까지 찾기";
      if (s.result && s.result.serial !== shown) { shown = s.result.serial; draw(s.result); }
      if (!s.running) begin(false);
    }, 1000);
  }

  PANES.comm = {
    title: "통신 점검", desc: "들어오는 값, 연결된 모듈 찾기, 문제 진단",
    build(ctx) {
      const tab = state.settings.commTab || "grid";
      ctx.actions.append(h("div", { class: "seg" }, [["grid", "모듈 1~10번"], ["live", "자세한 값"], ["find", "문제 진단"]].map(([id, label]) =>
        h("button", { class: tab === id ? "on" : "", onclick: () => { if (tab !== id) { state.settings.commTab = id; ctx.rebuild(); } } }, label))));
      if (tab === "grid") { moduleGrid(ctx); return; }
      if (tab === "find") { moduleFinder(ctx); return; }
      const body = h("tbody");
      const tbody = h("tbody");
      const info = h("div", { class: "note" });
      ctx.body.append(
        h("table", { class: "settable dense" }, h("thead", {}, h("tr", {}, h("th", {}, "센서"), h("th", {}, "모듈 번호"), h("th", {}, "전류 (mA)"), h("th", {}, "원시값"), h("th", {}, "응답 (ms)"), h("th", {}, "오류 횟수"), h("th", {}, "상태"))), body),
        h("table", { class: "settable dense" }, h("thead", {}, h("tr", {}, h("th", {}, "수온 센서"), h("th", {}, "고유번호"), h("th", {}, "수온 (℃)"), h("th", {}, "마지막 읽기"), h("th", {}, "상태"))), tbody),
        info);
      ctx.every(async () => {
        try {
          const d = await api.get("/api/diagnostics");
          if (!ctx.alive()) return;
          body.replaceChildren(...d.modules.map((m) => h("tr", {}, h("td", {}, `${m.key} ${m.name}`), h("td", {}, m.unit_id), h("td", {}, FR.fmt(shownMa(m.ma), 3)), h("td", {}, FR.fmt(m.raw, 0)), h("td", {}, FR.fmt(m.last_response_ms, 1)), h("td", {}, m.error_count),
            h("td", {}, h("span", { class: "badge " + (m.state === "ok" ? "ok" : "bad") }, m.state === "ok" ? "정상" : FR.STATE_TEXT[m.state] + (m.failing_s ? ` ${Math.round(m.failing_s)}초` : ""))))));
          const sensors = d.temperature_sensors.filter((s) => s.assigned);
          tbody.replaceChildren(...sensors.map((s) => h("tr", {}, h("td", {}, s.assigned === "TT1" ? "TT1 필터 입구" : "TT2 저수조"), h("td", {}, s.w1_id), h("td", {}, FR.fmt(s.temp_c, 2)), h("td", {}, s.last_ok_age_s === null ? "-" : `${FR.fmt(s.last_ok_age_s, 1)}초 전`),
            h("td", {}, h("span", { class: "badge " + (s.temp_c !== null ? "ok" : "bad") }, s.temp_c !== null ? "정상" : s.present ? "응답 없음" : "연결 안 됨")))));
          info.textContent = `통신 포트 ${d.serial_port === "auto" ? "자동 찾기" : d.serial_port} · 지금까지 ${d.timing.cycles}번 읽음 · 늦은 횟수 ${d.timing.overruns}번 · 가장 오래 걸린 읽기 ${FR.fmt(d.timing.max_cycle_ms, 0)} ms`;
        } catch (e) { if (ctx.alive()) info.textContent = "점검 값을 불러오지 못했습니다"; }
      }, 1000);
    },
  };

  // ---------- 센서 연결 확인 ('처음 설정' 안내용) ----------
  PANES.sensors = {
    title: "센서 연결 확인", desc: "",
    build(ctx) {
      const body = h("tbody");
      const HINT = { no_response: "변환 모듈의 전원과 통신선을 확인하세요", wire_break: "센서 배선과 커넥터를 확인하세요", over_range: "센서 범위와 배선을 확인하세요" };
      const VALUE = { PT1: "p_in_bar", PT2: "p_out_bar", FT1: "flow_lpm", CT1: "cond_us" };
      const NAME = { PT1: "전단 압력", PT2: "후단 압력", FT1: "유량", CT1: "전도도" };
      let fromMeter = false;
      api.get("/api/config").then((c) => { fromMeter = !!c.temperature.TT1.module; }).catch(() => {});
      ctx.body.append(
        h("div", { class: "note" }, "모든 줄이 「정상」이면 다음으로 넘어가세요. 「정상」이 아닌 줄은 오른쪽 안내를 따라 확인합니다."),
        h("table", { class: "settable dense" }, h("thead", {}, h("tr", {}, h("th", {}, "센서"), h("th", {}, "지금 값"), h("th", {}, "전류 (mA)"), h("th", {}, "상태"), h("th", { class: "left" }, "확인할 것"))), body));
      ctx.every(() => {
        const live = state.live;
        if (!live || FR.isStale() || !live.channels) { body.replaceChildren(h("tr", {}, h("td", { colspan: 5 }, "값을 기다리는 중입니다…"))); return; }
        const rows = Object.entries(live.channels).map(([k, c]) => h("tr", {}, h("td", {}, `${k} ${NAME[k] || ""}`),
          h("td", {}, `${FR.qtext(VALUE[k], live.values[VALUE[k]])} ${QUANT[VALUE[k]].unit()}`), h("td", {}, FR.fmt(c.ma, 2)),
          h("td", {}, h("span", { class: "badge " + (c.state === "ok" ? "ok" : "bad") }, c.state === "ok" ? "정상" : FR.STATE_TEXT[c.state])),
          h("td", { class: "left muted" }, HINT[c.state] || "")));
        for (const [k, key, name] of [["TT1", "temp_in_c", "수온 (필터 입구)"], ["TT2", "temp_tank_c", "수온 (저수조)"]]) {
          if (!FR.has(key)) continue;
          const ok = live.values[key] !== null;
          rows.push(h("tr", {}, h("td", {}, `${k} ${name}`), h("td", {}, `${FR.qtext(key, live.values[key])} ℃`), h("td", {}, "-"),
            h("td", {}, h("span", { class: "badge " + (ok ? "ok" : "bad") }, ok ? "정상" : "응답 없음")),
            h("td", { class: "left muted" }, ok ? "" : k === "TT1" && fromMeter ? "유량계의 출력 2 설정과 모듈을 확인하세요" : "배선(3가닥)을 확인하고, 4단계에서 센서를 지정하세요")));
        }
        body.replaceChildren(...rows);
      }, 1000);
    },
  };

  // ---------- 전류 보정 ----------
  PANES.current = {
    title: "전류 보정", desc: "기준 전류 4 mA·20 mA로 변환 모듈을 보정",
    async build(ctx) {
      const cfg = await api.get("/api/config");
      if (!ctx.alive()) return;
      const st = state.settings;
      if (!usedCh(cfg).length) { ctx.body.append(h("div", { class: "note" }, "보정할 센서가 없습니다. 「센서」에서 먼저 추가하세요.")); return; }
      if (!usedCh(cfg).includes(st.cal.channel)) st.cal = { channel: usedCh(cfg)[0], m4: null, m20: null };
      const cal = st.cal;
      const ch = cfg.channels[cal.channel];
      const liveVal = h("span", { class: "num" }, "--");
      const stable = h("span", { class: "badge" }, "");
      let lastMeasure = null;
      const dirty = () => cal.m4 !== null || cal.m20 !== null;
      const seg = h("div", { class: "seg" }, usedCh(cfg).map((k) => h("button", { class: cal.channel === k ? "on" : "", onclick: async () => {
        if (k === cal.channel) return;
        if (dirty() && !(await Keyboard.confirmDialog({ message: "잡아 둔 값을 버리고 다른 센서로 바꿀까요?", ok: "바꾸기" }))) return;
        st.cal = { channel: k, m4: null, m20: null };
        ctx.rebuild();
      } }, `${k} ${cfg.channels[k].name}`)));
      // 잡은 값이 기준에서 너무 멀면 그 자리에서 알린다(서버가 받아 주는 범위보다 좁히지 않는다)
      const RANGE = { m4: [2, 6, "4 mA"], m20: [16, 24, "20 mA"] };
      const capture = async (which) => {
        try {
          const m = await api.get(`/api/calibration/measure?channel=${cal.channel}`);
          const [lo, hi, name] = RANGE[which];
          if (m.ma_measured < lo || m.ma_measured > hi) {
            await Keyboard.alertDialog({ message: `${name} 근처의 값이 아닙니다`, sub: `지금 ${FR.fmt(m.ma_measured, 2)} mA가 들어오고 있습니다.\n기준 전류를 ${name}로 맞췄는지, 선을 바르게 연결했는지 확인하세요.` });
            return;
          }
          if (m.ma_max - m.ma_min > 0.05 && !(await Keyboard.confirmDialog({ message: "값이 아직 흔들리고 있습니다", sub: `최근 5초 동안 ${FR.fmt(m.ma_min, 3)} ~ ${FR.fmt(m.ma_max, 3)} mA 사이에서 움직였습니다.\n잠시 기다렸다가 잡는 것이 좋습니다.`, ok: "그래도 잡기", cancel: "기다리기" }))) return;
          cal[which] = m.ma_measured;
          ctx.rebuild();
        } catch (e) { FR.fail(e); }
      };
      const save = async (quiet) => {
        if (cal.m4 === null || cal.m20 === null) { FR.toast("4 mA와 20 mA를 모두 잡아야 저장할 수 있습니다", true); return false; }
        if (!quiet && !(await Keyboard.confirmDialog({ message: `${ch.name}의 전류 보정값을 저장할까요?`, lines: [`4 mA를 넣었을 때 ${FR.fmt(cal.m4, 3)} mA`, `20 mA를 넣었을 때 ${FR.fmt(cal.m20, 3)} mA`], ok: "저장" }))) return false;
        try {
          await api.post("/api/calibration/current", { channel: cal.channel, measured_at_4: cal.m4, measured_at_20: cal.m20 });
          st.cal = { channel: cal.channel, m4: null, m20: null };
          FR.toast("보정값을 저장했습니다");
          ctx.rebuild();
          return true;
        } catch (e) { FR.fail(e); return false; }
      };
      const clear = async () => {
        const ok = await Keyboard.confirmDialog({ message: `${ch.name}의 전류 보정을 지울까요?`, sub: "보정하지 않은 처음 상태로 되돌립니다.", ok: "지우기", danger: true });
        if (!ok) return;
        try {
          const fresh = await api.get("/api/config");
          fresh.channels[cal.channel].cal_gain = 1.0;
          fresh.channels[cal.channel].cal_offset_mA = 0.0;
          await api.put("/api/config", fresh);
          FR.toast("보정을 지웠습니다");
          ctx.rebuild();
        } catch (e) { FR.fail(e); }
      };
      ctx.setGuard({ dirty, save, changes: () => ["잡아 둔 전류 값이 저장되지 않았습니다"] });
      const plain = ch.cal_gain === 1 && ch.cal_offset_mA === 0;
      const now = plain ? "지금: 보정 없음" : `지금: 보정됨 (배율 ${ch.cal_gain}, 차이 ${ch.cal_offset_mA >= 0 ? "+" : ""}${ch.cal_offset_mA} mA)`;
      ctx.actions.append(h("button", { class: "btn", disabled: plain, onclick: FR.once(clear) }, "보정 지우기"));
      const step = (no, text, which, label) => h("div", { class: "step" + (cal[which] !== null ? " done" : "") }, h("span", { class: "no" }, no), h("span", { class: "txt" }, text),
        h("span", { class: "val" }, cal[which] === null ? "" : FR.fmt(cal[which], 3)), h("button", { class: "btn", onclick: FR.once(() => capture(which)) }, label));
      ctx.body.append(
        seg,
        h("div", { class: "setrow" }, h("span", { class: "grow" }, "지금 들어오는 전류 (최근 5초 평균)"), stable, h("span", { class: "bigval" }, liveVal, h("small", {}, " mA"))),
        h("div", { class: "steps" },
          step("1", "센서 선을 빼고 전류 신호 발생기로 4 mA를 넣은 뒤 누르세요", "m4", "4 mA 잡기"),
          step("2", "같은 방법으로 20 mA를 넣은 뒤 누르세요", "m20", "20 mA 잡기"),
          h("div", { class: "step" }, h("span", { class: "no" }, "3"), h("span", { class: "txt" }, `두 값을 잡았으면 저장하세요. ${now}`), h("button", { class: "btn primary", disabled: cal.m4 === null || cal.m20 === null, onclick: FR.once(() => save(false)) }, "보정값 저장"))),
        testRunning() ? h("div", { class: "note warn" }, "시험 중에는 보정값을 저장할 수 없습니다.")
          : FR.pump() && !FR.isLocal ? h("div", { class: "note warn" }, FR.FAR_NOTE) : null);
      ctx.every(async () => {
        try {
          lastMeasure = await api.get(`/api/calibration/measure?channel=${cal.channel}`);
          if (!ctx.alive()) return;
          liveVal.textContent = FR.fmt(lastMeasure.ma_measured, 3);
          const moving = lastMeasure.ma_max - lastMeasure.ma_min > 0.05;
          stable.textContent = moving ? "흔들리는 중" : "안정됨";
          stable.className = "badge " + (moving ? "interrupted" : "ok");
        } catch (e) { if (ctx.alive()) { liveVal.textContent = "--"; stable.textContent = "값 없음"; stable.className = "badge bad"; } }
      }, 1000);
    },
  };
})();
