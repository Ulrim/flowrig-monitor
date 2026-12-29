// 처음 설정 안내: 설치한 뒤 한 번, 시계 → 센서 연결 → 센서 범위 → 수온 센서 → 영점을 차례로 확인한다.
// 각 단계는 설정 화면의 칸을 그대로 쓴다. 건너뛸 수 있고, 설정 > 설치·점검에서 다시 열 수 있다.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, api = FR.api;

  const STEPS = [
    { pane: "time", name: "시계", guide: "장치 시계가 맞는지 봅니다. 틀리면 여기서 맞추세요." },
    { pane: "sensors", name: "센서 연결", guide: "센서와 변환 모듈이 모두 응답하는지 봅니다." },
    { pane: "ranges", name: "센서 범위", guide: "범위가 실제 센서와 같은지 봅니다. 고쳤으면 「저장」을 누르세요." },
    { pane: "temp", name: "수온 센서", guide: "어느 센서가 필터 입구 쪽인지 정합니다." },
    { pane: "zero", name: "영점", guide: "펌프를 멈추고 영점을 맞춥니다. 지금 못 하면 넘어가세요." },
    { pane: null, name: "완료", guide: "" },
  ];
  let closeWin = null;
  FR.setupOpen = () => !!closeWin;

  FR.openSetup = function openSetup() {
    if (closeWin) return;
    let i = 0, mount = null;
    const dots = h("div", { class: "wsteps" });
    const guide = h("div", { class: "note one grow" });
    const host = h("div", { class: "spane panel" });
    const foot = h("div", { class: "wfoot" });
    const win = h("div", { class: "window wizard" }, h("div", { class: "whead" }, h("div", { class: "title" }, "처음 설정"), dots), host, foot);
    const drop = () => { if (mount) mount.destroy(); mount = null; };
    const leaveOk = () => FR.guardPrompt(mount && mount.guard);
    const close = async () => { if (!(await leaveOk())) return; drop(); closeWin(); closeWin = null; };
    const mark = async (skipped) => {
      try { await api.post("/api/system/setup", { done: true, skipped }); if (state.live) state.live.setup_done = true; }
      catch (e) { FR.fail(e); return false; }
      return true;
    };
    const move = async (to) => { if (!(await leaveOk())) return; i = to; show(); };
    function show() {
      drop();
      const step = STEPS[i];
      dots.replaceChildren(...STEPS.map((s, n) => h("span", { class: n === i ? "on" : n < i ? "done" : "" }, `${n + 1} ${s.name}`)));
      if (step.pane) {
        mount = FR.mountPane(step.pane, host, { wizard: true, onRebuild: (m) => { mount = m; } });
      } else {
        host.replaceChildren(h("div", { class: "center" },
          h("div", { class: "title" }, "확인을 모두 마쳤습니다"),
          h("div", { class: "helpline" }, "「완료」를 누르면 처음 설정이 끝납니다. 이제 「시험」에서 시험을 시작할 수 있습니다."),
          h("div", { class: "note" }, "센서를 바꾸거나 다시 확인하고 싶으면 「설정 > 설치·점검 > 처음 설정」에서 언제든 다시 할 수 있습니다.")));
      }
      guide.textContent = step.guide;
      const last = i === STEPS.length - 1;
      const firstTime = !(state.live && state.live.setup_done);
      foot.replaceChildren(
        h("button", { class: "btn tall", disabled: i === 0, onclick: () => move(i - 1) }, "‹ 이전"),
        h("button", { class: "btn tall", onclick: close }, last ? "닫기" : "나중에 하기"),
        i === 0 && firstTime ? h("button", { class: "btn tall", onclick: FR.once(async () => {
          if (!(await Keyboard.confirmDialog({ message: "처음 설정을 하지 않고 넘어갈까요?", sub: "켤 때마다 묻지 않게 됩니다.\n「설정 > 설치·점검 > 처음 설정」에서 언제든 할 수 있습니다.", ok: "하지 않음" }))) return;
          if (await mark(true)) close();
        }) }, "하지 않음") : null,
        guide,
        last ? h("button", { class: "btn tall primary", onclick: FR.once(async () => { if (await mark(false)) { FR.toast("처음 설정을 마쳤습니다"); close(); } }) }, "완료")
          : h("button", { class: "btn tall primary", onclick: () => move(i + 1) }, "다음 ›"));
    }
    closeWin = Keyboard.openLayer(win, "layer-solid layer-full");
    show();
  };

  // 본체 화면에서, 처음 설정을 아직 하지 않았으면 켰을 때 한 번 안내를 연다.
  // 모의 모드에서는 저절로 열지 않는다(주소 끝에 ?firstrun 을 붙이면 연다).
  let offered = false;
  FR.offerSetup = function offerSetup() {
    const live = state.live;
    if (offered || !live || live.setup_done !== false || !FR.isLocal || FR.isStale()) return;
    if (live.mode === "sim" && !/[?&]firstrun\b/.test(location.search)) { offered = true; return; }
    if (live.test || live.interrupted || Keyboard.isOpen()) return;
    try { if (sessionStorage.getItem("flowrig.setupSeen")) { offered = true; return; } sessionStorage.setItem("flowrig.setupSeen", "1"); } catch (e) { /* 기억 못 하면 새로 읽을 때 한 번 더 묻는다 */ }
    offered = true;
    FR.openSetup();
  };
})();
