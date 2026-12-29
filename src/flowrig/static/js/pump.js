// 펌프: 상태 읽기, 늘 보이는 「펌프 정지」, 켜기, 자동 정지 확인, '꺼지지 않음' 안내.
// 원칙: 화면은 차단기가 알려 온 상태만 보여 준다(누르자마자 '꺼짐'으로 바꾸지 않는다).
// 끄기는 누르는 순간 보내고, 묻지 않으며, 어떤 창이 열려 있어도 눌린다.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, $ = FR.$, api = FR.api;

  // 펌프를 연결하지 않았으면 null. 연결이 끊긴 동안에는 마지막으로 받은 것이 남아 있다.
  FR.pump = () => (state.live && state.live.pump) || null;
  // 꺼진 것이 확인되지 않았는가(켜짐·켜는 중·끄는 중·모름). 연결이 끊겼으면 모르는 것이다.
  FR.pumpActive = () => { const p = FR.pump(); return !!p && (FR.isStale() || p.state !== "off"); };
  // 다른 기기에서는 펌프를 멈추게 하는 일을 할 수 없다
  FR.remoteBlocked = () => !FR.isLocal && FR.pumpActive();

  FR.FAR_NOTE = "펌프를 연결한 장치의 센서·경보 기준은 장치 본체의 화면에서만 바꿀 수 있습니다";

  const ago = (sec) => (sec < 60 ? "방금" : `${FR.spanText(sec)} 전`);
  const alarmNow = (test) => (state.live && !FR.isStale() ? state.live.alarms : []).find((a) => test(a.code));
  // 자동으로 멈춘 까닭에 맞는 할 일(서버가 경보와 함께 준다)
  FR.pumpAdvice = () => { const a = alarmNow((c) => c.startsWith("PUMP_AUTO_")); return (a && a.advice) || "까닭을 살펴본 뒤 「확인」을 누르세요."; };
  FR.wattText = (w) => (w === null || w === undefined ? "" : `${Math.round(w)} W`);

  // 상태를 나타내는 말. word: 넓은 자리, short: 좁은 자리
  FR.pumpView = function pumpView(p = FR.pump()) {
    const v = (word, cls, short = word) => ({ word, cls, short });
    if (!p) return v("", "off");
    if (FR.isStale()) return v("확인 안 됨", "bad");
    if (p.stop_fail) return /꺼지지 않습니다/.test(p.stop_fail) ? v("꺼지지 않음", "bad") : v("연결 끊김", "bad");
    if (p.state === "turning_on") return v("켜는 중", "wait");
    if (p.state === "turning_off") return v("끄는 중", "wait");
    if (p.state === "on") {
      if (p.activity === "running") return v("운전 중", "on");
      return p.activity === "standby" ? v("대기 (전원 켜짐)", "standby", "대기") : v("전원 켜짐", "on");
    }
    if (p.state === "off") return p.need_ack ? v("자동 정지됨", "stopped") : v("꺼짐", "off");
    const lost = !p.link.broker || !p.link.bridge || alarmNow((c) => c === "PUMP_UNREACHABLE");
    return lost ? v("연결 끊김", "bad") : v("확인하는 중", "wait");
  };

  // ---------- 펌프 정지 (모든 화면의 오른쪽 위) ----------
  let sendingUntil = 0; // 끄기를 보냈고 새 상태를 기다리는 동안
  let working = 0; // 켜기·시험 시작 요청이 끝나기를 기다리는 수
  let stopNo = 0;
  let failed = false; // 끄기 요청 자체가 실패했다
  FR.pumpStopCount = () => stopNo;

  async function sendOff() {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 2000); // 보통 0.1초 안에 대답한다. 늦으면 손잡이를 내리라고 알린다
    try {
      const res = await fetch("/api/pump/off", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}", signal: ctl.signal });
      const data = await res.json().catch(() => null);
      if (data && data.code === "pump_not_configured") return true;
      return res.ok && !!data && data.sent !== false;
    } catch (e) { return false; } finally { clearTimeout(timer); }
  }
  FR.pumpStop = async function pumpStop() {
    const mine = ++stopNo;
    sendingUntil = performance.now() + 2500;
    FR.updatePump();
    while (!(await sendOff())) {
      if (mine !== stopNo) return; // 그사이 다시 눌렀으면 그쪽이 이어서 한다
      sendingUntil = 0;
      if (!failed) { failed = true; small = false; }
      FR.updatePump();
      await new Promise((r) => setTimeout(r, 2000));
      if (mine !== stopNo || !failed) return;
    }
    if (mine === stopNo) { failed = false; FR.updatePump(); }
  };
  const stopBtn = $("#pump-stop");
  // 손이 닿는 순간 보낸다. 손을 떼기를 기다리지 않는다
  stopBtn.addEventListener("pointerdown", (ev) => { ev.preventDefault(); FR.pumpStop(); });
  stopBtn.addEventListener("click", (ev) => { if (ev.detail === 0) FR.pumpStop(); }); // 글쇠로 누른 경우

  let stateAtSend = null;
  function drawStop(p) {
    stopBtn.hidden = !(p && FR.isLocal);
    const pill = $("#pump-pill");
    pill.hidden = !(p && !FR.isLocal);
    if (!p) return;
    const view = FR.pumpView(p);
    if (!FR.isLocal) {
      pill.className = "pill status pump " + view.cls;
      pill.textContent = `펌프 ${view.short}`;
      return;
    }
    if (p.state !== stateAtSend) { stateAtSend = p.state; sendingUntil = 0; }
    const sending = performance.now() < sendingUntil;
    const idle = !FR.isStale() && p.state === "off" && !working && !failed;
    stopBtn.disabled = idle && !sending;
    stopBtn.className = idle && !sending ? "idle " + view.cls : "live";
    const watt = !FR.isStale() && p.state === "on" ? FR.wattText(p.power_w) : "";
    stopBtn.firstElementChild.textContent = idle && !sending ? "펌프 꺼짐" : "펌프 정지";
    stopBtn.lastElementChild.textContent = sending ? "끄기 보내는 중" : idle ? (p.need_ack ? "자동 정지됨" : "") : p.state === "off" && !FR.isStale() ? "켜는 중" : `${view.short} ${watt}`.trim();
  }

  // ---------- 켜기 ----------
  // 켜기나 '펌프 켜고 시작'이 도는 동안을 표시한다(그동안에도 「펌프 정지」는 눌린다)
  FR.pumpWork = async function pumpWork(fn) {
    working++;
    FR.updatePump();
    try { return await fn(); } finally { working--; FR.updatePump(); }
  };
  FR.pumpWorking = () => working > 0;
  FR.pumpOnFailed = async function pumpOnFailed(e, before, what) {
    if (e.code === "pump_on_cancelled" && before !== stopNo) { FR.toast("「펌프 정지」를 눌러 켜지 않았습니다"); return; }
    const more = (e.data && e.data.blockers) || [];
    const lines = more.length > 1 ? more.slice(0, 4).map((b) => b.message) : null;
    await Keyboard.alertDialog({ message: what, lines, sub: lines ? "" : e.message });
  };
  FR.pumpOn = async function pumpOn() {
    if (working || !FR.isLocal || Keyboard.isOpen()) return;
    const ok = await Keyboard.confirmDialog({
      message: "펌프를 켤까요?",
      sub: "저수조에 물이 있고 밸브가 열려 있는지, 펌프 옆에 사람이 없는지 확인하세요.\n끌 때는 오른쪽 위의 빨간 「펌프 정지」를 누르면 바로 꺼집니다.",
      ok: "펌프 켜기",
    });
    if (!ok || working) return;
    const before = stopNo;
    try { await FR.pumpWork(() => api.post("/api/pump/on")); }
    catch (e) { await FR.pumpOnFailed(e, before, "펌프를 켜지 못했습니다"); }
  };

  // ---------- 자동 정지 확인 ----------
  // '멈췄습니다'·'꺼져 있습니다'는 꺼진 것이 확인되었을 때만 쓴다
  FR.stopTitle = function stopTitle(p) {
    if (p.stop_fail) return "펌프가 꺼진 것을 확인하지 못했습니다";
    if (p.state === "turning_off") return p.auto_stop ? "펌프를 자동으로 끄는 중입니다" : "펌프를 끄는 중입니다";
    if (p.state === "turning_on") return "펌프를 켜는 중입니다";
    if (p.state === "on") return "펌프가 켜져 있습니다";
    if (p.state !== "off") return "펌프 상태를 확인하는 중입니다";
    return p.auto_stop ? "펌프가 자동으로 멈췄습니다" : "펌프가 꺼져 있습니다";
  };
  let acking = false;
  FR.pumpAck = async function pumpAck() {
    const p = FR.pump();
    if (!p || !p.auto_stop || acking || Keyboard.isOpen()) return;
    acking = true;
    const s = p.auto_stop, inTest = p.stopped_in_test;
    const pick = await Keyboard.choiceDialog({
      message: FR.stopTitle(p),
      lines: [`까닭: ${s.text}${s.detail ? ` (${s.detail})` : ""}`, `끈 때: ${ago(s.ago_s)}`],
      sub: `${FR.pumpAdvice()}\n\n「확인했습니다」를 눌러도 펌프는 켜지지 않습니다. 켤 때는 「펌프 켜기」를 따로 누르세요.${inTest ? "\n시험은 멈추지 않고 이어지고 있습니다." : ""}`,
      buttons: [{ label: "닫기", value: null }, inTest ? { label: "시험 종료", value: "end" } : null, { label: "확인했습니다", value: "ack", kind: "primary" }],
    });
    acking = false;
    if (pick === "end" && state.live && state.live.test) { await FR.stopTest(state.live.test); return; }
    if (pick !== "ack") return;
    try { await api.post("/api/pump/ack"); FR.toast("확인했습니다. 고친 뒤 「펌프 켜기」를 누르세요."); } catch (e) { FR.fail(e); }
  };

  // ---------- 꺼지지 않을 때: 화면을 덮는 안내 ----------
  let small = false; // 「화면 보기」로 접어 두었다. 붉은 띠는 남는다
  let kind = "";
  FR.pumpAlertOpen = () => !$("#pump-alert").hidden;
  FR.expandPumpAlert = () => { small = false; FR.updatePump(); };
  // 꺼지지 않는 중인가(접어 두었을 때 띠에 보일 글). 아니면 null
  FR.pumpDanger = () => { const p = FR.pump(); return p && ((p.stop_fail && !FR.isStale()) || (failed && FR.isLocal)) ? "펌프가 꺼진 것을 확인하지 못했습니다. 차단기 손잡이를 직접 내리세요" : null; };
  const alertBox = $("#pump-alert");
  const at = { title: h("div", { class: "t1" }), order: h("div", { class: "t2" }), sub: h("div", { class: "t3" }), vals: h("div", { class: "vals" }) };
  alertBox.append(h("div", { class: "alertbox" }, at.title, at.order, at.sub, at.vals,
    h("div", { class: "t4" }, "끄기를 계속 다시 보내고 있습니다. 꺼진 것이 확인되면 이 안내는 저절로 닫힙니다."),
    h("button", { class: "btn tall", onclick: () => { small = true; FR.updatePump(); } }, "화면 보기")));
  function drawAlert(p) {
    const answers = p && p.stop_fail && /꺼지지 않습니다/.test(p.stop_fail);
    const now = !p || !FR.isLocal ? "" : p.stop_fail && !FR.isStale() ? (answers ? "on" : "silent") : failed ? "send" : "";
    if (now !== kind) { if (now) small = false; kind = now; }
    alertBox.hidden = !now || small;
    if (alertBox.hidden) return;
    at.title.textContent = { send: "끄기를 보내지 못했습니다", on: "펌프가 꺼지지 않습니다", silent: "차단기와 연락이 되지 않습니다" }[now];
    at.order.textContent = now === "silent" ? "펌프가 돌고 있으면 차단기 손잡이를 직접 내리세요" : "차단기 손잡이를 직접 내리세요";
    at.sub.textContent = now === "silent" ? "펌프가 도는지 눈과 귀로 확인하세요. 멈춰 있으면 차단기에 전기가 들어오는지 보세요." : "펌프가 멈춘 것을 눈으로 확인할 때까지 자리를 뜨지 마세요.";
    const v = FR.values();
    const val = (name, text, unit) => h("div", {}, h("span", { class: "muted" }, name), h("b", {}, text), h("span", { class: "muted" }, unit));
    at.vals.replaceChildren(
      val("지금 유량", v ? FR.qtext("flow_lpm", v.flow_lpm) : "--", "L/min"),
      val("전단 압력", v ? FR.qtext("p_in_bar", v.p_in_bar) : "--", FR.QUANT.p_in_bar.unit()),
      val("펌프 전력", p.power_w === null || FR.isStale() ? "--" : String(Math.round(p.power_w)), "W"));
  }

  // ---------- 모니터링 화면의 펌프 줄 ----------
  // 켤 수 없는 까닭 가운데 설정에서 풀어야 하는 것
  const IN_SETUP = ["check", "memory", "device", "options"];
  FR.pumpText = function pumpText(p) {
    if (FR.isStale()) return ["프로그램과 연결이 끊겨 펌프 상태를 알 수 없습니다", FR.isLocal ? "펌프를 세워야 하면 차단기 손잡이를 직접 내리세요" : ""];
    const far = FR.isLocal ? "" : "조작은 장치 화면에서만 할 수 있습니다";
    if (p.stop_fail) return [p.stop_fail, far];
    if (p.state === "turning_on" || (working && p.state === "off")) return ["켜진 것을 확인하는 중입니다 (10초까지 걸립니다)", far];
    if (p.state === "turning_off") return ["꺼진 것을 확인하는 중입니다", far];
    if (p.state === "on") {
      const more = { standby: "전원은 들어와 있지만 펌프가 스스로 쉬고 있습니다", unknown: "전력을 아직 재지 못했습니다" }[p.activity];
      return [`켜진 지 ${FR.hms(p.on_s)}${more ? ` · ${more}` : ""}`, far || "끌 때는 오른쪽 위의 「펌프 정지」를 누르세요"];
    }
    if (p.need_ack) return [`까닭: ${p.auto_stop.text}${p.auto_stop.detail ? ` (${p.auto_stop.detail})` : ""}`, far || "「까닭 확인」을 눌러 할 일을 보세요"];
    const block = p.blockers.find((b) => b.code !== "min_off"); // 쉬는 시간은 단추에 나온다
    if (block) {
      const n = p.blockers.filter((b) => b.code !== "min_off").length;
      return [block.message + (n > 1 ? ` (외 ${n - 1}건)` : ""), far];
    }
    return [p.last_stop ? `마지막으로 멈춘 까닭: ${p.last_stop.text} (${ago(p.last_stop.ago_s)})` : "켤 수 있습니다", far];
  };
  FR.pumpRow = function pumpRow() {
    const word = h("span"), power = h("span", { class: "num" }), unit = h("small", {}, "W");
    const watt = h("div", { class: "ppower" }, power, unit);
    const l1 = h("div", { class: "l1" }), l2 = h("div", { class: "l2" });
    const on = h("button", { class: "btn tall primary", hidden: true, onclick: FR.pumpOn }, "펌프 켜기");
    const ack = h("button", { class: "btn tall primary", hidden: true, onclick: FR.pumpAck }, "까닭 확인");
    const setup = h("button", { class: "btn tall", hidden: true, onclick: () => FR.openSettings("install", "pumpset") }, "펌프 설정");
    const row = h("div", { class: "pumprow panel", hidden: true },
      h("div", { class: "pstate" }, h("div", { class: "muted" }, "펌프"), h("div", { class: "word" }, h("i", { class: "dot" }), word)),
      watt, h("div", { class: "ptext" }, l1, l2), on, ack, setup);
    row.update = () => {
      const p = FR.pump();
      row.hidden = !p;
      if (!p) return;
      const view = FR.pumpView(p);
      row.className = "pumprow panel " + view.cls;
      word.textContent = view.word;
      watt.hidden = p.state === "off" && !p.stop_fail && !FR.isStale(); // 꺼진 뒤에는 끄기 전에 잰 값이 남아 있을 수 있다
      power.textContent = FR.isStale() || p.power_w === null ? "--" : String(Math.round(p.power_w));
      const [a, b] = FR.pumpText(p);
      l1.textContent = a;
      l2.textContent = b;
      l1.classList.toggle("two", !b);
      const off = FR.isLocal && !FR.isStale() && p.state === "off" && !p.stop_fail;
      const needSetup = off && !p.need_ack && p.blockers.some((x) => IN_SETUP.includes(x.code));
      ack.hidden = !(off && p.need_ack);
      setup.hidden = !needSetup;
      on.hidden = !off || p.need_ack || needSetup || working > 0;
      FR.drawOnButton(on, p, "펌프 켜기");
    };
    return row;
  };
  // 켜기 단추: 다시 켤 수 있을 때까지 남은 시간을 보여 준다
  FR.drawOnButton = function drawOnButton(btn, p, label) {
    btn.disabled = !p.can_start || working > 0;
    btn.classList.toggle("primary", !btn.disabled); // 누를 수 없는 단추가 누를 수 있어 보이지 않게
    const left = Math.ceil(p.min_off_left_s);
    btn.textContent = left > 0 ? `${left}초 뒤 켤 수 있음` : label;
  };

  // ---------- 시험 결과의 펌프 항목 ----------
  const OFF_NOTE_S = 10; // 끝날 때 꺼짐을 확인하는 몇 초는 치지 않는다 (exporting.py와 같은 값)
  FR.pumpSummary = function pumpSummary(t) {
    const s = (t.summary && t.summary.pump) || t.pump;
    if (!s) return "";
    const wh = s.energy_wh >= 1000 ? `${(s.energy_wh / 1000).toFixed(2)} kWh` : `${FR.fmt(s.energy_wh, 1)} Wh`;
    const parts = [`켜져 있던 시간 ${FR.hms(s.run_s)}`, `쓴 전력량 약 ${wh}`];
    if (s.run_s > 0 && s.off_s >= OFF_NOTE_S) parts.push(`꺼져 있던 시간 ${FR.hms(s.off_s)} (평균에는 이 시간도 들어 있습니다)`);
    if (s.stops) parts.push(`자동 정지 ${s.stops}번`);
    if (s.end_text) parts.push(`${s.end_text}로 마침`);
    if (s.stop_unconfirmed) parts.push("펌프 정지 확인 안 됨");
    return parts.join(" · ");
  };
  FR.goalText = (s) => [s.target_duration_s ? `목표 시간 ${FR.minutesText(s.target_duration_s / 60)}` : "", s.target_volume_l ? `목표 유량 ${s.target_volume_l} L` : ""].filter(Boolean).join(" · ");
  FR.minutesText = (m) => (m >= 60 ? `${Math.floor(m / 60)}시간${m % 60 ? ` ${Math.round(m % 60)}분` : ""}` : `${Number(m.toFixed(1))}분`);

  // ---------- 장치를 멈추는 요청 (다시 시작, 끄기, 업데이트, 되살리기) ----------
  // 서버가 펌프를 먼저 끈다. 꺼진 것을 확인하지 못하면 사람이 보고 온 뒤에만 이어서 한다.
  FR.postSafe = async function postSafe(url, body = {}) {
    if (FR.pumpActive()) FR.toast("펌프를 먼저 끄고 꺼진 것을 확인하는 중입니다 (10초까지 걸립니다)");
    try { return await api.post(url, body); } catch (e) {
      if (e.code !== "pump_not_confirmed") throw e;
      const go = await Keyboard.confirmDialog({
        message: "펌프가 꺼진 것을 확인하지 못했습니다",
        sub: "차단기 손잡이를 직접 내리고, 펌프가 멈춘 것을 눈으로 확인한 뒤에만 이어서 하세요.",
        ok: "멈춘 것을 보았습니다", cancel: "취소", danger: true,
      });
      if (!go) { const stop = new Error("취소했습니다"); stop.cancelled = true; throw stop; }
      return api.post(url, { ...body, confirm: true });
    }
  };

  FR.updatePump = function updatePump() {
    const p = FR.pump();
    const root = document.documentElement.classList;
    const had = root.contains("has-pump");
    root.toggle("has-pump", !!p);
    root.toggle("pump-local", !!p && FR.isLocal);
    drawStop(p);
    drawAlert(p);
    if (FR.monPump) FR.monPump.update();
    if (had !== !!p && FR.pumpToggled) FR.pumpToggled();
  };
})();
