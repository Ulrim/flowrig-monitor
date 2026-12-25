// 시험 화면: 새 시험 입력, 진행 중 표시, 종료 요약.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, QUANT = FR.QUANT, $ = FR.$, api = FR.api;

  const testView = { mode: null, refs: {} };
  let starting = 0; // 시작 요청을 보낸 때. 화면이 바뀔 때까지 버튼을 잠가 둔다
  const testMode = () => (state.live && state.live.test ? "running" : state.lastDone ? "summary" : "idle");

  // 눌러서 화면 키보드로 고치는 글자 칸
  FR.textField = function textField(label, getValue, setValue, opt = {}) {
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
  };

  FR.summaryTable = function summaryTable(summary) {
    const condUsed = FR.hasCond() || !!(summary && summary.cond_us && summary.cond_us.avg != null);
    const rows = ["p_in_bar", "p_out_bar", "dp_bar", "flow_lpm", "temp_in_c", "temp_tank_c", "cond_us"].filter((k) => k !== "cond_us" || condUsed);
    return h("table", { class: "sumtable" },
      h("thead", {}, h("tr", {}, h("th", {}, "항목"), h("th", {}, "평균"), h("th", {}, "최소"), h("th", {}, "최대"))),
      h("tbody", {}, rows.map((k) => {
        const s = (summary && summary[k]) || {};
        const none = summary && (s.avg === null || s.avg === undefined);
        return h("tr", { class: none ? "none" : "" }, h("td", {}, `${QUANT[k].name} (${QUANT[k].unit()})`),
          none ? h("td", { colspan: 3 }, "측정 안 됨 (센서 이상)") : [h("td", {}, FR.qtext(k, s.avg)), h("td", {}, FR.qtext(k, s.min)), h("td", {}, FR.qtext(k, s.max))]);
      })));
  };
  FR.summaryLine = (t) => {
    const s = t.summary || {};
    if (s.summary_failed) return "요약을 계산하지 못했습니다. 측정값은 CSV로 내보내 확인하세요.";
    return `시험 시간 ${FR.hms(s.duration_s)} · 적산 유량 ${FR.fmt(s.total_l, 1)} L · 측정 ${s.samples ?? "--"}건` + (s.lost_samples ? ` · 저장 못 한 측정 ${s.lost_samples}건` : "");
  };

  // 시작 전 점검: 지금 받은 값만으로 바로 보여 준다(서버는 시작할 때 한 번 더 확인한다)
  const CH_NAME = { PT1: "전단 압력", PT2: "후단 압력", FT1: "유량", CT1: "전도도" };
  function precheck() {
    const live = state.live;
    const out = { block: null, lines: [] };
    if (!live || FR.isStale()) { out.block = "프로그램과 연결을 기다리는 중입니다"; return out; }
    const bad = [];
    for (const [k, c] of Object.entries(live.channels || {})) if (c.state !== "ok") bad.push(`${CH_NAME[k] || k} ${FR.STATE_TEXT[c.state]}`);
    const v = live.values || {};
    if (v.temp_in_c === null) bad.push("수온(필터 입구) 센서 응답 없음");
    if (v.temp_tank_c === null) bad.push("수온(저수조) 센서 응답 없음");
    out.lines.push(bad.length ? { ok: false, text: bad[0] + (bad.length > 1 ? ` 외 ${bad.length - 1}건` : "") } : { ok: true, text: "센서 정상" });
    const st = live.storage || {};
    if (st.ok === false) { out.block = "측정값을 저장하지 못하고 있어 시작할 수 없습니다"; out.lines.push({ ok: false, text: "저장 안 됨" }); }
    else if (st.low_space) { out.block = "저장 공간이 부족해 시작할 수 없습니다"; out.lines.push({ ok: false, text: `저장 공간 부족 (${FR.bytesText(st.free_bytes)} 남음)` }); }
    else out.lines.push({ ok: true, text: st.free_bytes != null ? `저장 공간 ${FR.bytesText(st.free_bytes)} 남음` : "저장 정상" });
    const ck = live.clock || {};
    if (ck.ok === false || ck.suspect) out.lines.push({ ok: false, text: "시계가 맞지 않습니다" });
    else if (ck.ok) out.lines.push({ ok: true, text: "시계 맞음" });
    return out;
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
      testView.refs = { start, hint, checks };
      const set = (k) => (v) => { f[k] = v; FR.saveForm(); FR.updateTest(); };
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, "새 시험"),
          h("div", {}, h("div", { class: "label" }, "시편명 (꼭 넣어야 합니다)"), FR.textField("시편명", () => f.name, set("name"), { placeholder: "눌러서 시편명 입력", maxLength: 80 })),
          h("div", {}, h("div", { class: "label" }, "시험 조건"), FR.textField("시험 조건", () => f.condition, set("condition"), { placeholder: "예: 유량 8 L/min, 수온 25 ℃", maxLength: 120 })),
          h("div", {}, h("div", { class: "label" }, "메모"), FR.textField("메모", () => f.note, set("note"), { placeholder: "눌러서 메모 입력", maxLength: 200 }))),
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
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, `시험 ${t.id}번 진행 중`),
          h("div", { class: "kv" },
            h("div", { class: "k" }, "시편명"), h("div", { class: "v" }, t.name),
            h("div", { class: "k" }, "시험 조건"), h("div", { class: "v" }, t.condition || "-"),
            h("div", { class: "k" }, "시작"), h("div", { class: "v" }, FR.dateText(t.started_at)),
            h("div", { class: "k" }, "메모"),
            FR.textField("메모", () => (state.live.test ? state.live.test.note : "") || "", async (v) => {
              try { const r = await api.patch(`/api/tests/${t.id}`, { note: v }); if (state.live.test) state.live.test.note = r.note; } catch (e) { FR.fail(e); }
            }, { placeholder: "눌러서 메모 입력", maxLength: 200 })),
          h("div", { class: "stat-row" }, stat("total_l"), stat("flow_lpm"), stat("dp_bar"), stat("temp_in_c"))),
        h("div", { class: "testside panel" }, timeLabel, time, stop));
    } else {
      const t = state.lastDone;
      page.replaceChildren(
        h("div", { class: "testform panel" },
          h("div", { class: "title" }, `시험 ${t.id}번 종료 — ${t.name}`),
          h("div", { class: "muted" }, FR.summaryLine(t)),
          FR.summaryTable(t.summary || {})),
        h("div", { class: "testside panel" },
          h("button", { class: "btn primary big", onclick: () => { state.lastDone = null; FR.buildTest(); FR.updateTest(); } }, "새 시험"),
          h("button", { class: "btn tall", onclick: () => { state.hist.selId = t.id; state.hist.page = 0; state.hist.search = ""; FR.showPage("history"); } }, "기록에서 보기")));
    }
  };

  FR.updateTest = function updateTest() {
    if (testMode() !== testView.mode || (testView.mode === "running" && testView.refs.id !== state.live.test.id)) FR.buildTest();
    const r = testView.refs;
    if (testView.mode === "idle") {
      const interrupted = state.live && state.live.interrupted;
      const pre = precheck();
      const named = !!state.form.name.trim();
      const waiting = starting && performance.now() - starting < 4000;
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
      for (const k of ["total_l", "flow_lpm", "dp_bar", "temp_in_c"]) r[k].textContent = v ? FR.qtext(k, v[k]) : "--";
    }
  };

  const startTest = FR.once(async () => {
    const f = state.form;
    const body = { name: f.name.trim(), condition: f.condition || null, note: f.note || null };
    try {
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
      starting = performance.now();
      state.form = { name: "", condition: "", note: "" };
      FR.saveForm();
      state.lastDone = null;
      FR.toast("시험을 시작했습니다");
      FR.updateTest();
    } catch (e) { FR.fail(e); }
  });

  async function stopTest(t) {
    const ok = await Keyboard.confirmDialog({ message: `시험 ${t.id}번 「${t.name}」을 종료할까요?`, sub: "종료하면 요약을 계산하고 기록에 저장합니다.", ok: "시험 종료", cancel: "계속 진행", danger: true });
    if (!ok) return;
    try {
      state.lastDone = await api.post(`/api/tests/${t.id}/stop`);
      if (state.live) state.live.test = null;
      FR.updateTop(); // 위쪽 '시험 중' 표시를 다음 수신을 기다리지 않고 바로 지운다
      FR.buildTest();
      FR.updateTest();
    } catch (e) { FR.fail(e); }
  }

  // 시험 중에 전원이 꺼졌다가 켜졌으면 어떻게 할지 묻는다
  FR.promptInterrupted = async function promptInterrupted() {
    const t = state.live && state.live.interrupted;
    if (!t || FR.isStale() || state.promptedInterrupted === t.id || Keyboard.isOpen()) return;
    state.promptedInterrupted = t.id;
    const resume = await Keyboard.confirmDialog({
      message: `시험 ${t.id}번 「${t.name}」이 끝나지 않은 채 멈춰 있습니다.`,
      sub: "시험 중에 프로그램이나 전원이 꺼졌습니다.\n이어서 기록하면 적산 유량이 마지막 값에서 계속됩니다.",
      ok: "이어서 기록", cancel: "시험 종료",
    });
    try {
      if (resume) { await api.post(`/api/tests/${t.id}/resume`); FR.toast("시험을 이어서 기록합니다"); }
      else { state.lastDone = await api.post(`/api/tests/${t.id}/stop`, { aborted: true }); FR.toast("멈춰 있던 시험을 종료했습니다"); }
    } catch (e) { state.promptedInterrupted = null; FR.fail(e); }
  };
})();
