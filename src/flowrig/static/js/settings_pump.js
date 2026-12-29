// 설정 > 펌프(자동 정지 기준), 설정 > 설치·점검 > 펌프 연결(차단기 연결, 켜고 끄기 확인, 타이머 확인).
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, api = FR.api, PANES = FR.PANES;
  const r4 = (v) => Number(Number(v).toPrecision(4));
  const PUMP_MAX_BAR = 3.9227; // KPH-605DI 최대 양정 40 m = 약 4.0 kgf/cm²

  // ---------- 자동 정지 기준 ----------
  const KEYS = ["stop_pressure_bar", "stop_pressure_delay_s", "stop_on_temp", "stop_temp_c", "stop_on_no_flow", "stop_on_dp", "stop_on_pressure_sensor", "stop_on_flow_sensor", "stop_on_temp_sensor",
    "start_grace_s", "no_flow_delay_s", "no_flow_lpm", "running_w", "min_off_s"];
  const onOff = (v) => (v ? "켬" : "끔");
  let limitsPage = 0;
  PANES.pumplimits = {
    title: "펌프 자동 정지 기준", desc: "",
    async build(ctx) {
      const cfg = await api.get("/api/config");
      if (!ctx.alive()) return;
      const pu = cfg.display.pressure_unit, pl = FR.P_LABEL[pu], pf = FR.P_FACTOR[pu];
      const alarms = cfg.alarms;
      const noTemp = ["TT1", "TT2"].every((k) => (cfg.unused_sensors || []).includes(k)); // 고온 정지가 볼 센서가 없다
      const tempText = (v) => (v === null ? `경보 기준 따름 (${alarms.temp_high_c} ℃)` : `${v} ℃`);
      const LABEL = {
        stop_pressure_bar: ["전단 압력", (v) => `${r4(v * pf)} ${pl}`], stop_pressure_delay_s: ["압력이 높은 채 이어지는 시간", (v) => `${v}초`],
        stop_on_temp: ["수온이 높을 때 정지", onOff], stop_temp_c: ["정지 수온", tempText], stop_on_no_flow: ["물이 흐르지 않을 때 정지", onOff], stop_on_dp: ["차압이 높을 때 정지", onOff],
        stop_on_pressure_sensor: ["전단 압력 센서 이상에 정지", onOff], stop_on_flow_sensor: ["유량 센서 이상에 정지", onOff], stop_on_temp_sensor: ["수온 센서 이상에 정지", onOff],
        start_grace_s: ["켠 뒤 물을 기다리는 시간", (v) => `${v}초`], no_flow_delay_s: ["물이 끊긴 뒤 기다리는 시간", (v) => `${v}초`], no_flow_lpm: ["물이 없다고 보는 유량", (v) => `${v} L/min`],
        running_w: ["운전 중으로 보는 전력", (v) => `${v} W`], min_off_s: ["다시 켤 때까지 쉬는 시간", (v) => `${v}초`],
      };
      const local = FR.isLocal;
      const read = (c) => Object.fromEntries(KEYS.map((k) => [k, c.pump[k]]));
      const d = local ? FR.makeDraft(ctx, cfg, {
        ask: "펌프 기준을 저장할까요?", read,
        write: (c, draft) => Object.assign(c.pump, draft),
        changes: (orig, draft) => KEYS.filter((k) => orig[k] !== draft[k]).map((k) => `${LABEL[k][0]}: ${LABEL[k][1](orig[k])} → ${LABEL[k][1](draft[k])}`),
      }) : { orig: read(cfg), draft: read(cfg), touch() {} };
      const v = d.draft;
      const list = h("div", { class: "rows" });
      const row = (title, note, ...right) => h("div", { class: "setrow" }, h("div", { class: "grow" }, h("div", {}, title), h("div", { class: "note" }, note)), right);
      // 다른 기기에서는 값만 보여 준다(누를 수 없는 단추를 두지 않는다)
      const num = (key, unit, min, max, f = 1) => [
        local ? FR.numField(LABEL[key][0], () => r4(v[key] * f), (n) => { v[key] = f === 1 ? n : Number((n / f).toPrecision(7)); }, { unit, min, max, onChange: () => { d.touch(); draw(); }, changed: () => v[key] !== d.orig[key] })
          : h("span", { class: "bigval num" }, r4(v[key] * f)),
        h("span", { class: "unit" }, unit)];
      const toggle = (key) => (local ? h("div", { class: "seg" }, [false, true].map((on) => h("button", {
        class: (v[key] === on ? "on" : "") + (v[key] === on && v[key] !== d.orig[key] ? " changed" : ""), onclick: () => { v[key] = on; d.touch(); draw(); } }, onOff(on)))) : h("span", { class: "badge " + (v[key] ? "ok" : "") }, onOff(v[key])));
      const tempMode = () => (!v.stop_on_temp ? "off" : v.stop_temp_c === null ? "follow" : "own");
      const origMode = !d.orig.stop_on_temp ? "off" : d.orig.stop_temp_c === null ? "follow" : "own";
      const setTemp = (m) => { v.stop_on_temp = m !== "off"; if (m === "follow") v.stop_temp_c = null; if (m === "own") v.stop_temp_c = d.orig.stop_temp_c === null ? alarms.temp_high_c : d.orig.stop_temp_c; d.touch(); draw(); };
      const PAGES = [
        () => [
          row("전단 압력 높음", v.stop_pressure_bar >= PUMP_MAX_BAR ? h("span", { class: "warn" }, `이 펌프는 ${r4(PUMP_MAX_BAR * pf)} ${pl} 넘게 올리지 못합니다. 더 낮게 정하세요`)
            : `이보다 높은 채 ${v.stop_pressure_delay_s}초 이어지면 펌프를 끕니다`, num("stop_pressure_bar", pl, r4(0.01 * pf), Math.floor(9.80665 * pf * 100) / 100, pf)),
          row("수온 높음", noTemp && tempMode() !== "off" ? h("span", { class: "warn" }, "수온 센서가 없어 멈추지 않습니다. 설치·점검 > 센서에서 추가하세요") : tempMode() === "follow" ? `수온 높음 경보 기준(${alarms.temp_high_c} ℃)과 같은 값에서 끕니다` : tempMode() === "off" ? "수온이 높아도 펌프를 끄지 않습니다" : "이보다 뜨거우면 펌프를 끕니다",
            tempMode() === "own" ? num("stop_temp_c", "℃", 1, 100) : null,
            local ? h("div", { class: "seg" }, [["off", "끔"], ["follow", "경보와 같게"], ["own", "따로"]].map(([m, label]) => h("button", { class: (tempMode() === m ? "on" : "") + (tempMode() === m && m !== origMode ? " changed" : ""), onclick: () => tempMode() === m || setTemp(m) }, label)))
              : tempMode() === "own" ? null : h("span", { class: "badge" }, tempMode() === "off" ? "끔" : "경보와 같게")),
          row("물이 흐르지 않음", "펌프가 도는데 물이 나오지 않으면 끕니다 (빈 저수조, 닫힌 밸브)", toggle("stop_on_no_flow")),
          row("차압 높음", `차압 높음 경보(${r4(alarms.dp_high_bar * pf)} ${pl})에 펌프도 멈춥니다. 보통은 「끔」`, toggle("stop_on_dp")),
          row("센서 이상", "값을 읽지 못하면 끕니다", [["stop_on_pressure_sensor", "전단 압력"], ["stop_on_flow_sensor", "유량"], ["stop_on_temp_sensor", "수온"]].map(([key, name]) =>
            local ? h("button", { class: "btn check2" + (v[key] ? " on" : "") + (v[key] !== d.orig[key] ? " changed" : ""), onclick: () => { v[key] = !v[key]; d.touch(); draw(); } }, `${v[key] ? "✓ " : ""}${name}`) : h("span", { class: "badge " + (v[key] ? "ok" : "") }, `${name} ${onOff(v[key])}`))),
        ],
        () => [
          row(LABEL.stop_pressure_delay_s[0], "짧게 튀는 압력에는 멈추지 않게 합니다", num("stop_pressure_delay_s", "초", 0, 30)),
          row(LABEL.start_grace_s[0], "펌프가 물을 끌어올리는 동안은 물이 없어도 기다립니다", num("start_grace_s", "초", 10, 300)),
          row(LABEL.no_flow_delay_s[0], "물이 나오다 끊기면 이만큼 기다렸다가 끕니다", num("no_flow_delay_s", "초", 5, 300)),
          row(LABEL.no_flow_lpm[0], "유량이 이보다 적으면 물이 흐르지 않는 것으로 봅니다", num("no_flow_lpm", "L/min", 0.05, 25)),
          row(LABEL.running_w[0], "전력이 이보다 적으면 「대기」로 봅니다", num("running_w", "W", 1, 2000)),
          row(LABEL.min_off_s[0], "끈 뒤 이 시간이 지나야 다시 켤 수 있습니다 (펌프 보호)", num("min_off_s", "초", 10, 300)),
        ],
      ];
      const tabs = h("div", { class: "seg" });
      const draw = () => {
        tabs.replaceChildren(...["멈추는 때", "시간·전력"].map((t, i) => h("button", { class: limitsPage === i ? "on" : "", onclick: () => { limitsPage = i; draw(); } }, t)));
        list.replaceChildren(...PAGES[limitsPage]());
      };
      draw();
      ctx.actions.prepend(tabs);
      ctx.body.append(list, local ? null : h("div", { class: "note warn" }, "펌프 기준은 장치 본체의 화면에서만 바꿀 수 있습니다."));
    },
  };

  // ---------- 펌프 연결 ----------
  const PAIRING = ["starting", "connecting", "searching", "interviewing", "naming"];
  const CHECKING = ["starting", "waiting", "turning_on", "ask_on", "turning_off", "ask_off"];
  const TIMING = ["starting", "waiting", "turning_on", "step1", "step2", "step3", "step4"];
  const DONGLES = [["ember", "Dongle-E, 또는 새로 나온 것 (EFR32·MG21·MG24)"], ["zstack", "Dongle-P, 이름이 「Plus」로 끝나는 것 (CC2652)"]];
  PANES.pumpset = {
    title: "펌프 연결", desc: "펌프를 켜고 끄는 차단기를 연결하고 확인",
    build(ctx) {
      ctx.actions.append(h("button", { class: "btn", onclick: () => FR.showHelp(FR.PUMP_LIMITS) }, "꼭 알아 둘 것"));
      if (!FR.isLocal) {
        ctx.body.append(h("div", { class: "helpline" }, FR.pump() ? "펌프 차단기가 연결되어 있습니다." : "펌프 차단기가 연결되어 있지 않습니다."),
          h("div", { class: "note warn" }, "펌프 연결과 확인은 장치 본체의 화면에서만 할 수 있습니다."));
        return;
      }
      let info = null, sig = "", busy = false;
      let last = null; // 방금 끝난 일의 결과 한 줄
      const running = () => (!info ? null : PAIRING.includes(info.pair.state) ? "pair" : CHECKING.includes(info.check.state) ? "check" : TIMING.includes(info.timer_check.state) ? "timer" : null);
      const remain = h("b", { class: "num" });
      const now = h("div", { class: "vals" });

      const send = (url, body) => FR.once(async () => {
        busy = true;
        try { last = null; info = await api.post(url, body); } catch (e) { FR.fail(e); }
        busy = false;
        if (ctx.alive()) draw();
      });
      const cancel = send("/api/pump/setup/cancel");
      const pair = send("/api/pump/setup/pair");
      const answer = (yes) => send("/api/pump/check/answer", { yes });
      const askThen = (dialog, act) => async (ev) => { if (await Keyboard.confirmDialog(dialog)) await act(ev); };
      const check = askThen({ message: "펌프를 실제로 켰다가 끕니다", sub: "저수조에 물이 있고 밸브가 열려 있는지 확인하세요.\n펌프가 보이거나 소리가 들리는 곳에서 하세요. 도는지, 멈추는지 화면이 묻습니다.", ok: "확인 시작" }, send("/api/pump/check/start"));
      const timer = askThen({ message: "차단기 자체 타이머를 확인할까요?", sub: "통신이 끊겨도 차단기가 스스로 꺼지는지 봅니다. 3분쯤 걸리고 그동안 펌프가 두 번 켜졌다 꺼집니다.\n저수조에 물이 있고 밸브가 열려 있는지 확인하세요.", ok: "확인 시작" }, send("/api/pump/timer-check/start"));
      const unpair = FR.once(async () => {
        if (!(await Keyboard.confirmDialog({ message: "펌프 차단기 연결을 끊을까요?", sub: "펌프를 끄고 연결을 끊습니다. 그 뒤로는 화면에서 펌프를 켜고 끌 수 없고, 자동 정지도 하지 않습니다.", ok: "연결 끊기", danger: true }))) return;
        try { info = await api.post("/api/pump/setup/unpair", {}); } catch (e) {
          if (e.code !== "pump_not_confirmed") { FR.fail(e); return; }
          if (!(await Keyboard.confirmDialog({ message: "펌프가 꺼진 것을 확인하지 못했습니다", sub: "차단기 손잡이를 직접 내리고, 펌프가 멈춘 것을 눈으로 확인하세요.", ok: "직접 내렸습니다", danger: true }))) return;
          try { info = await api.post("/api/pump/setup/unpair", { by_hand: true }); } catch (e2) { FR.fail(e2); return; }
        }
        last = { ok: true, text: "차단기 연결을 끊었습니다" };
        if (ctx.alive()) draw();
      });
      const chooseDongle = async () => {
        const list = info.dongle.candidates || [];
        if (!list.length) { await Keyboard.alertDialog({ message: "USB에 꽂힌 통신 장치가 없습니다", sub: "Zigbee 동글을 꽂고 10초쯤 기다린 뒤 다시 누르세요." }); return; }
        const port = await FR.pickList({ title: "Zigbee 동글을 고르세요", note: "센서용 변환기를 고르면 센서 값이 나오지 않습니다. 잘 모르겠으면 동글을 뺐다 꽂으며 어느 줄이 없어지는지 보세요.",
          items: list.slice(0, 4).map((c) => ({ value: c.port, label: c.port.split("/").pop().slice(0, 60), sub: c.zigbee ? "Zigbee 동글로 보임" : "" })) });
        if (!port) return;
        const adapter = await FR.pickList({ title: "동글의 종류를 고르세요", note: "동글 겉면이나 상자에 적힌 이름을 보세요.", items: DONGLES.map(([value, label]) => ({ value, label })) });
        if (!adapter) return;
        try { info = await api.post("/api/pump/setup/dongle", { port, adapter }); FR.toast("동글을 골랐습니다. 1분쯤 기다려 주세요."); if (ctx.alive()) draw(); } catch (e) { FR.fail(e); }
      };

      // 설정 단계 한 줄. mood: done(마침) | bad(확인 필요) | ""(아직)
      const step = (no, mood, title, text, ...buttons) => h("div", { class: "step two " + mood }, h("div", { class: "no" }, mood === "done" ? "✓" : mood === "bad" ? "!" : no),
        h("div", { class: "txt" }, h("b", {}, title), h("div", { class: "muted" }, text)), buttons);
      const btn = (label, fn, opt = {}) => h("button", { class: "btn" + (opt.primary ? " primary" : ""), disabled: !!opt.disabled || busy, onclick: fn }, label);

      function overview() {
        const g = info.dongle, dev = info.device, on = info.configured;
        const testing = !!(state.live && state.live.test);
        const ready = (g.state === "started" || g.state === "ok") && !g.problem;
        const choosing = ["choose_dongle", "choose_adapter", "bad_override"].includes(g.state);
        const dongleText = g.problem ? g.problem.text : { started: "꽂혀 있고 통신 프로그램이 돌고 있습니다", ok: "꽂혀 있습니다", choose_dongle: "동글로 보이는 장치가 여러 개입니다. 어느 것인지 골라 주세요", choose_adapter: "동글의 종류를 알 수 없습니다. 골라 주세요",
          bad_override: "골라 둔 동글이 맞지 않습니다. 다시 골라 주세요", no_dongle: "찾지 못했습니다. USB에 꽂아 주세요 (센서 값에는 영향이 없습니다)", waiting_broker: "통신 프로그램을 기다리는 중입니다" }[g.state] || g.message || "확인하는 중입니다";
        const linked = on && info.pump && info.pump.link.ok;
        const passed = on && info.check.result === "passed";
        const mem = info.memory;
        const tc = info.timer_check.result;
        const result = last || (testing ? { ok: false, text: "시험 중에는 연결과 확인을 할 수 없습니다. 시험을 종료한 뒤 하세요." } : null);
        return [
          h("div", { class: "steps" },
            step(1, ready ? "done" : "bad", "Zigbee 동글", dongleText, choosing || g.state === "no_dongle" || (g.problem && g.problem.code === "no_answer") ? btn("동글 고르기", chooseDongle, { primary: choosing }) : null),
            on ? step(2, linked ? "done" : "bad", "펌프 차단기", linked ? `연결됨${dev && dev.model ? ` · ${dev.model}` : ""}` : "연결해 두었지만 지금 연락이 되지 않습니다. 차단기에 전기가 들어오는지 보세요", btn("연결 끊기", unpair, { disabled: testing }))
              : step(2, "", "펌프 차단기", "아직 연결하지 않았습니다", btn("차단기 연결하기", pair, { primary: true, disabled: testing || g.state === "not_installed" || !!g.problem })),
            step(3, passed ? "done" : on ? "bad" : "", "켜고 끄기 확인", passed ? "펌프가 돌고 멈추는 것을 확인했습니다" : info.check.result === "failed" ? "확인하지 못했습니다. 고친 뒤 다시 하세요" : "확인해야 화면에서 펌프를 켤 수 있습니다",
              on ? btn(passed ? "다시 확인" : "확인 시작", check, { primary: !passed, disabled: testing }) : null),
            step(4, !on ? "" : mem && mem.state === "ok" ? "done" : mem && mem.state === "checking" ? "" : "bad", "정전 뒤의 동작", on && mem ? mem.text : "전기가 나갔다 들어와도 꺼진 채로 있는지 봅니다",
              on && mem && mem.need_ack ? btn("읽었습니다", send("/api/pump/setup/memory-ack"), { primary: true }) : null),
            step(5, tc === "supported" ? "done" : tc === "unsupported" ? "bad" : "", "차단기 자체 타이머", tc === "supported" ? "사용 중입니다. 통신이 끊겨도 2분 안에 스스로 꺼집니다"
              : tc === "unsupported" ? "사용 못 함. 통신이 끊기면 화면에서 끌 수 없으니 손잡이를 내려야 합니다" : "통신이 끊겨도 스스로 꺼지는지 아직 확인하지 않았습니다",
              on ? btn(tc === "unknown" ? "확인 시작" : "다시 확인", timer, { disabled: testing || !passed }) : null)),
          result ? h("div", { class: "statusline " + (result.ok ? "ok" : "bad") }, result.text) : null,
        ];
      }

      // 하고 있는 일: 할 일 하나만 크게 보여 준다
      function working(what) {
        const s = { pair: info.pair, check: info.check, timer: info.timer_check }[what];
        const asking = s.state === "ask_on" || s.state === "ask_off";
        const searching = what === "pair" && s.state === "searching";
        return [h("div", { class: "opbox" },
          h("div", { class: "muted" }, { pair: "차단기 연결하기", check: "켜고 끄기 확인", timer: "차단기 자체 타이머 확인" }[what]),
          h("div", { class: "opmsg" }, searching ? "차단기 앞면의 단추를 길게 누르세요" : s.message),
          searching ? h("div", { class: "opsteps" },
            h("div", {}, "1. 차단기에 전기가 들어와 있는지 봅니다."),
            h("div", {}, "2. 앞면의 단추를 5초쯤 누르고 있으면 불이 깜박입니다."),
            h("div", {}, "3. 불이 깜박이면 손을 떼고 기다립니다. 찾으면 저절로 넘어갑니다.")) : null,
          searching ? h("div", { class: "opleft" }, "남은 시간 ", remain) : null,
          asking ? h("div", { class: "note" }, s.state === "ask_on" ? "펌프를 보거나 소리를 들어 확인하세요." : "펌프가 완전히 멈췄는지 보세요.") : null,
          what === "pair" ? null : now,
          h("div", { class: "btnrow opbtns" }, asking
            ? [h("button", { class: "btn big", onclick: answer(false) }, s.state === "ask_on" ? "아니요, 안 돌아요" : "아니요, 아직 돌아요"), h("button", { class: "btn big primary", onclick: answer(true) }, s.state === "ask_on" ? "예, 돌아요" : "예, 멈췄어요")]
            : h("button", { class: "btn tall", onclick: cancel }, "그만두기")))];
      }

      function draw() {
        const what = running();
        if (info.pair.remaining_s !== null) remain.textContent = `${info.pair.remaining_s}초`;
        const v = FR.values(), p = info.pump;
        now.replaceChildren(h("div", {}, h("span", { class: "muted" }, "유량"), h("b", {}, v ? FR.qtext("flow_lpm", v.flow_lpm) : "--"), h("span", { class: "muted" }, "L/min")),
          h("div", {}, h("span", { class: "muted" }, "전력"), h("b", {}, p && p.power_w !== null ? Math.round(p.power_w) : "--"), h("span", { class: "muted" }, "W")));
        const { pump, pair: pr, ...rest } = info;
        const next = JSON.stringify([what, { ...pr, remaining_s: 0 }, rest, pump && pump.link.ok, last, busy, !!(state.live && state.live.test)]);
        if (next === sig) return;
        sig = next;
        ctx.body.replaceChildren(...(what ? working(what) : overview()));
      }
      const poll = async () => {
        if (busy) return;
        try {
          const before = running();
          const got = await api.get("/api/pump/setup");
          if (!ctx.alive() || busy) return;
          info = got;
          if (before && !running()) { // 하던 일이 끝났다
            const s = { pair: info.pair, check: info.check, timer: info.timer_check }[before];
            last = { ok: s.state === "done" && !(before === "timer" && info.timer_check.result !== "supported"), text: s.message };
          }
          draw();
        } catch (e) { if (ctx.alive() && !info) ctx.body.replaceChildren(h("div", { class: "muted center" }, e.message)); }
      };
      ctx.body.append(h("div", { class: "muted center" }, "불러오는 중…"));
      ctx.every(poll, 1000);
      // 화면을 떠나면 하던 일을 그만둔다(확인하느라 켜 둔 펌프도 꺼진다)
      ctx.onLeave(() => { if (running()) api.post("/api/pump/setup/cancel").catch(() => {}); });
    },
  };
})();
