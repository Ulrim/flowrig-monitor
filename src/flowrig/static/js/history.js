// 기록 화면: 시험 목록, 그래프·요약·경보, 내보내기, 지우기.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, $ = FR.$, api = FR.api;

  const HIST_PAGE = 5;
  const ALARM_PAGE = 3;
  const histView = { chart: null, plotBox: null, liveLine: null, ticks: 0 };
  const hs = state.hist;

  function dropChart() {
    if (histView.chart) histView.chart.destroy();
    histView.chart = null;
    histView.plotBox = null;
  }
  FR.leaveHistory = dropChart;

  FR.loadHistory = async function loadHistory() {
    try {
      const r = await api.get(`/api/tests?limit=${HIST_PAGE}&offset=${hs.page * HIST_PAGE}&search=${encodeURIComponent(hs.search)}`);
      hs.total = r.total;
      hs.items = r.items;
      if (hs.selId === null && r.items.length) hs.selId = r.items[0].id;
      if (state.page === "history") { FR.buildHistory(); await loadDetail(); }
    } catch (e) { if (state.page === "history") FR.fail(e); }
  };

  // 시험의 측정값을 그래프용으로 바꾼다: 가로축은 경과 시간, 끊긴 구간에는 빈 점
  function chartData(raw) {
    const elapsed = raw.elapsed_s && raw.elapsed_s.length === raw.t.length && raw.elapsed_s.every((v) => v !== null)
      ? raw.elapsed_s : raw.t.map((t) => t - raw.t[0]);
    return FR.withGaps({ ...raw, elapsed_s: elapsed }, raw.step, "elapsed_s");
  }

  async function loadDetail() {
    if (hs.selId === null) { hs.detail = null; hs.data = null; FR.buildHistory(); return; }
    try {
      const id = hs.selId;
      const [detail, data] = await Promise.all([api.get(`/api/tests/${id}`), api.get(`/api/samples?test_id=${id}`)]);
      if (hs.selId !== id) return;
      hs.detail = detail;
      hs.data = chartData(data);
      if (state.page === "history") FR.buildHistory();
    } catch (e) { FR.fail(e); }
  }

  // 진행 중인 시험을 보고 있으면 5초마다 값을 다시 받아 그래프를 늘린다(화면은 다시 짓지 않는다)
  FR.tickHistory = async function tickHistory() {
    const d = hs.detail;
    if (!d || d.status !== "running") return;
    if (histView.liveLine) histView.liveLine.textContent = runningLine();
    if (++histView.ticks % 5 || FR.isStale() || Keyboard.isOpen()) return;
    try {
      const id = d.id;
      const [detail, data] = await Promise.all([api.get(`/api/tests/${id}`), api.get(`/api/samples?test_id=${id}`)]);
      if (hs.selId !== id || state.page !== "history") return;
      const ended = detail.status !== "running";
      hs.detail = detail;
      hs.data = chartData(data);
      if (ended || hs.view === "alarms") { await FR.loadHistory(); return; }
      drawChart();
    } catch (e) { /* 다음 주기에 다시 */ }
  };
  const runningLine = () => {
    const live = state.live && state.live.test;
    const v = FR.values();
    return live && !FR.isStale() ? `지금까지: 경과 ${FR.hms(live.elapsed_s)} · 적산 유량 ${v ? FR.qtext("total_l", v.total_l) : "--"} L` : "진행 중인 시험입니다.";
  };

  function drawChart() {
    if (!histView.chart || !hs.data) return;
    const t = hs.data.t;
    histView.chart.draw(hs.kind, hs.data, 0, t.length > 1 ? Math.max(t[t.length - 1], 10) : 60);
  }

  FR.buildHistory = function buildHistory() {
    const page = $("#page-history");
    const pages = Math.max(1, Math.ceil(hs.total / HIST_PAGE));
    const go = (p) => () => { hs.page = p; hs.selId = null; hs.detail = null; FR.loadHistory(); };
    const search = FR.textField("시편명 검색", () => hs.search, async (v) => { hs.search = v; hs.page = 0; hs.selId = null; hs.detail = null; await FR.loadHistory(); }, { placeholder: "시편명 검색" });
    const rows = h("div", { class: "hrows" }, hs.items.length ? hs.items.map((t) =>
      h("button", { class: "hrow" + (t.id === hs.selId ? " on" : ""), onclick: () => { if (hs.selId === t.id) return; hs.selId = t.id; hs.detail = null; hs.alarmPage = 0; FR.buildHistory(); loadDetail(); } },
        h("div", { class: "n" }, h("span", {}, `${t.id}. ${t.name}`), h("span", { class: "badge " + t.status }, FR.STATUS_TEXT[t.status] || t.status)),
        h("div", { class: "d" }, FR.dateText(t.started_at)))) : h("div", { class: "muted pad" }, hs.search ? "찾는 시험이 없습니다" : "아직 시험 기록이 없습니다"));
    const pager = h("div", { class: "pager" },
      h("button", { class: "btn", disabled: hs.page <= 0, onclick: go(hs.page - 1) }, "이전"),
      h("span", { class: "muted" }, `${hs.page + 1} / ${pages}쪽 · ${hs.total}건`),
      h("button", { class: "btn", disabled: hs.page >= pages - 1, onclick: go(hs.page + 1) }, "다음"));
    const list = h("div", { class: "hlist panel" },
      h("div", { class: "hsearch" }, search, h("button", { class: "btn", disabled: hs.total === 0, onclick: FR.once(exportAll) }, "모두 내보내기")),
      rows, pager);

    dropChart();
    histView.liveLine = null;
    const d = hs.detail;
    let detail;
    if (!d) {
      detail = h("div", { class: "hdetail panel" }, h("div", { class: "muted center" }, hs.selId === null ? "왼쪽에서 시험을 고르세요" : "불러오는 중…"));
    } else {
      const edit = async (field, label, max) => {
        const out = await Keyboard.textInput({ label, value: d[field] || "", maxLength: max });
        if (out === null) return;
        try { await api.patch(`/api/tests/${d.id}`, { [field]: out }); await FR.loadHistory(); } catch (e) { FR.fail(e); }
      };
      const open = d.status === "running" || d.status === "interrupted";
      const alarms = d.alarms.slice().reverse();
      const setView = (v) => () => { hs.view = v; FR.buildHistory(); };
      const views = h("div", { class: "seg" },
        h("button", { class: hs.view === "graph" ? "on" : "", onclick: setView("graph") }, "그래프"),
        h("button", { class: hs.view === "summary" ? "on" : "", onclick: setView("summary") }, "요약"),
        h("button", { class: (hs.view === "alarms" ? "on" : "") + (alarms.length ? " hot" : ""), onclick: setView("alarms") }, `경보 ${alarms.length}건`));
      let body;
      if (hs.view === "graph") {
        histView.plotBox = h("div", { class: "plot" });
        histView.chart = FR.makeChart(histView.plotBox, "elapsed");
        body = [h("div", { class: "graphhead" }, FR.kindControls(hs.kind, (k) => { hs.kind = k; FR.buildHistory(); }), FR.legend(hs.kind)), histView.plotBox];
      } else if (hs.view === "summary") {
        const line = h("div", { class: "sumline" }, d.status === "running" ? runningLine() : d.summary ? FR.summaryLine(d) : "전원이 꺼져 멈춘 시험입니다. 이어서 기록하거나 종료하면 요약이 계산됩니다.");
        if (d.status === "running") histView.liveLine = line;
        body = [line,
          h("div", { class: "kv tight" },
            h("div", { class: "k" }, "시험 조건"), h("div", { class: "v" }, d.condition || "-"),
            FR.pumpSummary(d) ? [h("div", { class: "k" }, "펌프"), h("div", { class: "v wrap" }, FR.pumpSummary(d))] : null),
          d.summary && !d.summary.summary_failed ? FR.summaryTable(d.summary) : h("div", { class: "muted pad" }, d.status === "running" ? "시험을 종료하면 평균·최소·최대가 계산됩니다." : ""),
          // 메모는 길 수 있어(이어서 기록할 때 바뀐 센서 설정이 붙는다) 표 아래에 여러 줄로 둔다
          h("div", { class: "kv tight memo" }, h("div", { class: "k" }, "메모"), h("div", { class: "v" }, d.note || "-"))];
      } else {
        const apages = Math.max(1, Math.ceil(alarms.length / ALARM_PAGE));
        hs.alarmPage = Math.min(hs.alarmPage, apages - 1);
        const shown = alarms.slice(hs.alarmPage * ALARM_PAGE, (hs.alarmPage + 1) * ALARM_PAGE);
        const turn = (n) => () => { hs.alarmPage += n; FR.buildHistory(); };
        body = [
          alarms.length ? h("div", { class: "arows" }, shown.map((a) => FR.alarmRow(a))) : h("div", { class: "muted center" }, "이 시험 중에는 경보가 없었습니다"),
          apages > 1 ? h("div", { class: "pager" },
            h("button", { class: "btn", disabled: hs.alarmPage <= 0, onclick: turn(-1) }, "이전"),
            h("span", { class: "muted" }, `${hs.alarmPage + 1} / ${apages}쪽`),
            h("button", { class: "btn", disabled: hs.alarmPage >= apages - 1, onclick: turn(1) }, "다음")) : null];
      }
      detail = h("div", { class: "hdetail panel" },
        h("div", { class: "hhead" },
          h("div", { class: "t" },
            h("div", { class: "title" }, `${d.id}. ${d.name} `, h("span", { class: "badge " + d.status }, FR.STATUS_TEXT[d.status] || d.status)),
            h("div", { class: "muted one" }, `${FR.dateText(d.started_at)} ~ ${d.ended_at ? FR.dateText(d.ended_at).slice(11) : "진행 중"}`)),
          views),
        h("div", { class: "hbody" }, body),
        h("div", { class: "hfoot" },
          h("button", { class: "btn", onclick: () => edit("name", "시편명 고치기", 80) }, "이름 고치기"),
          h("button", { class: "btn", onclick: () => edit("note", "메모 고치기", FR.memoMax(d.note)) }, "메모 고치기"),
          h("button", { class: "btn", disabled: open, onclick: FR.once(() => deleteTest(d)) }, "지우기"),
          h("span", { class: "grow" }),
          h("button", { class: "btn primary", onclick: FR.once(() => exportTest(d)) }, "내보내기")));
    }
    page.replaceChildren(list, detail);
    if (d && hs.data && histView.chart) requestAnimationFrame(drawChart);
  };

  // ---------- 내보내기 ----------
  async function download(url, fallbackName) {
    // 파일을 받아서 이름을 직접 붙여 저장한다 (한글 파일명이 브라우저에 따라 깨지지 않게)
    const res = await fetch(url);
    if (!res.ok) throw new Error("파일을 만들지 못했습니다");
    const m = /filename\*=UTF-8''([^;]+)/.exec(res.headers.get("Content-Disposition") || "");
    const blobUrl = URL.createObjectURL(await res.blob());
    const a = h("a", { href: blobUrl, download: m ? decodeURIComponent(m[1]) : fallbackName });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 10000);
  }

  // USB가 없어 장치 안에 보관해 둔 파일을 USB로 옮긴다. 옮겼으면 true.
  FR.movePending = async function movePending(intro) {
    for (;;) {
      const go = await Keyboard.confirmDialog({
        message: intro || "보관해 둔 파일을 USB로 옮길까요?",
        sub: "USB 저장장치를 본체에 꽂고 10초쯤 기다린 뒤 「USB로 옮기기」를 누르세요.\n지금 옮기지 않아도 파일은 장치 안에 남아 있습니다. (설정 > 시스템 > 백업·내보내기)",
        ok: "USB로 옮기기", cancel: "나중에",
      });
      if (!go) return false;
      try {
        const r = await api.post("/api/export/pending/copy");
        await Keyboard.alertDialog({ message: "USB로 옮겼습니다", lines: r.copied.slice(0, 4).concat(r.copied.length > 4 ? [`외 ${r.copied.length - 4}개`] : []), sub: "이제 USB를 뽑아도 됩니다." });
        return true;
      } catch (e) {
        if (e.code !== "no_usb") { FR.fail(e); return false; }
        intro = "USB 저장장치를 찾지 못했습니다";
      }
    }
  };

  async function exportTest(t) {
    try {
      const targets = await api.get("/api/export/targets");
      if (targets.usb.length || targets.local_screen) {
        // 본체 화면에서는 브라우저 내려받기를 쓰지 않는다(받은 파일을 꺼낼 방법이 없다)
        const r = await api.post(`/api/tests/${t.id}/export`);
        if (r.pending) await FR.movePending("USB 저장장치가 꽂혀 있지 않아 장치 안에 보관했습니다");
        else await Keyboard.alertDialog({ message: "USB에 저장했습니다", lines: r.files, sub: "측정값 파일과 요약 파일입니다. 이제 USB를 뽑아도 됩니다." });
        return;
      }
      const pick = await Keyboard.choiceDialog({
        message: `시험 ${t.id}번을 이 기기로 내려받습니다`,
        sub: "장치에 USB가 꽂혀 있지 않습니다. 받을 파일을 고르세요.\n측정값은 1초마다의 값, 요약은 시험 정보·평균·경보 내역입니다.",
        buttons: [{ label: "닫기", value: null }, { label: "요약 받기", value: "summary" }, { label: "측정값 받기", value: "data", kind: "primary" }],
      });
      if (pick === "data") await download(`/api/tests/${t.id}/csv`, `test_${t.id}.csv`);
      if (pick === "summary") await download(`/api/tests/${t.id}/summary.csv`, `test_${t.id}_summary.csv`);
    } catch (e) { FR.fail(e); }
  }

  // 오래 걸리는 일(한꺼번에 내보내기, 백업)의 진행 상황을 보여 준다. 끝난 상태를 돌려준다.
  FR.watchJob = function watchJob(title) {
    return new Promise((resolve) => {
      const msg = h("div", { class: "sub" }, "준비하는 중…");
      const bar = h("i");
      const stop = h("button", { class: "btn" }, "그만두기");
      const box = h("div", { class: "dialog" }, h("div", { class: "msg" }, title), msg, h("div", { class: "bar" }, bar), h("div", { class: "btns" }, stop, h("span")));
      const close = Keyboard.openLayer(box);
      let fails = 0;
      stop.addEventListener("click", async () => { stop.disabled = true; try { await api.post("/api/export/job/cancel"); } catch (e) { /* 다음 확인 때 드러난다 */ } });
      const poll = async () => {
        let job;
        try { job = await api.get("/api/export/job"); fails = 0; } catch (e) {
          if (++fails > 10) { close(); resolve({ state: "error", error: "진행 상황을 확인하지 못했습니다" }); return; }
          setTimeout(poll, 1000);
          return;
        }
        if (job.state === "running") {
          msg.textContent = job.message || (job.total ? `${job.done} / ${job.total}` : "진행하는 중…");
          bar.style.width = job.total ? `${Math.round((100 * job.done) / job.total)}%` : "5%";
          setTimeout(poll, 1000);
          return;
        }
        close();
        resolve(job);
      };
      poll();
    });
  };

  const dayBefore = (days) => new Date((FR.deviceNow() + state.devOffsetMin * 60 - days * 86400) * 1000).toISOString().slice(0, 10);
  async function exportAll() {
    const pick = await Keyboard.choiceDialog({
      message: hs.search ? `「${hs.search}」로 찾은 시험을 한꺼번에 내보냅니다` : "시험 기록을 한꺼번에 내보냅니다",
      sub: "시험마다 측정값 파일과 요약 파일을 만듭니다.\nUSB가 꽂혀 있으면 USB에, 없으면 장치 안에 보관합니다.",
      buttons: [{ label: "취소", value: null }, { label: "최근 7일", value: 7 }, { label: "최근 30일", value: 30 }, { label: "전체", value: 0, kind: "primary" }],
    });
    if (pick === null) return;
    try {
      const body = { search: hs.search || null };
      if (pick) body.from = dayBefore(pick - 1);
      await api.post("/api/tests/export-all", body);
      const job = await FR.watchJob("시험 기록을 내보내는 중입니다");
      if (job.state === "done") {
        if (job.target === "local") await FR.movePending(`시험 ${job.total}건을 장치 안에 보관했습니다`);
        else await Keyboard.alertDialog({ message: `시험 ${job.total}건을 USB에 저장했습니다`, sub: "이제 USB를 뽑아도 됩니다." });
      } else if (job.state === "cancelled") FR.toast("내보내기를 그만두었습니다");
      else FR.toast(job.error || job.message || "내보내지 못했습니다", true);
    } catch (e) { FR.fail(e); }
  }

  async function deleteTest(t) {
    const ok = await Keyboard.confirmDialog({
      message: `시험 ${t.id}번 「${t.name}」을 지울까요?`,
      sub: "측정값과 경보 내역을 모두 지웁니다. 지우면 되돌릴 수 없습니다.\n필요하면 먼저 내보내세요.",
      ok: "지우기", cancel: "지우지 않음", danger: true,
    });
    if (!ok) return;
    try {
      await api.del(`/api/tests/${t.id}?confirm=true`);
      hs.selId = null;
      hs.detail = null;
      if (hs.items.length === 1 && hs.page > 0) hs.page--;
      FR.toast(`시험 ${t.id}번을 지웠습니다`);
      await FR.loadHistory();
    } catch (e) { FR.fail(e); }
  }
})();
