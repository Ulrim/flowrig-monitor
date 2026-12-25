// 외부에서 보는 웹 화면(cloud/viewer)을 실제 브라우저로 확인한다. 휴대전화 크기와 PC 크기 둘 다 본다.
//
// 사용: 저장소 흉내를 띄운 뒤(인터넷으로는 아무것도 나가지 않는다)
//   python tests/e2e/fake_supabase.py --port 54330
//   node tests/e2e/viewer_flow.js http://127.0.0.1:54330 [화면 갈무리 폴더]
// 옛 판 저장소에서도 화면이 뜨는지 보려면
//   python tests/e2e/fake_supabase.py --port 54330 --schema cloud/migrations/0001_initial.sql
//   node tests/e2e/viewer_flow.js http://127.0.0.1:54330 [폴더] --legacy
// Node.js와 Playwright(chromium)가 필요하다. 한 번 도는 데 1~2분 걸린다(화면이 5초마다 읽는 것을 기다린다).
const { chromium } = require("playwright");
const fs = require("fs");

const base = (process.argv[2] || "http://127.0.0.1:54330").replace(/\/$/, "");
const shots = process.argv[3] && !process.argv[3].startsWith("--") ? process.argv[3] : null;
const legacy = process.argv.includes("--legacy");
const problems = [];
const check = (ok, what) => { if (!ok) problems.push(what); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function post(path, body, raw) {
  const res = await fetch(base + path, { method: "POST", headers: { apikey: "local-test", "Content-Type": "application/json" }, body: raw ? body : JSON.stringify(body) });
  const out = await res.json();
  if (!res.ok) throw new Error(`${path} → ${res.status} ${JSON.stringify(out)}`);
  return out;
}
const rpc = (name, args) => post(`/rest/v1/rpc/${name}`, args);
const sql = (text) => post("/_test/sql", text, true);
const fail = (spec) => post("/_test/fail", spec);

const SECRET = "viewer-flow-secret-" + "x".repeat(30);
const iso = (ms) => new Date(ms).toISOString();
function sample(ms, testId, elapsed, over) {
  return { ts: iso(ms), test_id: testId, p_in_bar: 2.5, p_out_bar: 2.2, dp_bar: 0.3, flow_lpm: 8.0, total_l: elapsed * 0.13, temp_in_c: 22.1, temp_tank_c: 22.4, cond_us: null, status: 0, elapsed_s: elapsed, ...over };
}
const latest = (elapsed) => ({
  mode: "real", pressure_unit: "kgf/cm2", alarms: [], channels: { PT1: {}, PT2: {}, FT1: {} },
  test: { id: 2, name: "진행 중인 시험", elapsed_s: elapsed }, values: { p_in_bar: 2.5, p_out_bar: 2.2, dp_bar: 0.3, flow_lpm: 8.0, total_l: elapsed * 0.13, temp_in_c: 22.1, temp_tank_c: 22.4, cond_us: null },
});

// 장치가 올린 것처럼 자료를 넣는다: 3일짜리 끝난 시험(1분에 한 건, 중간에 차압이 튄다)과 10분째 진행 중인 시험
async function seed() {
  await sql("truncate public.devices cascade");
  const code = await rpc("flowrig_register", { p_secret: SECRET, p_name: "시험용 장치" });
  const now = Date.now();
  const longStart = now - 4 * 86400000, longN = 3 * 1440;
  const runStart = now - 600000;
  const tests = [
    { id: 1, name: "사흘 시험", condition: "8 L/min", note: null, started_at: iso(longStart), ended_at: iso(longStart + longN * 60000), status: "done",
      summary: { duration_s: longN * 60, total_l: 33696, samples: longN, p_in_bar: { avg: 2.5, min: 2.5, max: 2.5 }, p_out_bar: { avg: 2.2, min: 2.2, max: 2.2 }, dp_bar: { avg: 0.3, min: 0.3, max: 1.8 }, flow_lpm: { avg: 8, min: 8, max: 8 }, temp_in_c: { avg: 22.1, min: 22.1, max: 22.1 }, temp_tank_c: { avg: 22.4, min: 22.4, max: 22.4 } } },
    { id: 2, name: "진행 중인 시험", condition: null, note: null, started_at: iso(runStart), ended_at: null, status: "running", summary: null },
  ];
  const alarms = [{ id: 1, test_id: 1, code: "DP_HIGH", message: "차압이 높습니다", value: 1.8, threshold: 1.0, raised_at: iso(longStart + 2000 * 60000), cleared_at: iso(longStart + 2001 * 60000) }];
  const all = [];
  for (let i = 0; i < longN; i++) all.push(sample(longStart + i * 60000, 1, i * 60, i === 2000 ? { dp_bar: 1.8 } : {}));
  for (let i = 0; i < 598; i++) all.push(sample(runStart + i * 1000, 2, i));
  for (let i = 0; i < all.length; i += 1500) {
    await rpc("flowrig_push", { p_secret: SECRET, p_payload: { interval_s: 5, tests, alarms, samples: all.slice(i, i + 1500), latest: latest(598) } });
  }
  return { code, runStart, tests };
}

async function run(browser, name, viewport, touch, seeded) {
  const ctx = await browser.newContext({ viewport, hasTouch: touch, locale: "ko-KR", timezoneId: "Asia/Seoul", acceptDownloads: true });
  const page = await ctx.newPage();
  const note = (what) => problems.push(`[${name}] ${what}`);
  const calls = [];
  page.on("pageerror", (e) => note("스크립트 오류: " + e.message));
  page.on("console", (m) => { if (m.type() === "error" && !/Failed to load resource/.test(m.text())) note("콘솔 오류: " + m.text()); });
  page.on("request", (r) => {
    const u = r.url();
    if (!u.startsWith(base) && !u.startsWith("blob:")) note("외부 요청: " + u);
    if (u.includes("/rest/v1/rpc/")) calls.push({ fn: u.split("/rpc/")[1], body: r.postData() || "" });
  });
  const shot = async (what, full) => { if (shots) await page.screenshot({ path: `${shots}/${name}-${what}.png`, fullPage: full !== false }); };
  const text = (sel) => page.locator(sel).innerText();
  const noOverflow = async (where) => {
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    if (wide > 1) note(`${where}: 화면이 가로로 넘친다 (${wide}px)`);
    const small = await page.evaluate(() => [...document.querySelectorAll("button")].filter((b) => b.offsetParent && b.getBoundingClientRect().height < 40).map((b) => b.textContent.trim()));
    if (small.length) note(`${where}: 누르기에 작은 버튼 ${small.join(", ")}`);
  };
  const download = async (sel) => {
    const [d] = await Promise.all([page.waitForEvent("download"), page.locator(sel).click()]);
    return { name: d.suggestedFilename(), text: fs.readFileSync(await d.path(), "utf-8") };
  };

  // ---- 코드 입력 ----
  await page.goto(base + "/");
  await page.waitForSelector("#enter:not([hidden])");
  await noOverflow("코드 입력");
  await shot("1-enter", false);

  // ---- 미리보기 ----
  await page.locator("#demo").click();
  await page.waitForSelector("#tests .row");
  check((await text("#online")) === "연결됨", `[${name}] 미리보기: 연결됨 표시`);
  check(!(await page.locator("#demo-bar").isHidden()), `[${name}] 미리보기 알림 띠`);
  await page.locator("#tests .row").first().click();
  await page.waitForSelector("#d-chart canvas");
  await page.waitForFunction(() => document.querySelectorAll("#d-alarms .row").length === 1);
  check((await text("#d-note")).includes("최소~최대"), `[${name}] 미리보기: 그래프 설명`);
  await noOverflow("미리보기");
  await shot("2-demo");
  const demoCsv = await download("#csv-minute");
  check(demoCsv.text.startsWith("\ufeff시각(1분의 시작),경과(초),측정 건수,전단 압력(kgf/cm²) 평균"), `[${name}] 미리보기 CSV 머리줄: ${demoCsv.text.slice(0, 60)}`);
  check(demoCsv.text.trim().split("\r\n").length >= 25, `[${name}] 미리보기 CSV 줄 수`);
  check(!demoCsv.text.includes("전도도"), `[${name}] 미리보기 CSV: 재지 않은 전도도 열은 없어야 한다`);
  await page.goto(base + "/?demo=offline");
  await page.waitForSelector("#tests .row");
  check((await text("#online")) === "장치 꺼짐", `[${name}] 미리보기(꺼짐): 표시`);
  check((await text("#notice")).includes("값을 올리지 않습니다"), `[${name}] 미리보기(꺼짐): 알림`);
  check((await text("#tests .row >> nth=0")).includes("장치 응답 없음"), `[${name}] 미리보기(꺼짐): 진행 중이라고 하면 안 된다`);
  await shot("3-demo-offline", false);
  check(calls.length === 0, `[${name}] 미리보기는 저장소를 부르면 안 된다: ${calls.map((c) => c.fn)}`);

  // ---- 틀린 코드, 맞는 코드 ----
  await page.goto(base + "/");
  await page.locator("#code-input").fill("ZZZZ-ZZZZ");
  await page.locator("#code-go").click();
  await page.waitForSelector("#enter-error:not([hidden])");
  check((await text("#enter-error")).includes("찾지 못했습니다"), `[${name}] 틀린 코드 안내`);
  await page.locator("#code-input").fill(seeded.code.toLowerCase());
  await page.locator("#code-go").click();
  await page.waitForSelector("#main:not([hidden])");
  check((await text("#online")) === "연결됨", `[${name}] 연결됨 표시: ${await text("#online")}`);
  check((await text("#running")).includes("시험 2번 진행 중"), `[${name}] 진행 중 칸`);
  check((await text("#cards")).includes("2.549"), `[${name}] 지금 값(kgf/cm² 환산): ${(await text("#cards")).slice(0, 40)}`);
  check((await page.locator("#tests .row").count()) === 2, `[${name}] 시험 목록`);
  await noOverflow("연결됨");
  await shot("4-connected");

  // 단위 바꾸기
  await page.locator("#units button", { hasText: "kPa" }).click();
  check((await text("#cards")).includes("250.0"), `[${name}] kPa 환산`);
  await page.locator("#units button", { hasText: "kgf" }).click();

  // ---- 진행 중인 시험: 그래프를 이어 받는다 ----
  await page.locator("#tests .row", { hasText: "진행 중인 시험" }).click();
  await page.waitForSelector("#d-chart canvas");
  calls.length = 0;
  const elapsed = Math.round((Date.now() - seeded.runStart) / 1000);
  const more = [];
  for (let i = 598; i < elapsed; i++) more.push(sample(seeded.runStart + i * 1000, 2, i, i === elapsed - 2 ? { flow_lpm: 3.0 } : {}));
  await rpc("flowrig_push", { p_secret: SECRET, p_payload: { interval_s: 5, samples: more, latest: latest(elapsed) } });
  await sleep(11500);
  const views = calls.filter((c) => c.fn === "flowrig_view");
  const sampleCalls = calls.filter((c) => c.fn === "flowrig_view_samples");
  check(views.length >= 1 && views.length <= 3, `[${name}] 11초 동안 현재값 조회 ${views.length}번`);
  if (!legacy) {
    check(views.every((c) => /"p_known_rev":\d+/.test(c.body)), `[${name}] 현재값은 가볍게 읽어야 한다: ${views.map((c) => c.body)}`);
    check(sampleCalls.length >= 1 && sampleCalls.every((c) => c.body.includes('"p_after"')), `[${name}] 그래프는 새 구간만 받아야 한다: ${sampleCalls.map((c) => c.body)}`);
  }
  check((await text("#running")).includes(`경과 00:${String(Math.floor(elapsed / 60)).padStart(2, "0")}`), `[${name}] 경과가 따라 움직인다: ${await text("#running")}`);
  // 값 읽기: 손가락·마우스로 짚은 자리
  const box = await page.locator("#d-chart .u-over").boundingBox();
  if (touch) await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2); else await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await sleep(200);
  check(!(await text("#d-read")).includes("마지막 값") && (await text("#d-read")).includes("전단"), `[${name}] 짚은 자리의 값: ${await text("#d-read")}`);
  await shot("5-running-detail");
  if (!touch) await page.mouse.move(5, 5);

  // CSV
  if (!legacy) {
    const raw = await download("#csv-raw");
    check(raw.text.startsWith("\ufeff"), `[${name}] 원본 CSV: 엑셀용 표시(BOM)`);
    const lines = raw.text.trim().split("\r\n"); // trim이 BOM도 떼어 낸다
    check(lines[0] === "시각,경과(초),전단 압력(kgf/cm²),후단 압력(kgf/cm²),차압(kgf/cm²),유량(L/min),적산 유량(L),수온-필터 입구(℃),수온-저수조(℃),상태", `[${name}] 원본 CSV 머리줄: ${lines[0]}`);
    check(lines.length === elapsed + 1, `[${name}] 원본 CSV ${lines.length - 1}줄 (올린 것 ${elapsed}건)`);
    check(/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,0,2\.549,2\.243,0\.306,8\.00,0\.00,22\.10,22\.40,정상$/.test(lines[1]), `[${name}] 원본 CSV 첫 줄: ${lines[1]}`);
    // 한글 파일 이름은 UTF-8 로캘에서만 그대로 나온다(로캘이 없는 시험 환경에서는 브라우저가 'download'로 바꾼다)
    check(/^0002_진행_중인_시험_\d{8}_\d{4}\.csv$/.test(raw.name) || raw.name === "download", `[${name}] 원본 CSV 파일 이름: ${raw.name}`);
  }

  // ---- 사흘 시험: 날짜가 있는 가로축, 튄 값, 경보, 요약 ----
  await page.locator("#tests .row", { hasText: "사흘 시험" }).click();
  await page.waitForFunction(() => document.querySelector("#d-title").textContent.includes("사흘") && document.querySelector("#d-chart canvas"));
  await page.locator("#d-kinds button", { hasText: "차압" }).click();
  await sleep(600);
  check((await text("#d-summary")).includes("1.835"), `[${name}] 요약의 차압 최대(kgf/cm²)`);
  if (!legacy) {
    await page.waitForFunction(() => document.querySelectorAll("#d-alarms .row").length === 1);
    check((await text("#d-note")).includes("평균") && (await text("#d-note")).includes("4,320"), `[${name}] 긴 시험 설명: ${await text("#d-note")}`);
    // 튄 값이 그래프 자료에 살아 있다(구간의 최대)
    const kept = await page.evaluate(async (args) => {
      const res = await fetch(`${args.base}/rest/v1/rpc/flowrig_view_samples`, { method: "POST", headers: { apikey: "k", "Content-Type": "application/json" }, body: JSON.stringify({ p_code: args.code, p_test_id: 1, p_max_points: 400 }) });
      const got = await res.json();
      return { max: Math.max(...got.dp_bar_max), points: got.ts.length, bucket: got.bucket_s };
    }, { base, code: seeded.code });
    check(Math.abs(kept.max - 1.8) < 0.001 && kept.points <= 400, `[${name}] 튄 값 보존: ${JSON.stringify(kept)}`);
    const csv = await download("#csv-minute");
    const lines = csv.text.trim().split("\r\n");
    check(lines.length === 4321 && lines[2001].includes("1.835"), `[${name}] 1분 CSV: ${lines.length - 1}줄`);
  }
  await noOverflow("긴 시험");
  await shot("6-long-detail");
  await page.locator("#d-close").click();

  // ---- 화면이 가려져 있으면 읽지 않는다 ----
  await page.evaluate(() => { Object.defineProperty(document, "hidden", { configurable: true, get: () => true }); document.dispatchEvent(new Event("visibilitychange")); });
  await sleep(1000);
  calls.length = 0;
  await sleep(legacy ? 11000 : 6500);
  check(calls.length === 0, `[${name}] 가려진 화면이 저장소를 ${calls.length}번 불렀다`);
  await page.evaluate(() => { delete document.hidden; document.dispatchEvent(new Event("visibilitychange")); });
  await sleep(1500);
  check(calls.length >= 1, `[${name}] 다시 보이면 바로 읽어야 한다`);

  // ---- 저장소 연결 끊김 ----
  await fail({ status: 503, body: { message: "upstream" } });
  await page.waitForFunction(() => document.querySelector("#online").textContent === "저장소 연결 끊김", null, { timeout: 40000 });
  check((await text("#notice")).includes("전에 받은 값"), `[${name}] 끊김 알림: ${await text("#notice")}`);
  check(await page.evaluate(() => document.querySelector("#cards").classList.contains("stale")), `[${name}] 끊긴 동안 값은 흐리게`);
  check((await text("#cards")).includes("2.549"), `[${name}] 끊겨도 마지막 값은 남는다`);
  await shot("7-storage-lost", false);
  await fail(null);
  await page.waitForFunction(() => document.querySelector("#online").textContent !== "저장소 연결 끊김", null, { timeout: 40000 });

  // ---- 장치 꺼짐 ----
  await sql("update public.devices set last_seen_at = now() - interval '10 minutes'");
  await page.waitForFunction(() => document.querySelector("#online").textContent === "장치 꺼짐", null, { timeout: 30000 });
  check((await text("#notice")).includes("10분"), `[${name}] 꺼짐 알림: ${await text("#notice")}`);
  check((await text("#running")).includes("장치 응답 없음"), `[${name}] 꺼진 동안 진행 중이라고 하면 안 된다: ${await text("#running")}`);
  check((await text("#tests")).includes("장치 응답 없음"), `[${name}] 목록의 상태`);
  await shot("8-device-off");
  await rpc("flowrig_push", { p_secret: SECRET, p_payload: { interval_s: 5, latest: latest(elapsed + 60) } });
  await page.waitForFunction(() => document.querySelector("#online").textContent === "연결됨", null, { timeout: 70000 });

  await ctx.close();
}

