// 한글 두벌식 조합. 글쇠 순서(자모 배열)를 글자로 묶고, 글자를 글쇠 순서로 되돌린다.
// 화면 키보드는 입력란의 글쇠 순서를 들고 있다가 매번 compose()로 다시 묶는다.
(function (root) {
  "use strict";
  const CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ";
  const JUNG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ";
  const JONG = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ",
    "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"];
  const VOWEL_PAIR = { "ㅗㅏ": "ㅘ", "ㅗㅐ": "ㅙ", "ㅗㅣ": "ㅚ", "ㅜㅓ": "ㅝ", "ㅜㅔ": "ㅞ", "ㅜㅣ": "ㅟ", "ㅡㅣ": "ㅢ" };
  const FINAL_PAIR = { "ㄱㅅ": "ㄳ", "ㄴㅈ": "ㄵ", "ㄴㅎ": "ㄶ", "ㄹㄱ": "ㄺ", "ㄹㅁ": "ㄻ", "ㄹㅂ": "ㄼ", "ㄹㅅ": "ㄽ",
    "ㄹㅌ": "ㄾ", "ㄹㅍ": "ㄿ", "ㄹㅎ": "ㅀ", "ㅂㅅ": "ㅄ" };
  const SPLIT = {};
  for (const [pair, whole] of Object.entries({ ...VOWEL_PAIR, ...FINAL_PAIR })) SPLIT[whole] = [...pair];

  const isCho = (c) => CHO.includes(c);
  const isJung = (c) => JUNG.includes(c) && c.length === 1;
  const isJong = (c) => JONG.indexOf(c) > 0;

  function compose(keys) {
    let out = "";
    let cho = "", jung = "", jong = "";
    const flush = () => {
      if (cho && jung) {
        out += String.fromCharCode(0xac00 + (CHO.indexOf(cho) * 21 + JUNG.indexOf(jung)) * 28 + JONG.indexOf(jong));
      } else {
        out += cho + jung;
      }
      cho = jung = jong = "";
    };
    for (const c of keys) {
      if (isCho(c)) {
        if (jong) {
          const pair = FINAL_PAIR[jong + c];
          if (pair) { jong = pair; } else { flush(); cho = c; }
        } else if (cho && jung && isJong(c)) {
          jong = c;
        } else {
          flush(); cho = c;
        }
      } else if (isJung(c)) {
        if (jong) {
          // 받침이 다음 글자의 첫소리로 넘어간다 (겹받침이면 뒤쪽만)
          const parts = SPLIT[jong] || ["", jong];
          jong = parts[0];
          flush();
          cho = parts[1]; jung = c;
        } else if (jung) {
          const pair = VOWEL_PAIR[jung + c];
          if (pair) { jung = pair; } else { flush(); jung = c; }
        } else {
          jung = c;
        }
      } else {
        flush(); out += c;
      }
    }
    flush();
    return out;
  }

  function decompose(text) {
    const keys = [];
    const push = (jamo) => { if (jamo) keys.push(...(SPLIT[jamo] || [jamo])); };
    for (const ch of text) {
      const code = ch.charCodeAt(0) - 0xac00;
      if (ch.length === 1 && code >= 0 && code < 11172) {
        push(CHO[Math.floor(code / 588)]);
        push(JUNG[Math.floor((code % 588) / 28)]);
        push(JONG[code % 28]);
      } else if (SPLIT[ch]) {
        push(ch);
      } else {
        keys.push(ch);
      }
    }
    return keys;
  }

  root.Hangul = { compose, decompose };
})(typeof window !== "undefined" ? window : globalThis);
