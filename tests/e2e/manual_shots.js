// 사용설명서에 넣는 화면 그림을 만든다(docs/img/*.png).
// 모의 프로그램을 스스로 띄우고(정상 → 경보 상태 → 시험 중 꺼짐 → 펌프) 본체 화면 크기(800×480, 터치)로 눌러 가며 찍는다.
//
// 사용:  node tests/e2e/manual_shots.js [그림 폴더=docs/img] [포트=8136]
//        (보통은 tools/run_e2e.sh --shots 로 부른다)
// 일부만: ONLY=pump (normal, faulty, interrupted, pump 가운데 골라 쉼표로 잇는다)
// 환경 변수: PYTHON(기본 .venv/bin/python), FLOWRIG_SHOT_SCALE(기본 2: 1600×960 그림)
// Node.js와 Playwright(chromium)가 필요하다. 임시 폴더의 설정·자료만 쓰고 끝나면 지운다.
const { chromium } = require("playwright");
const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const repo = path.resolve(__dirname, "../..");
const out = path.resolve(process.argv[2] || path.join(repo, "docs/img"));
const port = Number(process.argv[3] || 8136);
const base = `http://127.0.0.1:${port}`;
const python = process.env.PYTHON || path.join(repo, ".venv/bin/python");
const scale = Number(process.env.FLOWRIG_SHOT_SCALE || 2);
const work = fs.mkdtempSync(path.join(os.tmpdir(), "flowrig-shots-"));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let sim = null;

function writeConfig() {
  const text = fs.readFileSync(path.join(repo, "config/config.example.yaml"), "utf8")
    .replace(/^data_dir:.*$/m, `data_dir: ${work}/data`)
    .replace("port: 8080", `port: ${port}`)
    .replace(/^ {2}url: ""/m, '  url: "http://127.0.0.1:9"'); // 실제 인터넷 저장소로 나가지 않게
  fs.writeFileSync(path.join(work, "config.yaml"), text);
}

async function startSim(env = {}) {
  sim = spawn(python, ["-m", "flowrig", "--config", path.join(work, "config.yaml")], {
    cwd: repo, env: { ...process.env, TZ: "Asia/Seoul", ...env }, stdio: "ignore",
  });
  for (let i = 0; i < 60; i++) {
    try { if ((await fetch(base + "/api/status")).ok) return; } catch (e) { /* 아직 안 떴다 */ }
    await sleep(500);
  }
  throw new Error("모의 프로그램이 뜨지 않았습니다");
}

async function stopSim(signal = "SIGTERM") {
  if (!sim) return;
  const p = sim;
  sim = null;
  await new Promise((done) => { p.once("exit", done); p.kill(signal); });
}

