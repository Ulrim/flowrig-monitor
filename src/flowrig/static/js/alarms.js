// 경보 창: 지금 떠 있는 경보와 지난 경보, 경보마다 할 일 한 줄.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, api = FR.api;
  const PER_PAGE = 3;

  // 경보 한 건: 언제, 무엇이, (지금 상태), 할 일
  FR.alarmRow = function alarmRow(a, live = false) {
    let tag = null;
    if (a.active_at_start) tag = h("span", { class: "badge interrupted" }, "시험 시작 전부터");
    else if (live || !a.cleared_at) tag = live ? null : h("span", { class: "badge bad" }, "아직 풀리지 않음");
    const until = a.cleared_at ? ` ~ ${a.cleared_at.slice(0, 10) === a.raised_at.slice(0, 10) ? FR.timeText(a.cleared_at).slice(0, 5) : FR.dayTimeText(a.cleared_at)}` : "";
    return h("div", { class: "arow" + (live || !a.cleared_at ? " active" : "") },
      h("div", { class: "a1" }, h("span", { class: "when num" }, FR.dayTimeText(a.raised_at) + until), h("b", {}, a.message), tag),
      h("div", { class: "a2" }, a.advice || "관리자에게 알려 주세요."));
  };

  let closeWin = null;
  FR.alarmsOpen = () => !!closeWin;
  FR.openAlarms = function openAlarms(startTab) {
    if (closeWin) return;
    let tab = startTab || ((state.live && state.live.alarms.length) ? "now" : "past");
    let page = 0, past = { total: 0, items: [] }, sig = "", loading = false;
    const tabs = h("div", { class: "seg" });
    const body = h("div", { class: "arows" });
    const pager = h("div", { class: "pager" });
    const done = () => { clearInterval(timer); closeWin(); closeWin = null; };
    const win = h("div", { class: "window" },
      h("div", { class: "whead" }, h("div", { class: "title" }, "경보"), tabs, h("span", { class: "grow" }), h("button", { class: "btn tall", onclick: done }, "닫기")),
      body, pager);
    const liveAlarms = () => (state.live && !FR.isStale() ? state.live.alarms : []);
    const loadPast = async () => {
      loading = true;
      try { past = await api.get(`/api/alarms/history?limit=${PER_PAGE}&offset=${page * PER_PAGE}`); } catch (e) { past = { total: 0, items: [], failed: true }; }
      loading = false;
      sig = "";
      draw();
    };
    const setTab = (t) => () => { tab = t; page = 0; sig = ""; if (t === "past") loadPast(); else draw(); };
    function draw() {
      const now = liveAlarms();
      const total = tab === "now" ? now.length : past.total;
      const pages = Math.max(1, Math.ceil(total / PER_PAGE));
      if (page > pages - 1) page = pages - 1;
      const newSig = [tab, page, total, loading, tab === "now" ? now.map((a) => a.code).join() : past.items.map((a) => a.id + ":" + a.cleared_at).join()].join("|");
      if (newSig === sig) return;
      sig = newSig;
      tabs.replaceChildren(
        h("button", { class: tab === "now" ? "on" : "", onclick: setTab("now") }, `지금 경보 ${now.length}건`),
        h("button", { class: tab === "past" ? "on" : "", onclick: setTab("past") }, "지난 경보"));
      const shown = tab === "now" ? now.slice().reverse().slice(page * PER_PAGE, (page + 1) * PER_PAGE) : past.items;
      const emptyText = tab === "now" ? (FR.isStale() ? "프로그램과 연결이 끊겨 지금 경보를 알 수 없습니다" : "지금은 경보가 없습니다") : past.failed ? "경보 기록을 불러오지 못했습니다" : loading ? "불러오는 중…" : "지난 경보가 없습니다";
      body.replaceChildren(...(shown.length ? shown.map((a) => FR.alarmRow(a, tab === "now")) : [h("div", { class: "muted center" }, emptyText)]));
      const turn = (n) => () => { page += n; if (tab === "past") loadPast(); else draw(); };
      pager.replaceChildren(
        h("button", { class: "btn", disabled: page <= 0, onclick: turn(-1) }, "이전"),
        h("span", { class: "muted" }, tab === "past" ? `${page + 1} / ${pages}쪽 · 최근 것부터 ${total}건` : `${page + 1} / ${pages}쪽 · 소리는 나지 않습니다. 풀린 경보는 「지난 경보」에 남습니다`),
        h("button", { class: "btn", disabled: page >= pages - 1, onclick: turn(1) }, "다음"));
    }
    closeWin = Keyboard.openLayer(win);
    const timer = setInterval(() => { if (tab === "now") draw(); }, 1000);
    if (tab === "past") loadPast(); else draw();
  };
})();
