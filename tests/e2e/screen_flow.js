// 실제 브라우저로 본체 화면(800×480 터치)을 처음부터 끝까지 눌러 본다.
// 시험 시작 → 기록 → 조회 → 내보내기 → 지우기, 설정의 모든 칸, 처음 설정 안내, 설정 잠금, 화면 키보드,
// 연결 끊김 안내, 세로로 든 휴대폰 보기까지 확인하고, 화면마다 넘침·작은 글자·작은 버튼이 없는지 잰다.
//
// 사용: 모의 모드로 프로그램을 띄운 뒤
//   node tests/e2e/screen_flow.js [주소] [화면 갈무리 폴더]
// 고장 스위치(FLOWRIG_SIM_WIRE_BREAK=PT1 등)를 켜고 띄웠으면 경보 화면 쪽을 대신 확인한다.
// E2E_PUMP=1 이면 대신 펌프 화면(pump_flow.js)을 확인한다. tools/run_e2e.sh --pump 가 이렇게 부른다.
// Node.js와 Playwright(chromium)가 필요하다. pytest에는 포함되지 않는다.
// 주의: 시험 기록을 만들고 지우며 설정을 잠깐 바꿨다가 되돌린다. 모의 모드의 빈 자료 폴더에서만 돌릴 것.
const { chromium } = require("playwright");

