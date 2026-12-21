// 화면 키보드(한글·영문·숫자)와 숫자판. 운영체제 키보드에 기대지 않는다.
(function () {
  "use strict";
  const overlay = () => document.getElementById("overlay");
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  // 누르는 순간 반응하게 한다(터치에서 click은 늦다). 마우스로도 동작한다.
  const onPress = (node, fn) => node.addEventListener("pointerdown", (ev) => { ev.preventDefault(); fn(); });

  const LAYOUTS = {
    ko: [[..."ㅂㅈㄷㄱㅅㅛㅕㅑㅐㅔ"], [..."ㅁㄴㅇㄹㅎㅗㅓㅏㅣ"], [..."ㅋㅌㅊㅍㅠㅜㅡ,.-"]],
    koShift: [[..."ㅃㅉㄸㄲㅆㅛㅕㅑㅒㅖ"], [..."ㅁㄴㅇㄹㅎㅗㅓㅏㅣ"], [..."ㅋㅌㅊㅍㅠㅜㅡ,.-"]],
    en: [[..."qwertyuiop"], [..."asdfghjkl"], [..."zxcvbnm,.-"]],
    enShift: [[..."QWERTYUIOP"], [..."ASDFGHJKL"], [..."ZXCVBNM,.-"]],
  };
  const DIGITS = [..."1234567890"];
  const SYMBOLS = [..."!@#%&*()/_"];

  function closeOverlay() {
    const o = overlay();
    o.hidden = true;
    o.replaceChildren();
  }

  // 글자 입력. 확인하면 문자열, 취소하면 null로 끝난다.
  function textInput({ label, value = "", maxLength = 60, lang: startLang = "ko" }) {
    return new Promise((resolve) => {
      let keys = Hangul.decompose(value);
      let lang = startLang;
      let shift = false;
      const root = el("div", "kb");
      const top = el("div", "kb-top");
      top.append(el("div", "kb-label", label));
      const text = el("div", "kb-text");
      top.append(text);
      const keysBox = el("div", "kb-keys");
      root.append(top, keysBox);

      const show = () => {
        text.replaceChildren(document.createTextNode(Hangul.compose(keys)), el("span", "caret"));
      };
      const put = (c) => {
        if (Hangul.compose(keys).length >= maxLength) return;
        keys.push(c);
        if (shift) { shift = false; draw(); }
        show();
      };
      const finish = (result) => { closeOverlay(); resolve(result); };
      const draw = () => {
        keysBox.replaceChildren();
        const rows = [shift ? SYMBOLS : DIGITS, ...LAYOUTS[lang + (shift ? "Shift" : "")]];
        for (const row of rows) {
          const r = el("div", "kb-row");
          for (const c of row) {
            const k = el("button", "key", c);
            onPress(k, () => put(c));
            r.append(k);
          }
          keysBox.append(r);
        }
        const r = el("div", "kb-row");
        const add = (cls, label, fn) => { const k = el("button", "key " + cls, label); onPress(k, fn); r.append(k); return k; };
        add("fn wide", "취소", () => finish(null));
        add("fn" + (shift ? " on" : ""), "⇧", () => { shift = !shift; draw(); });
        add("fn", lang === "ko" ? "한/영" : "영/한", () => { lang = lang === "ko" ? "en" : "ko"; shift = false; draw(); });
        add("space", "띄우기", () => put(" "));
        add("fn", "⌫", () => { keys.pop(); show(); });
        add("ok", "확인", () => finish(Hangul.compose(keys).trim()));
        keysBox.append(r);
      };
      draw();
      show();
      const o = overlay();
      o.replaceChildren(root);
      o.hidden = false;
    });
  }

  // 숫자 입력. 확인하면 숫자, 취소하면 null.
  function numberInput({ label, value = "", unit = "", min = null, max = null }) {
    return new Promise((resolve) => {
      let s = value === null || value === undefined ? "" : String(value);
      let fresh = true; // 첫 글쇠는 기존 값을 지우고 새로 쓴다
      const root = el("div", "numpad");
      root.append(el("div", "kb-label", label + (unit ? ` (${unit})` : "")));
      const text = el("div", "kb-text");
      const hint = el("div", "note");
      const grid = el("div", "grid");
      root.append(text, grid, hint);
      const show = () => { text.textContent = s === "" ? " " : s; };
      const finish = (result) => { closeOverlay(); resolve(result); };
      const type = (c) => {
        if (fresh) { s = ""; fresh = false; }
        if (c === "." && s.includes(".")) return;
        if (s.replace("-", "").length >= 9) return;
        s += c;
        show();
      };
      const keys = ["7", "8", "9", "⌫", "4", "5", "6", "±", "1", "2", "3", "취소", "0", ".", "", "확인"];
      for (const c of keys) {
        if (c === "") { grid.append(el("span")); continue; }
        const fn = ["⌫", "±", "취소"].includes(c);
        const k = el("button", "key" + (fn ? " fn" : "") + (c === "확인" ? " ok" : ""), c);
        onPress(k, () => {
          hint.textContent = "";
          if (c === "⌫") { fresh = false; s = s.slice(0, -1); show(); }
          else if (c === "±") { fresh = false; s = s.startsWith("-") ? s.slice(1) : "-" + s; show(); }
          else if (c === "취소") finish(null);
          else if (c === "확인") {
            const n = Number(s);
            if (s === "" || s === "-" || !Number.isFinite(n)) { hint.textContent = "숫자를 입력하세요"; return; }
            if (min !== null && n < min) { hint.textContent = `${min} 이상이어야 합니다`; return; }
            if (max !== null && n > max) { hint.textContent = `${max} 이하여야 합니다`; return; }
            finish(n);
          } else type(c);
        });
        grid.append(k);
      }
      hint.style.marginTop = "12px";
      hint.style.minHeight = "24px";
      hint.classList.add("warn");
      show();
      const o = overlay();
      o.replaceChildren(root);
      o.hidden = false;
    });
  }

  // 확인 창. 버튼은 양 끝에 떨어뜨려 둔다. 확인이면 true.
  function confirmDialog({ message, sub = "", ok = "확인", cancel = "취소", danger = false }) {
    return new Promise((resolve) => {
      const d = el("div", "dialog");
      d.append(el("div", "msg", message));
      if (sub) d.append(el("div", "sub", sub));
      const btns = el("div", "btns");
      const finish = (v) => { closeOverlay(); resolve(v); };
      if (cancel) {
        const no = el("button", "btn", cancel);
        no.addEventListener("click", () => finish(false));
        btns.append(no);
      } else {
        btns.append(el("span"));
      }
      const yes = el("button", "btn " + (danger ? "danger" : "primary"), ok);
      yes.addEventListener("click", () => finish(true));
      btns.append(yes);
      d.append(btns);
      const o = overlay();
      o.replaceChildren(d);
      o.hidden = false;
    });
  }

  window.Keyboard = { textInput, numberInput, confirmDialog };
})();