async function api(method, url, body) {
  const r = await fetch(base + url, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  return r.json();
}

async function open(browser, url = base) {
  const ctx = await browser.newContext({ viewport: { width: 800, height: 480 }, deviceScaleFactor: scale, hasTouch: true, locale: "ko-KR", timezoneId: "Asia/Seoul" });
  const page = await ctx.newPage();
  await page.goto(url);
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  page.tap1 = async (sel) => { await page.locator(sel).first().tap(); await page.waitForTimeout(350); };
  page.tapText = async (text, scope = "#app") => { await page.locator(scope).getByRole("button", { name: text, exact: true }).first().tap(); await page.waitForTimeout(350); };
  page.keys = async (keys) => { for (const k of keys) await page.locator(".kb-keys .key").getByText(k, { exact: true }).first().tap(); };
  page.settings = async (section, tile) => {
    await page.tapText(section, ".smenu");
    if (tile) await page.locator(".tile", { hasText: tile }).first().tap();
    await page.waitForTimeout(1000);
  };
  page.shot = async (name) => { await page.waitForTimeout(250); await page.screenshot({ path: path.join(out, name + ".png") }); console.log("  " + name + ".png"); };
  return page;
}

// ---------- 1. 정상 상태: 시험 한 번을 처음부터 끝까지 ----------
async function normal(browser) {
  await startSim();
  await api("POST", "/api/system/setup", { done: true }); // 「처음 설정」 띠가 그림마다 보이지 않게
  const page = await open(browser);
  await page.waitForSelector("#page-monitor .u-wrap canvas");
  await page.waitForTimeout(25000); // 그래프에 선이 보일 만큼 기다린다
  await page.shot("01_모니터링");
  const plot = await page.locator("#page-monitor .plot").boundingBox();
  await page.touchscreen.tap(plot.x + plot.width * 0.9, plot.y + plot.height * 0.5);
  await page.shot("02_모니터링_그래프_값");
  await page.locator("#page-monitor .readout").tap();

  await page.tap1(".tab[data-page=test]");
  await page.shot("03_시험_새_시험");
  await page.tap1("#page-test .testform .field");
  await page.keys(["ㅍ", "ㅣ", "ㄹ", "ㅌ", "ㅓ"]);
  await page.tapText("영문", ".kb");
  await page.locator(".kb-keys .key.fn").nth(1).tap(); // ⇧
  await page.keys(["A"]);
  await page.shot("04_시험_자판");
  await page.tapText("확인", ".kb");
  await page.waitForTimeout(500);
  await page.shot("05_시험_시작_전");
  await page.tapText("시험 시작", "#page-test");
  await page.waitForFunction(() => window.flowrig.state.live && window.flowrig.state.live.test, null, { timeout: 8000 });
  await page.waitForTimeout(40000);
  await page.shot("06_시험_진행_중");
  await page.tapText("시험 종료", "#page-test");
  await page.shot("07_시험_종료_확인");
  await page.locator("#overlay .dialog .btn.danger").tap();
  await page.waitForFunction(() => window.flowrig.state.live && !window.flowrig.state.live.test, null, { timeout: 8000 });
  await page.shot("08_시험_요약");

  await page.tapText("기록에서 보기", "#page-test");
  await page.waitForTimeout(1200);
  await page.shot("09_기록_그래프");
  await page.tapText("요약", "#page-history");
  await page.shot("10_기록_요약");
  await page.tapText("내보내기", "#page-history");
  await page.waitForTimeout(1000);
  await page.shot("11_내보내기_USB_없음");
  await page.tapText("나중에", "#overlay");
  await page.tapText("모두 내보내기", "#page-history");
  await page.shot("12_모두_내보내기");
  await page.tapText("취소", "#overlay");
  await page.tapText("지우기", "#page-history");
  await page.shot("13_기록_지우기_확인");
  await page.tapText("지우지 않음", "#overlay");

  await page.tap1("#status-pill");
  await page.shot("14_경보_창_정상");
  await page.tapText("닫기", "#overlay");

  await page.tap1(".tab[data-page=settings]");
  await page.waitForTimeout(800);
  const panes = [
    ["20_설정_경보_기준", "경보 기준", null], ["21_설정_화면", "화면", null], ["22_설정_연결", "연결", null],
    ["23_설정_와이파이", "연결", "와이파이·랜선"], ["24_설정_인터넷_저장", "연결", "인터넷 저장"], ["25_설정_다른_기기", "연결", "다른 기기에서 보기"],
    ["26_설정_날짜_시각", "날짜·시각", null], ["27_설정_시스템", "시스템", null], ["28_설정_장치_정보", "시스템", "장치 정보"],
    ["29_설정_끄기", "시스템", "끄기·다시 시작"], ["30_설정_백업", "시스템", "백업·내보내기"], ["31_설정_업데이트", "시스템", "프로그램 업데이트"],
    ["32_설정_잠금", "시스템", "설정 잠금"], ["33_설정_도움말", "시스템", "도움말"], ["34_설정_설치_점검", "설치·점검", null],
    ["35_설정_센서_범위", "설치·점검", "센서 범위"], ["36_설정_영점_맞춤", "설치·점검", "영점 맞춤"], ["37_설정_수온_센서", "설치·점검", "수온 센서 지정"],
    ["38_설정_통신_점검", "설치·점검", "통신 점검"], ["39_설정_전류_보정", "설치·점검", "전류 보정"],
  ];
  for (const [name, section, tile] of panes) {
    await page.settings(section, tile);
    await page.shot(name);
  }
  await page.settings("경보 기준", null);
  await page.tap1(".spane .numfield");
  await page.shot("40_숫자판");
  await page.locator(".numpad .key").getByText("취소", { exact: true }).tap();
  await page.context().close();

  // 처음 설정 안내(실제 장치에서는 처음 켰을 때 저절로 열린다)
  await api("POST", "/api/system/setup", { done: false });
  const first = await open(browser, base + "/?firstrun");
  await first.waitForSelector("#overlay .layer", { timeout: 8000 });
  await first.shot("41_처음_설정");
  await first.context().close();
  await api("POST", "/api/system/setup", { done: true });
}

// ---------- 2. 경보가 있는 상태 ----------
async function faulty(browser) {
  await stopSim();
  await startSim({ FLOWRIG_SIM_DP_HIGH: "1", FLOWRIG_SIM_WIRE_BREAK: "FT1" });
  const page = await open(browser);
  await page.waitForSelector("#band:not([hidden])", { timeout: 20000 });
  await page.waitForTimeout(8000);
  await page.shot("50_경보_모니터링");
  await page.tap1("#band");
  await page.shot("51_경보_창");
  await page.tapText("닫기", "#overlay");
  await page.tap1(".tab[data-page=test]");
  await page.tap1("#page-test .testform .field");
  await page.keys(["ㅍ", "ㅣ", "ㄹ", "ㅌ", "ㅓ"]);
  await page.tapText("확인", ".kb");
  await page.waitForTimeout(500);
  await page.shot("52_시험_시작_전_점검_이상");
  await page.tapText("시험 시작", "#page-test");
  await page.waitForTimeout(800);
  await page.shot("53_시험_시작_경고");
  await page.locator("#overlay .dialog .btns .btn").first().tap();
  await page.context().close();
}

// ---------- 3. 시험 중에 꺼졌다 켜진 상태, 연결 끊김 ----------
async function interrupted(browser) {
  await stopSim();
  await startSim();
  await api("POST", "/api/tests", { name: "필터B", confirm: true });
  const page = await open(browser);
  await page.waitForTimeout(6000);
  await stopSim("SIGKILL"); // 전원이 갑자기 꺼진 것과 같다
  await page.waitForTimeout(13000);
  await page.shot("60_연결_끊김");
  await startSim();
  await page.waitForFunction(() => document.querySelector("#overlay .layer"), null, { timeout: 30000 });
  await page.waitForTimeout(1500);
  await page.shot("61_이어서_기록");
  await page.context().close();
  const t = (await api("GET", "/api/status")).interrupted;
  if (t) await api("POST", `/api/tests/${t.id}/stop`);
}

// ---------- 4. 펌프: 연결하기부터 자동 정지까지. 모의 차단기를 쓰고 기다리는 시간은 실제와 같다 ----------
async function pump(browser) {
  await stopSim();
  fs.rmSync(path.join(work, "data"), { recursive: true, force: true });
  await startSim();
  await api("POST", "/api/system/setup", { done: true });
  const sim = (body) => api("POST", "/api/sim/pump", body);
  const state = async () => (await api("GET", "/api/status")).pump;
  const until = async (what, test, ms = 60000) => {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(200)) if (await test()) return;
    throw new Error("기다려도 되지 않음: " + what);
  };
  const page = await open(browser);
  const sees = (sel, text) => async () => (await page.locator(sel).count()) > 0 && (await page.locator(sel).first().innerText()).includes(text);
  const go = (tab) => page.tap1(`.tab[data-page=${tab}]`);
  const step = (name) => page.locator(".step", { hasText: name }).locator("button").first().tap();

  // 차단기 연결하기와 확인
  await go("settings");
  await page.settings("설치·점검", "펌프 연결");
  await page.shot("70_펌프_연결_전");
  await page.tapText("차단기 연결하기", "#page-settings");
  await until("찾는 중", sees(".opbox", "길게 누르세요"));
  await page.shot("71_펌프_차단기_찾는_중");
  await until("연결됨", sees(".steps", "연결됨"));
  await step("켜고 끄기 확인");
  await page.waitForTimeout(300);
  await page.tapText("확인 시작", "#overlay");
  await until("돌았나요", sees(".opbox", "예, 돌아요"), 90000);
  await until("전력", async () => (await state()).activity === "running");
  await page.waitForTimeout(3000);
  await page.shot("72_펌프_돌았나요");
  await page.tapText("예, 돌아요", ".opbox");
  await until("멈췄나요", sees(".opbox", "예, 멈췄어요"));
  await page.tapText("예, 멈췄어요", ".opbox");
  await until("확인 끝", sees("#page-settings", "돌고 멈추는 것을 확인했습니다"));
  await sim({ firmware: "tuya" }); // 이 기종에서 예상하는 결과(사용 못 함)
  await step("자체 타이머");
  await page.waitForTimeout(300);
  await page.tapText("확인 시작", "#overlay");
  await until("타이머 결과", sees(".steps", "사용 못 함"), 200000);
  await until("꺼짐", async () => (await state()).state === "off");
  await page.waitForTimeout(800);
  await page.shot("73_펌프_연결_확인_끝");

  // 자동 정지 기준
  await page.settings("펌프");
  await page.shot("74_설정_펌프_멈추는_때");
  await page.tapText("시간·전력", "#page-settings");
  await page.shot("75_설정_펌프_시간_전력");

  // 켜고 끄기
  await go("monitor");
  await until("켤 수 있음", async () => (await state()).can_start);
  await page.waitForTimeout(1200);
  await page.tapText("펌프 켜기", ".pumprow");
  await page.shot("76_펌프_켜기_확인");
  await page.tapText("펌프 켜기", "#overlay");
  await until("운전 중", async () => (await state()).activity === "running");
  await page.waitForTimeout(40000);
  await page.shot("77_펌프_운전_중");

  // 물이 끊겨 자동으로 멈춤
  await sim({ dry_run: true });
  await until("자동 정지", async () => { const p = await state(); return p.need_ack && p.state === "off"; });
  await page.waitForTimeout(1200);
  await page.shot("78_펌프_자동_정지");
  await page.tapText("까닭 확인", ".pumprow");
  await page.shot("79_펌프_자동_정지_까닭");
  await sim({ dry_run: false });
  await page.tapText("확인했습니다", "#overlay");

  // 펌프와 함께 시험하기
  await page.evaluate(() => sessionStorage.setItem("flowrig.form", JSON.stringify({ name: "필터A", condition: "유량 8 L/min, 수온 25 ℃", note: "", minutes: 60, liters: 500 })));
  await page.reload();
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  await go("test");
  await page.locator(".pumpopts .seg button", { hasText: /^켬$/ }).tap();
  await until("켤 수 있음", async () => (await state()).can_start);
  await page.waitForTimeout(1500);
  await page.shot("80_펌프_시험_준비");
  await page.tapText("펌프 켜고 시작", "#page-test");
  await page.waitForTimeout(700);
  await page.shot("81_펌프_시험_시작_확인");
  await page.tapText("펌프 켜고 시작", "#overlay");
  await until("시험 시작", async () => (await api("GET", "/api/status")).test);
  await page.waitForTimeout(40000);
  await page.shot("82_펌프_시험_중");
  await sim({ dry_run: true });
  await until("시험 중 자동 정지", async () => { const p = await state(); return p.need_ack && p.state === "off"; });
  await page.waitForTimeout(1200);
  await page.shot("83_펌프_시험_중_멈춤");
  await sim({ dry_run: false });
  await page.tapText("확인", ".halted");
  await page.tapText("시험 종료", "#page-test");
  await page.tapText("시험 종료", "#overlay");
  await until("시험 끝", async () => !(await api("GET", "/api/status")).test);
  await page.waitForTimeout(1000);
  await page.shot("84_펌프_시험_요약");

  // 꺼지지 않음
  await go("monitor");
  await until("켤 수 있음", async () => (await state()).can_start);
  await api("POST", "/api/pump/on");
  await until("운전 중", async () => (await state()).activity === "running");
  await sim({ ignore_commands: true });
  await page.locator("#pump-stop").tap();
  await until("꺼지지 않음", () => page.locator("#pump-alert").isVisible());
  await page.waitForTimeout(800);
  await page.shot("85_펌프_꺼지지_않음");
  await sim({ ignore_commands: false });
  await until("꺼짐", async () => (await state()).state === "off");
  await page.context().close();
}

(async () => {
  fs.mkdirSync(out, { recursive: true });
  writeConfig();
  const browser = await chromium.launch();
  let code = 0;
  try {
    const only = process.env.ONLY ? process.env.ONLY.split(",") : ["normal", "faulty", "interrupted", "pump"];
    if (only.includes("normal")) await normal(browser);
    if (only.includes("faulty")) await faulty(browser);
    if (only.includes("interrupted")) await interrupted(browser);
    if (only.includes("pump")) await pump(browser);
    console.log("그림을 만들었습니다: " + out);
  } catch (e) {
    console.error("그림 만들기 실패: " + (e.stack || e));
    code = 1;
  } finally {
    await browser.close();
    await stopSim();
    fs.rmSync(work, { recursive: true, force: true });
  }
  process.exit(code);
})();
