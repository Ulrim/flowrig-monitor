// 수류 시험장치 모니터링 화면 — 위쪽 띠, 화면 전환, 실시간 연결, 화면 크기 맞춤.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, $ = FR.$, api = FR.api;
  const bootAt = performance.now();
  let lastTouch = performance.now();

  // ---------- 위쪽 띠 ----------
  const clockBad = () => { const c = state.live && state.live.clock; return !!(c && (c.ok === false || c.suspect)); };
  let bandAction = null;

  FR.updateTop = function updateTop() {
    const live = state.live;
    const stale = FR.isStale();
    // 시계: 장치의 시각을 보여 준다(보는 기기의 시각이 아니다)
    const clock = $("#clock");
    clock.textContent = state.clockOffset === null ? "--:--:--" : FR.clockText(FR.deviceNow());
    clock.classList.toggle("warn", clockBad());
    // 상태 표시 하나로 '지금 값을 믿어도 되는가'를 알린다
    const pill = $("#status-pill");
    const alarms = !stale && live ? live.alarms : [];
    let cls = "muted", text = "연결하는 중";
    if (live || performance.now() - bootAt > 4000) {
      const trouble = FR.sensorTrouble();
      if (stale) { cls = "bad"; text = state.connected ? "값이 오지 않음" : "연결 끊김"; }
      else if (alarms.length) { cls = "alarm"; text = `경보 ${alarms.length}건`; }
      else if (trouble) { cls = "warn"; text = `센서 확인 ${trouble}건`; }
      else { cls = "ok"; text = "측정 정상"; }
    }
    pill.className = "pill status " + cls;
    $("#status-text").textContent = text;
    $("#sim-badge").hidden = !(live && live.mode === "sim");
    const tp = $("#test-pill");
    tp.hidden = !(live && live.test);
    if (live && live.test) {
      // 연결이 끊긴 동안에는 멈춘 시간을 '시험 중'처럼 보이지 않게 한다
      tp.textContent = stale ? "시험 상태 확인 중" : `시험 중 ${FR.hms(live.test.elapsed_s)}`;
      tp.classList.toggle("stale", stale);
    }
    // 알림 띠: 가장 급한 것 하나만 보여 준다
    let band = null;
    const storage = (live && live.storage) || {};
    const danger = FR.pumpDanger();
    // 펌프가 자동으로 멈춘 것은 사람이 확인해야 풀리므로 다른 경보보다 앞에 둔다
    const pumpAuto = alarms.find((a) => a.code.startsWith("PUMP_AUTO_"));
    if (danger) {
      band = { cls: "alarm blink", text: danger, go: FR.isLocal ? "크게 보기 ›" : "조치 보기 ›", act: () => (FR.isLocal ? FR.expandPumpAlert() : FR.openAlarms("now")) };
    } else if (alarms.length) {
      const first = pumpAuto || alarms[alarms.length - 1];
      const mine = pumpAuto && FR.isLocal && FR.pump() && FR.pump().auto_stop;
      band = { cls: "alarm", text: first.message + (alarms.length > 1 ? `  외 ${alarms.length - 1}건` : ""), go: mine ? "까닭 확인 ›" : "조치 보기 ›", act: () => (mine ? FR.pumpAck() : FR.openAlarms("now")) };
    } else if (state.finished) {
      band = { cls: "info", text: state.finished.text, go: "결과 보기 ›", act: FR.showFinished };
    } else if (!stale && storage.recovered_from) {
      band = { cls: "warn", text: "기록 파일이 손상되어 새 파일로 기록을 시작했습니다", go: "자세히 ›", act: ackRecovery };
    } else if (!stale && clockBad()) {
      band = { cls: "warn", text: "시계가 맞지 않습니다. 기록되는 날짜와 시각이 틀릴 수 있습니다", go: "시계 맞추기 ›", act: () => FR.openSettings("time") };
    } else if (state.pendingReload) {
      band = { cls: "info", text: "프로그램이 업데이트되었습니다", go: "화면 새로 고치기 ›", act: () => location.reload() };
    } else if (!stale && live && live.setup_done === false && FR.isLocal && live.mode !== "sim") {
      band = { cls: "info", text: "처음 설정을 아직 마치지 않았습니다", go: "처음 설정 ›", act: () => FR.openSetup() };
    }
    const el = $("#band");
    const wasHidden = el.hidden;
    el.hidden = !band;
    if (band) {
      el.className = band.cls;
      $("#band-text").textContent = band.text;
      $("#band-go").textContent = band.go;
      bandAction = band.act;
    }
    const hadPump = document.documentElement.classList.contains("has-pump");
    FR.updatePump();
    if (wasHidden !== el.hidden || hadPump !== !!FR.pump()) requestAnimationFrame(FR.drawMonitorGraph);
  };

  async function ackRecovery() {
    const s = (state.live && state.live.storage) || {};
    const ok = await Keyboard.confirmDialog({
      message: "기록 파일이 손상되어 새 파일로 시작했습니다",
      sub: `손상된 파일은 지우지 않고 장치 안에 따로 보관했습니다.\n${String(s.recovered_from || "").split("/").pop()}\n이전 시험 기록이 필요하면 관리자에게 알려 주세요. 새 시험은 정상으로 기록됩니다.`,
      ok: "확인했습니다", cancel: "나중에",
    });
    if (!ok) return;
    try { await api.post("/api/system/storage/ack-recovery"); if (state.live && state.live.storage) state.live.storage.recovered_from = null; FR.updateTop(); } catch (e) { FR.fail(e); }
  }

  // ---------- 화면 전환 ----------
  FR.showPage = async function showPage(name, opt) {
    if (name === state.page && !opt) return;
    if (!(await FR.canLeave())) return; // 저장하지 않은 설정이 있으면 먼저 묻는다
    if (state.page === "settings") FR.leaveSettings();
    if (state.page === "history") FR.leaveHistory();
    state.page = name;
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.page === name));
    document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + name));
    if (name === "monitor") { FR.updateMonitor(); requestAnimationFrame(FR.drawMonitorGraph); }
    if (name === "test") { FR.buildTest(); FR.updateTest(); }
    if (name === "history") { FR.buildHistory(); FR.loadHistory(); }
    if (name === "settings") {
      if (opt) { state.settings.section = opt.section; state.settings.pane = opt.pane || null; }
      FR.buildSettings();
    }
  };

  function refresh() {
    FR.updateTop();
    if (state.page === "monitor") { FR.updateMonitor(); FR.drawMonitorGraph(); }
    if (state.page === "test") FR.updateTest();
    if (state.page === "history") FR.tickHistory();
    FR.promptInterrupted();
    FR.offerSetup();
    updateDown();
    askStatus();
    updatePortrait();
    maybeReload();
    maybeDim();
  }

  // ---------- 값이 뜸할 때 ----------
  // 연결은 살아 있는데 새 값이 오지 않으면(저장이 막힘) 직접 물어본다. 펌프 상태와 경보가 늦지 않게
  let asking = false;
  async function askStatus() {
    if (asking || !FR.pump() || !state.connected || performance.now() - state.lastMsgAt < 2500) return;
    asking = true;
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 2500);
    const before = state.lastMsgAt;
    try {
      const msg = await (await fetch("/api/status", { signal: ctl.signal })).json();
      // 묻는 사이에 새 값이 왔으면 그쪽이 낫다. 측정이 멈춘 것이면 '값이 오지 않음'으로 남긴다
      if (state.connected && state.lastMsgAt === before && msg.alarms && msg.last_sample_age_s < 3) onMessage(msg);
    } catch (e) { /* 다음 번에 다시 */ } finally { clearTimeout(timer); asking = false; }
  }

  // ---------- 연결 끊김 안내 ----------
  // 잠깐 끊긴 것(프로그램 다시 시작, 업데이트)에는 깜박이지 않게 10초를 넘겼을 때만 덮는다
  let fatalText = "", lastProbe = 0;
  function updateDown() {
    const down = $("#down");
    const since = state.connected && !FR.isStale() ? null : state.downSince;
    const sec = since === null ? 0 : (performance.now() - since) / 1000;
    const show = sec > 10 && !FR.goodbyeOpen();
    down.hidden = !show;
    if (!show) return;
    $("#down-sec").textContent = `끊긴 지 ${sec < 90 ? Math.round(sec) + "초" : Math.round(sec / 60) + "분"}`;
    $("#down-detail").textContent = (FR.pump() && FR.isLocal ? "펌프가 돌고 있으면 차단기 손잡이를 직접 내리세요. " : "") + (fatalText || "몇 분이 지나도 그대로면 관리자에게 알려 주세요. 전원을 그냥 뽑지는 마세요.");
    if (performance.now() - lastProbe > 5000) {
      lastProbe = performance.now();
      // 프로그램은 떠 있는데 저장 장치를 못 여는 경우, 그 까닭을 받아 보여 준다
      fetch("/api/status").then((r) => r.json()).then((s) => { fatalText = s && s.fatal ? String(s.detail || "") : ""; }).catch(() => { fatalText = ""; });
    }
  }

  // ---------- 새 버전 ----------
  // 입력 중이거나 창이 열려 있으면 미루고, 한가해졌을 때 새로 읽는다
  function maybeReload() {
    if (!state.pendingReload || Keyboard.isOpen() || FR.isStale()) return;
    if (performance.now() - lastTouch < 15000) return;
    if (state.page === "settings" && FR.settingsDirty()) return;
    location.reload();
  }

  // ---------- 만지지 않으면 어둡게 (본체 화면만) ----------
  let dimmed = false, dimBlocked = false, swallowUntil = 0;
  async function maybeDim() {
    const minutes = FR.dimMinutes();
    if (!FR.isLocal || !minutes || dimmed || dimBlocked || FR.isStale()) return;
    if (state.live && state.live.alarms.length) return;
    if (performance.now() - lastTouch < minutes * 60000) return;
    dimmed = true;
    try { await api.post("/api/system/brightness", { percent: 10, dim: true }); }
    catch (e) { dimmed = false; dimBlocked = true; } // 밝기 조절이 안 되는 화면이면 다시 시도하지 않는다
  }
  async function wake() {
    dimmed = false;
    try {
      const b = await api.get("/api/system/brightness");
      if (b.available) await api.post("/api/system/brightness", { percent: b.saved_percent || 100 });
    } catch (e) { /* 다음에 만질 때 다시 */ }
  }
  document.addEventListener("pointerdown", (ev) => {
    lastTouch = performance.now();
    if (!dimmed) return;
    // 「펌프 정지」만은 어두워진 화면에서도 첫 손길에 눌린다
    if (ev.target.closest && ev.target.closest("#pump-stop")) { wake(); return; }
    // 어두워진 화면을 깨우는 첫 손길은 아무 버튼도 누르지 않게 삼킨다
    swallowUntil = performance.now() + 800;
    ev.preventDefault();
    ev.stopPropagation();
    wake();
  }, true);
  for (const name of ["pointerup", "click"]) {
    document.addEventListener(name, (ev) => { if (performance.now() < swallowUntil) { ev.preventDefault(); ev.stopPropagation(); } }, true);
  }

  // ---------- 실시간 연결 ----------
  function onMessage(msg) {
    const prevUnit = state.live && state.live.pressure_unit;
    const hadAlarms = state.live ? state.live.alarms.length : 0;
    const prev = state.live;
    state.live = msg;
    FR.noticeFinished(prev, msg);
    // 프로그램이 새 버전으로 바뀌었으면 화면 파일도 새로 읽어야 한다(한가할 때)
    if (state.build !== undefined && msg.build !== state.build) state.pendingReload = true;
    else state.build = msg.build;
    state.lastMsgAt = performance.now();
    state.downSince = null;
    if (msg.ts) {
      const t = Date.parse(msg.ts) / 1000;
      const off = t - Date.now() / 1000;
      // 장치 시계와 이 기기 시계의 차이. 값마다 흔들리지 않게 천천히 따라간다(크게 바뀌면 바로 맞춘다)
      state.clockOffset = state.clockOffset === null || Math.abs(off - state.clockOffset) > 2 ? off : state.clockOffset + (off - state.clockOffset) * 0.1;
      const m = /([+-])(\d\d):(\d\d)$/.exec(msg.ts);
      if (m) state.devOffsetMin = (m[1] === "-" ? -1 : 1) * (Number(m[2]) * 60 + Number(m[3]));
      else if (msg.ts.endsWith("Z")) state.devOffsetMin = 0;
    }
    FR.pushLive(msg);
    if (msg.alarms.length > hadAlarms) dimmed = false; // 새 경보가 나면 프로그램이 화면을 다시 밝힌다
    if (prevUnit && prevUnit !== msg.pressure_unit) {
      if (state.page === "history") FR.buildHistory();
      if (state.page === "test") FR.buildTest();
      FR.drawMonitorHead();
    }
    refresh();
  }

  function connect() {
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/live`);
    ws.onopen = () => {
      const wasDown = state.downSince !== null && performance.now() - state.downSince > 3000;
      state.connected = true;
      FR.reconnected();
      FR.loadLiveHistory();
      // 끊겼다가 다시 붙었으면 보던 화면을 새로 불러온다(고치던 설정은 건드리지 않는다)
      if (wasDown && state.page === "history") FR.loadHistory();
      if (wasDown && state.page === "settings" && !FR.settingsDirty() && !Keyboard.isOpen()) FR.buildSettings();
    };
    ws.onmessage = (ev) => { try { onMessage(JSON.parse(ev.data)); } catch (e) { console.error(e); } };
    ws.onclose = () => {
      state.connected = false;
      if (state.downSince === null) state.downSince = performance.now();
      refresh();
      setTimeout(connect, 2000);
    };
    ws.onerror = () => ws.close();
  }
  FR.settingsDirty = () => false; // settings.js가 덮어쓴다(아래)

  // ---------- 화면 크기 맞춤 ----------
  // 1280×720으로 짠 화면을 브라우저 크기에 맞춰 통째로 늘리거나 줄인다 (800×480 본체 화면에서는 0.625배)
  let fullOnPhone = false;
  function fitScreen() {
    const app = $("#app");
    const portrait = window.innerHeight > window.innerWidth * 1.15;
    document.documentElement.classList.toggle("portrait", portrait);
    document.documentElement.classList.toggle("simple", portrait && !fullOnPhone);
    // 가로 1280은 그대로 두고, 세로는 화면 비율에 맞춰 720~800 사이에서 늘린다 (800×480 화면이면 768)
    const height = Math.max(720, Math.min(800, Math.round((1280 * window.innerHeight) / window.innerWidth)));
    app.style.height = height + "px";
    const s = Math.min(window.innerWidth / 1280, window.innerHeight / height);
    // 「펌프 정지」는 실제 화면에서 64px보다 작아지면 안 된다. 줄여 보이는 화면은 세로가 720보다
    // 길게 잡혀 있어(800×480이면 768) 상단이 두꺼워져도 아래 내용이 들어간다
    const bar = Math.max(68, Math.min(104, Math.ceil(64 / s) + 1));
    document.documentElement.style.setProperty("--bar", bar + "px");
    document.documentElement.classList.toggle("tall-bar", bar > 90);
    if (portrait) {
      // 세로로 든 휴대폰: 화면을 위쪽에 붙이고 아래에 안내를 둔다
      app.style.top = "0";
      app.style.transform = `translate(-50%, 0) scale(${s})`;
      $("#portrait").style.top = fullOnPhone ? `${Math.round(height * s)}px` : "0";
    } else {
      app.style.top = "50%";
      app.style.transform = `translate(-50%, -50%) scale(${s})`;
    }
    requestAnimationFrame(FR.drawMonitorGraph);
  }

  // 세로로 든 휴대폰용 간단 보기: 큰 숫자만 읽기 좋게 보여 준다(조작은 가로로 돌려서)
  const PORTRAIT_KEYS = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us", "total_l"];
  function updatePortrait() {
    if (!document.documentElement.classList.contains("portrait")) return;
    const box = $("#portrait-body");
    if (fullOnPhone) {
      box.replaceChildren(h("div", { class: "phint" }, "휴대폰을 가로로 돌리면 크게 보입니다. 두 손가락으로 벌려 확대할 수도 있습니다."),
        h("button", { class: "pbtn", onclick: () => { fullOnPhone = false; fitScreen(); updatePortrait(); } }, "큰 숫자로 보기"));
      return;
    }
    const live = state.live, v = FR.values(), stale = FR.isStale();
    const alarms = live && !stale ? live.alarms : [];
    box.replaceChildren(
      h("div", { class: "phead" },
        h("span", { class: "pstate " + (stale ? "bad" : alarms.length ? "bad" : "ok") }, $("#status-text").textContent),
        FR.pump() ? h("span", { class: "pstate" + (FR.pump().stop_fail ? " bad" : "") }, `펌프 ${FR.pumpView().word}`) : null,
        live && live.test && !stale ? h("span", { class: "pstate test" }, `시험 중 ${FR.hms(live.test.elapsed_s)}`) : null,
        h("span", { class: "pclock" }, $("#clock").textContent)),
      alarms.length ? h("div", { class: "palarms" }, alarms.slice(-3).map((a) => h("div", {}, a.message))) : null,
      h("div", { class: "ptiles" }, PORTRAIT_KEYS.filter(FR.has).map((k) =>
        h("div", { class: "ptile" + (FR.whyMissing(k) ? " missing" : "") }, h("div", { class: "pname" }, FR.QUANT[k].name),
          h("div", { class: "pvalue" }, v ? FR.qtext(k, v[k]) : "--", h("small", {}, FR.QUANT[k].unit())), h("div", { class: "pwhy" }, FR.whyMissing(k)))),
        FR.extras().map((e) => h("div", { class: "ptile" + (e.value === null && !stale ? " missing" : "") }, h("div", { class: "pname" }, e.name),
          h("div", { class: "pvalue" }, stale ? "--" : FR.autoFmt(e.value), h("small", {}, e.unit)), h("div", { class: "pwhy" }, e.value === null && !stale ? "값 없음" : "")))),
      h("div", { class: "phint" }, "보기 전용 화면입니다. 시험 시작·기록·설정은 휴대폰을 가로로 돌려서 하세요."),
      h("button", { class: "pbtn", onclick: () => { fullOnPhone = true; fitScreen(); updatePortrait(); } }, "원래 화면 작게 보기"));
  }

  // ---------- 시작 ----------
  FR.goodbyeOpen = () => !!document.querySelector("#overlay .layer-solid .dialog.center");
  FR.settingsDirty = () => { const m = FR.currentGuard && FR.currentGuard(); return !!(m && m.dirty()); };
  document.addEventListener("contextmenu", (e) => e.preventDefault());
  document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => FR.showPage(t.dataset.page)));
  $("#status-pill").addEventListener("click", () => FR.openAlarms());
  $("#band").addEventListener("click", () => { if (bandAction) bandAction(); });
  $("#test-pill").addEventListener("click", () => FR.showPage("test"));
  $("#clock").addEventListener("click", () => { if (clockBad()) FR.openSettings("time"); });
  window.addEventListener("resize", fitScreen);
  state.downSince = performance.now();
  fitScreen();
  FR.buildMonitor();
  FR.updateTop();
  setInterval(refresh, 1000);
  connect();
  window.flowrig = { state, showPage: FR.showPage, FR }; // 점검용
})();
