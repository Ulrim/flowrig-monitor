// 화면 키보드(한글·영문·숫자·기호)와 숫자판, 확인 창. 운영체제 키보드에 기대지 않는다.
// 창은 겹쳐 열 수 있다(예: 처음 설정 안내 위에 숫자판). 닫으면 바로 아래 창이 다시 보인다.
(function () {
  "use strict";
  const overlay = () => document.getElementById("overlay");
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  // 글자 글쇠는 누르는 순간 반응한다(터치에서 click은 늦다).
  const onPress = (node, fn) => node.addEventListener("pointerdown", (ev) => { ev.preventDefault(); fn(); });
  // 창을 닫는 글쇠(확인·취소)는 손을 뗀 뒤(click)에 동작한다.
  // 누르는 순간 닫으면 뒤따르는 click이 아래 화면의 버튼에 떨어진다(유령 클릭).
  const onTap = (node, fn) => node.addEventListener("click", (ev) => { ev.preventDefault(); fn(); });

  // ---------- 겹침 창 ----------
  const closers = [];
  function openLayer(node, cls) {
    const layer = el("div", "layer" + (cls ? " " + cls : ""));
    layer.append(node);
    const o = overlay();
    o.append(layer);
    o.hidden = false;
    let open = true;
    const close = () => {
      if (!open) return;
      open = false;
      layer.remove();
      const i = closers.indexOf(close);
      if (i >= 0) closers.splice(i, 1);
      if (!o.children.length) o.hidden = true;
      document.dispatchEvent(new CustomEvent("flowrig:overlay"));
    };
    closers.push(close);
    return close;
  }
  const isOpen = () => closers.length > 0;

  // 물리 키보드가 꽂혀 있으면 그것으로도 넣을 수 있다(설치 담당자용). 맨 위 창만 받는다.
  const keyHandlers = [];
  document.addEventListener("keydown", (ev) => {
    const handler = keyHandlers[keyHandlers.length - 1];
    if (!handler || ev.ctrlKey || ev.metaKey || ev.altKey || ev.isComposing) return;
    if (handler(ev)) ev.preventDefault();
  });
  const withKeys = (handler, close) => {
    keyHandlers.push(handler);
    return () => { const i = keyHandlers.indexOf(handler); if (i >= 0) keyHandlers.splice(i, 1); close(); };
  };

  const LAYOUTS = {
    ko: ["ㅂㅈㄷㄱㅅㅛㅕㅑㅐㅔ", "ㅁㄴㅇㄹㅎㅗㅓㅏㅣ", "ㅋㅌㅊㅍㅠㅜㅡ,.-"],
    koShift: ["ㅃㅉㄸㄲㅆㅛㅕㅑㅒㅖ", "ㅁㄴㅇㄹㅎㅗㅓㅏㅣ", "ㅋㅌㅊㅍㅠㅜㅡ,.-"],
    en: ["qwertyuiop", "asdfghjkl", "zxcvbnm,.-"],
    enShift: ["QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM,.-"],
    // 기호 1쪽과 숫자·영문 판을 합치면 자판에서 칠 수 있는 기호가 모두 나온다(와이파이 비밀번호용)
    sym0: ["!@#$%^&*()", "-_=+[]{}\\|", ";:'\",./?<>"],
    sym1: ["`~℃°±µ²³·×", "÷≈≤≥→←Ω‰㎥ℓ", "「」『』…※§¶№"],
  };
  const DIGITS = "1234567890";

  // 글자 입력. 확인하면 문자열, 취소하면 null로 끝난다.
  // trim: 앞뒤 공백을 지운다(비밀번호는 false). password: 가리기/보이기 글쇠를 둔다.
  function textInput({ label, value = "", maxLength = 60, lang: startLang = "ko", trim = true, password = false, hint = "" }) {
    return new Promise((resolve) => {
      let keys = Hangul.decompose(value);
      let lang = startLang;
      let sym = false, symPage = 0;
      let shift = 0; // 0 꺼짐, 1 한 글자만, 2 고정
      let masked = false;
      const root = el("div", "kb");
      const top = el("div", "kb-top");
      top.append(el("div", "kb-label", label));
      const line = el("div", "kb-line");
      const text = el("div", "kb-text");
      const side = el("div", "kb-side");
      line.append(text, side);
      top.append(line);
      if (hint) top.append(el("div", "kb-hint", hint));
      const rowsBox = el("div", "kb-rows");
      const fnRow = el("div", "kb-row");
      const keysBox = el("div", "kb-keys");
      keysBox.append(rowsBox, fnRow);
      root.append(top, keysBox);

      const current = () => Hangul.compose(keys);
      const show = () => {
        const s = current();
        text.replaceChildren(document.createTextNode(masked ? "●".repeat(s.length) : s), el("span", "caret"));
        text.scrollTop = text.scrollHeight; // 쓰는 자리는 늘 끝이다
        count.textContent = `${s.length} / ${maxLength}자`;
      };
      const put = (c) => {
        if (current().length >= maxLength) return;
        keys.push(c);
        if (shift === 1) { shift = 0; draw(); }
        show();
      };
      let close = null;
      const finish = (result) => { close(); resolve(result); };

      const count = el("span", "kb-count");
      const clearBtn = el("button", "key fn", "모두 지움");
      onPress(clearBtn, () => { keys = []; show(); });
      side.append(clearBtn);
      let maskBtn = null;
      if (password) {
        maskBtn = el("button", "key fn", "가리기");
        onPress(maskBtn, () => { masked = !masked; maskBtn.textContent = masked ? "보이기" : "가리기"; show(); });
        side.append(maskBtn);
      }
      top.firstChild.append(count);

      // 아래 줄은 한 번만 만든다. 판을 바꿔도 같은 글쇠가 같은 자리에 남아야
      // 누르는 도중에 글쇠가 바뀌어 엉뚱한 것이 눌리는 일이 없다.
      const addFn = (cls, labelText, fn, tap) => { const k = el("button", "key " + cls, labelText); (tap ? onTap : onPress)(k, fn); fnRow.append(k); return k; };
      addFn("fn wide", "취소", () => finish(null), true);
      const shiftKey = addFn("fn", "⇧", () => {
        if (sym) symPage = 1 - symPage;
        else shift = (shift + 1) % 3;
        draw();
      });
      const langKey = addFn("fn", "영문", () => { if (!sym) lang = lang === "ko" ? "en" : "ko"; sym = false; shift = 0; draw(); });
      const symKey = addFn("fn", "기호", () => { sym = !sym; symPage = 0; shift = 0; draw(); });
      addFn("space", "띄우기", () => put(" "));
      addFn("fn", "⌫", () => { keys.pop(); show(); });
      addFn("ok", "확인", () => { const s = current(); finish(trim ? s.trim() : s); }, true);

      const draw = () => {
        const rows = [DIGITS, ...(sym ? LAYOUTS["sym" + symPage] : LAYOUTS[lang + (shift ? "Shift" : "")])];
        rowsBox.replaceChildren(...rows.map((row) => {
          const r = el("div", "kb-row");
          for (const c of row) {
            const k = el("button", "key", c);
            onPress(k, () => put(c));
            r.append(k);
          }
          return r;
        }));
        shiftKey.textContent = sym ? `${symPage + 1}/2` : shift === 2 ? "⇪" : "⇧";
        shiftKey.classList.toggle("on", !sym && shift > 0);
        shiftKey.classList.toggle("lock", !sym && shift === 2);
        langKey.textContent = (lang === "ko") === sym ? "한글" : "영문"; // 누르면 바뀔 글자판의 이름
        symKey.textContent = sym ? "글자" : "기호";
        symKey.classList.toggle("on", sym);
      };
      draw();
      show();
      close = withKeys((ev) => {
        if (ev.key === "Enter") { const s = current(); finish(trim ? s.trim() : s); }
        else if (ev.key === "Escape") finish(null);
        else if (ev.key === "Backspace") { keys.pop(); show(); }
        else if (ev.key.length === 1) put(ev.key);
        else return false;
        return true;
      }, openLayer(root, "layer-kb"));
    });
  }

  // 숫자판 공통. mode: "number"(숫자, 확인하면 Number) | "pin"(가려서 보이는 숫자열, 확인하면 문자열)
  function pad({ label, sub = "", initial = "", mode, min = null, max = null, integer = false, minLen = 4, maxLen = 6 }) {
    return new Promise((resolve) => {
      const pin = mode === "pin";
      let s = initial;
      let fresh = true; // 첫 글쇠는 기존 값을 지우고 새로 쓴다
      const root = el("div", "numpad");
      root.append(el("div", "kb-label", label));
      if (sub) root.append(el("div", "kb-sub", sub));
      const text = el("div", "kb-text");
      const hint = el("div", "kb-warn");
      const grid = el("div", "grid");
      root.append(text, grid, hint);
      const show = () => { text.textContent = s === "" ? " " : pin ? "●".repeat(s.length) : s; };
      let close = null;
      const finish = (result) => { close(); resolve(result); };
      const type = (c) => {
        if (fresh) { s = ""; fresh = false; }
        if (c === "." && (s.includes(".") || integer || pin)) return;
        if (pin ? s.length >= maxLen : s.replace("-", "").length >= 9) return;
        s += c;
        show();
      };
      const confirm = () => {
        if (pin) {
          if (s.length < minLen) { hint.textContent = `숫자 ${minLen}~${maxLen}자리를 넣으세요`; return; }
          finish(s);
          return;
        }
        const n = Number(s);
        if (s === "" || s === "-" || !Number.isFinite(n)) { hint.textContent = "숫자를 입력하세요"; return; }
        if (min !== null && n < min) { hint.textContent = `${min} 이상이어야 합니다`; return; }
        if (max !== null && n > max) { hint.textContent = `${max} 이하여야 합니다`; return; }
        finish(n);
      };
      const act = (c) => {
        hint.textContent = "";
        if (c === "⌫") { fresh = false; s = s.slice(0, -1); show(); }
        else if (c === "±") { fresh = false; s = s.startsWith("-") ? s.slice(1) : "-" + s; show(); }
        else type(c);
      };
      const keys = ["7", "8", "9", "⌫", "4", "5", "6", pin || (min !== null && min >= 0) ? "" : "±", "1", "2", "3", "취소", "0", pin || integer ? "" : ".", "", "확인"];
      for (const c of keys) {
        if (c === "") { grid.append(el("span")); continue; }
        const fn = ["⌫", "±", "취소"].includes(c);
        const k = el("button", "key" + (fn ? " fn" : "") + (c === "확인" ? " ok" : ""), c);
        if (c === "취소") onTap(k, () => finish(null));
        else if (c === "확인") onTap(k, confirm);
        else onPress(k, () => act(c));
        grid.append(k);
      }
      show();
      close = withKeys((ev) => {
        if (ev.key === "Enter") confirm();
        else if (ev.key === "Escape") finish(null);
        else if (ev.key === "Backspace") act("⌫");
        else if (/^[0-9.]$/.test(ev.key)) act(ev.key);
        else if (ev.key === "-" && !pin) act("±");
        else return false;
        return true;
      }, openLayer(root));
    });
  }

  // 숫자 입력. 확인하면 숫자, 취소하면 null.
  const numberInput = ({ label, value = "", unit = "", min = null, max = null, integer = false, sub = "" }) =>
    pad({ label: label + (unit ? ` (${unit})` : ""), sub, initial: value === null || value === undefined ? "" : String(value), mode: "number", min, max, integer });
  // 잠금 번호 입력. 확인하면 숫자열(문자열), 취소하면 null.
  const pinInput = ({ label, sub = "" }) => pad({ label, sub, mode: "pin" });

  // 확인 창. 버튼은 양 끝에 떨어뜨려 둔다. buttons: [{ label, value, kind }] (kind: primary | danger | "")
  function choiceDialog({ message, sub = "", lines = null, buttons }) {
    return new Promise((resolve) => {
      const d = el("div", "dialog");
      d.append(el("div", "msg", message));
      if (lines && lines.length) {
        const ul = el("div", "lines");
        for (const line of lines) ul.append(el("div", "line", line));
        d.append(ul);
      }
      if (sub) d.append(el("div", "sub", sub));
      const btns = el("div", "btns");
      let close = null;
      for (const b of buttons) {
        if (!b) { btns.append(el("span")); continue; }
        const k = el("button", "btn " + (b.kind || ""), b.label);
        onTap(k, () => { close(); resolve(b.value); });
        btns.append(k);
      }
      d.append(btns);
      close = openLayer(d);
    });
  }
  const confirmDialog = ({ message, sub = "", lines = null, ok = "확인", cancel = "취소", danger = false }) =>
    choiceDialog({ message, sub, lines, buttons: [cancel ? { label: cancel, value: false } : null, { label: ok, value: true, kind: danger ? "danger" : "primary" }] });
  const alertDialog = ({ message, sub = "", lines = null, ok = "확인" }) => confirmDialog({ message, sub, lines, ok, cancel: null });

  window.Keyboard = { textInput, numberInput, pinInput, confirmDialog, choiceDialog, alertDialog, openLayer, isOpen };
})();
