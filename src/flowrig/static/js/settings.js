// 설정 화면의 뼈대와 매일 쓰는 칸(경보 기준, 화면, 연결, 날짜·시각).
// 칸마다 제 초안만 들고 있고, 저장은 그 칸의 항목만 보낸다.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, $ = FR.$, api = FR.api;
  const st = state.settings;

  // 왼쪽 메뉴. 칸이 하나뿐인 묶음은 바로 그 칸이 열린다.
  const SECTIONS = [
    { id: "alarms", label: "경보 기준", pane: "alarms" },
    { id: "pump", label: "펌프", pane: "pumplimits", when: () => !!FR.pump() }, // 펌프를 연결했을 때만
    { id: "display", label: "화면", pane: "display" },
    { id: "connect", label: "연결", items: ["wifi", "cloud", "lan"], desc: "와이파이, 인터넷 저장, 다른 기기에서 보기" },
    { id: "time", label: "날짜·시각", pane: "time" },
    { id: "system", label: "시스템", items: ["info", "power", "backup", "update", "lock", "help"], desc: "장치 정보, 끄기, 백업, 업데이트, 잠금, 도움말" },
    { id: "install", label: "설치·점검", items: ["setup", "sensorlist", "zero", "temp", "comm", "current", "faults", "pumpset"], desc: "장치를 처음 설치하거나 센서를 바꿨을 때 쓰는 곳입니다. 평소에는 건드리지 않습니다." },
  ];
  const sections = () => SECTIONS.filter((s) => !s.when || s.when());
  const PANES = (FR.PANES = {}); // id → { title, desc, build(ctx) }

  // ---------- 칸 올리기 ----------
  // 칸 하나를 container에 올린다. 설정 화면과 '처음 설정' 안내가 함께 쓴다.
  // 돌려주는 것: { destroy(), guard: { dirty(), save() } | null }
  FR.mountPane = function mountPane(id, container, opt = {}) {
    const timers = [];
    let alive = true;
    const actions = h("div", { class: "pactions" });
    const body = h("div", { class: "pbody" });
    const leavers = [];
    const mount = { guard: null };
    const ctx = {
      body, actions, wizard: !!opt.wizard,
      alive: () => alive,
      // 주기 작업. 칸을 떠나면 저절로 멈춘다(겹쳐 열려도 타이머가 남지 않는다)
      every(fn, ms) { const run = () => { if (alive) fn(); }; run(); timers.push(setInterval(run, ms)); },
      later(fn, ms) { timers.push(setTimeout(() => { if (alive) fn(); }, ms)); },
      setGuard(g) { mount.guard = g; },
      onLeave(fn) { leavers.push(fn); }, // 칸을 떠날 때 한 번 부른다
      rebuild() { if (!alive) return; mount.destroy(); Object.assign(mount, FR.mountPane(id, container, opt)); if (opt.onRebuild) opt.onRebuild(mount); },
    };
    const pane = PANES[id];
    const back = opt.onBack ? h("button", { class: "btn back", onclick: opt.onBack }, "‹ 뒤로") : null;
    container.replaceChildren(h("div", { class: "phead" }, back, h("div", { class: "title" }, pane.title), actions), body);
    mount.destroy = () => { if (alive) for (const fn of leavers) fn(); alive = false; for (const t of timers) { clearInterval(t); clearTimeout(t); } timers.length = 0; };
    Promise.resolve().then(() => pane.build(ctx)).catch((e) => {
      if (!alive) return;
      body.replaceChildren(h("div", { class: "muted center" }, h("div", {}, "이 화면을 불러오지 못했습니다."), h("div", { class: "note" }, e.message || String(e)),
        h("button", { class: "btn", onclick: () => ctx.rebuild() }, "다시 시도")));
    });
    return mount;
  };

  let mounted = null;
  let gen = 0;
  function unmount() {
    if (mounted) mounted.destroy();
    mounted = null;
  }
  FR.leaveSettings = unmount;
  // 바꾼 것이 저장되지 않았으면 묻는다. 떠나도 되면 true.
  FR.guardPrompt = async function guardPrompt(guard) {
    if (!guard || !guard.dirty()) return true;
    const pick = await Keyboard.choiceDialog({
      message: "바꾼 내용이 저장되지 않았습니다",
      lines: guard.changes ? guard.changes().slice(0, 5) : null,
      buttons: [{ label: "계속 고치기", value: "stay" }, { label: "버리기", value: "drop" }, { label: "저장", value: "save", kind: "primary" }],
    });
    if (pick === "drop") return true;
    if (pick === "save") return guard.save(true);
    return false;
  };
  FR.leaveGuard = () => FR.guardPrompt(mounted && mounted.guard);

  async function go(section, pane) {
    if (!(await FR.canLeave())) return;
    st.section = section;
    st.pane = pane;
    FR.buildSettings();
  }
  FR.openSettings = async function openSettings(section, pane) {
    if (state.page !== "settings") { await FR.showPage("settings", { section, pane }); return; }
    await go(section, pane || null);
  };

  const drawMenu = (menu, current) => menu.replaceChildren(...sections().map((s) => h("button", { class: s.id === current ? "on" : "", onclick: () => go(s.id, null) }, s.label)));
  // 펌프를 연결하거나 끊으면 메뉴의 「펌프」가 생기거나 없어진다. 보던 칸은 건드리지 않는다
  FR.pumpToggled = () => {
    const menu = $("#page-settings .smenu");
    if (state.page !== "settings" || !menu) return;
    if (st.section === "pump" && !FR.pump()) FR.buildSettings(); else drawMenu(menu, st.section);
  };

  FR.buildSettings = function buildSettings() {
    unmount();
    gen++;
    const page = $("#page-settings");
    const sec = sections().find((s) => s.id === st.section) || SECTIONS[0];
    const menu = h("div", { class: "smenu" });
    drawMenu(menu, sec.id);
    const pane = h("div", { class: "spane panel" });
    page.replaceChildren(menu, pane);
    const paneId = sec.pane || st.pane;
    if (paneId && PANES[paneId]) {
      mounted = FR.mountPane(paneId, pane, { onBack: sec.items ? () => go(sec.id, null) : null, onRebuild: (m) => { mounted = m; } });
      return;
    }
    // 묶음의 첫 화면: 큰 칸들 가운데 하나를 고른다
    pane.append(
      h("div", { class: "phead" }, h("div", { class: "title" }, sec.label), h("div", { class: "note one" }, sec.desc || "")),
      h("div", { class: "tiles n" + sec.items.length }, sec.items.map((id) => h("button", { class: "tile", onclick: () => go(sec.id, id) },
        h("b", {}, PANES[id].title), h("span", {}, PANES[id].desc || "")))));
  };

  // ---------- 칸에서 쓰는 부품 ----------
  // 눌러서 숫자판으로 고치는 칸. opt.changed()가 참이면 바뀐 칸으로 표시한다.
  FR.numField = function numField(label, getValue, setValue, opt = {}) {
    const btn = h("button", { class: "field numfield" });
    const show = () => { btn.textContent = String(getValue()); btn.classList.toggle("changed", !!(opt.changed && opt.changed())); };
    btn.addEventListener("click", async () => {
      const out = await Keyboard.numberInput({ label, value: getValue(), unit: opt.unit || "", min: opt.min ?? null, max: opt.max ?? null, integer: !!opt.integer, sub: opt.sub || "" });
      if (out !== null) { setValue(out); show(); if (opt.onChange) opt.onChange(); }
    });
    btn.show = show;
    show();
    return btn;
  };

  // 초안을 들고 있다가, 저장할 때 최신 설정을 새로 받아 이 칸의 항목만 덮어써 보낸다.
  //   read(cfg) → 이 칸의 값만 담은 객체,  write(cfg, draft) → cfg에 덮어쓰기
  //   changes(orig, draft) → ["수온 높음 40 → 30 ℃", ...]
  FR.makeDraft = function makeDraft(ctx, cfg, { read, write, changes, ask, guarded = true }) {
    const orig = read(cfg);
    const draft = JSON.parse(JSON.stringify(orig));
    const dirty = () => JSON.stringify(draft) !== JSON.stringify(orig);
    const save = async (quiet) => {
      if (!quiet) {
        const ok = await Keyboard.confirmDialog({ message: ask, lines: changes(orig, draft).slice(0, 6), sub: "저장하면 바로 적용됩니다.", ok: "저장" });
        if (!ok) return false;
      }
      try {
        const fresh = await api.get("/api/config");
        write(fresh, draft);
        const r = await api.put("/api/config", fresh);
        FR.toast(r.restart_required ? "저장했습니다. 일부 항목은 프로그램을 다시 시작해야 적용됩니다." : "저장했습니다");
        Object.assign(orig, JSON.parse(JSON.stringify(draft)));
        ctx.rebuild();
        return true;
      } catch (e) { FR.fail(e); return false; }
    };
    const saveBtn = h("button", { class: "btn primary", onclick: FR.once(() => save(false)) }, "저장");
    const undoBtn = h("button", { class: "btn", onclick: () => ctx.rebuild() }, "되돌리기");
    const touch = () => { saveBtn.disabled = undoBtn.disabled = !dirty(); };
    ctx.actions.append(undoBtn, saveBtn);
    // 자동 정지가 믿는 값들이라, 펌프를 연결한 장치의 센서·경보 기준은 다른 기기에서 저장할 수 없다
    if (guarded && FR.pump() && !FR.isLocal) saveBtn.replaceWith(h("div", { class: "note warn" }, FR.FAR_NOTE));
    ctx.setGuard({ dirty, save, changes: () => changes(orig, draft) });
    touch();
    return { orig, draft, dirty, touch };
  };

  const r4 = (v) => Number(Number(v).toPrecision(4));

  // ---------- 경보 기준 / 고장 판정 기준 ----------
  function thresholdPane(rowsOf, ask, note) {
    return async (ctx) => {
      const cfg = await api.get("/api/config");
      if (!ctx.alive()) return;
      const pu = cfg.display.pressure_unit;
      const rows = rowsOf(FR.P_LABEL[pu], FR.P_FACTOR[pu]);
      // 압력 기준은 bar로 저장하고, 화면에서는 표시 단위로 보여 주고 고친다
      const shown = (key, f) => r4(d.draft[key] * f);
      const d = FR.makeDraft(ctx, cfg, {
        ask,
        read: (c) => Object.fromEntries(rows.map(([key]) => [key, c.alarms[key]])),
        write: (c, draft) => Object.assign(c.alarms, draft),
        changes: (orig, draft) => rows.filter(([key]) => orig[key] !== draft[key]).map(([key, label, , unit, , , f = 1]) => `${label}: ${r4(orig[key] * f)} → ${r4(draft[key] * f)} ${unit}`),
      });
      ctx.body.append(
        h("div", { class: "rows" }, rows.map(([key, label, desc, unit, min, max, f = 1]) =>
          h("div", { class: "setrow" },
            h("div", { class: "grow" }, h("div", {}, label), h("div", { class: "note" }, desc)),
            FR.numField(label, () => shown(key, f), (v) => { d.draft[key] = f === 1 ? v : Number((v / f).toPrecision(7)); }, { unit, min, max, onChange: d.touch, changed: () => d.draft[key] !== d.orig[key] }),
            h("span", { class: "unit" }, unit)))),
        note ? h("div", { class: "note" }, typeof note === "function" ? note() : note) : null);
    };
  }
  PANES.alarms = {
    title: "경보 기준", desc: "수온·유량·차압·압력의 경보 기준",
    build: thresholdPane((pl, pf) => [
      ["temp_high_c", "수온 높음", "물 온도가 이보다 높으면 알립니다 (펌프 설명서의 허용 수온보다 낮게)", "℃", 0, 100],
      ["flow_low_lpm", "유량 낮음", "시험 중에 유량이 이보다 낮으면 알립니다", "L/min", 0, 1000],
      ["dp_high_bar", "차압 높음", "필터 앞뒤의 압력 차이가 이보다 크면 알립니다", pl, 0.001, 10000, pf],
      ["p_in_high_bar", "전단 압력 높음", "필터 앞의 압력이 이보다 높으면 알립니다", pl, 0.001, 10000, pf],
    ], "경보 기준을 저장할까요?", () => "경보는 화면에만 나오고 소리는 나지 않습니다. 값이 5초 넘게 정상이면 저절로 풀립니다." + (FR.pump() ? " 펌프가 멈추는 기준은 왼쪽 「펌프」에서 정합니다." : "")),
  };
  PANES.faults = {
    title: "고장 판정 기준", desc: "센서 단선·응답 없음으로 보는 기준",
    build: thresholdPane(() => [
      ["wire_break_mA", "단선으로 보는 전류", "센서 전류가 이보다 낮으면 선이 끊긴 것으로 봅니다", "mA", 0, 4],
      ["over_range_mA", "범위 초과로 보는 전류", "센서 전류가 이보다 높으면 범위를 넘은 것으로 봅니다", "mA", 20, 25],
      ["module_timeout_s", "변환 모듈 응답 없음", "이 시간 동안 응답이 없으면 알립니다", "초", 1, 600],
      ["temp_timeout_s", "수온 센서 응답 없음", "이 시간 동안 읽지 못하면 알립니다", "초", 1, 600],
    ], "고장 판정 기준을 저장할까요?", "보통은 바꿀 필요가 없습니다."),
  };

  // ---------- 화면: 표시 단위, 밝기 ----------
  const DIM_KEY = "flowrig.dimMinutes";
  FR.dimMinutes = () => { try { return Number(localStorage.getItem(DIM_KEY)) || 0; } catch (e) { return 0; } };
  PANES.display = {
    title: "화면", desc: "압력 표시 단위, 화면 밝기",
    async build(ctx) {
      const [cfg, bright] = await Promise.all([api.get("/api/config"), api.get("/api/system/brightness").catch(() => ({ available: false }))]);
      if (!ctx.alive()) return;
      const d = FR.makeDraft(ctx, cfg, {
        guarded: false,
        ask: "압력 표시 단위를 저장할까요?",
        read: (c) => ({ unit: c.display.pressure_unit }),
        write: (c, draft) => { c.display.pressure_unit = draft.unit; },
        changes: (orig, draft) => (orig.unit === draft.unit ? [] : [`압력 표시 단위: ${FR.P_LABEL[orig.unit]} → ${FR.P_LABEL[draft.unit]}`]),
      });
      const unitSeg = h("div", { class: "seg" });
      const drawUnit = () => unitSeg.replaceChildren(...Object.keys(FR.P_LABEL).map((u) => h("button", { class: (d.draft.unit === u ? "on" : "") + (d.draft.unit === u && u !== d.orig.unit ? " changed" : ""), onclick: () => { d.draft.unit = u; drawUnit(); d.touch(); } }, FR.P_LABEL[u])));
      drawUnit();

      // 밝기: 누르는 즉시 바뀐다(저장 버튼과 무관). 본체 화면에서만.
      const usable = bright.available && FR.isLocal;
      let percent = bright.saved_percent || bright.percent || 100;
      const bar = h("div", { class: "bright" });
      const drawBar = () => bar.replaceChildren(...[10, 20, 30, 40, 50, 60, 70, 80, 90, 100].map((p) =>
        h("button", { class: p <= percent ? "on" : "", disabled: !usable, "aria-label": `밝기 ${p}%`, onclick: async () => {
          try { const r = await api.post("/api/system/brightness", { percent: p }); percent = r.saved_percent || p; drawBar(); } catch (e) { FR.fail(e); }
        } })));
      drawBar();
      const dimSeg = h("div", { class: "seg" });
      const drawDim = () => dimSeg.replaceChildren(...[[0, "끔"], [5, "5분"], [10, "10분"], [30, "30분"]].map(([m, label]) =>
        h("button", { class: FR.dimMinutes() === m ? "on" : "", disabled: !usable, onclick: () => { try { localStorage.setItem(DIM_KEY, String(m)); } catch (e) { /* 기억 못 해도 이번에는 적용된다 */ } drawDim(); } }, label)));
      drawDim();
      ctx.body.append(
        h("div", { class: "rows" },
          h("div", { class: "setrow" }, h("div", { class: "grow" }, h("div", {}, "압력 표시 단위"), h("div", { class: "note" }, "화면, 경보 기준, CSV 파일에 함께 적용됩니다")), unitSeg),
          usable ? [
            h("div", { class: "setrow" }, h("div", { class: "grow" }, h("div", {}, "화면 밝기"), h("div", { class: "note" }, "누르면 바로 바뀝니다")), h("span", { class: "muted" }, "어둡게"), bar, h("span", { class: "muted" }, "밝게")),
            h("div", { class: "setrow" }, h("div", { class: "grow" }, h("div", {}, "만지지 않으면 어둡게"), h("div", { class: "note" }, "만지거나 경보가 나면 다시 밝아집니다")), dimSeg),
          ] : null),
        usable ? null : h("div", { class: "note" }, bright.available ? "화면 밝기는 장치 본체의 화면에서만 바꿀 수 있습니다." : "이 화면은 밝기 조절을 지원하지 않습니다."));
    },
  };

  // ---------- 날짜·시각 ----------
  const stamp = (epoch) => new Date((epoch + state.devOffsetMin * 60) * 1000).toISOString();
  PANES.time = {
    title: "날짜·시각", desc: "장치 시계 확인, 직접 맞추기",
    async build(ctx) {
      const info = await api.get("/api/system/time");
      if (!ctx.alive()) return;
      const clock = h("div", { class: "bigclock num" }, "--");
      const iso = stamp(info.epoch);
      const val = { y: +iso.slice(0, 4), mo: +iso.slice(5, 7), d: +iso.slice(8, 10), hh: +iso.slice(11, 13), mm: +iso.slice(14, 16) };
      let status;
      if (info.ntp_synchronized) status = ["ok", "인터넷 시각과 맞춰져 있습니다. 따로 할 일이 없습니다."];
      else if (info.suspect || info.ok === false) status = ["bad", "시계가 맞지 않을 수 있습니다. 인터넷에 연결하거나 아래에서 직접 맞추세요."];
      else if (info.manual) status = ["ok", "직접 맞춘 시각입니다. 전원을 껐다 켜면 다시 확인해야 합니다."];
      else status = ["", "이 기기에서는 시계가 맞는지 확인할 수 없습니다."];
      const set = async (confirm) => {
        const text = `${val.y}-${FR.pad2(val.mo)}-${FR.pad2(val.d)} ${FR.pad2(val.hh)}:${FR.pad2(val.mm)}:00`;
        if (!confirm && !(await Keyboard.confirmDialog({ message: "장치 시계를 이 시각으로 맞출까요?", lines: [text.slice(0, 16)], sub: "「맞추기」를 누르는 순간이 이 시각의 0초가 됩니다.", ok: "맞추기" }))) return;
        try {
          await api.post("/api/system/time", { time: text, confirm });
          FR.toast("시계를 맞췄습니다");
          ctx.later(() => ctx.rebuild(), 1500); // 새 시각의 값이 올 때까지 잠깐 기다린다
        } catch (e) {
          if (e.code === "confirm_required" && !confirm) {
            if (await Keyboard.confirmDialog({ message: "지금 시계와 1년 넘게 차이가 납니다", sub: `${e.message}\n넣은 날짜가 맞습니까?`, ok: "맞습니다", danger: true })) await set(true);
          } else FR.fail(e);
        }
      };
      let editor;
      if (!FR.isLocal) editor = h("div", { class: "note" }, "시계는 장치 본체의 화면에서만 맞출 수 있습니다.");
      else if (info.ntp_synchronized) editor = null;
      else if (!info.can_set) editor = h("div", { class: "note warn" }, "시험 중에는 시계를 바꿀 수 없습니다. 시험을 종료한 뒤 맞추세요.");
      else {
        const f = (key, label, unit, min, max) => h("div", { class: "tfield" }, FR.numField(label, () => val[key], (v) => { val[key] = v; }, { min, max, integer: true }), h("span", {}, unit));
        editor = h("div", { class: "timeedit" },
          f("y", "년", "년", 2025, 2099), f("mo", "월", "월", 1, 12), f("d", "일", "일", 1, 31), f("hh", "시 (0~23)", "시", 0, 23), f("mm", "분", "분", 0, 59),
          h("button", { class: "btn primary", onclick: FR.once(() => set(false)) }, "이 시각으로 맞추기"));
      }
      ctx.body.append(
        h("div", { class: "label" }, "지금 장치 시계"), clock,
        h("div", { class: "statusline " + status[0] }, status[1]),
        editor,
        h("div", { class: "note bottom" }, "이 장치에는 시계용 배터리가 없습니다. 인터넷 없이 쓰면 전원이 꺼져 있던 만큼 시계가 늦어지므로, 켠 뒤에 한 번 확인하세요."));
      ctx.every(() => { const s = stamp(FR.deviceNow()); clock.textContent = `${s.slice(0, 10)}  ${s.slice(11, 19)}`; }, 500);
    },
  };

  // ---------- 연결: 와이파이·랜선 ----------
  PANES.wifi = {
    title: "와이파이·랜선", desc: "인터넷에 연결합니다",
    build(ctx) {
      const devBox = h("div", { class: "steps" });
      const list = h("div", { class: "wifilist" });
      const info = h("div", { class: "note grow" });
      const scanBtn = h("button", { class: "btn" }, "와이파이 찾기");
      let busy = false; // 연결하는 동안(최대 45초)에는 다른 것을 누르지 못하게 한다
      let found = [];
      const drawStatus = (s) => {
        if (!s.available) { devBox.replaceChildren(h("div", { class: "muted" }, "이 기기에서는 연결 설정을 할 수 없습니다. 장치 본체에서 쓸 수 있습니다.")); scanBtn.disabled = true; return; }
        devBox.replaceChildren(...(s.devices.length ? s.devices : [{ type_text: "연결 장치", connected: false, addresses: [] }]).map((d) => h("div", { class: "step" + (d.connected ? " done" : "") },
          h("div", { class: "no" }, d.connected ? "✓" : "–"),
          h("div", { class: "txt" }, d.type_text + (d.connected && d.type === "wifi" && d.name ? ` (${d.name})` : "")),
          h("div", { class: d.connected ? "" : "muted" }, d.connected ? (d.addresses[0] || "주소 받는 중") : d.type === "ethernet" ? "랜선이 꽂혀 있지 않음" : "연결 안 됨"))));
      };
      const drawList = () => list.replaceChildren(...found.slice(0, 3).map((n) => h("button", { class: "wifi" + (n.in_use ? " on" : ""), disabled: busy, onclick: () => connect(n) },
        h("span", { class: "ssid" }, n.ssid), n.in_use ? h("span", { class: "badge ok" }, "연결됨") : "", h("span", { class: "muted" }, n.secured ? "비밀번호 있음" : "비밀번호 없음"), h("span", { class: "num muted" }, `세기 ${n.signal}%`))));
      const setBusy = (on) => { busy = on; scanBtn.disabled = on; drawList(); };
      const loadStatus = async () => { if (busy) return; try { const s = await api.get("/api/network"); if (ctx.alive() && !busy) drawStatus(s); } catch (e) { /* 다음 주기에 다시 */ } };
      const connect = async (n) => {
        if (busy) return;
        let password = null;
        if (n.secured) {
          password = await Keyboard.textInput({ label: `「${n.ssid}」 비밀번호`, value: "", maxLength: 63, lang: "en", trim: false, password: true, hint: "대문자는 ⇧, 기호는 「기호」를 누르세요. 띄어쓰기도 글자로 들어갑니다." });
          if (password === null || password === undefined) return;
          if (password.length < 8) { FR.toast("비밀번호는 8자 이상입니다", true); return; }
        } else if (!(await Keyboard.confirmDialog({ message: `「${n.ssid}」에 연결할까요?`, sub: "비밀번호가 없는 와이파이입니다.", ok: "연결" }))) return;
        if (busy || !ctx.alive()) return;
        setBusy(true);
        info.textContent = `「${n.ssid}」에 연결하는 중입니다… 최대 45초 걸립니다. 기다려 주세요.`;
        info.classList.add("busy");
        try {
          const s = await api.post("/api/network/wifi", { ssid: n.ssid, password });
          if (ctx.alive()) { drawStatus(s); FR.toast(`「${n.ssid}」에 연결했습니다`); }
        } catch (e) { if (ctx.alive()) FR.fail(e); }
        info.classList.remove("busy");
        if (!ctx.alive()) return;
        info.textContent = "";
        setBusy(false);
        scan();
      };
      const scan = async () => {
        if (busy) return;
        scanBtn.disabled = true;
        info.textContent = "주변 와이파이를 찾는 중…";
        try {
          const r = await api.get("/api/network/wifi");
          if (!ctx.alive() || busy) return;
          found = r;
          drawList();
          info.textContent = found.length ? "연결할 와이파이를 누르세요. 세기가 센 것부터 3개까지 보입니다." : "와이파이를 찾지 못했습니다.";
        } catch (e) { if (ctx.alive()) info.textContent = e.message; }
        if (!busy) scanBtn.disabled = false;
      };
      scanBtn.addEventListener("click", scan);
      ctx.actions.append(scanBtn);
      ctx.body.append(
        h("div", { class: "note" }, "랜선은 꽂으면 저절로 연결됩니다. 와이파이는 한 번 연결하면 전원을 껐다 켜도 다시 연결됩니다."),
        devBox, list, info);
      ctx.every(loadStatus, 3000);
    },
  };

  // ---------- 연결: 인터넷 저장(원격 보기) ----------
  PANES.cloud = {
    title: "인터넷 저장 (원격 보기)", desc: "밖에서도 기록을 볼 수 있게 올립니다",
    build(ctx) {
      const STATE = { off: ["꺼짐", ""], unconfigured: ["준비되지 않음", "bad"], connecting: ["연결하는 중", ""], ok: ["올리는 중 (정상)", "ok"], error: ["올리지 못하고 있음", "bad"], sim: ["모의 모드라 올리지 않음", ""] };
      const badge = h("span", { class: "badge" });
      const code = h("div", { class: "bigcode" }, "----");
      const codeNote = h("div", { class: "note" });
      const detail = h("div", { class: "note" });
      const seg = h("div", { class: "seg" });
      const rotate = h("button", { class: "btn", hidden: true }, "연결 코드 새로 받기");
      let enabled = null;
      const setEnabled = async (on) => {
        const ok = await Keyboard.confirmDialog({
          message: on ? "인터넷 저장을 켤까요?" : "인터넷 저장을 끌까요?",
          sub: on ? "시험 기록과 측정값을 인터넷의 저장소에도 올립니다.\n인터넷이 끊기면 모아 두었다가 다시 올립니다." : "장치 안에는 계속 저장됩니다. 이미 올린 자료는 지워지지 않습니다.",
          ok: on ? "켜기" : "끄기",
        });
        if (!ok) return;
        try { const cfg = await api.get("/api/config"); cfg.cloud.enabled = on; await api.put("/api/config", cfg); tick(); } catch (e) { FR.fail(e); }
      };
      rotate.addEventListener("click", FR.once(async () => {
        const ok = await Keyboard.confirmDialog({ message: "연결 코드를 새로 받을까요?", sub: "지금 코드는 바로 못 쓰게 됩니다. 밖에서 보던 사람은 새 코드를 넣어야 합니다.\n기록은 그대로 남습니다.", ok: "새로 받기", danger: true });
        if (!ok) return;
        try { await api.post("/api/cloud/rotate-code"); FR.toast("새 연결 코드를 받았습니다"); tick(); } catch (e) { FR.fail(e); }
      }));
      const tick = async () => {
        let c;
        try { c = await api.get("/api/cloud"); } catch (e) { return; }
        if (!ctx.alive()) return;
        const [text, cls] = STATE[c.state] || [c.state, ""];
        badge.textContent = text;
        badge.className = "badge " + cls;
        if (enabled !== c.enabled) {
          enabled = c.enabled;
          seg.replaceChildren(h("button", { class: c.enabled ? "" : "on", onclick: () => enabled && setEnabled(false) }, "끔"), h("button", { class: c.enabled ? "on" : "", onclick: () => enabled || setEnabled(true) }, "켬"));
        }
        code.textContent = c.code || "----";
        rotate.hidden = !(c.code && FR.isLocal);
        codeNote.textContent = c.code
          ? `밖에서 볼 때 웹 화면에 이 코드를 넣습니다.${c.viewer_url ? " 주소: " + c.viewer_url : ""}`
          : c.state === "unconfigured" ? "인터넷 저장이 아직 준비되지 않았습니다. 설치 담당자에게 문의하세요." : c.state === "sim" ? "모의 모드에서는 연결 코드를 받지 않습니다." : "인터넷 저장소에 처음 연결되면 코드가 나옵니다.";
        const parts = [];
        if (c.notice) parts.push(c.notice);
        if (c.last_ok_at) parts.push(`마지막으로 올린 때 ${FR.dayTimeText(c.last_ok_at)}`);
        if (c.pending_samples) parts.push(`아직 못 올린 측정값 ${c.pending_samples}건`);
        if (c.last_error) parts.push(c.last_error);
        detail.textContent = parts.join(" · ");
      };
      ctx.actions.append(rotate);
      ctx.body.append(
        h("div", { class: "note" }, "장치 안의 저장은 그대로이고, 인터넷이 끊겨도 시험은 계속 기록됩니다."),
        h("div", { class: "rows" },
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "인터넷 저장"), seg),
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "지금 상태"), badge)),
        h("div", { class: "label" }, "연결 코드"), code, codeNote, detail);
      ctx.every(tick, 2000);
    },
  };

  // ---------- 연결: 다른 기기에서 보기 ----------
  PANES.lan = {
    title: "다른 기기에서 보기", desc: "같은 공유기에 연결된 PC·휴대폰에서 봅니다",
    async build(ctx) {
      const net = await api.get("/api/system/network");
      if (!ctx.alive()) return;
      const pending = net.lan_access !== net.active;
      const setLan = async (on) => {
        const ok = await Keyboard.confirmDialog({
          message: on ? "다른 기기에서 보는 것을 허용할까요?" : "다른 기기에서 보는 것을 막을까요?",
          sub: on ? "같은 공유기에 연결된 PC·휴대폰의 인터넷 창에서 이 화면을 보고 조작할 수 있게 됩니다.\n믿을 수 있는 사내 통신망에서만 켜세요." : "이 본체의 화면에서만 볼 수 있게 됩니다.",
          ok: on ? "허용" : "막기",
        });
        if (!ok) return;
        try { const cfg = await api.get("/api/config"); cfg.server.lan_access = on; await api.put("/api/config", cfg); ctx.rebuild(); } catch (e) { FR.fail(e); }
      };
      ctx.body.append(
        h("div", { class: "note" }, "회사 밖(인터넷)에서는 이 주소로 들어올 수 없습니다. 밖에서 보려면 「인터넷 저장」을 쓰세요."),
        h("div", { class: "rows" },
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "다른 기기에서 보기"),
            h("div", { class: "seg" }, h("button", { class: net.lan_access ? "" : "on", onclick: () => net.lan_access && setLan(false) }, "막음"), h("button", { class: net.lan_access ? "on" : "", onclick: () => net.lan_access || setLan(true) }, "허용"))),
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "지금 상태"), h("span", { class: "badge " + (net.active ? "ok" : "") }, net.active ? "허용하는 중" : "이 본체에서만 열림"))));
      if (net.active || net.lan_access) {
        ctx.body.append(h("div", { class: "label" }, pending ? "다시 시작한 뒤, 인터넷 창의 주소 칸에 넣을 주소" : "인터넷 창의 주소 칸에 넣을 주소"),
          ...(net.addresses.length ? net.addresses.slice(0, 2).map((a) => h("div", { class: "netaddr num" }, a)) : [h("div", { class: "muted" }, "연결되어 있지 않습니다. 랜선이나 와이파이를 확인하세요.")]));
      }
      if (pending) {
        ctx.body.append(h("div", { class: "note warn bottom" }, "바꾼 내용은 프로그램을 다시 시작해야 적용됩니다. (설정 > 시스템 > 끄기·다시 시작)"));
      }
    },
  };
})();
