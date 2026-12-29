// 설정 > 시스템: 장치 정보, 끄기·다시 시작, 백업·내보내기, 업데이트, 설정 잠금, 도움말.
(function () {
  "use strict";
  const FR = window.FR, h = FR.h, state = FR.state, api = FR.api, PANES = FR.PANES;

  // 목록에서 하나 고르는 창. 고르면 value, 닫으면 null.
  FR.pickList = function pickList({ title, note = "", items }) {
    return new Promise((resolve) => {
      let close = null;
      const done = (v) => { close(); resolve(v); };
      const win = h("div", { class: "window" },
        h("div", { class: "whead" }, h("div", { class: "title" }, title), h("span", { class: "grow" }), h("button", { class: "btn tall", onclick: () => done(null) }, "닫기")),
        note ? h("div", { class: "note" }, note) : null,
        h("div", { class: "arows" }, items.map((it) => h("button", { class: "pickrow", onclick: () => done(it.value) }, h("b", {}, it.label), h("span", { class: "muted" }, it.sub || "")))));
      close = Keyboard.openLayer(win);
    });
  };

  // 여러 쪽으로 넘겨 보는 글 창 (바뀐 내역, 도움말)
  function pagedWindow(title, rowsOf, perPage, total) {
    let page = 0, close = null;
    const body = h("div", { class: "arows" });
    const pager = h("div", { class: "pager" });
    const pages = Math.max(1, Math.ceil(total / perPage));
    const draw = () => {
      body.replaceChildren(...rowsOf(page * perPage, (page + 1) * perPage));
      pager.hidden = pages <= 1;
      pager.replaceChildren(
        h("button", { class: "btn", disabled: page <= 0, onclick: () => { page--; draw(); } }, "이전"),
        h("span", { class: "muted" }, `${page + 1} / ${pages}쪽`),
        h("button", { class: "btn", disabled: page >= pages - 1, onclick: () => { page++; draw(); } }, "다음"));
    };
    const win = h("div", { class: "window" },
      h("div", { class: "whead" }, h("div", { class: "title" }, title), h("span", { class: "grow" }), h("button", { class: "btn tall", onclick: () => close() }, "닫기")),
      body, pager);
    draw();
    close = Keyboard.openLayer(win);
  }

  // ---------- 장치 정보 ----------
  PANES.info = {
    title: "장치 정보", desc: "버전, 주소, 저장 공간, 바뀐 내역",
    async build(ctx) {
      const i = await api.get("/api/system/info");
      if (!ctx.alive()) return;
      const clock = i.clock || {};
      const rows = [
        ["프로그램 버전", i.version_text || "-"],
        ["설치한 날", i.installed_at ? FR.dateText(i.installed_at) : "-"],
        ["장치 이름", i.device_name || "-"],
        ["연결 코드", i.cloud_code || "아직 없음"],
        ["주소", i.addresses && i.addresses.length ? `${i.addresses[0]}:${i.port}` : "연결 안 됨"],
        ["켜진 지", FR.spanText(i.system_uptime_s ?? i.uptime_s)],
        ["시계", clock.synced ? "인터넷 시각과 맞음" : clock.suspect || clock.ok === false ? "확인 필요" : clock.manual ? "직접 맞춤" : "알 수 없음"],
        ["저장 공간", i.disk && i.disk.free_bytes != null ? `${FR.bytesText(i.disk.free_bytes)} 남음 (전체 ${FR.bytesText(i.disk.total_bytes)})` : "-"],
        ["기록 파일 크기", FR.bytesText(i.db_bytes)],
        ["시험 기록", i.counts && i.counts.tests != null ? `${i.counts.tests}건` : "-"],
        ["마지막 백업", i.last_backup_at ? FR.dateText(i.last_backup_at) : "한 적 없음"],
        ["본체 온도", i.cpu_temp_c != null ? `${FR.fmt(i.cpu_temp_c, 0)} ℃` : "-"],
        ["통신 포트", i.serial_port === "auto" ? "자동 찾기" : (i.serial_port || "-")],
        ["본체", i.model || i.os || "-"],
      ];
      const col = (part) => h("div", { class: "kv info" }, part.map(([k, v]) => [h("div", { class: "k" }, k), h("div", { class: "v" + (v === "확인 필요" ? " warn" : "") }, v)]));
      ctx.actions.append(h("button", { class: "btn", onclick: FR.once(showEvents) }, "바뀐 내역 보기"));
      ctx.body.append(h("div", { class: "cols" }, col(rows.slice(0, 7)), col(rows.slice(7))),
        h("div", { class: "note bottom" }, "고장 문의를 할 때 이 화면의 내용을 알려 주면 도움이 됩니다."));
    },
  };
  async function showEvents() {
    try {
      const events = await api.get("/api/events?limit=60");
      pagedWindow("바뀐 내역 (최근 것부터)", (a, b) => (events.length ? events.slice(a, b).map((e) =>
        h("div", { class: "arow" }, h("div", { class: "a1" }, h("span", { class: "when num" }, FR.dayTimeText(e.ts)), h("span", { class: "wrap" }, e.detail || e.kind)))) : [h("div", { class: "muted center" }, "남은 내역이 없습니다")]), 6, events.length);
    } catch (e) { FR.fail(e); }
  }

  // ---------- 끄기·다시 시작 ----------
  // 끄거나 다시 켜는 동안 화면을 덮는 안내. 다시 연결되면 저절로 닫힌다(끄기는 남는다).
  let closeGoodbye = null;
  FR.goodbye = function goodbye(message, sub, stay) {
    if (closeGoodbye) closeGoodbye();
    const close = Keyboard.openLayer(h("div", { class: "dialog center" }, h("div", { class: "msg" }, message), h("div", { class: "sub" }, sub)), "layer-solid");
    closeGoodbye = stay ? null : close;
    if (!stay) setTimeout(() => { if (closeGoodbye === close) { close(); closeGoodbye = null; } }, 180000);
  };
  FR.reconnected = () => { if (closeGoodbye) { closeGoodbye(); closeGoodbye = null; } };

  PANES.power = {
    title: "끄기·다시 시작", desc: "장치를 안전하게 끕니다",
    build(ctx) {
      const power = async (action) => {
        const off = action === "poweroff";
        const ok = await Keyboard.confirmDialog({
          message: off ? "장치를 끌까요?" : "장치를 다시 켤까요?",
          sub: (FR.pumpActive() ? "펌프를 먼저 끕니다. " : "") + (off ? "화면이 멈춘 뒤 본체의 초록 불이 꺼지면 전원을 내려도 됩니다.\n다시 쓰려면 전원을 다시 넣으세요." : "1~2분 뒤에 화면이 다시 나옵니다. 그동안 값은 기록되지 않습니다."),
          ok: off ? "장치 끄기" : "다시 켜기", danger: true,
        });
        if (!ok) return;
        const send = async (confirm) => {
          try {
            const r = await FR.postSafe(`/api/system/${action}`, { confirm });
            FR.goodbye(off ? "장치를 끄는 중입니다" : "장치를 다시 켜는 중입니다", r.message, off);
          } catch (e) {
            if (e.code === "test_running" && !confirm) {
              if (await Keyboard.confirmDialog({ message: "시험이 진행 중입니다", sub: e.message, ok: off ? "그래도 끄기" : "그래도 다시 켜기", cancel: "취소", danger: true })) await send(true);
            } else FR.fail(e);
          }
        };
        await send(false);
      };
      const restart = async () => {
        const ok = await Keyboard.confirmDialog({ message: "프로그램을 다시 시작할까요?", sub: (FR.pumpActive() ? "펌프를 먼저 끕니다. " : "") + "몇 초 동안 값이 기록되지 않습니다. 화면은 저절로 다시 연결됩니다.", ok: "다시 시작" });
        if (!ok) return;
        try { await FR.postSafe("/api/system/restart"); FR.goodbye("프로그램을 다시 시작하는 중입니다", "잠시 뒤 화면이 저절로 돌아옵니다."); } catch (e) { FR.fail(e); }
      };
      const row = (title, desc, label, fn, cls, disabled) => h("div", { class: "setrow tallrow" }, h("div", { class: "grow" }, h("div", {}, title), h("div", { class: "note" }, desc)),
        h("button", { class: "btn tall " + cls, disabled, onclick: FR.once(fn) }, label));
      const remote = !FR.isLocal;
      ctx.body.append(h("div", { class: "rows" },
        row("장치 끄기", "하루 일을 마치고 전원을 내리기 전에 누릅니다. 그냥 전원을 뽑으면 기록이 상할 수 있습니다.", "장치 끄기", () => power("poweroff"), "danger", remote),
        row("장치 다시 켜기", "화면이나 연결이 이상할 때 장치를 껐다가 켭니다.", "다시 켜기", () => power("reboot"), "", remote),
        row("프로그램만 다시 시작", "설정을 바꾼 뒤 안내가 나왔을 때 누릅니다. 시험 중에는 할 수 없습니다.", "다시 시작", restart, "", FR.remoteBlocked())),
      remote ? h("div", { class: "note warn" }, "장치를 끄거나 다시 켜는 일은 장치 본체의 화면에서만 할 수 있습니다.") : null);
    },
  };

  // ---------- 백업·내보내기 ----------
  PANES.backup = {
    title: "백업·내보내기", desc: "USB로 백업, 설정 되살리기, 보관한 파일",
    async build(ctx) {
      const [b, p] = await Promise.all([api.get("/api/system/backups"), api.get("/api/export/pending")]);
      if (!ctx.alive()) return;
      const remote = !FR.isLocal;
      const backup = async (includeData) => {
        try {
          await api.post("/api/system/backup", { include_data: includeData });
          const job = await FR.watchJob(includeData ? "설정과 시험 기록을 USB로 백업하는 중입니다" : "설정을 USB로 백업하는 중입니다");
          if (job.state === "done") await Keyboard.alertDialog({ message: "USB로 백업했습니다", lines: [job.name || ""], sub: "이제 USB를 뽑아도 됩니다. USB는 안전한 곳에 보관하세요." });
          else if (job.state === "cancelled") FR.toast("백업을 그만두었습니다");
          else FR.toast(job.error || job.message || "백업하지 못했습니다", true);
        } catch (e) { FR.fail(e); }
        ctx.rebuild();
      };
      const restore = async () => {
        try {
          const list = await api.get("/api/system/backups");
          if (!list.usb.length) { await Keyboard.alertDialog({ message: "USB 저장장치를 찾지 못했습니다", sub: "백업이 들어 있는 USB를 꽂고 10초쯤 기다린 뒤 다시 누르세요." }); return; }
          if (!list.items.length) { await Keyboard.alertDialog({ message: "이 USB에는 백업이 없습니다" }); return; }
          const name = await FR.pickList({ title: "되살릴 백업을 고르세요", note: "설정(센서 범위·보정값·경보 기준)만 되살립니다. 시험 기록은 지금 그대로 남습니다.",
            items: list.items.slice(0, 4).map((it) => ({ value: it.name, label: it.created_at ? FR.dateText(it.created_at) : it.name, sub: `${it.device_name || ""} ${it.version || ""}${it.includes_data ? " · 시험 기록 포함" : " · 설정만"}` })) });
          if (!name) return;
          if (!(await Keyboard.confirmDialog({ message: "이 백업의 설정으로 되돌릴까요?", lines: [name], sub: "지금 설정은 백업의 설정으로 바뀝니다.", ok: "되살리기", danger: true }))) return;
          const r = await FR.postSafe("/api/system/restore", { name });
          FR.toast(r.restart_required ? "설정을 되살렸습니다. 일부 항목은 프로그램을 다시 시작해야 적용됩니다." : "설정을 되살렸습니다");
        } catch (e) { FR.fail(e); }
      };
      const clear = async () => {
        if (!(await Keyboard.confirmDialog({ message: `보관한 파일 ${p.items.length}개를 지울까요?`, sub: "장치 안에 보관해 둔 내보내기 파일만 지웁니다. 시험 기록은 그대로입니다.", ok: "지우기", danger: true }))) return;
        try { await api.del("/api/export/pending?confirm=true"); FR.toast("보관한 파일을 지웠습니다"); } catch (e) { FR.fail(e); }
        ctx.rebuild();
      };
      ctx.body.append(h("div", { class: "rows" },
        h("div", { class: "setrow tallrow" }, h("div", { class: "grow" }, h("div", {}, "USB로 백업"), h("div", { class: "note" }, `마지막 백업: ${b.last_backup_at ? FR.dateText(b.last_backup_at) : "한 적 없음"}. 기록이 많으면 몇 분 걸립니다.`)),
          h("button", { class: "btn tall", disabled: remote, onclick: FR.once(() => backup(false)) }, "설정만"),
          h("button", { class: "btn tall primary", disabled: remote, onclick: FR.once(() => backup(true)) }, "모두 백업")),
        h("div", { class: "setrow tallrow" }, h("div", { class: "grow" }, h("div", {}, "설정 되살리기"), h("div", { class: "note" }, "USB의 백업에서 센서 범위·보정값·경보 기준을 되돌립니다.")),
          h("button", { class: "btn tall", disabled: remote, onclick: FR.once(restore) }, "백업 고르기")),
        h("div", { class: "setrow tallrow" }, h("div", { class: "grow" }, h("div", {}, `보관한 내보내기 파일 ${p.items.length}개`), h("div", { class: "note" }, "USB 없이 내보낸 파일은 장치 안에 보관됩니다. USB를 꽂고 옮기세요.")),
          h("button", { class: "btn tall", disabled: !p.items.length, onclick: FR.once(clear) }, "지우기"),
          h("button", { class: "btn tall", disabled: !p.items.length, onclick: FR.once(async () => { await FR.movePending(); ctx.rebuild(); }) }, "USB로 옮기기"))),
      remote ? h("div", { class: "note warn" }, "백업과 설정 되살리기는 장치 본체의 화면에서만 할 수 있습니다.") : null);
    },
  };

  // ---------- 프로그램 업데이트 ----------
  const UPDATE_RESULT = { up_to_date: ["최신 버전", "ok"], updated: ["업데이트함", "ok"], available: ["새 버전 있음", "warn"], running: ["업데이트하는 중", "warn"], failed: ["실패", "bad"], rolled_back: ["이전 버전으로 되돌림", "bad"] };
  PANES.update = {
    title: "프로그램 업데이트", desc: "새 버전 확인과 설치",
    build(ctx) {
      const version = h("span", { class: "num" }, "--");
      const badge = h("span", { class: "badge" }, "--");
      const message = h("div", { class: "note" });
      const seg = h("div", { class: "seg" });
      let auto = null;
      const setAuto = async (on) => {
        const ok = await Keyboard.confirmDialog({
          message: on ? "자동 업데이트를 켤까요?" : "자동 업데이트를 끌까요?",
          sub: on ? "새 버전이 나오면 스스로 설치합니다. 시험 중에는 설치하지 않습니다." : "새 버전이 나와도 설치하지 않습니다. 이 화면의 「지금 업데이트」로만 설치합니다.",
          ok: on ? "켜기" : "끄기",
        });
        if (!ok) return;
        try { const cfg = await api.get("/api/config"); cfg.update = { ...(cfg.update || {}), auto: on }; await api.put("/api/config", cfg); tick(); } catch (e) { FR.fail(e); }
      };
      const runNow = async () => {
        const ok = await Keyboard.confirmDialog({ message: "지금 새 버전을 확인하고 설치할까요?", sub: (FR.pumpActive() ? "펌프를 먼저 끕니다. " : "") + "새 버전이 있으면 프로그램이 다시 시작됩니다. 1~2분 걸리고, 그동안 값이 기록되지 않습니다.", ok: "지금 업데이트" });
        if (!ok) return;
        try { await FR.postSafe("/api/system/update"); FR.toast("업데이트를 시작했습니다. 1~2분 걸립니다."); } catch (e) { FR.fail(e); }
      };
      const tick = async () => {
        let u;
        try { u = await api.get("/api/system/update"); } catch (e) { return; }
        if (!ctx.alive()) return;
        nowBtn.hidden = FR.remoteBlocked(); // 업데이트는 펌프를 멈추게 하므로 다른 기기에서는 할 수 없다
        version.textContent = (u.version || "알 수 없음") + (u.installed_at ? ` · ${FR.dateText(u.installed_at)} 설치` : "");
        const s = u.status;
        const [text, cls] = (s && UPDATE_RESULT[s.result]) || ["아직 확인 안 함", ""];
        badge.textContent = text + (s && s.result === "available" && s.available ? ` (${s.available})` : "");
        badge.className = "badge " + cls;
        message.textContent = s ? `${s.message || ""}${s.checked_at ? ` (${FR.dateText(s.checked_at)} 확인)` : ""}` : "켠 뒤 10분쯤 지나면 처음 확인합니다.";
        if (auto !== u.auto) {
          auto = u.auto;
          seg.replaceChildren(h("button", { class: u.auto ? "" : "on", onclick: () => auto && setAuto(false) }, "끔"), h("button", { class: u.auto ? "on" : "", onclick: () => auto || setAuto(true) }, "켬"));
        }
      };
      const nowBtn = h("button", { class: "btn primary", onclick: FR.once(runNow) }, "지금 업데이트");
      ctx.actions.append(nowBtn);
      ctx.body.append(
        h("div", { class: "note" }, "인터넷에 연결되어 있으면 6시간마다 새 버전을 확인합니다. 시험 중에는 설치하지 않고, 설치한 뒤 문제가 있으면 이전 버전으로 되돌립니다. 설정과 기록은 그대로 남습니다."),
        h("div", { class: "rows" },
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "지금 버전"), version),
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "자동 업데이트"), seg),
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "마지막 확인"), badge)),
        message);
      ctx.every(tick, 3000);
    },
  };

  // ---------- 설정 잠금 ----------
  PANES.lock = {
    title: "설정 잠금", desc: "실수로 설정을 바꾸지 않게 번호로 잠급니다",
    async build(ctx) {
      const s = await api.get("/api/system/lock");
      if (!ctx.alive()) return;
      const remote = !FR.isLocal;
      const newPin = async () => {
        const a = await Keyboard.pinInput({ label: "새 잠금 번호", sub: "숫자 4~6자리를 넣으세요." });
        if (a === null) return null;
        const b = await Keyboard.pinInput({ label: "새 잠금 번호 한 번 더", sub: "같은 번호를 한 번 더 넣으세요." });
        if (b === null) return null;
        if (a !== b) { FR.toast("두 번호가 다릅니다. 다시 해 주세요.", true); return null; }
        return a;
      };
      const setPin = async () => {
        const pin = await newPin();
        if (pin === null) return;
        try { await api.post("/api/system/lock", { pin }); FR.forgetUnlock(); FR.toast("설정 잠금을 켰습니다. 번호를 잊지 않게 적어 두세요."); ctx.rebuild(); } catch (e) { FR.fail(e); }
      };
      const clear = async () => {
        if (!(await Keyboard.confirmDialog({ message: "설정 잠금을 끌까요?", sub: "누구나 번호 없이 설정을 바꿀 수 있게 됩니다.", ok: "잠금 끄기", danger: true }))) return;
        try { await api.del("/api/system/lock"); FR.forgetUnlock(); FR.toast("설정 잠금을 껐습니다"); ctx.rebuild(); } catch (e) { FR.fail(e); }
      };
      const lockNow = async () => { try { await api.post("/api/system/lock/lock-now"); FR.forgetUnlock(); FR.toast("다시 잠갔습니다"); ctx.rebuild(); } catch (e) { FR.fail(e); } };
      ctx.body.append(
        h("div", { class: "rows" },
          h("div", { class: "setrow" }, h("span", { class: "grow" }, "설정 잠금"), h("span", { class: "badge " + (s.enabled ? "ok" : "") }, s.enabled ? (s.unlocked ? "켜짐 (지금은 열려 있음)" : "켜짐") : "꺼짐"))),
        h("div", { class: "note" }, "잠그면 설정 저장, 영점 맞춤, 전류 보정, 시계 맞추기, 설정 되살리기, 시험 지우기를 할 때 번호를 묻습니다. 한 번 넣으면 5분 동안 열립니다. 시험 시작·종료와 내보내기는 번호 없이 할 수 있습니다." + (FR.pump() ? " 펌프를 켜고 끄는 것도 번호를 묻지 않습니다." : "")),
        h("div", { class: "btnrow" },
          s.enabled ? [
            h("button", { class: "btn tall", onclick: FR.once(lockNow) }, "지금 잠그기"),
            h("button", { class: "btn tall", disabled: remote, onclick: FR.once(setPin) }, "번호 바꾸기"),
            h("button", { class: "btn tall", disabled: remote, onclick: FR.once(clear) }, "잠금 끄기"),
          ] : h("button", { class: "btn tall primary", disabled: remote, onclick: FR.once(setPin) }, "잠금 번호 정하기")),
        h("div", { class: "note bottom" }, (remote ? "잠금 번호는 장치 본체의 화면에서만 정하거나 바꿀 수 있습니다. " : "") + "번호를 잊었으면 설치 담당자에게 문의하세요. 담당자가 잠금을 풀어 줄 수 있습니다."));
    },
  };

  // ---------- 도움말 ----------
  FR.HELP = [
    { title: "시험하기", lines: [
      "1. 「시험」을 누르고 시편명을 넣습니다. 시험 조건과 메모는 넣지 않아도 됩니다.",
      "2. 「시험 시작」을 누르면 그때부터 1초마다 값을 기록하고 적산 유량이 0부터 쌓입니다.",
      "3. 센서에 문제가 있으면 시작하기 전에 알려 줍니다. 확인하고 시작할지 정하세요.",
      "4. 끝나면 「시험 종료」를 누릅니다. 평균·최소·최대가 계산되어 「기록」에 남습니다.",
      "시험 중에는 위쪽에 초록색 「시험 중」과 지난 시간이 보입니다." ] },
    { title: "기록 꺼내기 (USB)", lines: [
      "1. USB 저장장치를 본체에 꽂고 10초쯤 기다립니다.",
      "2. 「기록」에서 시험을 고르고 「내보내기」를 누릅니다.",
      "3. 「USB에 저장했습니다」가 나오면 USB를 뽑아도 됩니다.",
      "USB에는 측정값 파일(.csv)과 요약 파일(_요약.csv)이 생깁니다. 엑셀에서 바로 열립니다.",
      "USB 없이 누르면 장치 안에 보관됩니다. 나중에 USB를 꽂고 「USB로 옮기기」를 누르세요.",
      "「모두 내보내기」는 여러 시험을 한꺼번에 꺼냅니다." ] },
    { title: "경보가 떴을 때", lines: [
      "화면 위에 붉은 띠가 나오고 해당 값의 칸이 붉어집니다. 소리는 나지 않습니다.",
      "붉은 띠를 누르면 무슨 경보인지, 무엇을 확인해야 하는지 나옵니다.",
      "원인이 없어지고 5초가 지나면 경보는 저절로 풀립니다.",
      "풀린 경보는 경보 창의 「지난 경보」에서 다시 볼 수 있습니다.",
      "값 자리에 「--」가 나오면 그 센서의 값을 읽지 못하는 것입니다. 칸 아래에 까닭이 나옵니다." ] },
    { title: "영점 맞춤", lines: [
      "물이 흐르지 않으면 필터 앞과 뒤의 압력이 같아야 합니다. 그 차이를 0으로 맞추는 일입니다.",
      "1. 펌프를 멈추고 유량이 0이 될 때까지 기다립니다.",
      "2. 「설정 > 설치·점검 > 영점 맞춤」에서 「영점 맞춤」을 누릅니다.",
      "펌프가 도는 중에 맞추면 필터의 실제 차압까지 지워지므로 꼭 멈춘 뒤에 하세요.",
      "시험 중에는 할 수 없습니다." ] },
    { title: "끄기와 전원", lines: [
      "끌 때: 「설정 > 시스템 > 끄기·다시 시작」에서 「장치 끄기」를 누르고, 본체의 초록 불이 꺼지면 전원을 내립니다.",
      "그냥 전원을 뽑으면 기록이 상할 수 있습니다.",
      "시험 중에 전원이 꺼졌다면: 다시 켰을 때 「이어서 기록」할지 묻습니다. 이어서 하면 적산 유량이 마지막 값에서 계속됩니다.",
      "켠 뒤에는 화면 오른쪽 위 시계가 맞는지 한 번 보세요. 틀리면 「설정 > 날짜·시각」에서 맞춥니다." ] },
    { title: "그래프 보는 법", lines: [
      "그래프를 손가락으로 누르면 그때의 값이 큰 글씨로 나옵니다. 누른 채 옆으로 움직여도 됩니다.",
      "「압력·차압 / 유량 / 수온」을 눌러 보고 싶은 값을 고릅니다.",
      "차압은 오른쪽 눈금으로 읽습니다.",
      "선이 끊겨 있는 곳은 값을 받지 못한 시간입니다.",
      "「기록」의 그래프는 가로축이 시험을 시작한 뒤 지난 시간입니다." ] },
  ];
  // 펌프를 연결했을 때만 보이는 도움말
  FR.PUMP_HELP = { title: "펌프 켜고 끄기", lines: [
    "켤 때: 「모니터링」의 펌프 줄에서 「펌프 켜기」를 누르고 한 번 더 확인합니다.",
    "끌 때: 어느 화면에서든 오른쪽 위의 빨간 「펌프 정지」를 누르면 묻지 않고 바로 끕니다.",
    "「시험」에서 「펌프도 함께 켜기」를 고르면 펌프를 켠 뒤 시험을 시작합니다. 시험을 종료하면 펌프도 꺼집니다.",
    "목표 시간이나 목표 유량을 정하면 닿았을 때 펌프를 끄고 시험을 마칩니다. 목표 시간은 펌프가 켜져 있던 시간만 셉니다.",
    "압력이나 수온이 기준을 넘거나, 물이 흐르지 않거나, 센서나 통신에 이상이 있으면 펌프가 자동으로 멈춥니다.",
    "자동으로 멈추면 까닭을 살펴보고 「확인」을 누른 뒤 다시 켭니다. 저절로 다시 켜지지는 않습니다.",
    "끈 뒤에는 펌프를 보호하려고 잠시 켤 수 없습니다. 단추에 남은 시간이 나옵니다.",
    "「대기」는 전원은 켜져 있지만 펌프가 스스로 쉬는 상태입니다. 물이 저절로 다시 나올 수 있습니다.",
    "차단기 손잡이를 직접 움직여도 됩니다. 화면이 잠시 뒤에 따라갑니다.",
  ] };
  FR.PUMP_LIMITS = { title: "펌프 안전: 꼭 알아 둘 것", lines: [
    "화면의 「펌프 정지」는 비상 정지가 아닙니다. 급하거나 펌프가 멈추지 않으면 차단기 손잡이를 직접 내리세요.",
    "본체의 전원만 꺼지거나 Zigbee 동글이 빠지면 화면에서 펌프를 끌 수 없습니다. 펌프가 계속 돌 수 있습니다.",
    "그래서 본체와 펌프를 같은 스위치에 물려, 전기가 나갈 때 함께 꺼지게 하는 것이 좋습니다.",
    "배관에는 기계식 압력 스위치나 안전밸브를, 전원에는 비상 정지 단추를 따로 다는 것을 권합니다.",
    "이 차단기는 두 선 가운데 한 선만 끊습니다. 꺼져 있어도 다른 선에는 전기가 살아 있고, 멀리서 켜질 수도 있습니다.",
    "펌프나 배관을 만지기 전에는 위쪽(분전반) 차단기를 내리고, 다른 사람이 올리지 못하게 하세요.",
    "차단기의 63 A는 600 W 펌프를 보호하기에 너무 큽니다. 펌프 용량에 맞는 누전 차단기를 위쪽에 따로 두세요.",
    "Zigbee 동글은 짧은 USB 연장선으로 본체에서 떼어, 파란색이 아닌 검은색 USB(2.0) 구멍에 꽂으면 통신이 덜 끊깁니다.",
  ] };
  FR.showHelp = (t) => pagedWindow(t.title, (a, b) => t.lines.slice(a, b).map((l) => h("div", { class: "helpline" }, l)), 6, t.lines.length);
  PANES.help = {
    title: "도움말", desc: "시험하는 법, 기록 꺼내기, 경보, 끄는 법",
    build(ctx) {
      const topics = FR.HELP.concat(FR.pump() ? [FR.PUMP_HELP, FR.PUMP_LIMITS] : []);
      ctx.body.append(h("div", { class: "tiles n" + topics.length }, topics.map((t) => h("button", { class: "tile", onclick: () => FR.showHelp(t) }, h("b", {}, t.title)))));
    },
  };
})();
