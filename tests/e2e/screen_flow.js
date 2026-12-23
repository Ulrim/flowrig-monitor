// 화면만으로 시험 시작 → 기록 → 조회 → CSV까지 되는지 실제 브라우저로 확인한다 (4단계 완료 기준).
// 사용: 모의 모드로 프로그램을 띄운 뒤  node tests/e2e/screen_flow.js [주소] [화면 갈무리 폴더]
// Node.js와 Playwright(chromium)가 필요하다. pytest에는 포함되지 않는다.
const { chromium } = require("playwright");

const base = process.argv[2] || "http://127.0.0.1:8080";
const shots = process.argv[3] || null;
const scale = Number(process.env.SHOT_SCALE || 1);

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 }, hasTouch: true, deviceScaleFactor: scale, acceptDownloads: true });
  const page = await ctx.newPage();
  const problems = [];
  page.on("pageerror", (e) => problems.push("스크립트 오류: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") problems.push("콘솔 오류: " + m.text()); });
  page.on("requestfailed", (r) => problems.push("요청 실패: " + r.url()));
  page.on("request", (r) => { if (!r.url().startsWith(base) && !r.url().startsWith("ws://")) problems.push("외부 요청: " + r.url()); });

  const shot = async (name) => { if (shots) await page.screenshot({ path: `${shots}/${name}.png` }); };
  const tap = (sel) => page.locator(sel).first().tap();
  const tapText = (text, scope = "body") => page.locator(scope).getByText(text, { exact: true }).first().tap();
  const check = (ok, what) => { if (!ok) problems.push(what); };
  // 화면 키보드로 글쇠를 하나씩 누른다
  const typeKeys = async (keys) => { for (const k of keys) await page.locator(".kb-keys .key").getByText(k, { exact: true }).first().tap(); };
  // 스크롤이 생기지 않고, 보이는 버튼이 모두 56×56 이상인지 본다
  const audit = async (where) => {
    const r = await page.evaluate(() => {
      const small = [];
      for (const b of document.querySelectorAll("button")) {
        const box = b.getBoundingClientRect();
        if (box.width === 0 || box.height === 0) continue;
        if (box.width < 56 || box.height < 56) small.push(`${b.textContent.trim().slice(0, 12)} ${Math.round(box.width)}x${Math.round(box.height)}`);
        if (box.right > 1281 || box.bottom > 721) small.push(`화면 밖: ${b.textContent.trim().slice(0, 12)}`);
      }
      const clipped = [];
      for (const p of document.querySelectorAll(".page.active .panel")) {
        if (p.scrollHeight > p.clientHeight + 2) clipped.push(`${p.className} ${p.scrollHeight}>${p.clientHeight}`);
        // 가로로 잘리거나 화면 밖으로 나간 칸 (긴 단위가 카드를 밀어내는 경우)
        if (p.getBoundingClientRect().right > 1281 || p.scrollWidth > p.clientWidth + 2) clipped.push(`가로 넘침: ${p.className} ${p.textContent.trim().slice(0, 12)}`);
      }
      const fonts = new Set();
      for (const e of document.querySelectorAll("body *")) {
        if (e.closest(".u-wrap") || !e.offsetParent) continue;
        if ([...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) {
          const size = parseFloat(getComputedStyle(e).fontSize);
          if (size < 16) fonts.add(`${e.tagName}.${e.className} ${size}px`);
        }
      }
      return { scroll: [document.documentElement.scrollWidth, document.documentElement.scrollHeight], small, clipped, fonts: [...fonts] };
    });
    check(r.scroll[0] <= 1280 && r.scroll[1] <= 720, `${where}: 스크롤 발생 ${r.scroll}`);
    check(r.small.length === 0, `${where}: 작은 터치 대상 ${r.small.join(", ")}`);
    check(r.clipped.length === 0, `${where}: 내용이 넘침 ${r.clipped.join(", ")}`);
    check(r.fonts.length === 0, `${where}: 작은 글자 ${r.fonts.join(", ")}`);
  };

  await page.goto(base);
  await page.waitForFunction(() => document.querySelector("#page-monitor .value .num").textContent !== "--");
  await page.waitForSelector("#page-monitor .u-wrap canvas");
  await page.waitForTimeout(2500);
  check((await page.locator("#comm-text").textContent()) === "통신 정상", "통신 상태가 정상이 아님");
  await audit("모니터링");
  await shot("01_모니터링");
  await tapText("유량", "#page-monitor .graphhead");
  await tapText("1시간", "#page-monitor .graphhead");
  await page.waitForTimeout(400);
  await audit("모니터링(유량)");
  await shot("02_모니터링_유량_1시간");
  await tapText("수온", "#page-monitor .graphhead");
  await tapText("압력·차압", "#page-monitor .graphhead");
  await tapText("10분", "#page-monitor .graphhead");

  // 시험 시작
  await tap('.tab[data-page="test"]');
  await audit("시험(대기)");
  check(await page.locator("#page-test .btn.primary").isDisabled(), "시편명 없이 시작 버튼이 눌림");
  await page.locator("#page-test .field").nth(0).tap();
  await typeKeys([..."ㅍㅣㄹㅌㅓ"]);
  await typeKeys(["한/영", "⇧", "A", "-", "1"]);
  await audit("화면 키보드");
  await shot("03_화면_키보드");
  await typeKeys(["확인"]);
  check((await page.locator("#page-test .field").nth(0).textContent()) === "필터A-1", "키보드 입력 결과가 다름: " + (await page.locator("#page-test .field").nth(0).textContent()));
  await page.locator("#page-test .field").nth(1).tap();
  await typeKeys([..."ㅇㅠㄹㅑㅇ", "띄우기", "8", "띄우기", "한/영", "⇧", "L"]);
  await typeKeys(["확인"]);
  await shot("04_시험_입력");
  await tapText("시험 시작");
  await page.waitForSelector("#page-test .bigtime");
  await page.waitForFunction(() => document.querySelector("#page-test .bigtime").textContent >= "00:00:04", null, { timeout: 15000 });
  await audit("시험(진행)");
  await shot("05_시험_진행");
  check(!(await page.locator("#test-pill").isHidden()), "상단에 시험 중 표시가 없음");

  // 종료: 확인 창에서 한 번 취소한 뒤 종료
  await tapText("시험 종료", "#page-test");
  await shot("06_종료_확인");
  await audit("확인 창");
  const gap = await page.evaluate(() => {
    const b = [...document.querySelectorAll(".dialog .btn")].map((x) => x.getBoundingClientRect());
    return b[1].left - b[0].right;
  });
  check(gap >= 100, `확인 창 버튼 간격이 좁음: ${gap}px`);
  await tapText("계속 진행");
  check(await page.locator("#page-test .bigtime").isVisible(), "취소했는데 시험이 끝남");
  await tapText("시험 종료", "#page-test");
  await tapText("시험 종료", ".dialog");
  await page.waitForSelector("#page-test .sumtable");
  await audit("시험(요약)");
  await shot("07_시험_요약");
  const summary = await page.locator("#page-test .testform").textContent();
  check(/유량 \(L\/min\)\s*[78]\.\d\d/.test(summary.replace(/\s+/g, " ")), "요약에 유량 평균이 없음");

  // 기록 조회
  await tapText("기록에서 보기");
  await page.waitForSelector("#page-history .hdetail .u-wrap canvas");
  await page.waitForTimeout(400);
  await audit("기록");
  await shot("08_기록");
  check((await page.locator("#page-history .hrow.on").textContent()).includes("필터A-1"), "기록 목록에 방금 시험이 없음");
  await tapText("유량", "#page-history .graphhead");
  await page.waitForSelector("#page-history .hdetail .u-wrap canvas");

  // CSV: USB가 없으므로 내려받기
  const [download] = await Promise.all([page.waitForEvent("download"), tapText("CSV 내보내기")]);
  const name = download.suggestedFilename();
  check(/^\d{4}_필터A-1_\d{8}_\d{4}\.csv$/.test(name), "CSV 파일명이 다름: " + name);
  const csv = require("fs").readFileSync(await download.path());
  check(csv[0] === 0xef && csv[1] === 0xbb && csv[2] === 0xbf, "CSV에 BOM이 없음");
  const lines = csv.toString("utf8").trim().split("\r\n");
  check(lines[0].includes("시각,경과(초),전단 압력(kgf/cm²)"), "CSV 머리글이 다름");
  check(lines.length >= 5, "CSV 행이 너무 적음: " + lines.length);

  // 검색
  await page.locator("#page-history .hlist .field").tap();
  await typeKeys([..."ㅇㅓㅄㅡㅁ".replace("ㅄ", "ㅂㅅ")]);
  await typeKeys(["확인"]);
  await page.waitForFunction(() => document.querySelector("#page-history .hrows").textContent.includes("찾는 시험이 없습니다"));
  await page.locator("#page-history .hlist .field").tap();
  for (let i = 0; i < 6; i++) await typeKeys(["⌫"]);
  await typeKeys(["확인"]);
  await page.waitForSelector("#page-history .hrow");

  // 설정 화면들
  await tap('.tab[data-page="settings"]');
  await page.waitForSelector("#page-settings .settable");
  await audit("설정(채널)");
  await shot("09_설정_채널");
  await page.locator("#page-settings .numfield").nth(5).tap();
  await audit("숫자판");
  await shot("10_숫자판");
  await tapText("취소", ".numpad");
  for (const [label, file] of [["경보 기준", "11_설정_경보"], ["전류 보정", "12_설정_전류보정"], ["영점 맞춤", "13_설정_영점"], ["통신 점검", "14_설정_통신점검"], ["수온 센서", "15_설정_수온센서"]]) {
    await tapText(label, ".smenu");
    await page.waitForTimeout(1300);
    await audit("설정(" + label + ")");
    await shot(file);
  }

  // 경보 기준을 낮춰 저장하면 모니터링에 붉은 띠와 카드 강조가 나온다
  await tapText("경보 기준", ".smenu");
  await page.locator("#page-settings .numfield").nth(2).tap();
  for (const k of ["0", ".", "0", "5", "확인"]) await page.locator(".numpad .key").getByText(k, { exact: true }).tap();
  await tapText("저장", "#page-settings");
  await tapText("저장", ".dialog");
  await tap('.tab[data-page="monitor"]');
  await page.waitForSelector("#alarm-band:not([hidden])");
  await page.waitForTimeout(600);
  check((await page.locator("#alarm-band").textContent()).includes("차압이 높습니다"), "경보 띠 내용이 다름");
  check(await page.locator("#page-monitor .card.alarm").count() === 1, "차압 카드가 강조되지 않음");
  await audit("모니터링(경보)");
  await shot("16_모니터링_경보");
  // 원래 기준으로 되돌린다
  await tap('.tab[data-page="settings"]');
  await tapText("경보 기준", ".smenu");
  await page.locator("#page-settings .numfield").nth(2).tap();
  for (const k of ["1", "확인"]) await page.locator(".numpad .key").getByText(k, { exact: true }).tap();
  await tapText("저장", "#page-settings");
  await tapText("저장", ".dialog");
  await tap('.tab[data-page="monitor"]');
  await page.waitForSelector("#alarm-band", { state: "hidden", timeout: 15000 });

  await browser.close();
  if (problems.length) { console.log("문제 " + problems.length + "건:\n - " + problems.join("\n - ")); process.exit(1); }
  console.log("화면 흐름 확인 완료: 시험 시작 → 종료 → 기록 조회 → CSV(" + name + ", " + (lines.length - 1) + "행)");
})().catch((e) => { console.error(e); process.exit(1); });
