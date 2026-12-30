// 설정 > 설치·점검 > 센서: 쓰는 센서의 목록. 「+ 센서 추가」로 더하고, 눌러서 고치거나 뺀다.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, api = FR.api, PANES = FR.PANES;
  const KINDS = [["PT1", "전단 압력"], ["PT2", "후단 압력"], ["FT1", "유량"], ["TT1", "수온 (필터 입구)"], ["TT2", "수온 (저수조)"]];
  const COUNT = 10; // 고를 수 있는 모듈 번호
  const unitText = (u) => FR.UNIT_TEXT[u] || u;
  const isTemp = (key) => key === "TT1" || key === "TT2";
  const maText = (ma) => `${FR.fmt(Math.max(0, ma), 1)} mA`;

  // 설정에서 쓰는 센서의 목록을 만든다: 모듈 번호(DS18B20이면 null), 범위, 단위
  function listOf(cfg) {
    const unused = cfg.unused_sensors || [];
    const out = [];
    for (const [key, label] of [...KINDS, ["CT1", "전도도"]]) {
      if (unused.includes(key)) continue;
      const ch = cfg.channels[key], t = cfg.temperature[key];
      if (ch) out.push({ id: key, key, label, unit_id: ch.unit_id, unit: unitText(ch.unit), min: ch.min, max: ch.max });
      else if (t) out.push({ id: key, key, label, unit_id: t.module ? t.module.unit_id : null, unit: "℃", min: t.module ? t.module.min : 0, max: t.module ? t.module.max : 50 });
    }
    for (const e of cfg.extra_sensors || []) out.push({ id: `X${e.unit_id}`, key: null, label: e.name, unit_id: e.unit_id, unit: e.unit, min: e.min, max: e.max });
    return out;
  }

  // 큰 단추 가운데 하나를 고르는 창. options: [{ label, sub, value, cls, off }]
  function choose(title, sub, options, extra) {
    return new Promise((resolve) => {
      let close = null;
      const done = (v) => { close(); resolve(v); };
      const box = h("div", { class: "opts" });
      const draw = (list) => box.replaceChildren(...list.map((o) => h("button", { class: "btn opt" + (o.cls ? " " + o.cls : ""), disabled: !!o.off, onclick: () => done(o.value) }, h("span", {}, o.label), o.sub ? h("small", {}, o.sub) : null)));
      draw(options);
      close = Keyboard.openLayer(h("div", { class: "dialog picker" }, h("div", { class: "msg" }, title), sub ? h("div", { class: "picksub" }, sub) : null, box,
        h("div", { class: "btns" }, h("button", { class: "btn", onclick: () => done(undefined) }, "취소"))));
      if (extra) extra(draw, box);
    });
  }

  // 모듈 번호 고르기. 지금 대답하는 모듈을 찾아 바로 표시한다. move면 다른 센서와 서로 바꿀 수도 있다.
  function chooseModule(name, sensors, { move = null, swap = !!move, wire = false } = {}) {
    const options = (found) => {
      const list = Array.from({ length: COUNT }, (_, i) => {
        const n = i + 1, by = sensors.find((s) => s.unit_id === n), m = found && found.modules.find((x) => x.unit_id === n);
        if (by && by.id === move) return { label: `${n}번`, sub: "지금 번호", value: n, off: true };
        if (by) return { label: `${n}번`, sub: swap ? `${by.label} 센서와 서로 바꾸기` : `${by.label} 사용 중`, value: n, off: !swap };
        if (m && m.good) return { label: `${n}번`, sub: `연결됨 · ${maText(m.ma)}`, value: n, cls: "on" };
        return { label: `${n}번`, sub: m && m.broken.length ? "번호 겹침 의심" : found ? "대답 없음" : "찾는 중…", value: n };
      });
      if (wire) list.push({ label: "모듈 없이", sub: "DS18B20", value: null });
      return list;
    };
    return choose(`${name} — 몇 번 모듈에 연결했나요?`, "초록 테두리가 지금 연결된 빈 모듈입니다.", options(null), (draw, box) => {
      let last = "";
      const step = async () => {
        if (!box.isConnected) return;
        try {
          const s = await api.get("/api/modules/scan");
          if (!s.running) await api.post("/api/modules/scan", {});
          const now = s.result ? JSON.stringify(options(s.result)) : "";
          if (now && now !== last && box.isConnected) { last = now; draw(options(s.result)); }
        } catch (e) { /* 찾지 못해도 번호는 고를 수 있다 */ }
        setTimeout(step, 1000);
      };
      step();
    });
  }

  // 4 mA·20 mA일 때의 값을 차례로 묻는다. 20 mA 쪽이 더 크지 않으면 알리고 다시 묻는다. 그만두면 null.
  const askRange = FR.askRange = async (name, unit, old) => {
    const min = await Keyboard.numberInput({ label: `${name} — 4 mA일 때의 값`, unit, value: old.min });
    if (min === null) return null;
    for (;;) {
      const max = await Keyboard.numberInput({ label: `${name} — 20 mA일 때의 값`, unit, value: old.max, sub: `4 mA일 때의 값(${min})보다 커야 합니다` });
      if (max === null) return null;
      if (max > min) return { min, max };
      await Keyboard.alertDialog({ message: "20 mA일 때의 값이 더 커야 합니다", lines: [`4 mA일 때: ${min} ${unit}`, `20 mA일 때: ${max} ${unit}`], sub: "20 mA일 때의 값을 다시 넣어 주세요." });
    }
  };
  async function askName(old) {
    const name = await Keyboard.textInput({ label: "센서 이름", value: old ? old.label : "", maxLength: 20 });
    if (!name) return null;
    const unit = await Keyboard.textInput({ label: `${name}의 단위 (없으면 비워 두세요)`, value: old ? old.unit : "", maxLength: 12, lang: "en" });
    return unit === null ? null : { label: name, unit };
  }

  // 번호에 센서를 정한다. 다른 센서가 쓰는 번호면 그 센서를 빼도 되는지 묻는다. 그만두면 false.
  FR.assignModule = async (body) => {
    try { await api.post("/api/modules/assign", body); return true; } catch (e) {
      if (e.code !== "module_in_use") throw e;
      const ok = await Keyboard.confirmDialog({ message: e.message, sub: "그 센서를 빼고 이 센서로 바꿀까요?\n뺀 센서는 화면과 기록에서 사라지며, 나중에 다시 추가할 수 있습니다.", ok: "빼고 바꾸기", danger: true });
      if (!ok) return false;
      await api.post("/api/modules/assign", { ...body, replace: true });
      return true;
    }
  };

  FR.addSensor = FR.once(async function addSensor() {
    if (FR.state.live && FR.state.live.test) { FR.toast("시험 중에는 센서를 바꿀 수 없습니다. 시험을 끝낸 뒤 하세요.", true); return false; }
    try {
      const cfg = await api.get("/api/config"), sensors = listOf(cfg), unused = cfg.unused_sensors || [];
      const kind = await choose("어떤 센서를 추가할까요?", "", [
        ...KINDS.filter(([k]) => unused.includes(k)).map(([k, label]) => ({ label, value: k })),
        { label: "다른 센서", sub: "이름을 직접 입력", value: "custom" }]);
      if (kind === undefined) return false;
      let s = { key: null, min: 0, max: 100 };
      if (kind === "custom") {
        const named = await askName(null);
        if (!named) return false;
        Object.assign(s, named);
      } else {
        s = listOf({ ...cfg, unused_sensors: [] }).find((x) => x.key === kind);
      }
      const unit_id = await chooseModule(s.label, sensors, { wire: isTemp(s.key) });
      if (unit_id === undefined) return false;
      if (unit_id === null) {
        await api.post("/api/modules/assign", { key: s.key });
        FR.toast(`${s.label} 센서를 추가했습니다`);
        FR.openSettings("install", "temp"); // 어느 DS18B20인지 고르는 화면
        return true;
      }
      for (;;) {
        const pick = await Keyboard.choiceDialog({
          message: `${s.label} 센서를 추가할까요?`, lines: [`모듈: ${unit_id}번`, `4 mA일 때: ${s.min} ${s.unit}`, `20 mA일 때: ${s.max} ${s.unit}`],
          sub: "센서에 적힌 측정 범위와 같아야 값이 맞습니다.",
          buttons: [{ label: "취소", value: "no" }, { label: "범위 고치기", value: "range" }, { label: "추가", value: "ok", kind: "primary" }],
        });
        if (pick === "range") { Object.assign(s, (await askRange(s.label, s.unit, s)) || {}); continue; }
        if (pick !== "ok") return false;
        break;
      }
      await save(s, unit_id);
      FR.toast(`${s.label} 센서를 추가했습니다`);
      return true;
    } catch (e) { FR.fail(e); return false; }
  });

  const save = (s, unit_id, moved_from) => api.post("/api/modules/assign", s.key
    ? { unit_id, key: s.key, min: s.min, max: s.max }
    : { unit_id, extra: { name: s.label, unit: s.unit, min: s.min, max: s.max }, ...(moved_from ? { moved_from } : {}) });

  async function editSensor(s, sensors) {
    const act = await choose(s.label, s.unit_id === null ? "모듈 없이 DS18B20으로 읽습니다." : `${s.unit_id}번 모듈 · 4 mA일 때 ${s.min}, 20 mA일 때 ${s.max} ${s.unit}`, [
      { label: s.unit_id === null ? "모듈로 바꾸기" : "모듈 번호 바꾸기", value: "module" },
      s.unit_id === null ? { label: "DS18B20 고르기", value: "wire" } : { label: "범위 고치기", value: "range" },
      ...(s.key ? [] : [{ label: "이름·단위 고치기", value: "name" }]),
      ...(s.key === "CT1" ? [] : [{ label: "이 센서 빼기", value: "remove", cls: "danger" }]),
    ]);
    if (act === undefined) return;
    if (act === "wire") { FR.openSettings("install", "temp"); return; }
    if (act === "remove") {
      if (!(await Keyboard.confirmDialog({ message: `${s.label} 센서를 뺄까요?`, sub: "화면과 경보에서 사라지고 더는 기록하지 않습니다.\n지난 기록은 그대로 남고, 언제든 다시 추가할 수 있습니다.", ok: "빼기", danger: true }))) return;
      await api.post("/api/modules/remove", s.key ? { key: s.key } : { unit_id: s.unit_id });
      FR.toast(`${s.label} 센서를 뺐습니다`);
      return;
    }
    if (act === "module") {
      const n = await chooseModule(s.label, sensors, { move: s.id, swap: s.unit_id !== null, wire: isTemp(s.key) && s.unit_id !== null });
      if (n === undefined) return;
      if (n === null) { await api.post("/api/modules/assign", { key: s.key }); FR.openSettings("install", "temp"); return; }
      await save(s, n, s.key ? null : s.unit_id);
    } else {
      const changed = act === "range" ? await askRange(s.label, s.unit, s) : await askName(s);
      if (!changed) return;
      await save({ ...s, ...changed }, s.unit_id);
    }
    FR.toast("저장했습니다");
  }

  PANES.sensorlist = {
    title: "센서", desc: "센서 추가, 고치기, 빼기",
    build(ctx) {
      const line = h("div", { class: "note" }, "불러오는 중입니다…"), box = h("div", { class: "mods sensors" });
      let sensors = [], live = null, busy = false, shape = "";
      const cells = {};
      const load = async () => {
        const cfg = await api.get("/api/config");
        if (!ctx.alive()) return;
        sensors = listOf(cfg);
        const now = JSON.stringify(sensors);
        if (now === shape) return;
        shape = now;
        line.textContent = sensors.length ? "센서를 누르면 고치거나 뺄 수 있습니다." : "아직 센서가 없습니다. 아래를 눌러 추가하세요.";
        box.replaceChildren(...sensors.map((s) => {
          const value = h("span", { class: "mv" }), ma = h("span", { class: "ma" });
          const root = h("button", { class: "mod", onclick: () => run(() => editSensor(s, sensors)) }, h("span", { class: "mt" }, h("span", { class: "mn" }, s.label), ma), value);
          cells[s.id] = { root, value, ma };
          return root;
        }), h("button", { class: "mod add", onclick: () => run(FR.addSensor) }, "+ 센서 추가"));
      };
      const run = async (work) => {
        if (busy) return;
        if (FR.state.live && FR.state.live.test) { FR.toast("시험 중에는 센서를 바꿀 수 없습니다. 시험을 끝낸 뒤 하세요.", true); return; }
        busy = true;
        try { await work(); } catch (e) { FR.fail(e); }
        busy = false;
        if (ctx.alive()) { try { await load(); draw(); } catch (e) { /* 다음 주기에 다시 */ } }
      };
      const draw = () => {
        for (const s of sensors) {
          const c = cells[s.id];
          if (!c) continue;
          let cls = "", value = "--", ma = s.unit_id === null ? "DS18B20" : `${s.unit_id}번 모듈`;
          if (live && s.unit_id === null) {
            const t = live.temperature_sensors.find((x) => x.assigned === s.key);
            const ok = t && t.temp_c !== null;
            value = ok ? `${FR.fmt(t.temp_c, 1)} ℃` : "응답 없음"; cls = ok ? "ok" : "bad";
          } else if (live) {
            const m = live.modules.find((x) => x.unit_id === s.unit_id);
            if (m && m.state === "ok") { value = `${FR.autoFmt(m.value)} ${s.unit}`; cls = "ok"; }
            else if (m) { value = m.state === "wire_break" ? "전류 없음" : FR.STATE_TEXT[m.state]; cls = m.state === "no_response" ? "bad" : "warn"; }
            if (m && m.ma !== null) ma += ` · ${maText(m.ma)}`;
          }
          c.root.className = "mod " + cls;
          c.value.textContent = value;
          c.ma.textContent = ma;
        }
      };
      ctx.body.append(line, box);
      ctx.every(async () => {
        try {
          const d = await api.get("/api/diagnostics");
          if (!ctx.alive() || busy) return;
          live = d;
          await load();
          draw();
        } catch (e) { /* 다음 주기에 다시 */ }
      }, 1000);
    },
  };
})();