// 연결 코드를 새로 받으면 옛 코드로는 더 볼 수 없다
async function rotated(browser, seeded) {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, locale: "ko-KR" });
  const page = await ctx.newPage();
  await page.goto(`${base}/?code=${seeded.code}`);
  await page.waitForSelector("#main:not([hidden])");
  const fresh = await rpc("flowrig_rotate_code", { p_secret: SECRET });
  await page.waitForSelector("#enter:not([hidden])", { timeout: 30000 });
  check((await page.locator("#enter-error").innerText()).includes("더 볼 수 없습니다"), "코드가 바뀐 뒤의 안내");
  if (shots) await page.screenshot({ path: `${shots}/9-code-rotated.png` });
  await page.locator("#code-input").fill(fresh);
  await page.locator("#code-go").click();
  await page.waitForSelector("#main:not([hidden])");
  await ctx.close();
}

(async () => {
  const browser = await chromium.launch();
  try {
    const seeded = await seed();
    await run(browser, "phone", { width: 390, height: 844 }, true, seeded);
    const again = await seed();
    await run(browser, "pc", { width: 1280, height: 900 }, false, again);
    if (!legacy) await rotated(browser, again);
  } catch (e) {
    problems.push("중단: " + (e && e.stack ? e.stack : e));
  } finally {
    await browser.close();
  }
  if (problems.length) { console.log("문제:\n - " + problems.join("\n - ")); process.exit(1); }
  console.log(`웹 화면 확인 통과 (${legacy ? "옛 판 저장소" : "새 저장소"}, 휴대전화·PC)`);
})();
