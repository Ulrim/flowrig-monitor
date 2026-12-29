// 펌프 화면 점검. tools/run_e2e.sh --pump 가 pump_sim.py를 띄운 뒤 screen_flow.js를 거쳐 부른다.
// 차단기를 연결하지 않은 상태에서 시작해 연결 → 확인 → 켜고 끄기 → 자동 정지 → 꺼지지 않음 → 목표 시험 → 다른 기기 → 연결 끊기까지 간다.
const os = require("os");

module.exports = function pumpFlow({ shoot, base, api, audit, open, check, sleep, page, browser, tour }) {
  const pump = async () => (await api("GET", "/api/status")).pump;
  const sim = (body) => api("POST", "/api/sim/pump", body);
  const until = async (what, test, ms = 30000) => {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(150)) if (await test()) return true;
    return check(false, `기다려도 되지 않음: ${what}`);
  };
  const text = (sel) => page.locator(sel).first().innerText();
  const row = () => text(".pumprow");
  const stopText = () => text("#pump-stop");
  const toOff = async () => { await api("POST", "/api/pump/off"); await until("꺼짐 확인", async () => (await pump()).state === "off"); const p = await pump(); if (p.need_ack) await api("POST", "/api/pump/ack"); };
  const canStart = () => until("켤 수 있게 됨", async () => (await pump()).can_start, 40000);
  const turnOn = async () => { await canStart(); await api("POST", "/api/pump/on"); await until("운전 중", async () => (await pump()).activity === "running"); await page.waitForTimeout(400); };
  const setConfig = async (change) => { const c = await api("GET", "/api/config"); change(c); return api("PUT", "/api/config", c); };
  const monitor = () => page.tap1(".tab[data-page=monitor]");
  // 「펌프 정지」의 가운데와 네 귀를 눌렀을 때 정말 그 단추가 눌리는가(다른 창에 가리지 않는가)
  const stopReachable = async (where, p = page) => {
    const r = await p.evaluate(() => {
      const b = document.querySelector("#pump-stop"), box = b.getBoundingClientRect();
      const pts = [[0.5, 0.5], [0.05, 0.1], [0.95, 0.1], [0.05, 0.9], [0.95, 0.9]];
      return { hit: pts.every(([x, y]) => b.contains(document.elementFromPoint(box.left + box.width * x, box.top + box.height * y))), disabled: b.disabled, x: Math.round(box.left), y: Math.round(box.top), h: box.height };
    });
    check(r.hit && !r.disabled, `${where}: 「펌프 정지」를 누를 수 없음 ${JSON.stringify(r)}`);
    check(r.h >= 64, `${where}: 「펌프 정지」의 실제 높이가 64px보다 작음 ${r.h}`);
    return `${r.x},${r.y}`;
  };
  // 켜기·끄기 요청을 센다
  const calls = [];
  page.on("request", (r) => { if (r.method() === "POST" && /\/api\/(pump|tests)/.test(r.url())) calls.push(r.url().replace(base, "")); });

  async function unconfigured() {
    await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
    await page.waitForTimeout(800);
    check(!(await page.locator("#app").innerText()).includes("펌프"), "연결하지 않았는데 펌프가 보임");
    await page.tap1(".tab[data-page=test]");
    check(!(await page.locator("#page-test").innerText()).includes("펌프"), "연결하지 않았는데 시험 화면에 펌프가 보임");
    await page.tap1(".tab[data-page=settings]");
    check(!(await page.locator(".smenu").innerText()).includes("펌프"), "연결하지 않았는데 설정 메뉴에 펌프가 보임");
    await page.settings("시스템", "도움말");
    check(!(await page.locator("#page-settings").innerText()).includes("펌프"), "연결하지 않았는데 도움말에 펌프가 보임");
    await page.settings("설치·점검");
    await audit(page, "펌프 연결 항목");
    await page.settings("설치·점검", "펌프 연결");
    await audit(page, "펌프 연결 전");
  }

  async function pairing() {
    await page.tapText("차단기 연결하기", "#page-settings");
    await until("찾는 중 화면", async () => (await page.locator(".opbox").count()) && (await text(".opbox")).includes("길게 누르세요"));
    await audit(page, "펌프 연결 찾는 중");
    await until("연결됨", async () => (await page.locator(".steps").count()) && (await text("#page-settings")).includes("연결됨"));
    await page.waitForTimeout(1500);
    await audit(page, "펌프 연결됨");
    check(await page.locator("#pump-stop").isVisible(), "연결했는데 「펌프 정지」 자리가 없음");
    check((await page.locator(".smenu").innerText()).includes("펌프"), "연결했는데 설정 메뉴에 펌프가 없음");
    // 확인하기 전에는 켤 수 없고, 어디로 가야 하는지 단추가 있다
    await monitor();
    await until("확인 전 안내", async () => (await page.locator(".pumprow").getByText("펌프 설정", { exact: true }).isVisible()), 15000);
    await audit(page, "펌프 확인 전 모니터링");
    await page.tapText("펌프 설정", ".pumprow");
    await page.waitForTimeout(1200);

    await page.locator(".step", { hasText: "켜고 끄기 확인" }).locator("button").tap();
    await page.waitForTimeout(250);
    await audit(page, "펌프 켜고 끄기 확인 창");
    await page.tapText("확인 시작", "#overlay");
    await until("돌았나요", async () => (await page.locator(".opbox").count()) && /예, 돌아요/.test(await text(".opbox")), 40000);
    await stopReachable("켜고 끄기 확인 중");
    await audit(page, "펌프 돌았나요");
    await page.tapText("예, 돌아요", ".opbox");
    await until("멈췄나요", async () => (await page.locator(".opbox").count()) && /예, 멈췄어요/.test(await text(".opbox")), 40000);
    await audit(page, "펌프 멈췄나요");
    await page.tapText("예, 멈췄어요", ".opbox");
    await until("확인 끝", async () => (await text("#page-settings")).includes("돌고 멈추는 것을 확인했습니다"));
    await page.waitForTimeout(400);
    await audit(page, "펌프 확인 끝");
  }

  async function timer(firmware, want, name) {
    await sim({ firmware });
    await page.locator(".step", { hasText: "자체 타이머" }).locator("button").tap();
    await page.waitForTimeout(250);
    await page.tapText("확인 시작", "#overlay");
    await until("타이머 확인 중", async () => (await page.locator(".opbox").count()) > 0);
    await page.waitForTimeout(1200);
    await audit(page, `펌프 타이머 확인 중 ${name}`);
    await until(`타이머 결과 ${name}`, async () => (await page.locator(".steps").count()) && (await text(".steps")).includes(want), 120000);
    await page.waitForTimeout(400);
    await audit(page, `펌프 타이머 결과 ${name}`);
  }
  // 「못 씀」으로 끝낸다: 타이머가 살아 있으면 뒤의 '꺼지지 않음' 확인에서 차단기가 스스로 꺼져 버린다
  const timers = async () => { await timer("standard", "스스로 꺼집니다", "씀"); await timer("tuya", "사용 못 함", "못 씀"); };

  async function onOff() {
    await monitor();
    await turnOn();
    await toOff();
    await until("쉬는 시간 표시", async () => /초 뒤 켤 수 있음/.test(await row()), 4000);
    await audit(page, "펌프 쉬는 시간");
    await canStart();
    await page.waitForTimeout(500);
    check((await stopText()).includes("펌프 꺼짐") && (await page.locator("#pump-stop").isDisabled()), "꺼져 있을 때의 정지 단추가 이상함");
    await audit(page, "펌프 꺼짐");
    calls.length = 0;
    await sim({ delay_s: 1.5 }); // 켜는 중을 볼 수 있게 늦춘다
    const on = page.locator(".pumprow .btn", { hasText: "펌프 켜기" });
    const box = await on.boundingBox();
    await page.touchscreen.tap(box.x + 20, box.y + 20); // 두 번 빨리 누른다
    await page.touchscreen.tap(box.x + 20, box.y + 20);
    await page.waitForTimeout(300);
    check((await page.layers()) === 1, `켜기를 두 번 눌렀더니 창이 ${await page.layers()}개`);
    check(calls.length === 0, "확인 전에 켜기를 보냄");
    await audit(page, "펌프 켜기 확인");
    const ok = await page.locator("#overlay").getByRole("button", { name: "펌프 켜기", exact: true }).boundingBox();
    await page.touchscreen.tap(ok.x + 20, ok.y + 20);
    await page.touchscreen.tap(ok.x + 20, ok.y + 20);
    await until("켜는 중", async () => /켜는 중/.test(await row()), 4000);
    await stopReachable("켜는 중");
    await audit(page, "펌프 켜는 중");
    await until("운전 중", async () => /운전 중/.test(await row()));
    check(calls.join() === "/api/pump/on", `켜기를 두 번 눌러 보낸 요청: ${calls.join()}`);
    await sim({ delay_s: 0.2 });
    await until("전력 표시", async () => /\d+ W/.test(await stopText()));
    await audit(page, "펌프 운전 중");

    // 모든 화면에서 같은 자리에 있고 눌린다
    const spots = new Set([await stopReachable("모니터링")]);
    for (const t of ["test", "history", "settings"]) { await page.tap1(`.tab[data-page=${t}]`); await page.waitForTimeout(300); spots.add(await stopReachable(t)); await audit(page, `펌프 켜진 채 ${t}`); }
    await page.settings("시스템", "도움말");
    await audit(page, "펌프 켜진 채 도움말");
    for (const t of ["펌프 켜고 끄기", "펌프 안전"]) {
      await page.locator(".tile", { hasText: t }).tap();
      await page.waitForTimeout(250);
      spots.add(await stopReachable(`도움말 ${t}`));
      await audit(page, `펌프 도움말 ${t}`);
      await page.tapText("다음", "#overlay");
      await audit(page, `펌프 도움말 ${t} 2`);
      await page.tapText("닫기", "#overlay");
    }
    // 키보드, 숫자판, 비밀 번호판, 처음 설정 안내가 떠 있어도 눌린다
    await page.tap1(".tab[data-page=test]");
    await page.tap1("#page-test .testform .field");
    spots.add(await stopReachable("화면 키보드"));
    await audit(page, "펌프 켜진 채 키보드");
    await page.reload();
    await page.waitForTimeout(1200);
    await page.evaluate(() => { window.Keyboard.pinInput({ label: "잠금 번호" }); });
    await page.waitForTimeout(250);
    spots.add(await stopReachable("비밀 번호판"));
    await audit(page, "펌프 켜진 채 번호판");
    await page.reload();
    await page.waitForTimeout(1200);
    await page.evaluate(() => window.flowrig.FR.openAlarms("now"));
    await page.waitForTimeout(400);
    spots.add(await stopReachable("경보 창"));
    await audit(page, "펌프 켜진 채 경보 창");
    await page.reload();
    await page.waitForTimeout(1200);
    await page.tap1(".tab[data-page=settings]");
    await page.settings("설치·점검", "처음 설정");
    await page.locator("#page-settings .btnrow .btn.primary").tap();
    await page.waitForTimeout(700);
    spots.add(await stopReachable("처음 설정 안내"));
    await audit(page, "펌프 켜진 채 처음 설정");
    await page.reload();
    await page.waitForTimeout(1200);
    await page.evaluate(() => window.flowrig.FR.openAlarms("now"));
    await page.waitForTimeout(300);
    check(spots.size === 1, `「펌프 정지」의 자리가 화면마다 다름: ${[...spots].join(" / ")}`);

    // 창이 열린 채로 누르면 손이 닿는 순간 보낸다
    calls.length = 0;
    const b = await page.locator("#pump-stop").boundingBox();
    await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
    await page.mouse.down();
    await until("누르는 순간 끄기", async () => calls.includes("/api/pump/off"), 1000);
    await page.mouse.up();
    await page.waitForTimeout(200);
    check(calls.length === 1, `정지를 한 번 눌러 보낸 요청: ${calls.join()}`);
    await audit(page, "펌프 끄는 중");
    await until("꺼짐", async () => (await pump()).state === "off");
    await page.reload();
    await page.waitForTimeout(1200);

    // 켜는 중에 정지: 켜지지 않는다(취소되었다는 409 응답은 콘솔에 남는다)
    page.expectErrors = true;
    await canStart();
    await page.waitForTimeout(500);
    await sim({ delay_s: 1.5 });
    await page.tapText("펌프 켜기", ".pumprow");
    await page.tapText("펌프 켜기", "#overlay");
    await page.waitForTimeout(500);
    await page.locator("#pump-stop").tap();
    await until("켜기 취소", async () => { const p = await pump(); return p.state === "off" && !p.busy; });
    await sim({ delay_s: 0.2 });
    await page.waitForTimeout(600);
    check(!(await page.layers()), "켜는 중에 정지했는데 창이 남음: " + (await page.dialogText()));
    page.expectErrors = false;
  }

  async function dimAndCut() {
    // 어두워진 화면에서도 첫 손길에 꺼진다
    await turnOn();
    calls.length = 0;
    await page.evaluate(() => { document.querySelector("#app").classList.add("dim"); });
    await page.locator("#pump-stop").tap();
    await until("어두운 화면에서 정지", async () => calls.includes("/api/pump/off"), 1500);
    await until("꺼짐", async () => (await pump()).state === "off");
    // 실시간 연결이 끊겨도 눌린다
    const cut = await open(browser, { width: 800, height: 480 }, (p) => { p.expectErrors = true; return p.addInitScript(() => {
      const W = window.WebSocket; window.cutLive = () => { window.isCut = true; window.socks.forEach((s) => s.close()); }; window.socks = [];
      window.WebSocket = class extends W { constructor(...a) { super(window.isCut ? "ws://127.0.0.1:9" : a[0]); window.socks.push(this); } };
    }); });
    await turnOn();
    await cut.page.waitForTimeout(800);
    await cut.page.evaluate(() => window.cutLive());
    await cut.page.waitForTimeout(6500);
    check(/확인 안 됨/.test(await cut.page.locator("#pump-stop").innerText()), "연결이 끊겼는데 옛 상태를 보여 줌");
    await stopReachable("실시간 연결 끊김", cut.page);
    await audit(cut.page, "펌프 연결 끊김");
    await cut.page.waitForTimeout(6000);
    await stopReachable("연결 끊김 안내", cut.page);
    await audit(cut.page, "펌프 연결 끊김 오래");
    await cut.page.locator("#pump-stop").tap();
    await until("끊긴 채 정지", async () => (await pump()).state === "off");
    // 요청조차 갈 수 없으면 곧바로 손잡이를 내리라고 한다
    await cut.ctx.setOffline(true);
    await cut.page.locator("#pump-stop").tap();
    await cut.page.waitForTimeout(700);
    check(/차단기 손잡이를 직접 내리세요/.test(await cut.page.locator("#pump-alert").innerText()), "끄기를 보내지 못했는데 안내가 없음");
    await audit(cut.page, "펌프 끄기 못 보냄");
    await cut.ctx.setOffline(false);
    await until("다시 보내지면 닫힘", async () => !(await cut.page.locator("#pump-alert").isVisible()), 6000);
    await cut.ctx.close();
  }

  async function autoStop() {
    await monitor();
    await turnOn();
    const before = (await api("GET", "/api/config")).pump.stop_pressure_bar;
    await setConfig((c) => { c.pump.stop_pressure_bar = 0.2; });
    await until("자동 정지", async () => (await pump()).need_ack && (await pump()).state === "off");
    await page.waitForTimeout(700);
    check(/자동 정지됨/.test(await row()) && /자동 정지됨/.test(await stopText()), "자동 정지가 보이지 않음");
    check(!(await page.locator(".pumprow").getByText("펌프 켜기", { exact: true }).isVisible()), "확인 전에 켜기 단추가 보임");
    await audit(page, "펌프 자동 정지");
    await page.tap1("#band");
    check(/자동으로 멈췄습니다/.test(await page.dialogText()), "띠를 눌러도 까닭이 나오지 않음");
    await audit(page, "펌프 자동 정지 까닭");
    await setConfig((c) => { c.pump.stop_pressure_bar = before; });
    await page.tapText("확인했습니다", "#overlay");
    await until("확인됨", async () => !(await pump()).need_ack);
    check((await pump()).state === "off", "확인했더니 펌프가 켜짐");
    // 대기
    await sim({ standby: true });
    await canStart();
    await api("POST", "/api/pump/on");
    await until("대기", async () => /대기 \(전원 켜짐\)/.test(await row()));
    await audit(page, "펌프 대기");
    await sim({ standby: false });
    // 차단기에서 직접 내림
    await sim({ toggle: false });
    await until("손잡이로 꺼짐", async () => /차단기에서 직접/.test(await row()));
    await page.waitForTimeout(500);
    await audit(page, "펌프 손잡이로 꺼짐");
    await toOff();
  }

  async function wontStop() {
    await monitor();
    for (const [fault, want, name] of [[{ ignore_commands: true }, "꺼지지 않습니다", "명령 무시"], [{ keeps_running: true }, "꺼지지 않습니다", "계속 돔"], [{ unreachable: true }, "연락이 되지 않습니다", "대답 없음"]]) {
      await turnOn();
      await sim(fault);
      await page.locator("#pump-stop").tap();
      await until(`꺼지지 않음 안내(${name})`, async () => page.locator("#pump-alert").isVisible(), 20000);
      const t = await text("#pump-alert");
      check(t.includes(want) && t.includes("차단기 손잡이를 직접 내리세요"), `안내 글이 다름(${name}): ${t}`);
      await stopReachable(`꺼지지 않음(${name})`);
      await audit(page, `펌프 꺼지지 않음 ${name}`);
      await page.tapText("화면 보기", "#pump-alert");
      await audit(page, `펌프 꺼지지 않음 접음 ${name}`);
      check(/직접 내리세요/.test(await text("#band")), "접은 뒤 붉은 띠가 없음");
      await page.tap1("#band");
      check(await page.locator("#pump-alert").isVisible(), "띠를 눌러도 다시 커지지 않음");
      await sim({ ignore_commands: false, keeps_running: false, unreachable: false });
      await until("안내가 닫힘", async () => !(await page.locator("#pump-alert").isVisible()), 40000);
      await toOff();
    }
  }

  async function tests() {
    await page.tap1(".tab[data-page=test]");
    await audit(page, "펌프 시험 대기");
    await page.evaluate(() => sessionStorage.setItem("flowrig.form", JSON.stringify({ name: "펌프 시험", condition: "유량 8 L/min", note: "" })));
    await page.reload();
    await page.waitForTimeout(1200);
    await page.tap1(".tab[data-page=test]");
    await page.locator(".pumpopts .seg button", { hasText: /^켬$/ }).tap();
    await page.locator(".pumpopts .field").nth(0).tap();
    await page.waitForTimeout(250);
    await audit(page, "펌프 목표 시간");
    await page.pad("60");
    await page.locator(".pumpopts .field").nth(1).tap();
    await page.waitForTimeout(250);
    await page.pad("500");
    await canStart();
    await page.waitForTimeout(700);
    await audit(page, "펌프 시험 준비");
    calls.length = 0;
    await page.tapText("펌프 켜고 시작", "#page-test");
    await page.waitForTimeout(500);
    await audit(page, "펌프 시험 시작 확인");
    await page.tapText("펌프 켜고 시작", "#overlay");
    await until("시험 시작", async () => (await api("GET", "/api/status")).test);
    check(calls.filter((c) => c === "/api/tests").length === 1, `시험 시작 요청: ${calls.join()}`);
    await until("운전 중", async () => (await pump()).activity === "running");
    await page.waitForTimeout(3500);
    check(/목표 시간/.test(await text("#page-test")) && /1:00:00/.test(await text("#page-test")), "목표까지 진행이 보이지 않음");
    await audit(page, "펌프 시험 중");
    // 꺼지지 않는 동안 시험 화면이 '꺼져 있습니다'·'멈췄습니다'라고 하지 않는다
    await sim({ ignore_commands: true });
    await page.locator("#pump-stop").tap();
    await until("끄는 중 안내", async () => (await page.locator(".halted").isVisible()) && /끄는 중입니다/.test(await text(".halted")), 3000);
    check(!/꺼져 있습니다|멈췄습니다/.test(await text(".halted")) && !/다시 켜기/.test(await text(".halted")), "꺼지는 중인데 꺼졌다고 함: " + (await text(".halted")));
    await until("꺼지지 않음 안내", async () => page.locator("#pump-alert").isVisible(), 20000);
    await page.tapText("화면 보기", "#pump-alert");
    const wont = await text(".halted");
    check(/확인하지 못했습니다/.test(wont) && /손잡이를 직접 내리세요/.test(wont) && !/꺼져 있습니다|다시 켜기/.test(wont), "꺼지지 않는데 시험 화면의 글이 다름: " + wont);
    await audit(page, "펌프 시험 중 꺼지지 않음");
    await sim({ ignore_commands: false });
    await until("이제 꺼짐", async () => /꺼져 있습니다/.test(await text(".halted")), 20000);
    const again = page.locator(".halted .btn", { hasText: /켤 수 있음|다시 켜기/ });
    check((await again.isDisabled()) !== (await again.evaluate((e) => e.classList.contains("primary"))), "누를 수 없는 단추가 누를 수 있어 보임");
    await turnOn();
    // 시험 중 자동 정지
    const limit = (await api("GET", "/api/config")).pump.stop_pressure_bar;
    await setConfig((c) => { c.pump.stop_pressure_bar = 0.2; });
    await until("시험 중 자동 정지", async () => (await pump()).need_ack && (await pump()).state === "off");
    await page.waitForTimeout(700);
    check((await api("GET", "/api/status")).test, "자동 정지로 시험이 닫힘");
    check(/자동으로 멈췄습니다/.test(await text(".halted")), "시험 화면에 자동 정지 안내가 없음");
    await audit(page, "펌프 시험 중 자동 정지");
    await monitor();
    await page.tapText("까닭 확인", ".pumprow");
    await audit(page, "펌프 시험 중 까닭 창");
    await page.tapText("닫기", "#overlay");
    await setConfig((c) => { c.pump.stop_pressure_bar = limit; });
    await page.tap1(".tab[data-page=test]");
    await until("압력이 내려감", async () => !(await pump()).blockers.some((b) => b.code === "pressure"));
    await page.tapText("확인", ".halted");
    await until("다시 켜기", async () => (await pump()).can_start);
    await page.waitForTimeout(600);
    await audit(page, "펌프 시험 중 다시 켜기");
    await page.waitForTimeout(6000); // 요약에 꺼져 있던 시간이 나올 만큼
    await page.tapText("펌프 다시 켜기", ".halted");
    await page.tapText("펌프 켜기", "#overlay");
    await until("다시 운전", async () => (await pump()).activity === "running");
    await page.tapText("시험 종료", "#page-test");
    await audit(page, "펌프 시험 종료 확인");
    await page.tapText("시험 종료", "#overlay");
    await until("시험 끝", async () => !(await api("GET", "/api/status")).test);
    await until("펌프도 꺼짐", async () => (await pump()).state === "off");
    await page.waitForTimeout(800);
    check(/자동 정지 1번/.test(await text("#page-test")), "요약에 자동 정지가 없음");
    check(/평균에는 이 시간도 들어 있습니다/.test(await text("#page-test")), "요약에 꺼져 있던 시간의 설명이 없음");
    await audit(page, "펌프 시험 요약");
    // 목표에 닿으면 저절로 끝나고 다른 화면에서도 알린다
    await canStart();
    const r = await api("POST", "/api/tests", { name: "목표 시험", condition: "유량", pump: true, target_duration_s: 6, confirm: true });
    check(r.id, "목표 시험이 시작되지 않음: " + JSON.stringify(r));
    await monitor();
    await until("목표에 닿아 끝남", async () => !(await api("GET", "/api/status")).test, 40000);
    await until("끝났다는 띠", async () => /끝났습니다/.test(await text("#band")), 6000);
    await audit(page, "펌프 목표 도달 띠");
    await page.tap1("#band");
    await audit(page, "펌프 목표 도달 요약");
    await page.tap1(".tab[data-page=history]");
    await page.waitForTimeout(600);
    await page.evaluate(() => { const r = [...document.querySelectorAll("#page-history button, #page-history .hrow")].find((e) => e.innerText.includes("목표 시험")); if (r) r.click(); });
    await page.waitForTimeout(800);
    await page.tapText("요약", "#page-history");
    await page.waitForTimeout(500);
    check(/목표 시간 도달/.test(await text("#page-history")), "기록 요약에 마친 까닭이 없음");
    await audit(page, "펌프 기록 요약");
  }

  async function limits() {
    await page.tap1(".tab[data-page=settings]");
    await page.settings("펌프");
    check(/3\.5/.test(await text("#page-settings")), "정지 압력이 표시 단위로 나오지 않음");
    await audit(page, "펌프 자동 정지 기준");
    await page.tapText("시간·전력", "#page-settings");
    await audit(page, "펌프 자동 정지 시간");
    await page.tapText("멈추는 때", "#page-settings");
    await page.tapText("따로", "#page-settings");
    await page.locator("#page-settings .setrow", { hasText: "전단 압력 높음" }).locator(".numfield, .field").first().tap();
    await page.waitForTimeout(250);
    await audit(page, "펌프 정지 압력 숫자판");
    await page.pad("3.2");
    await audit(page, "펌프 기준 고친 뒤");
    await page.tapText("저장", "#page-settings");
    await audit(page, "펌프 기준 저장 확인");
    await page.locator("#overlay .btn.primary").last().tap();
    await page.waitForTimeout(900);
    const c = (await api("GET", "/api/config")).pump;
    check(Math.abs(c.stop_pressure_bar - 3.13813) < 0.001 && c.stop_temp_c === 40, `저장한 기준이 다름: ${c.stop_pressure_bar} ${c.stop_temp_c}`);
    await setConfig((x) => { x.pump.stop_pressure_bar = 3.432328; x.pump.stop_temp_c = null; });
    // 전원 화면
    await turnOn();
    await page.settings("시스템", "끄기·다시 시작");
    await audit(page, "펌프 켜진 채 전원 화면");
    await toOff();
  }

  async function remote() {
    const ip = Object.values(os.networkInterfaces()).flat().find((i) => i && i.family === "IPv4" && !i.internal);
    if (!ip) { console.log("  다른 기기 확인은 건너뜀: 이 컴퓨터에 바깥 주소가 없음"); return; }
    const far = base.replace("127.0.0.1", ip.address);
    await turnOn();
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 } });
    const p = await ctx.newPage();
    p.on("pageerror", (e) => check(false, "다른 기기 스크립트 오류: " + e.message));
    // 바깥 주소의 WebSocket은 브라우저의 프록시 설정에 막힐 수 있어, 같은 내용인 /api/status를 1초마다 건네준다.
    // (화면이 받는 내용만 대신한다. 다른 기기로 보이는지는 진짜 바깥 주소로 가는 HTTP 요청이 정한다)
    let feed = null;
    p.on("close", () => clearInterval(feed));
    await p.routeWebSocket(/\/ws\/live/, (ws) => {
      const send = async () => { try { ws.send(await (await fetch(far + "/api/status")).text()); } catch (e) { /* 다음 번에 다시 */ } };
      clearInterval(feed);
      feed = setInterval(send, 1000);
      send();
    });
    await p.goto(far);
    await p.waitForTimeout(1800);
    const names = () => p.evaluate(() => [...document.querySelectorAll("button")].filter((b) => b.offsetParent).map((b) => b.innerText.trim()).filter((t) => /펌프/.test(t)));
    check(!(await p.locator("#pump-stop").isVisible()), "다른 기기에 정지 단추가 보임");
    check((await names()).length === 0, `다른 기기의 펌프 단추: ${await names()}`);
    check(/조작은 장치 화면에서만/.test(await p.locator(".pumprow").innerText()), "다른 기기에 안내 글이 없음");
    check(/운전 중/.test(await p.locator("#pump-pill").innerText()), "다른 기기에 펌프 상태가 없음");
    await audit(p, "다른 기기 모니터링");
    await p.locator(".tab[data-page=test]").click();
    await p.waitForTimeout(400);
    check(!(await p.locator(".pumpopts").count()), "다른 기기 시험 화면에 펌프 선택이 보임");
    await audit(p, "다른 기기 시험");
    await p.locator(".tab[data-page=settings]").click();
    await p.waitForTimeout(400);
    for (const [s, t] of [["펌프"], ["설치·점검", "펌프 연결"], ["설치·점검", "영점 맞춤"], ["경보 기준"], ["시스템", "끄기·다시 시작"], ["시스템", "프로그램 업데이트"]]) {
      await p.locator(".smenu").getByRole("button", { name: s, exact: true }).click();
      if (t) await p.locator(".tile", { hasText: t }).click();
      await p.waitForTimeout(900);
      await audit(p, `다른 기기 설정 ${s} ${t || ""}`);
    }
    clearInterval(feed); // 남겨 두면 다 끝난 뒤에도 node가 끝나지 않는다
    for (const path of ["/api/pump/on", "/api/pump/off", "/api/pump/ack"]) {
      const res = await fetch(far + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      check(res.status === 403, `다른 기기에서 ${path} 응답이 ${res.status}`);
    }
    check((await pump()).state === "on", "다른 기기의 요청으로 펌프가 바뀜");
    await ctx.close();
    await toOff();
  }

  async function wide() {
    await turnOn();
    for (const [w, h] of [[1280, 720], [1280, 768]]) {
      const v = await open(browser, { width: w, height: h });
      await v.page.waitForTimeout(1200);
      for (const t of ["monitor", "test", "history", "settings"]) { await v.page.tap1(`.tab[data-page=${t}]`); await v.page.waitForTimeout(300); await audit(v.page, `펌프 ${w}x${h} ${t}`); }
      await v.page.settings("펌프");
      await audit(v.page, `펌프 ${w}x${h} 기준`);
      await v.page.settings("설치·점검", "펌프 연결");
      await audit(v.page, `펌프 ${w}x${h} 연결`);
      await v.ctx.close();
    }
    const tall = await open(browser, { width: 390, height: 780 });
    await tall.page.waitForTimeout(1200);
    check(/펌프 운전 중/.test(await tall.page.locator("#portrait").innerText()), "세로 화면에 펌프 상태가 없음");
    check(await tall.page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), "세로 화면이 옆으로 넘침");
    await shoot(tall.page, "펌프 세로 화면");
    await tall.ctx.close();
    await toOff();
    await tour(); // 펌프가 연결된 채로 설정의 모든 칸
  }

  async function unpair() {
    await page.tap1(".tab[data-page=settings]");
    await page.settings("설치·점검", "펌프 연결");
    await page.tapText("연결 끊기", ".steps");
    await audit(page, "펌프 연결 끊기 확인");
    await page.tapText("연결 끊기", "#overlay");
    await until("연결 끊김", async () => (await pump()) === null);
    await page.waitForTimeout(1500);
    check(!(await page.locator("#pump-stop").isVisible()), "연결을 끊었는데 정지 단추가 남음");
    await audit(page, "펌프 연결 끊은 뒤");
  }

  // 한 단계가 실패해도 다음 단계는 고장 없이 꺼진 펌프에서 시작한다
  const clean = (fn) => async () => { try { await fn(); } finally { await sim({ unreachable: false, ignore_commands: false, keeps_running: false, standby: false, delay_s: 0.2 }); if (await pump()) await toOff(); } };
  const steps = [["펌프 연결 전", unconfigured], ["펌프 연결", pairing], ["펌프 타이머", timers], ["펌프 켜고 끄기", onOff], ["펌프 어두운 화면·끊김", dimAndCut], ["펌프 자동 정지", autoStop],
    ["펌프 꺼지지 않음", wontStop], ["펌프 시험", tests], ["펌프 기준", limits], ["펌프 다른 기기", remote], ["펌프 넓은 화면", wide], ["펌프 연결 끊기", unpair]];
  return steps.map(([name, fn]) => [name, clean(fn)]);
};
