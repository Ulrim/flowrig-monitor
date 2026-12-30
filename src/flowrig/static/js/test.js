// 시험 화면: 새 시험 입력, 진행 중 표시, 종료 요약.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, QUANT = FR.QUANT, $ = FR.$, api = FR.api;

  const testView = { mode: null, refs: {} };
  let starting = 0; // 시작 요청을 보낸 때. 화면이 바뀔 때까지 버튼을 잠가 둔다
  const testMode = () => (state.live && state.live.test ? "running" : state.lastDone ? "summary" : "idle");

  // 눌러서 화면 키보드로 고치는 글자 칸
  // 메모에 쓸 수 있는 길이. 프로그램이 덧붙인 기록 때문에 이미 길어도 더 쓸 수 있게 한다 (서버의 한도는 2000자)
  FR.memoMax = (memo) => Math.min(2000, Math.max(200, (memo || "").length + 200));

  FR.textField = function textField(label, getValue, setValue, opt = {}) {
    const btn = h("button", { class: "field" });
    const show = () => {
      const v = getValue();
      btn.textContent = v || opt.placeholder || "눌러서 입력";
      btn.classList.toggle("empty", !v);
    };
    btn.addEventListener("click", async () => {
      const out = await Keyboard.textInput({ label, value: getValue() || "", maxLength: opt.memo ? FR.memoMax(getValue()) : opt.maxLength || 60 });
      if (out !== null) { await setValue(out); show(); }
    });
    show();
    return btn;
  };

  // 직접 입력한 센서. 화면에 다 들어가지 않으므로 두 개까지만 보여 주고 나머지는 CSV로 본다
  function extraRows(summary) {
    const all = (summary && summary.extras) || [], shown = all.length > 2 ? all.slice(0, 1) : all;
    const cell = (v) => h("td", {}, FR.fmt(v, 2));
    return [...shown.map((e) => h("tr", { class: e.avg === null ? "none" : "" }, h("td", {}, e.label), e.avg === null ? h("td", { colspan: 3 }, "측정 안 됨 (센서 이상)") : [cell(e.avg), cell(e.min), cell(e.max)])),
      all.length > shown.length ? h("tr", { class: "none" }, h("td", { colspan: 4 }, `직접 입력한 센서 ${all.length - shown.length}개가 더 있습니다. CSV에서 보세요.`)) : null];
  }
  FR.summaryTable = function summaryTable(summary) {
    const rows = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us"].filter((k) => FR.has(k) || !!(summary && summary[k] && summary[k].avg != null)); // 지금은 뺀 센서도 그때 쟀으면 보인다
    return h("table", { class: "sumtable" },
      h("thead", {}, h("tr", {}, h("th", {}, "항목"), h("th", {}, "평균"), h("th", {}, "최소"), h("th", {}, "최대"))),
      h("tbody", {}, rows.map((k) => {
        const s = (summary && summary[k]) || {};
        const none = summary && (s.avg === null || s.avg === undefined);
        return h("tr", { class: none ? "none" : "" }, h("td", {}, `${QUANT[k].name} (${QUANT[k].unit()})`),
          none ? h("td", { colspan: 3 }, "측정 안 됨 (센서 이상)") : [h("td", {}, FR.qtext(k, s.avg)), h("td", {}, FR.qtext(k, s.min)), h("td", {}, FR.qtext(k, s.max))]);
      }), extraRows(summary)));
  };
  FR.summaryLine = (t) => {
    const s = t.summary || {};
    if (s.summary_failed) return "요약을 계산하지 못했습니다. 측정값은 CSV로 내보내 확인하세요.";
    return `시험 시간 ${FR.hms(s.duration_s)} · 적산 유량 ${FR.fmt(s.total_l, 1)} L · 측정 ${s.samples ?? "--"}건` + (s.lost_samples ? ` · 저장 못 한 측정 ${s.lost_samples}건` : "");
  };

  // 시작 전 점검: 지금 받은 값만으로 바로 보여 준다(서버는 시작할 때 한 번 더 확인한다)
  const STATS = ["total_l", "flow_lpm", "dp_bar", "temp_in_c"];
  const CH_NAME = { PT1: "전단 압력", PT2: "후단 압력", FT1: "유량", CT1: "전도도" };
  function precheck() {
    const live = state.live;
    const out = { block: null, lines: [] };
    const pump = FR.pump();
    if (!live || FR.isStale()) { out.block = "프로그램과 연결을 기다리는 중입니다"; return out; }
    const bad = [];
    for (const [k, c] of Object.entries(live.channels || {})) if (c.state !== "ok") bad.push(`${CH_NAME[k] || k} ${FR.STATE_TEXT[c.state]}`);
    const v = live.values || {};
    if (FR.has("temp_in_c") && v.temp_in_c === null) bad.push("수온(필터 입구) 센서 응답 없음");
    if (FR.has("temp_tank_c") && v.temp_tank_c === null) bad.push("수온(저수조) 센서 응답 없음");
    for (const e of FR.extras()) if (e.value === null) bad.push(`${e.name} 값 없음`);
    out.lines.push(bad.length ? { ok: false, text: bad[0] + (bad.length > 1 ? ` 외 ${bad.length - 1}건` : "") } : { ok: true, text: "센서 정상" });
    const st = live.storage || {};
    if (st.ok === false) { out.block = "측정값을 저장하지 못하고 있어 시작할 수 없습니다"; out.lines.push({ ok: false, text: "저장 안 됨" }); }
    else if (st.low_space) { out.block = "저장 공간이 부족해 시작할 수 없습니다"; out.lines.push({ ok: false, text: `저장 공간 부족 (${FR.bytesText(st.free_bytes)} 남음)` }); }
    else out.lines.push({ ok: true, text: st.free_bytes != null ? `저장 공간 ${FR.bytesText(st.free_bytes)} 남음` : "저장 정상" });
    const ck = live.clock || {};
    if (ck.ok === false || ck.suspect) out.lines.push({ ok: false, text: "시계가 맞지 않습니다" });
    else if (ck.ok) out.lines.push({ ok: true, text: "시계 맞음" });
    if (withPump() && !pumpIsOn()) {
      const block = pump.blockers.find((b) => b.code !== "min_off");
      const left = Math.ceil(pump.min_off_left_s);
      if (block) { out.block = out.block || block.message; out.lines.push({ ok: false, text: "펌프를 켤 수 없음" }); }
      else if (left > 0) { out.block = out.block || `펌프 보호를 위해 ${left}초 뒤에 시작할 수 있습니다`; out.lines.push({ ok: true, text: "펌프 꺼짐 (쉬는 중)" }); }
      else out.lines.push({ ok: true, text: "펌프 켤 수 있음" });
    }
    return out;
  }

  // ---------- 펌프와 함께 시험하기 (펌프를 연결한 본체 화면에서만) ----------
  const PUMP_KEY = "flowrig.testWithPump";
  // 마지막에 고른 것을 기억한다. 켤 때는 단추 글자와 확인 창이 한 번 더 알린다
  const wantPump = () => { try { return localStorage.getItem(PUMP_KEY) === "1"; } catch (e) { return false; } };
  const pumpIsOn = () => { const p = FR.pump(); return !!p && !FR.isStale() && p.state === "on"; };
  const withPump = () => !!FR.pump() && FR.isLocal && (wantPump() || pumpIsOn());

  function pumpOptions() {
    const f = state.form;
    const seg = h("div", { class: "seg" });
    const label = h("div", { class: "label" });
    const goal = (title, key, unit, max, text) => {
      const btn = h("button", { class: "field" });
      btn.addEventListener("click", async () => {
        const out = await Keyboard.numberInput({ label: title, value: f[key] || "", unit, min: 0, max, integer: key === "minutes", sub: "닿으면 펌프를 끄고 시험을 마칩니다. 0을 넣으면 목표 없이 합니다." });
        if (out === null) return;
        f[key] = out;
        FR.saveForm();
        FR.updateTest();
      });
      btn.draw = (on) => { btn.disabled = !on; btn.textContent = f[key] ? text(f[key]) : "목표 없음"; btn.classList.toggle("empty", !f[key] || !on); };
      return btn;
    };
    const minutes = goal("목표 시간", "minutes", "분", 43200, (v) => FR.minutesText(v));
    const liters = goal("목표 유량", "liters", "L", 1000000, (v) => `${v} L`);
    const pick = (on) => () => { try { localStorage.setItem(PUMP_KEY, on ? "1" : "0"); } catch (e) { /* 기억 못 하면 끔으로 남는다 */ } FR.updateTest(); };
    const box = h("div", { class: "pumpopts" },
      h("div", {}, label, seg), h("div", {}, h("div", { class: "label" }, "목표 시간"), minutes), h("div", {}, h("div", { class: "label" }, "목표 유량"), liters));
    let drawn = "";
    box.update = () => {
      const running = pumpIsOn(), on = withPump();
      const sig = `${running}|${on}`;
      if (sig !== drawn) {
        drawn = sig;
        label.textContent = "펌프도 함께 켜기";
        seg.replaceChildren(running ? h("span", { class: "already" }, "켜져 있음")
          : [h("button", { class: on ? "" : "on", onclick: pick(false) }, "안 켬"), h("button", { class: on ? "on" : "", onclick: pick(true) }, "켬")]);
      }
      minutes.draw(on);
      liters.draw(on);
    };
    return box;
  }

  // 진행 중: 목표까지 얼마나 왔는가
  function goalBar(title) {
    const text = h("span", { class: "num" }), bar = h("i");
    const box = h("div", { class: "goal" }, h("div", { class: "g1" }, h("span", { class: "muted" }, title), text), h("div", { class: "bar" }, bar));
    box.set = (now, goal, show) => { text.textContent = `${show(now)} / ${show(goal)}`; bar.style.width = `${Math.min(100, (100 * now) / goal)}%`; };
    return box;
  }

  // 진행 중: 시험은 이어지는데 펌프가 멈춰 있을 때의 안내
  function stoppedNotice() {
    const title = h("div", { class: "s1" }), why = h("div", { class: "s2" }), todo = h("div", { class: "s3" });
    const ack = h("button", { class: "btn tall primary", onclick: FR.once(async () => { try { await api.post("/api/pump/ack"); } catch (e) { FR.fail(e); } }) }, "확인");
    const on = h("button", { class: "btn tall primary", onclick: FR.pumpOn }, "펌프 다시 켜기");
    const box = h("div", { class: "halted", hidden: true }, h("div", { class: "grow" }, title, why, todo), h("div", { class: "sbtns" }, ack, on));
    box.update = (p) => {
      const auto = p.auto_stop, last = p.auto_stop || p.last_stop;
      const off = p.state === "off" && !p.stop_fail; // 꺼진 것이 확인되었다
      box.classList.toggle("auto", !!auto || !!p.stop_fail);
      title.textContent = FR.stopTitle(p);
      why.textContent = last ? `까닭: ${last.text}${last.detail ? ` (${last.detail})` : ""}` : "";
      why.hidden = !last;
      const block = p.blockers.find((b) => b.code !== "min_off");
      todo.textContent = p.stop_fail ? "차단기 손잡이를 직접 내리세요. 펌프가 멈춘 것을 눈으로 확인하세요."
        : !off ? "꺼진 것을 확인하고 있습니다. 잠시 기다리세요."
        : !FR.isLocal ? "펌프 조작은 장치 화면에서만 할 수 있습니다."
        : auto ? FR.pumpAdvice()
          : block ? block.message : "이어서 하려면 펌프를 다시 켜고, 끝내려면 「시험 종료」를 누르세요.";
      ack.hidden = !FR.isLocal || !auto || !off;
      on.hidden = !FR.isLocal || !!auto || !off;
      FR.drawOnButton(on, p, "펌프 다시 켜기");
    };
    return box;
  }

  FR.buildTest = function buildTest() {
    const page = $("#page-test");
    const mode = testMode();
    testView.mode = mode;
    testView.refs = {};
    if (mode === "idle") {
      const f = state.form;
      const start = h("button", { class: "btn primary big", onclick: startTest }, "시험 시작");
      const hint = h("div", { class: "note" });
      const checks = h("div", { class: "checks" });
      const opts = FR.pump() && FR.isLocal ? pumpOptions() : null;
      testView.refs = { start, hint, checks, opts };
      const set = (k) => (v) => { f[k] = v; FR.saveForm(); FR.updateTest(); };
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, "새 시험"),
          h("div", {}, h("div", { class: "label" }, "시편명 (꼭 넣어야 합니다)"), FR.textField("시편명", () => f.name, set("name"), { placeholder: "눌러서 시편명 입력", maxLength: 80 })),
          h("div", {}, h("div", { class: "label" }, "시험 조건"), FR.textField("시험 조건", () => f.condition, set("condition"), { placeholder: "예: 유량 8 L/min, 수온 25 ℃", maxLength: 120 })),
          h("div", {}, h("div", { class: "label" }, "메모"), FR.textField("메모", () => f.note, set("note"), { placeholder: "눌러서 메모 입력", maxLength: 200 })), opts),
        h("div", { class: "testside panel" }, h("div", { class: "label" }, "시작 전 점검"), checks, start, hint));
    } else if (mode === "running") {
      const t = state.live.test;
      const time = h("div", { class: "bigtime" }, "00:00:00");
      const stat = (key) => {
        const v = h("span", {}, "--");
        testView.refs[key] = v;
        return h("div", { class: "stat" }, h("div", { class: "label" }, key === "temp_in_c" ? "수온" : QUANT[key].name, h("small", {}, QUANT[key].unit())), h("div", { class: "v" }, v));
      };
      const stop = h("button", { class: "btn danger big", onclick: FR.once(() => stopTest(t)) }, "시험 종료");
      const timeLabel = h("div", { class: "label" }, "경과 시간");
      testView.refs.time = time;
      testView.refs.timeLabel = timeLabel;
      testView.refs.stop = stop;
      testView.refs.id = t.id;
      const minutes = goalBar("목표 시간"), liters = goalBar("목표 유량");
      const notice = stoppedNotice();
      const far = h("div", { class: "note", hidden: true }, "펌프가 켜져 있는 동안 시험 종료는 장치 화면에서만 할 수 있습니다.");
      const when = [h("div", { class: "k" }, "시작"), h("div", { class: "v" }, FR.dateText(t.started_at))];
      const memo = [h("div", { class: "k" }, "메모"),
        FR.textField("메모", () => (state.live.test ? state.live.test.note : "") || "", async (v) => {
          try { const r = await api.patch(`/api/tests/${t.id}`, { note: v }); if (state.live.test) state.live.test.note = r.note; } catch (e) { FR.fail(e); }
        }, { placeholder: "눌러서 메모 입력", memo: true })];
      Object.assign(testView.refs, { minutes, liters, notice, far, spare: [...when, ...memo] });
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, `시험 ${t.id}번 진행 중`),
          h("div", { class: "kv" },
            h("div", { class: "k" }, "시편명"), h("div", { class: "v" }, t.name),
            h("div", { class: "k" }, "시험 조건"), h("div", { class: "v" }, t.condition || "-"),
            when, memo),
          notice,
          h("div", { class: "stat-row" }, STATS.filter(FR.has).map(stat))),
        h("div", { class: "testside panel" }, timeLabel, time, minutes, liters, stop, far));
    } else {
      const t = state.lastDone;
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, `시험 ${t.id}번 종료 — ${t.name}`),
          h("div", { class: "muted" }, FR.summaryLine(t)),
          FR.pumpSummary(t) ? h("div", { class: "muted" }, `펌프: ${FR.pumpSummary(t)}`) : null,
          FR.summaryTable(t.summary || {})),
        h("div", { class: "testside panel" },
          h("button", { class: "btn primary big", onclick: () => { state.lastDone = null; FR.buildTest(); FR.updateTest(); } }, "새 시험"),
          h("button", { class: "btn tall", onclick: () => { state.hist.selId = t.id; state.hist.page = 0; state.hist.search = ""; FR.showPage("history"); } }, "기록에서 보기")));
    }
  };

  FR.updateTest = function updateTest() {
    if (state.finished && testMode() === "summary") { state.finished = null; FR.updateTop(); } // 결과를 보았다
    if (testMode() !== testView.mode || (testView.mode === "running" && testView.refs.id !== state.live.test.id)) FR.buildTest();
    const r = testView.refs;
    if (testView.mode === "idle") {
      const interrupted = state.live && state.live.interrupted;
      const pre = precheck();
      const named = !!state.form.name.trim();
      const waiting = (starting && performance.now() - starting < 4000) || FR.pumpWorking();
      if (!!r.opts !== !!(FR.pump() && FR.isLocal)) { FR.buildTest(); return FR.updateTest(); } // 펌프를 막 연결했거나 끊었다
      if (r.opts) r.opts.update();
      r.start.textContent = FR.pumpWorking() ? "펌프를 켜는 중…" : withPump() && !pumpIsOn() ? "펌프 켜고 시작" : "시험 시작";
      r.start.disabled = !named || !!interrupted || !!pre.block || waiting;
      r.checks.replaceChildren(...pre.lines.map((l) => h("div", { class: "check " + (l.ok ? "ok" : "bad") }, h("i", {}, l.ok ? "✓" : "!"), l.text)));
      r.hint.textContent = interrupted ? "전원이 꺼져 멈춘 시험을 먼저 정리해야 합니다" : pre.block ? pre.block : !named ? "시편명을 넣으면 시작할 수 있습니다" : "시작하면 적산 유량이 0부터 쌓입니다";
      r.hint.classList.toggle("warn", !!(interrupted || pre.block));
    } else if (testView.mode === "running") {
      const v = FR.values();
      const stale = FR.isStale();
      // 연결이 끊긴 동안에는 멈춘 시간을 살아 있는 것처럼 보이지 않게 흐리게 한다
      r.time.classList.toggle("stale", stale);
      r.timeLabel.textContent = stale ? "경과 시간 (연결이 끊겨 멈춰 보입니다)" : "경과 시간";
      r.stop.disabled = stale;
      if (!stale) r.time.textContent = FR.hms(state.live.test.elapsed_s);
      const p = FR.pump(), goal = p && p.target;
      r.minutes.hidden = !(goal && goal.duration_s);
      r.liters.hidden = !(goal && goal.volume_l);
      if (!r.minutes.hidden) r.minutes.set(goal.run_s, goal.duration_s, FR.hms);
      if (!r.liters.hidden && v && v.total_l !== null) r.liters.set(v.total_l, goal.volume_l, (x) => `${FR.fmt(x, x < 100 ? 1 : 0)} L`);
      const halted = !!p && p.stopped_in_test && !stale;
      r.notice.hidden = !halted;
      for (const e of r.spare) e.hidden = halted; // 안내가 들어갈 자리를 비운다
      if (halted) r.notice.update(p);
      r.far.hidden = !FR.remoteBlocked();
      r.stop.hidden = !r.far.hidden;
      for (const k of STATS) if (r[k]) r[k].textContent = v ? FR.qtext(k, v[k]) : "--";
    }
  };

  function begun() {
    starting = performance.now();
    state.form = { ...FR.EMPTY_FORM };
    FR.saveForm();
    state.lastDone = null;
    state.finished = null;
    FR.toast("시험을 시작했습니다");
    FR.updateTest();
  }

  // 펌프를 켜고 시작한다. 알릴 것은 한 창에 모아 한 번만 묻는다. 켜진 것이 확인되어야 시험이 시작된다
  async function startWithPump(body) {
    const pre = await api.get("/api/tests/precheck");
    const goal = FR.goalText(body);
    const warnings = (pre.warnings || []).map((w) => w.message);
    const lines = [...(goal ? [goal, "닿으면 펌프를 끄고 시험을 마칩니다"] : ["목표 없음: 「시험 종료」를 누를 때까지 이어집니다"]), ...warnings.slice(0, 3)];
    if (warnings.length > 3) lines.push(`외 ${warnings.length - 3}건`);
    const go = await Keyboard.confirmDialog({
      message: warnings.length ? "확인할 것이 있습니다. 그래도 펌프를 켜고 시작할까요?" : "펌프를 켜고 시험을 시작할까요?",
      lines, sub: "저수조에 물이 있고 밸브가 열려 있는지, 펌프 옆에 사람이 없는지 확인하세요.\n펌프가 켜진 것이 확인되면 기록을 시작합니다.",
      ok: "펌프 켜고 시작", cancel: "시작 안 함", danger: warnings.length > 0,
    });
    if (!go) return;
    const before = FR.pumpStopCount();
    try {
      await FR.pumpWork(async () => { FR.updateTest(); await api.post("/api/tests", { ...body, confirm: true }); });
      begun();
    } catch (e) { await FR.pumpOnFailed(e, before, "시험을 시작하지 못했습니다"); }
    FR.updateTest();
  }

  const startTest = FR.once(async () => {
    const f = state.form;
    const body = { name: f.name.trim(), condition: f.condition || null, note: f.note || null };
    if (withPump()) Object.assign(body, { pump: true, target_duration_s: f.minutes ? f.minutes * 60 : null, target_volume_l: f.liters || null });
    try {
      if (withPump() && !pumpIsOn()) { await startWithPump(body); return; }
      try {
        await api.post("/api/tests", { ...body, confirm: false });
      } catch (e) {
        if (e.code !== "confirm_required") throw e;
        // 센서 이상 등 알릴 것이 있다. 막지는 않고, 알고 시작하는지 한 번 묻는다
        const warnings = (e.data.warnings || []).map((w) => w.message);
        const go = await Keyboard.confirmDialog({
          message: "확인할 것이 있습니다. 그래도 시작할까요?",
          lines: warnings.slice(0, 5).concat(warnings.length > 5 ? [`외 ${warnings.length - 5}건`] : []),
          sub: "이대로 시작하면 해당 값은 기록되지 않거나 틀릴 수 있습니다.",
          ok: "그래도 시작", cancel: "시작 안 함", danger: true,
        });
        if (!go) return;
        await api.post("/api/tests", { ...body, confirm: true });
      }
      begun();
    } catch (e) { FR.fail(e); }
  });

  // 목표에 닿아 저절로 끝난 시험: 결과를 불러 두고 위쪽 띠로 알린다
  let stopping = false;
  FR.noticeFinished = async function noticeFinished(prev, msg) {
    const t = prev && prev.test, goal = prev && prev.pump && prev.pump.target;
    if (!t || msg.test || stopping || !goal || !(goal.duration_s || goal.volume_l)) return;
    try {
      const done = await api.get(`/api/tests/${t.id}`);
      const s = done.summary && done.summary.pump;
      if (done.status !== "done" || !s || !s.end_reason || (state.live && state.live.test)) return;
      state.lastDone = done;
      state.finished = { id: t.id, text: `시험 ${t.id}번이 ${s.end_text}로 끝났습니다. ${s.stop_unconfirmed ? "펌프 정지는 확인되지 않았습니다" : "펌프는 꺼졌습니다"}` };
      if (state.page === "test") FR.updateTest(); else FR.updateTop();
    } catch (e) { /* 기록 화면에서 볼 수 있다 */ }
  };
  FR.showFinished = () => { state.finished = null; FR.showPage("test"); FR.updateTop(); };

  const stopTest = (FR.stopTest = async function stopTest(t) {
    const ok = await Keyboard.confirmDialog({ message: `시험 ${t.id}번 「${t.name}」을 종료할까요?`, sub: (FR.pumpActive() ? "펌프를 끄고, " : "종료하면 ") + "요약을 계산하고 기록에 저장합니다.", ok: "시험 종료", cancel: "계속 진행", danger: true });
    if (!ok) return;
    stopping = true;
    try {
      state.lastDone = await api.post(`/api/tests/${t.id}/stop`);
      if (state.live) state.live.test = null;
      FR.updateTop(); // 위쪽 '시험 중' 표시를 다음 수신을 기다리지 않고 바로 지운다
      if (state.page === "test") { FR.buildTest(); FR.updateTest(); } else FR.showPage("test");
    } catch (e) { FR.fail(e); }
    stopping = false;
  });

  // 시험 중에 전원이 꺼졌다가 켜졌으면 어떻게 할지 묻는다
  FR.promptInterrupted = async function promptInterrupted() {
    const t = state.live && state.live.interrupted;
    if (!t || FR.isStale() || state.promptedInterrupted === t.id || Keyboard.isOpen()) return;
    state.promptedInterrupted = t.id;
    const resume = await Keyboard.confirmDialog({
      message: `시험 ${t.id}번 「${t.name}」이 끝나지 않은 채 멈춰 있습니다.`,
      sub: `시험 중에 프로그램이나 전원이 꺼졌습니다.\n이어서 기록하면 적산 유량이 마지막 값에서 계속됩니다.${FR.pump() ? "\n펌프는 저절로 켜지지 않습니다. 이어서 한 뒤 직접 켜세요." : ""}`,
      ok: "이어서 기록", cancel: "시험 종료",
    });
    try {
      if (resume) { await api.post(`/api/tests/${t.id}/resume`); FR.toast("시험을 이어서 기록합니다"); }
      else { state.lastDone = await api.post(`/api/tests/${t.id}/stop`, { aborted: true }); FR.toast("멈춰 있던 시험을 종료했습니다"); }
    } catch (e) { state.promptedInterrupted = null; FR.fail(e); }
  };
})();