const base = process.argv[2] || "http://127.0.0.1:8080";
const shots = process.argv[3] || null;
const problems = [];
const check = (ok, what) => { if (!ok) problems.push(what); return ok; };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(method, path, body) {
  const r = await fetch(base + path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  return r.json();
}

// 화면 하나를 잰다. 값은 모두 실제 화면의 픽셀(800×480 기준)이다.
//   글자 13.5px 이상(설계 22px × 0.625), 누르는 곳 38px 이상(설계 64px × 0.625 = 40px)
async function audit(page, where) {
  const r = await page.evaluate(() => {
    const vw = window.innerWidth, vh = window.innerHeight;
    const seen = (e) => { const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0 && getComputedStyle(e).visibility !== "hidden"; };
    const top = document.querySelector("#overlay:not([hidden]) .layer:last-child") || document.querySelector("#app");
    const small = [], outside = [], fonts = new Set(), clipped = [];
    const name = (e) => `${e.tagName.toLowerCase()}.${String(e.className).split(" ")[0]} "${e.textContent.trim().slice(0, 14)}"`;
    for (const b of top.querySelectorAll("button")) {
      if (!seen(b)) continue;
      const box = b.getBoundingClientRect();
      if (box.width < 38 || box.height < 38) small.push(`${name(b)} ${Math.round(box.width)}x${Math.round(box.height)}`);
      if (box.left < -1 || box.top < -1 || box.right > vw + 1 || box.bottom > vh + 1) outside.push(name(b));
    }
    for (const e of top.querySelectorAll("*")) {
      if (e.closest(".u-wrap") || !seen(e)) continue;
      const style = getComputedStyle(e);
      const box = e.getBoundingClientRect();
      if ([...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) {
        const size = parseFloat(style.fontSize) * (box.width / (e.offsetWidth || box.width));
        if (size < 13.5) fonts.add(`${name(e)} ${size.toFixed(1)}px`);
        if (box.right > vw + 1 || box.bottom > vh + 1) outside.push(name(e));
      }
      // 잘린 내용: 말줄임(…)으로 일부러 줄인 것은 빼고, 넘치는데 가려지는 칸을 찾는다
      const hides = style.overflowX === "hidden" || style.overflowY === "hidden";
      if (hides && style.textOverflow !== "ellipsis" && !e.matches(".plot, #app, .bar, .seg")) {
        if (e.scrollWidth > e.clientWidth + 2) clipped.push(`가로 ${name(e)} ${e.scrollWidth}>${e.clientWidth}`);
        if (e.scrollHeight > e.clientHeight + 2) clipped.push(`세로 ${name(e)} ${e.scrollHeight}>${e.clientHeight}`);
      }
    }
    // 겹침: 같은 줄의 형제 버튼끼리 겹치면 안 된다
    const overlap = [];
    const btns = [...top.querySelectorAll("button")].filter(seen);
    for (const a of btns) for (const b of btns) {
      if (a === b || a.contains(b) || b.contains(a) || a.parentElement !== b.parentElement) continue;
      const x = a.getBoundingClientRect(), y = b.getBoundingClientRect();
      if (x.left < y.right - 1 && y.left < x.right - 1 && x.top < y.bottom - 1 && y.top < x.bottom - 1) overlap.push(`${name(a)} / ${name(b)}`);
    }
    const de = document.documentElement;
    return { scroll: de.scrollWidth > vw || de.scrollHeight > vh, small, outside: [...new Set(outside)], fonts: [...fonts], clipped, overlap: overlap.slice(0, 4),
      nulls: /\bnull\b|undefined|\[object|NaN/.test(top.innerText) ? top.innerText.match(/.{0,20}(\bnull\b|undefined|\[object|NaN).{0,20}/)[0] : "" };
  });
  check(!r.scroll, `${where}: 스크롤 발생`);
  check(r.small.length === 0, `${where}: 작은 터치 대상 ${r.small.join(", ")}`);
  check(r.outside.length === 0, `${where}: 화면 밖 ${r.outside.join(", ")}`);
  check(r.fonts.length === 0, `${where}: 작은 글자 ${r.fonts.join(", ")}`);
  check(r.clipped.length === 0, `${where}: 내용이 잘림 ${r.clipped.join(", ")}`);
  check(r.overlap.length === 0, `${where}: 버튼 겹침 ${r.overlap.join(", ")}`);
  check(!r.nulls, `${where}: 화면에 값 아닌 글자 「${r.nulls}」`);
  await shoot(page, where);
}
async function shoot(page, where) {
  if (shots) await page.screenshot({ path: `${shots}/${where.replace(/[^0-9A-Za-z가-힣]+/g, "_")}.png` });
}

async function open(browser, viewport, before) {
  const ctx = await browser.newContext({ viewport, hasTouch: true, acceptDownloads: true });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => problems.push("스크립트 오류: " + e.message));
  page.on("console", (m) => { if (m.type() === "error" && !page.expectErrors) problems.push("콘솔 오류: " + m.text()); });
  page.on("request", (r) => { if (!r.url().startsWith(base) && !r.url().startsWith("ws://") && !r.url().startsWith("data:")) problems.push("외부 요청: " + r.url()); });
  if (before) await before(page);
  await page.goto(base);
  page.tap1 = async (sel) => { await page.locator(sel).first().tap(); await page.waitForTimeout(250); };
  page.tapText = async (text, scope = "#app") => { await page.locator(scope).getByRole("button", { name: text, exact: true }).first().tap(); await page.waitForTimeout(250); };
  page.dialogText = () => page.evaluate(() => { const d = document.querySelector("#overlay .layer:last-child"); return d ? d.innerText : ""; });
  page.layers = () => page.evaluate(() => document.querySelectorAll("#overlay .layer").length);
  page.keys = async (keys) => { for (const k of keys) await page.locator(".kb-keys .key").getByText(k, { exact: true }).first().tap(); };
  page.pad = async (digits) => { for (const d of String(digits)) await page.locator(".numpad .key").getByText(d, { exact: true }).first().tap(); await page.locator(".numpad .key.ok").tap(); await page.waitForTimeout(250); };
  page.settings = async (section, tile) => {
    await page.tapText(section, ".smenu");
    if (tile) await page.locator(".tile", { hasText: tile }).first().tap();
    await page.waitForTimeout(900);
  };
  return { ctx, page };
}

// ---------- 모니터링 ----------
async function monitorFlow(page, faulty) {
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  await page.waitForSelector("#page-monitor .u-wrap canvas");
  await page.waitForTimeout(1500);
  await audit(page, "모니터링");
  const cards = await page.locator("#page-monitor .card").count();
  check(cards === 5, `모니터링 큰 카드가 5개가 아님: ${cards}`);
  // 그래프 종류를 여러 번 바꿔도 그래프(canvas)는 하나뿐이어야 한다 (이전 그래프를 치우는지)
  for (const kind of ["유량", "수온", "압력·차압", "유량"]) await page.tapText(kind, "#page-monitor");
  check((await page.locator("#page-monitor canvas").count()) === 1, "모니터링 그래프가 겹쳐 쌓임");
  await page.tapText("1시간", "#page-monitor");
  await page.tapText("10분", "#page-monitor");
  if (faulty) await page.tapText("수온", "#page-monitor"); // 고장 스위치를 켜면 유량 값이 없다
  // 그래프를 누르면 그때의 값이 큰 글씨로 나온다
  const plot = await page.locator("#page-monitor .plot").boundingBox();
  await page.touchscreen.tap(plot.x + plot.width * 0.9, plot.y + plot.height * 0.5);
  await page.waitForTimeout(300);
  const readout = page.locator("#page-monitor .readout");
  if (check(await readout.isVisible(), "그래프를 눌러도 값이 나오지 않음")) {
    const text = await readout.innerText();
    check(/\d\d:\d\d:\d\d/.test(text) && /(유량|필터 입구)\s+\d+\.\d/.test(text), `그래프 값 표시가 이상함: ${text}`);
    await audit(page, "모니터링 그래프 값 보기");
    await readout.tap();
    check(!(await readout.isVisible()), "그래프 값 표시가 닫히지 않음");
  }
  await page.tapText("압력·차압", "#page-monitor");
  // 시계는 장치의 시각이다
  const dev = (await api("GET", "/api/status")).ts.slice(11, 16);
  const clock = await page.locator("#clock").innerText();
  check(clock.startsWith(dev.slice(0, 4)), `위쪽 시계가 장치 시각이 아님: ${clock} / ${dev}`);
}

// ---------- 화면 키보드 ----------
async function keyboardFlow(page) {
  await page.tap1(".tab[data-page=test]");
  await audit(page, "시험 대기");
  check(await page.locator("#page-test .btn.big").isDisabled(), "시편명 없이 시험 시작 단추가 눌림");
  await page.tap1("#page-test .testform .field");
  await audit(page, "키보드 한글");
  // 모든 글자판을 돌며 넣을 수 있는 글자를 모은다: 와이파이 비밀번호에 쓰는 아스키 글자가 다 있어야 한다
  const have = new Set();
  const collect = async () => { for (const t of await page.locator(".kb-rows .key").allInnerTexts()) if (t.length === 1) have.add(t); };
  await page.tapText("영문", ".kb");
  await collect();
  await audit(page, "키보드 영문");
  await page.locator(".kb-keys .key.fn").nth(1).tap(); // ⇧
  await collect();
  await page.locator(".kb-keys .key.fn").nth(1).tap();
  await page.locator(".kb-keys .key.fn").nth(1).tap();
  await page.tapText("기호", ".kb");
  await collect();
  await audit(page, "키보드 기호");
  await page.locator(".kb-keys .key.fn").nth(1).tap(); // 기호 2쪽
  await collect();
  await page.tapText("글자", ".kb");
  const missing = [];
  for (let c = 0x21; c <= 0x7e; c++) if (!have.has(String.fromCharCode(c))) missing.push(String.fromCharCode(c));
  check(missing.length === 0, `키보드로 넣을 수 없는 글자: ${missing.join(" ")}`);
  // 영문·기호·한글을 섞어 넣는다
  await page.keys(["a", "b"]);
  await page.tapText("기호", ".kb");
  await page.keys(["#", "-"]);
  await page.tapText("글자", ".kb");
  await page.tapText("한글", ".kb");
  await page.keys(["ㅅ", "ㅣ", "ㅍ", "ㅕ", "ㄴ"]);
  const typed = await page.locator(".kb-text").innerText();
  check(typed.trim() === "ab#-시편", `키보드 입력이 다름: ${typed}`);
  // 「확인」 자리 바로 밑에는 「시험 시작」 단추가 있다. 확인을 누른 손길이 밑의 단추까지 누르면 안 된다(유령 클릭)
  await page.tapText("확인", ".kb");
  await page.waitForTimeout(600);
  check((await page.layers()) === 0, "키보드를 닫은 뒤 다른 창이 열림(유령 클릭)");
  check((await api("GET", "/api/status")).test === null, "키보드 확인만 눌렀는데 시험이 시작됨(유령 클릭)");
  check((await page.locator("#page-test .testform .field").first().innerText()) === "ab#-시편", "시편명이 칸에 들어가지 않음");
  // 다른 화면에 다녀와도, 새로 읽어도 쓰던 내용이 남는다
  await page.tap1(".tab[data-page=monitor]");
  await page.reload();
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  await page.tap1(".tab[data-page=test]");
  check((await page.locator("#page-test .testform .field").first().innerText()) === "ab#-시편", "새로 읽으면 쓰던 시편명이 사라짐");
  // 취소는 아무것도 바꾸지 않는다
  await page.tap1("#page-test .testform .field");
  await page.keys(["ㅋ"]);
  await page.tapText("취소", ".kb");
  check((await page.locator("#page-test .testform .field").first().innerText()) === "ab#-시편", "취소했는데 값이 바뀜");
}

// ---------- 시험 ----------
async function testFlow(page, faulty) {
  page.expectErrors = faulty; // 확인이 필요하다는 답(409)은 브라우저 콘솔에 오류로 찍힌다
  await page.tapText("시험 시작", "#page-test");
  await page.waitForTimeout(500);
  page.expectErrors = false;
  if (faulty) {
    // 센서에 문제가 있으면 무엇이 문제인지 보여 주고 한 번 더 묻는다
    const text = await page.dialogText();
    check(/그래도 시작|시작할까요/.test(text), `센서 이상인데 시작 전 확인을 묻지 않음: ${text.slice(0, 60)}`);
    await audit(page, "시험 시작 전 경고");
    await page.locator("#overlay .dialog .btns .btn").last().tap();
  }
  await page.waitForFunction(() => window.flowrig.state.live && window.flowrig.state.live.test, null, { timeout: 8000 }).catch(() => check(false, "시험이 시작되지 않음"));
  await page.waitForTimeout(2600);
  await audit(page, "시험 진행 중");
  check(/시험 중 00:00:0\d/.test(await page.locator("#test-pill").innerText()), "위쪽에 시험 중 표시가 없음");
  const big = await page.locator("#page-test .bigtime").innerText();
  check(/^00:00:0\d$/.test(big), `경과 시간이 이상함: ${big}`);
  await page.tap1(".tab[data-page=history]");
  await page.waitForTimeout(700);
  await audit(page, "기록 (진행 중인 시험)");
  check(await page.getByRole("button", { name: "지우기", exact: true }).isDisabled(), "진행 중인 시험을 지울 수 있음");
  await page.tap1("#test-pill"); // 위쪽 「시험 중」을 누르면 시험 화면으로 간다
  await page.tapText("시험 종료", "#page-test");
  await audit(page, "시험 종료 확인");
  await page.tapText("계속 진행", "#overlay");
  check((await api("GET", "/api/status")).test !== null, "「계속 진행」을 눌렀는데 시험이 끝남");
  await page.tapText("시험 종료", "#page-test");
  await page.locator("#overlay .dialog .btn.danger").tap();
  await page.waitForFunction(() => window.flowrig.state.live && !window.flowrig.state.live.test, null, { timeout: 8000 }).catch(() => check(false, "시험이 종료되지 않음"));
  await page.waitForTimeout(500);
  await audit(page, "시험 요약");
  check((await page.locator("#page-test .sumtable tbody tr").count()) >= 6, "종료 요약 표가 없음");
  await page.tapText("기록에서 보기", "#page-test");
  await page.waitForTimeout(900);
}

// ---------- 기록 ----------
async function historyFlow(page, faulty) {
  await audit(page, "기록 그래프");
  check((await page.locator("#page-history .hrow").count()) >= 1, "기록 목록이 비어 있음");
  check(/ab#-시편/.test(await page.locator("#page-history .hhead").innerText()), "기록 제목에 시편명이 없음");
  for (const kind of ["유량", "수온", "압력·차압"]) await page.tapText(kind, "#page-history");
  await page.tapText("요약", "#page-history");
  await page.tapText("그래프", "#page-history");
  check((await page.locator("#page-history canvas").count()) === 1, "기록 그래프가 겹쳐 쌓임");
  const plot = await page.locator("#page-history .plot").boundingBox();
  await page.touchscreen.tap(plot.x + plot.width * 0.4, plot.y + plot.height * 0.5);
  await page.waitForTimeout(300);
  check(/경과 00:00:0\d/.test(await page.locator("#page-history .readout").innerText().catch(() => "")), "기록 그래프를 눌러도 경과 시간과 값이 나오지 않음");
  await page.tapText("요약", "#page-history");
  await audit(page, "기록 요약");
  await page.locator("#page-history .hhead .seg button").nth(2).tap();
  await page.waitForTimeout(300);
  await audit(page, "기록 경보");
  if (faulty) {
    const text = await page.locator("#page-history .hbody").innerText();
    check(/시험 시작 전부터/.test(text), "시험 전부터 있던 경보가 시험 기록에 보이지 않음");
  }
  // 이름 고치기
  await page.tapText("이름 고치기", "#page-history");
  await page.keys(["1"]);
  await page.tapText("확인", ".kb");
  await page.waitForTimeout(500);
  check(/ab#-시편1/.test(await page.locator("#page-history .hhead").innerText()), "이름 고치기가 반영되지 않음");
  // 내보내기: 본체 화면에서는 브라우저 내려받기를 쓰지 않는다. USB가 없으면 장치 안에 보관한다
  let downloaded = false;
  page.once("download", () => { downloaded = true; });
  await page.tapText("내보내기", "#page-history");
  await page.waitForTimeout(900);
  const text = await page.dialogText();
  check(/장치 안에 보관/.test(text), `USB 없이 내보냈을 때 안내가 다름: ${text.slice(0, 50)}`);
  await audit(page, "내보내기 안내");
  await page.tapText("나중에", "#overlay");
  check(!downloaded, "본체 화면에서 브라우저 내려받기가 일어남");
  check((await api("GET", "/api/export/pending")).items.length >= 2, "보관한 내보내기 파일이 없음");
  // 모두 내보내기
  await page.tapText("모두 내보내기", "#page-history");
  await audit(page, "모두 내보내기");
  await page.tapText("최근 7일", "#overlay");
  await page.waitForFunction(() => /내보냈습니다|보관했습니다|저장했습니다/.test((document.querySelector("#overlay .layer:last-child") || {}).innerText || ""), null, { timeout: 15000 }).catch(() => check(false, "모두 내보내기가 끝나지 않음"));
  await audit(page, "모두 내보내기 결과");
  await page.locator("#overlay .dialog .btns .btn").first().tap();
  await page.waitForTimeout(300);
  check((await page.layers()) === 0, "모두 내보내기 창이 닫히지 않음");
  // 검색
  await page.tap1("#page-history .hsearch .field");
  await page.keys(["ㅎ"]);
  await page.tapText("확인", ".kb");
  await page.waitForTimeout(600);
  check((await page.locator("#page-history .hrow").count()) === 0, "검색해도 목록이 줄지 않음");
  await audit(page, "기록 검색 결과 없음");
  await page.tap1("#page-history .hsearch .field");
  await page.tapText("모두 지움", ".kb");
  await page.tapText("확인", ".kb");
  await page.waitForTimeout(600);
  await page.tap1("#page-history .hrow");
  await page.waitForTimeout(500);
}

async function deleteFlow(page) {
  await page.tap1(".tab[data-page=history]");
  await page.waitForTimeout(600);
  const before = await page.locator("#page-history .hrow").count();
  await page.tap1("#page-history .hrow");
  await page.tapText("지우기", "#page-history");
  await audit(page, "시험 지우기 확인");
  await page.tapText("지우지 않음", "#overlay");
  check((await page.locator("#page-history .hrow").count()) === before, "지우지 않음을 눌렀는데 지워짐");
  await page.tapText("지우기", "#page-history");
  await page.locator("#overlay .dialog .btn.danger").tap();
  await page.waitForTimeout(900);
  check((await page.locator("#page-history .hrow").count()) === before - 1, "시험이 지워지지 않음");
  await audit(page, "기록 지운 뒤");
}

// ---------- 경보 ----------
async function alarmFlow(page, faulty) {
  await page.tap1(".tab[data-page=monitor]");
  if (faulty) {
    check(await page.locator("#band").isVisible(), "경보가 있는데 붉은 띠가 없음");
    check(/조치 보기/.test(await page.locator("#band").innerText()), "경보 띠에 「조치 보기」가 없음");
    check(/경보 \d+건/.test(await page.locator("#status-pill").innerText()), "위쪽 상태에 경보 건수가 없음");
    const states = (await page.locator("#page-monitor .state").allInnerTexts()).filter((t) => t.trim());
    check(states.length > 0, "값이 「--」인 까닭이 카드에 없음");
    await audit(page, "모니터링 (경보 중)");
    await page.tap1("#band");
    const text = await page.dialogText();
    check(/확인하세요|보세요|하세요/.test(text), `경보 창에 조치 안내가 없음: ${text.slice(0, 80)}`);
  } else {
    check(!(await page.locator("#band").isVisible()), "경보가 없는데 띠가 보임");
    check((await page.locator("#status-pill").innerText()).trim() === "측정 정상", "위쪽 상태가 「측정 정상」이 아님");
    await page.tap1("#status-pill");
  }
  await audit(page, "경보 창 (지금 경보)");
  await page.locator("#overlay .window .seg button").nth(1).tap();
  await page.waitForTimeout(500);
  await audit(page, "경보 창 (지난 경보)");
  await page.tapText("닫기", "#overlay");
  check((await page.layers()) === 0, "경보 창이 닫히지 않음");
}

// ---------- 설정 ----------
const SECTIONS = [
  ["경보 기준", null], ["화면", null], ["연결", "와이파이·랜선"], ["연결", "인터넷 저장"], ["연결", "다른 기기에서 보기"], ["날짜·시각", null],
  ["시스템", "장치 정보"], ["시스템", "끄기·다시 시작"], ["시스템", "백업·내보내기"], ["시스템", "프로그램 업데이트"], ["시스템", "설정 잠금"], ["시스템", "도움말"],
  ["설치·점검", "처음 설정"], ["설치·점검", "센서"], ["설치·점검", "영점 맞춤"], ["설치·점검", "수온 센서 지정"], ["설치·점검", "통신 점검"], ["설치·점검", "전류 보정"], ["설치·점검", "고장 판정 기준"],
];
async function settingsTour(page) {
  await page.tap1(".tab[data-page=settings]");
  check((await page.locator(".smenu button").count()) <= 7, "설정 첫 화면의 항목이 7개를 넘음");
  for (const group of ["연결", "시스템", "설치·점검"]) {
    await page.settings(group, null);
    await audit(page, `설정 ${group}`);
    // 설치·점검에는 「펌프 연결」이 더 있다
    check((await page.locator(".tile").count()) <= (group === "설치·점검" ? 8 : 7), `설정 ${group}의 항목이 너무 많음`);
  }
  for (const [section, tile] of SECTIONS) {
    await page.settings(section, tile);
    await audit(page, `설정 ${section}${tile ? " " + tile : ""}`);
    check(!/불러오지 못했습니다/.test(await page.locator(".spane").innerText()), `설정 ${tile || section} 화면을 불러오지 못함`);
  }
  // 센서 빼기와 다시 추가하기
  await page.settings("설치·점검", "센서");
  await page.waitForSelector(".mod.add");
  const count0 = await page.locator(".sensors .mod").count();
  await page.locator(".sensors .mod", { hasText: "수온 (저수조)" }).click();
  await audit(page, "센서 고치기");
  await page.tapText("이 센서 빼기", ".picker");
  await page.locator("#overlay .btn.danger, #overlay .btn", { hasText: /^빼기$/ }).tap();
  await page.waitForFunction((n) => document.querySelectorAll(".sensors .mod").length === n - 1, count0);
  await page.locator(".mod.add").click();
  await audit(page, "추가할 센서 고르기");
  await page.tapText("수온 (저수조)", ".picker");
  await page.waitForFunction(() => /모듈 없이/.test(document.querySelector(".picker").innerText));
  await audit(page, "추가할 모듈 고르기");
  await page.locator(".picker .opt", { hasText: "모듈 없이" }).tap();
  await page.waitForFunction(() => /수온 센서 지정/.test(document.querySelector(".spane").innerText));
  await page.settings("설치·점검", "센서");
  await page.waitForFunction((n) => document.querySelectorAll(".sensors .mod").length === n, count0);
  // 20 mA 쪽이 더 크지 않으면 저장하지 않고 다시 묻는다(넣던 것을 잃지 않는다)
  await page.locator(".sensors .mod").first().tap();
  await page.tapText("범위 고치기", ".picker");
  await page.pad(5);
  await page.pad(5);
  check(/20 mA일 때의 값이 더 커야/.test(await page.dialogText()), "거꾸로 된 범위를 다시 묻지 않음");
  await audit(page, "거꾸로 된 범위");
  await page.tapText("확인", "#overlay .dialog");
  await page.locator(".numpad .key", { hasText: "취소" }).tap();
  // 다른 센서가 쓰는 번호로는 유량계 수온을 고를 수 없다고 바로 알린다
  const taken = await api("POST", "/api/modules/assign", { unit_id: 4, extra: { name: "수위", unit: "cm", min: 0, max: 100 } });
  check(!!taken, "직접 입력한 센서를 더하지 못함");
  await page.settings("설치·점검", "수온 센서 지정");
  await page.locator(".spane .seg button", { hasText: "유량계" }).tap();
  check(/수위 센서가 쓰고 있습니다/.test(await page.locator("#toast").innerText()), "쓰는 번호라고 알리지 않음");
  await page.locator("#toast").tap();
  await api("POST", "/api/modules/remove", { unit_id: 4 });
  // 타이머가 쌓이지 않는지: 칸을 여러 번 드나든 뒤 통신 점검 요청이 1초에 한 번꼴인지 센다
  for (let i = 0; i < 4; i++) { await page.settings("설치·점검", "통신 점검"); await page.settings("경보 기준", null); }
  await page.settings("설치·점검", "통신 점검");
  check((await page.locator(".mod").count()) === 10, "모듈 1~10번이 다 보이지 않음");
  await audit(page, "설정 통신 점검 모듈 1~10번");
  await page.locator(".mod").nth(4).click();
  await page.waitForSelector(".picker .opt");
  await audit(page, "모듈의 센서 고르기");
  await page.tapText("취소", ".picker");
  await page.tapText("자세한 값", ".spane");
  await page.waitForTimeout(1500);
  await audit(page, "설정 통신 점검 자세한 값");
  await page.tapText("문제 진단", ".spane");
  await page.waitForFunction(() => document.querySelectorAll(".finding").length > 0, null, { timeout: 20000 });
  await audit(page, "설정 통신 점검 모듈 찾기");
  check(/번/.test(await page.locator(".finder table").innerText()), "모듈 찾기 표가 비어 있음");
  await page.tapText("자세한 값", ".spane");
  let calls = 0;
  const count = (r) => { if (r.url().endsWith("/api/diagnostics")) calls++; };
  page.on("request", count);
  await page.waitForTimeout(3100);
  page.off("request", count);
  check(calls <= 4, `통신 점검 요청이 겹쳐 나감: 3초에 ${calls}번`);
  await page.settings("경보 기준", null);
  calls = 0;
  page.on("request", count);
  await page.waitForTimeout(1500);
  page.off("request", count);
  check(calls === 0, "칸을 떠났는데 통신 점검 요청이 계속 나감");
}

async function settingsDraftFlow(page) {
  const before = await api("GET", "/api/config");
  await page.settings("경보 기준", null);
  check(await page.getByRole("button", { name: "저장", exact: true }).isDisabled(), "바꾼 것이 없는데 저장 단추가 켜져 있음");
  // 고치고 저장하지 않은 채 다른 칸으로 가면 묻는다
  await page.tap1(".spane .numfield");
  await audit(page, "숫자판");
  await page.pad(41);
  check((await page.locator(".spane .numfield").first().innerText()) === "41", "숫자판 값이 칸에 들어가지 않음");
  check(await page.locator(".spane .numfield.changed").count() === 1, "바꾼 칸이 표시되지 않음");
  await page.tapText("화면", ".smenu");
  let text = await page.dialogText();
  check(/저장되지 않았습니다/.test(text), "저장하지 않고 떠날 때 묻지 않음");
  await audit(page, "저장하지 않고 떠날 때");
  await page.tapText("계속 고치기", "#overlay");
  check((await page.locator(".spane .numfield").first().innerText()) === "41", "「계속 고치기」인데 고치던 값이 사라짐");
  await page.tap1(".tab[data-page=monitor]"); // 위쪽 탭으로 떠나려 해도 묻는다
  check(/저장되지 않았습니다/.test(await page.dialogText()), "탭으로 떠날 때 묻지 않음");
  await page.tapText("버리기", "#overlay");
  check((await api("GET", "/api/config")).alarms.temp_high_c === before.alarms.temp_high_c, "버렸는데 저장됨");
  // 화면 칸에서 단위를 바꾸고 저장: 경보 기준은 건드리지 않는다
  await page.tap1(".tab[data-page=settings]");
  await page.settings("화면", null);
  await page.tapText("bar", ".spane");
  await page.tapText("저장", ".spane");
  await audit(page, "저장 확인");
  check(/kgf\/cm² → bar/.test(await page.dialogText()), "저장 확인 창에 바뀌는 내용이 없음");
  await page.tapText("저장", "#overlay");
  await page.waitForTimeout(900);
  let now = await api("GET", "/api/config");
  check(now.display.pressure_unit === "bar", "압력 표시 단위가 저장되지 않음");
  check(JSON.stringify(now.alarms) === JSON.stringify(before.alarms), "화면 칸의 저장이 경보 기준을 바꿈");
  await page.tap1(".tab[data-page=monitor]");
  await page.waitForTimeout(1300);
  check(/bar/.test(await page.locator("#page-monitor .card .unit").first().innerText()), "모니터링 단위가 bar로 바뀌지 않음");
  await audit(page, "모니터링 (bar)");
  // 경보 기준은 표시 단위로 보인다 (1 kgf/cm² = 0.9807 bar)
  await page.tap1(".tab[data-page=settings]");
  await page.settings("경보 기준", null);
  check(/bar/.test(await page.locator(".spane").innerText()), "경보 기준이 표시 단위로 보이지 않음");
  // kPa에서도 넘치지 않는지
  await page.settings("화면", null);
  await page.tapText("kPa", ".spane");
  await page.tapText("저장", ".spane");
  await page.tapText("저장", "#overlay");
  await page.waitForTimeout(900);
  await page.tap1(".tab[data-page=monitor]");
  await page.waitForTimeout(1300);
  await audit(page, "모니터링 (kPa)");
  await page.tap1(".tab[data-page=history]");
  await page.waitForTimeout(700);
  await page.tapText("요약", "#page-history");
  await audit(page, "기록 요약 (kPa)");
  await api("PUT", "/api/config", before);
  await page.waitForTimeout(1300);
}

async function wizardFlow(page) {
  await page.tap1(".tab[data-page=settings]");
  await page.settings("설치·점검", "처음 설정");
  await page.locator(".spane .pbody .btn.primary").tap();
  await page.waitForTimeout(900);
  const names = ["시계", "센서 연결", "센서 범위", "수온 센서", "영점", "완료"];
  for (let i = 0; i < names.length; i++) {
    check((await page.locator(".wsteps .on").innerText()).includes(names[i]), `처음 설정 ${i + 1}단계가 「${names[i]}」가 아님`);
    await page.waitForTimeout(1200);
    await audit(page, `처음 설정 ${i + 1} ${names[i]}`);
    if (i < names.length - 1) await page.tapText("다음 ›", "#overlay");
  }
  await page.tapText("완료", "#overlay");
  await page.waitForTimeout(600);
  check((await page.layers()) === 0, "처음 설정 창이 닫히지 않음");
  check((await api("GET", "/api/status")).setup_done === true, "처음 설정을 마쳤는데 기록되지 않음");
  await api("POST", "/api/system/setup", { done: false });
}

async function lockFlow(page) {
  await page.settings("시스템", "설정 잠금");
  await page.tapText("잠금 번호 정하기", ".spane");
  await audit(page, "잠금 번호 넣기");
  check(!/1/.test(await page.locator(".numpad .kb-text").innerText()), "잠금 번호 칸이 비어 있지 않음");
  await page.pad(2580);
  await page.pad(2580);
  await page.waitForTimeout(900);
  check((await api("GET", "/api/system/lock")).enabled === true, "설정 잠금이 켜지지 않음");
  await audit(page, "설정 잠금 켜짐");
  // 잠근 뒤에는 설정을 저장할 때 번호를 묻는다. 틀리면 다시 묻고, 맞으면 저장된다
  await page.settings("경보 기준", null);
  await page.tap1(".spane .numfield");
  await page.pad(42);
  page.expectErrors = true; // 잠김(423)과 틀린 번호(403)는 브라우저 콘솔에 오류로 찍힌다
  await page.tapText("저장", ".spane");
  await page.tapText("저장", "#overlay");
  await page.waitForTimeout(600);
  check(/잠금 번호/.test(await page.dialogText()), "잠겨 있는데 번호를 묻지 않음");
  await page.pad(1111);
  await page.waitForTimeout(600);
  check(/잠금 번호/.test(await page.dialogText()), "틀린 번호 뒤에 다시 묻지 않음");
  await page.pad(2580);
  await page.waitForTimeout(1200);
  page.expectErrors = false;
  check((await api("GET", "/api/config")).alarms.temp_high_c === 42, "번호를 넣었는데 저장되지 않음");
  // 되돌리고 잠금을 끈다 (5분 동안은 다시 묻지 않는다)
  await page.tap1(".spane .numfield");
  await page.pad(40);
  await page.tapText("저장", ".spane");
  await page.tapText("저장", "#overlay");
  await page.waitForTimeout(900);
  check((await api("GET", "/api/config")).alarms.temp_high_c === 40, "잠금이 열린 동안 저장되지 않음");
  await page.settings("시스템", "설정 잠금");
  await page.tapText("잠금 끄기", ".spane");
  await page.locator("#overlay .dialog .btn.danger").tap();
  await page.waitForTimeout(900);
  check((await api("GET", "/api/system/lock")).enabled === false, "설정 잠금이 꺼지지 않음");
}

async function miscSettingsFlow(page) {
  // 모의 모드에서는 장치를 끌 수 없다는 안내가 나와야 한다 (실제 장치에서는 꺼진다)
  await page.settings("시스템", "끄기·다시 시작");
  await page.tapText("장치 끄기", ".spane");
  await audit(page, "장치 끄기 확인");
  page.expectErrors = true;
  await page.locator("#overlay .dialog .btn.danger").tap();
  await page.waitForTimeout(700);
  check(/끌 수 없습니다/.test(await page.locator("#toast").innerText()), "모의 모드의 끄기 안내가 없음");
  await audit(page, "오류 안내");
  await page.locator("#toast").tap();
  check(!(await page.locator("#toast").isVisible()), "오류 안내가 눌러도 닫히지 않음");
  // USB 없이 백업
  await page.settings("시스템", "백업·내보내기");
  await page.tapText("모두 백업", ".spane");
  await page.waitForTimeout(700);
  check(/USB/.test(await page.locator("#toast").innerText()), "USB 없이 백업했을 때 안내가 없음");
  await page.locator("#toast").tap();
  page.expectErrors = false;
  // 보관한 내보내기 파일 지우기
  await page.tapText("지우기", ".spane");
  await page.locator("#overlay .dialog .btn.danger").tap();
  await page.waitForTimeout(900);
  check((await api("GET", "/api/export/pending")).items.length === 0, "보관한 파일이 지워지지 않음");
  // 도움말
  await page.settings("시스템", "도움말");
  for (let i = 0; i < 6; i++) {
    await page.locator(".tile").nth(i).tap();
    await page.waitForTimeout(250);
    await audit(page, `도움말 ${i + 1}`);
    await page.tapText("닫기", "#overlay");
  }
  await page.settings("시스템", "장치 정보");
  await page.tapText("바뀐 내역 보기", ".spane");
  await page.waitForTimeout(500);
  await audit(page, "바뀐 내역");
  await page.tapText("닫기", "#overlay");
  // 영점 맞춤: 물이 흐르는 중에는 한 번 더 묻는다
  await page.settings("설치·점검", "영점 맞춤");
  page.expectErrors = true;
  await page.tapText("영점 맞춤", ".phead");
  await page.tapText("영점 맞춤", "#overlay");
  await page.waitForTimeout(700);
  const text = await page.dialogText();
  check(/그래도 진행/.test(text), `물이 흐르는데 영점 맞춤을 다시 묻지 않음: ${text.slice(0, 60)}`);
  await audit(page, "영점 맞춤 경고");
  await page.tapText("취소", "#overlay");
  page.expectErrors = false;
  // 전류 보정: 4 mA 근처가 아닌 값은 잡지 않는다
  await page.settings("설치·점검", "전류 보정");
  await page.tapText("4 mA 잡기", ".spane");
  await page.waitForTimeout(600);
  check(/근처의 값이 아닙니다/.test(await page.dialogText()), "엉뚱한 전류를 4 mA로 잡음");
  await audit(page, "전류 보정 경고");
  await page.locator("#overlay .dialog .btns .btn").last().tap();
}

// ---------- 연결 끊김 ----------
async function disconnectFlow(browser) {
  // 실시간 연결을 이 시험이 쥐고 있다가 끊는다(프로그램이 멈추거나 다시 시작하는 상황)
  let down = false;
  const sockets = [];
  const { ctx, page } = await open(browser, { width: 800, height: 480 }, async (p) => {
    await p.routeWebSocket(/\/ws\/live/, (ws) => { if (down) { ws.close(); return; } ws.connectToServer(); sockets.push(ws); });
    await p.route("**/api/**", (r) => (down ? r.abort() : r.continue()));
  });
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  await page.waitForTimeout(1200);
  page.expectErrors = true;
  down = true;
  for (const ws of sockets) await ws.close();
  // 새 값이 오지 않으면 화면은 값을 지우고, 10초가 넘으면 안내로 덮는다
  await page.waitForTimeout(1500);
  check((await page.locator("#page-monitor .card .value").nth(1).innerText()).trim() === "--", "연결이 끊겼는데 옛 값이 그대로 보임");
  check(/끊김|오지 않음/.test(await page.locator("#status-pill").innerText()), "위쪽 상태가 연결 끊김이 아님");
  check(!(await page.locator("#down").isVisible()), "잠깐 끊긴 것인데 바로 화면을 덮음");
  await page.waitForTimeout(10500);
  if (check(await page.locator("#down").isVisible(), "10초 넘게 끊겼는데 안내가 없음")) {
    const text = await page.locator("#down").innerText();
    check(/저절로 다시 연결/.test(text) && !/껐다 켜/.test(text), `연결 끊김 안내 문구가 다름: ${text.slice(0, 60)}`);
    if (shots) await page.screenshot({ path: `${shots}/연결_끊김.png` });
  }
  // 다시 이어지면 안내가 저절로 사라지고 값이 돌아온다
  down = false;
  await page.waitForFunction(() => document.querySelector("#down").hidden && document.querySelectorAll("#page-monitor .card .value")[1].textContent.trim() !== "--", null, { timeout: 8000 })
    .catch(() => check(false, "다시 연결됐는데 화면이 돌아오지 않음"));
  await ctx.close();
}

// ---------- 세로로 든 휴대폰 ----------
async function portraitFlow(browser) {
  const { ctx, page } = await open(browser, { width: 390, height: 800 });
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  await page.waitForTimeout(1500);
  check(await page.locator("#portrait .ptiles").isVisible(), "세로 화면용 간단 보기가 나오지 않음");
  const value = (await page.locator("#portrait .pvalue").allInnerTexts()).join(" ");
  check(/\d\.\d/.test(value), `세로 화면에 값이 없음: ${value}`);
  const size = await page.locator("#portrait .pvalue").first().evaluate((e) => parseFloat(getComputedStyle(e).fontSize));
  check(size >= 36, `세로 화면의 숫자가 작음: ${size}px`);
  if (shots) await page.screenshot({ path: `${shots}/세로_간단.png` });
  await page.locator("#portrait .pbtn").tap();
  await page.waitForTimeout(400);
  check(await page.locator("#app #tabs").isVisible(), "세로 화면에서 원래 화면으로 바꿀 수 없음");
  if (shots) await page.screenshot({ path: `${shots}/세로_원래.png` });
  await ctx.close();
}

// ---------- 1280×720 (PC나 다른 화면) ----------
async function wideFlow(browser) {
  const { ctx, page } = await open(browser, { width: 1280, height: 720 });
  await page.waitForFunction(() => window.flowrig && window.flowrig.state.live);
  await page.waitForTimeout(1500);
  const wide = async (where) => {
    const r = await page.evaluate(() => {
      const out = [];
      for (const e of document.querySelectorAll("#app .panel, #app .card, #app button")) {
        const b = e.getBoundingClientRect();
        if (b.width && (b.right > 1281 || b.bottom > 721)) out.push(String(e.className).split(" ")[0] + " " + e.textContent.trim().slice(0, 10));
        const s = getComputedStyle(e);
        if (b.width && s.overflowY === "hidden" && e.scrollHeight > e.clientHeight + 2 && e.matches(".panel, .card")) out.push("잘림 " + String(e.className) + " " + e.scrollHeight + ">" + e.clientHeight);
      }
      return out;
    });
    check(r.length === 0, `1280×720 ${where}: ${r.join(", ")}`);
    if (shots) await page.screenshot({ path: `${shots}/wide_${where}.png` });
  };
  await wide("모니터링");
  await page.tap1(".tab[data-page=test]");
  await wide("시험");
  await page.tap1(".tab[data-page=history]");
  await page.waitForTimeout(600);
  await wide("기록");
  await page.tap1(".tab[data-page=settings]");
  for (const [section, tile] of SECTIONS) {
    await page.settings(section, tile);
    await wide(`설정_${tile || section}`);
  }
  await ctx.close();
}

(async () => {
  const browser = await chromium.launch();
  const status = await api("GET", "/api/status");
  if (status.mode !== "sim") { console.log("모의 모드에서만 돌릴 수 있습니다."); process.exit(2); }
  if ((await api("GET", "/api/system/lock")).enabled) { console.log("설정 잠금이 켜져 있습니다. 설정 파일을 새로 만들어(또는 tools/reset_pin.py) 다시 띄운 뒤 돌리세요."); process.exit(2); }
  if (status.test) await api("POST", `/api/tests/${status.test.id}/stop`);
  const faulty = status.alarms.length > 0;
  console.log(faulty ? `고장 스위치가 켜진 상태(경보 ${status.alarms.length}건)로 확인합니다.` : "정상 상태로 확인합니다.");
  const { ctx, page } = await open(browser, { width: 800, height: 480 });
  const steps = process.env.E2E_PUMP ? require("./pump_flow.js")({ shoot, base, api, audit, open, check, sleep, page, browser, tour: () => settingsTour(page) }) : [
    ["모니터링", () => monitorFlow(page, faulty)],
    ["경보", () => alarmFlow(page, faulty)],
    ["키보드", () => keyboardFlow(page)],
    ["시험", () => testFlow(page, faulty)],
    ["기록", () => historyFlow(page, faulty)],
    ["설정 둘러보기", () => settingsTour(page)],
    ["설정 저장", () => settingsDraftFlow(page)],
    ["처음 설정", () => wizardFlow(page)],
    ["설정 잠금", () => lockFlow(page)],
    ["그 밖의 설정", () => (faulty ? null : miscSettingsFlow(page))],
    ["지우기", () => deleteFlow(page)],
    ["1280×720", () => wideFlow(browser)],
    ["세로 화면", () => portraitFlow(browser)],
    ["연결 끊김", () => disconnectFlow(browser)],
  ];
  const only = process.env.ONLY ? process.env.ONLY.split(",") : null; // 일부만 돌릴 때: ONLY=키보드,시험
  const unknown = (only || []).filter((name) => !steps.some(([n]) => n === name));
  if (unknown.length) { console.log(`ONLY에 없는 점검 이름: ${unknown.join(", ")}`); process.exit(1); } // 아무것도 안 돌리고 통과하지 않게
  for (const [name, run] of steps) {
    if (only && !only.includes(name)) continue;
    const before = problems.length;
    try { await run(); } catch (e) {
      problems.push(`${name}: 진행 중 멈춤 — ${String(e.message).split("\n").slice(0, 2).join(" ")} @ ${(String(e.stack).match(/(screen|pump)_flow\.js:\d+/g) || []).slice(0, 2).join(" < ")}`);
      if (shots) await page.screenshot({ path: `${shots}/멈춤_${name}.png` }).catch(() => {});
      // 다음 단계가 이어질 수 있게 열린 창을 닫고 처음 화면으로 돌아간다
      await page.reload().catch(() => {});
      await page.waitForTimeout(1500);
    }
    console.log(`${problems.length === before ? "통과" : "실패"}  ${name}`);
  }
  await ctx.close();
  await browser.close();
  if (problems.length) {
    console.log(`\n문제 ${problems.length}건:`);
    for (const p of problems) console.log(" - " + p);
    process.exit(1);
  }
  console.log("\n화면 흐름 확인 통과");
})();
