"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const ime = require("../web/terminal-ime.js");

// Exercise the actual pinned vendor implementation, without a browser, PTY or
// native session. Only its webpack entry is redirected to CompositionHelper.
const bundle = fs.readFileSync(path.join(__dirname, "../web/vendor/xterm.js"), "utf8");
const entry = "var s={};return(()=>{var e=s;";
assert.equal(bundle.split(entry).length, 2, "review this fixture when upgrading xterm");
function fixture(patched = true) {
  const timers = new Map(), chunks = []; let next = 0;
  const clock = { setTimeout(fn) { timers.set(++next, fn); return next; }, clearTimeout(id) { timers.delete(id); } };
  const box = { module: { exports: {} }, exports: {}, ...clock,
    navigator: { platform: "MacIntel", userAgent: "Chrome", language: "ko-KR" }, TextDecoder, TextEncoder };
  vm.runInNewContext(bundle.replace(entry, "var s={};return i(3618);(()=>{var e=s;"), box);
  const field = { value: "", selectionStart: 0, selectionEnd: 0, style: {} };
  const helper = new box.module.exports.CompositionHelper(field, { classList: { add() {}, remove() {} }, style: {} },
    { buffer: { isCursorInViewport: false } }, {}, { triggerDataEvent(text) { chunks.push(text); } }, {});
  const term = { textarea: field, _core: { _compositionHelper: helper }, reset() {}, dispose() {} };
  if (patched) assert.equal(ime.install(term, clock), true);
  const update = (value) => { field.value = value; field.selectionStart = field.selectionEnd = value.length; helper.compositionupdate({ data: value }); };
  const tick = () => { while (timers.size) { const [id, fn] = timers.entries().next().value; timers.delete(id); fn(); } };
  return { helper, term, field, chunks, update, tick, clock };
}

test("stock xterm reproduces dropped Hangul while the installed fix preserves commits once and before a control key", () => {
  for (const patched of [false, true]) {
    const f = fixture(patched);
    f.helper.compositionstart(); f.update("니"); f.helper.compositionend();
    f.helper.compositionstart(); f.update("니다"); f.helper.compositionend();
    f.helper.keydown({ keyCode: 32 }); f.tick();
    assert.equal(f.chunks.join(""), patched ? "니다" : "니");
  }
});

test("a vowel moving the previous final consonant uses the final textarea, not an outdated composition event", () => {
  const f = fixture();
  f.helper.compositionstart(); f.update("국"); f.helper.compositionend();
  // Before the deferred send runs, the browser moves ㄱ to the next syllable.
  f.field.value = "구"; f.field.selectionEnd = 1;
  f.helper.compositionstart(); f.update("구거"); f.tick();
  assert.deepEqual(f.chunks, ["구"]);
  f.helper.compositionend(); f.tick();
  assert.equal(f.chunks.join(""), "구거");
});

test("a composing vowel with a non-229 keyCode never finalizes the first consonant", () => {
  const f = fixture(); f.helper.compositionstart(); f.update("ㅎ"); f.tick();
  assert.equal(f.helper.keydown({ keyCode: 75, isComposing: true }), false);
  assert.equal(ime.composing(f.term), true); assert.deepEqual(f.chunks, []);
  f.update("하"); f.helper.compositionend(); f.tick(); assert.deepEqual(f.chunks, ["하"]);
});

test("the current caret preserves a composition interrupted before its update timer and late end does not duplicate", () => {
  const f = fixture(); f.helper.compositionstart(); f.update("가");
  f.helper.keydown({ keyCode: 13 }); assert.deepEqual(f.chunks, ["가"]);
  f.helper.compositionend(); f.tick(); assert.deepEqual(f.chunks, ["가"]);
});

test("a screen reset drains only committed text, disposal cancels delayed input, and reinstall is idempotent", () => {
  const f = fixture(); assert.equal(ime.install(f.term, f.clock), true);
  f.helper.compositionstart(); f.update("한"); f.helper.compositionend(); f.term.reset();
  assert.deepEqual(f.chunks, ["한"]); f.tick(); assert.deepEqual(f.chunks, ["한"]);
  f.field.value = ""; f.helper.compositionstart(); f.update("글"); f.helper.compositionend();
  f.term.dispose(); f.tick(); assert.deepEqual(f.chunks, ["한"]);
});

test("IME keys and held Shift stay in native composition; unsupported helpers are left alone", () => {
  const f = fixture(); f.helper.compositionstart(); f.update("ㅆ");
  for (const keyCode of [16, 17, 18, 20, 229]) assert.equal(f.helper.keydown({ keyCode }), false);
  assert.equal(ime.composing(f.term), true); assert.deepEqual(f.chunks, []);
  f.helper.compositionend(); f.tick(); assert.deepEqual(f.chunks, ["ㅆ"]);
  const unknown = { textarea: {}, _core: { _compositionHelper: {} } }; assert.equal(ime.install(unknown), false);
});

test("identical repeated syllables are retained and many queued commits remain in order", () => {
  const f = fixture();
  for (const value of ["가", "가가", "가가나", "가가나다"]) {
    f.helper.compositionstart(); f.update(value); f.helper.compositionend();
  }
  f.tick(); assert.equal(f.chunks.join(""), "가가나다");
});

// Run the actual terminal key, input and clipboard listeners. The fixture only
// stands in for the textarea, event propagation and renderer geometry.
function directFixture(patched = true, screenReaderMode = false) {
  const timers = new Map(), chunks = [], traces = [];
  let next = 0;
  const clock = { setTimeout(fn) { timers.set(++next, fn); return next; }, clearTimeout(id) { timers.delete(id); } };
  const box = { module: { exports: {} }, exports: {}, ...clock, window: {}, document: {},
    navigator: { platform: "MacIntel", userAgent: "AppleWebKit Safari", language: "ko-KR" },
    TextDecoder, TextEncoder, queueMicrotask };
  vm.runInNewContext(bundle.replace(entry, "var s={};s.CompositionHelper=i(3618).CompositionHelper;return(()=>{var e=s;"), box);
  const { Terminal, CompositionHelper } = box.module.exports;
  const term = new Terminal({ screenReaderMode }), core = term._core;
  // Node's EventTarget runs target listeners in registration order. A DOM
  // target calls its capture listeners first, including xterm's paste path.
  function target() {
    const listeners = new Map();
    return {
      addEventListener(type, fn, capture) {
        const group = listeners.get(type) || [];
        if (capture) group.unshift(fn);
        else group.push(fn);
        listeners.set(type, group);
      },
      removeEventListener(type, fn) {
        listeners.set(type, (listeners.get(type) || []).filter((listener) => listener !== fn));
      },
      dispatchEvent(event) {
        for (const fn of listeners.get(event.type) || []) fn(event);
      },
    };
  }
  const field = Object.assign(target(), {
    value: "", selectionStart: 0, selectionEnd: 0, style: {}, focus() {},
    setRangeText(data, start, end) {
      this.value = this.value.slice(0, start) + data + this.value.slice(end);
      this.selectionStart = this.selectionEnd = start + data.length;
    },
  });
  const classes = new Set();
  const view = { textContent: "", style: {}, classList: { add: (s) => classes.add(s), remove: (s) => classes.delete(s) },
    getBoundingClientRect: () => ({ width: 16, height: 16 }) };
  const render = { dimensions: { css: { cell: { width: 8, height: 16 } } } };
  core.element = Object.assign(target(), { classList: { add() {}, remove() {} } });
  core.textarea = field;
  core._compositionHelper = new CompositionHelper(field, view,
    { buffer: { isCursorInViewport: true, x: 3, y: 2 }, cols: 80 }, core.optionsService, core.coreService, render);
  core._initGlobal();
  term.onData((data) => chunks.push(data));
  if (patched) {
    assert.equal(ime.install(term, clock, (trace) => traces.push(trace)), true);
    term.attachCustomKeyEventHandler((event) => ime.keyEvent(term, event, () => true));
  }
  const trigger = (type, { composed = false, ...props } = {}, target = field) => {
    const event = Object.assign(new Event(type, { cancelable: true, composed }), props);
    target.dispatchEvent(event);
    return !event.defaultPrevented;
  };
  const key = (key, keyCode, properties = {}) => {
    const props = { key, keyCode, getModifierState: () => false, ...properties };
    const down = trigger("keydown", props);
    // xterm suppresses the browser's default action for normal terminal keys.
    if (down && key.length === 1 && !properties.ctrlKey && !properties.altKey && !properties.metaKey) {
      trigger("keypress", { ...props, charCode: key.charCodeAt(0) });
    }
    trigger("keyup", props);
  };
  const edit = (inputType, data, start = field.selectionStart, end = field.selectionEnd, props = {}) => {
    const fields = { inputType, data, composed: true, ...props };
    if (trigger("beforeinput", fields)) {
      field.setRangeText(data ?? "", start, end);
      trigger("input", fields);
    }
  };
  const tick = () => { while (timers.size) { const [id, fn] = timers.entries().next().value; timers.delete(id); fn(); } };
  return { term, field, view, classes, traces, chunks, trigger, key, edit, tick, root: core.element };
}

test("stock xterm forwards the first jamo and loses Safari replacement edits", () => {
  const f = directFixture(false);
  f.edit("insertText", "ㅎ");
  f.edit("insertReplacementText", "하", 0, 1);
  f.edit("insertReplacementText", "한", 0, 1);
  f.key("Enter", 13);
  assert.equal(f.chunks.join(""), "ㅎ\r");
});

const raw = (f, text, source = "input") => {
  for (const char of text) {
    if (char === " ") { f.key(" ", 32); continue; }
    if (source === "input") f.edit("insertText", char);
    else if (source === "keydown") f.key(char, 65);
    else {
      f.trigger("keydown", { key: "Unidentified", keyCode: 0, getModifierState: () => false });
      f.trigger("keypress", { key: "Unidentified", charCode: char.charCodeAt(0), getModifierState: () => false });
      f.trigger("keyup", { key: char, keyCode: 0, getModifierState: () => false });
    }
  }
};

test("bare jamo compose from insertText, keydown and keypress without changing standalone jamo", () => {
  for (const [input, expected] of [
    ["ㅂㅣㅂㅓㄴ ㅅㅓㄹㅈㅓㅇㅎㅐㅆㅇㅡㅁ", "비번 설정했음"],
    ["ㅎㅏㄴㄱㅡㄹ", "한글"], ["ㄱㅏㅂㅅ", "값"], ["ㅇㅣㄹㄱㄷㅏ", "읽다"],
    ["ㅇㅏㄴㅈㄷㅏ", "앉다"], ["ㄱㅜㄱㅇㅓ", "국어"], ["ㄱㅜㄱㅓ", "구거"],
    ["ㄱㅗㅐㄴㅊㅏㄴㅎㄷㅏ", "괜찮다"], ["ㄱㅏㅂㅅㅏ", "갑사"], ["ㅋㅋ", "ㅋㅋ"], ["ㅏ", "ㅏ"],
  ]) {
    for (const source of ["input", "keydown", "keypress"]) {
      const f = directFixture();
      raw(f, input, source);
      f.key("Enter", 13);
      assert.equal(f.chunks.join(""), expected + "\r", source + " " + expected);
    }
  }
});

function safariStroke(f, data, replace = false, keyOrder = "after") {
  if (keyOrder === "before") f.trigger("keydown", { key: data, keyCode: 229 });
  const end = f.field.selectionEnd;
  f.edit(replace ? "insertReplacementText" : "insertText", data, replace ? end - 1 : end, end);
  if (keyOrder === "after") {
    f.trigger("keydown", { key: data, keyCode: 229 });
    f.trigger("keyup", { key: data, keyCode: 229 });
  }
  if (keyOrder === "before") f.trigger("keyup", { key: data, keyCode: 229 });
  f.tick();
}
function ipadStroke(f, key, data, replace = false, keyCode = 0) {
  const p = { key, keyCode, getModifierState: () => false };
  assert.equal(f.trigger("keydown", p), true, "WebKit can edit the textarea");
  assert.equal(f.trigger("keypress", { ...p, charCode: key.charCodeAt(0) }), true);
  if (replace) {
    const end = f.field.selectionEnd;
    f.edit("deleteContentBackward", null, end - 1, end);
  }
  f.edit("insertText", data);
  f.trigger("keyup", p);
  f.tick();
}
function strokes(f, mode, syllables) {
  for (const chars of syllables) {
    for (const [index, [key, data]] of chars.entries()) {
      if (mode === "Safari") safariStroke(f, data, index > 0);
      else ipadStroke(f, key, data, index > 0, mode === "iPad" ? 65 : 0);
    }
  }
}
const han = [["ㅎ", "ㅎ"], ["ㅏ", "하"], ["ㄴ", "한"]];
const geul = [["ㄱ", "ㄱ"], ["ㅡ", "그"], ["ㄹ", "글"]];

test("WebKit rewrites stay local, show at the cursor and commit in terminal input order", () => {
  const greeting = [
    [["ㅇ", "ㅇ"], ["ㅏ", "아"], ["ㄴ", "안"]], [["ㄴ", "ㄴ"], ["ㅕ", "녀"], ["ㅇ", "녕"]],
    [["ㅎ", "ㅎ"], ["ㅏ", "하"]], [["ㅅ", "ㅅ"], ["ㅔ", "세"]], [["ㅇ", "ㅇ"], ["ㅛ", "요"]],
  ];
  for (const mode of ["Safari", "iPad", "iPad keyCode 0"]) {
    const f = directFixture();
    strokes(f, mode, [han]);
    assert.deepEqual(f.chunks, []);
    assert.equal(f.view.textContent, "한");
    assert.equal(f.classes.has("active"), true);
    assert.equal(f.view.style.left, "24px");
    assert.equal(f.view.style.top, "32px");
    strokes(f, mode, [geul]);
    assert.deepEqual(f.chunks, ["한"]);
    f.key("Enter", 13);
    assert.equal(f.chunks.join(""), "한글\r");
    assert.equal(f.classes.has("active"), false);
    strokes(f, mode, greeting);
    f.trigger("blur");
    assert.equal(f.chunks.join(""), "한글\r안녕하세요");
    strokes(f, mode, [han]);
    f.key("Enter", 13);
    assert.equal(f.chunks.join(""), "한글\r안녕하세요한\r");
  }
});

test("the reported phrase reaches onData in both WebKit event orders", () => {
  const firstWord = [[["ㅂ", "ㅂ"], ["ㅣ", "비"]], [["ㅂ", "ㅂ"], ["ㅓ", "버"], ["ㄴ", "번"]]];
  const secondWord = [
    [["ㅅ", "ㅅ"], ["ㅓ", "서"], ["ㄹ", "설"]], [["ㅈ", "ㅈ"], ["ㅓ", "저"], ["ㅇ", "정"]],
    [["ㅎ", "ㅎ"], ["ㅐ", "해"], ["ㅆ", "했"]], [["ㅇ", "ㅇ"], ["ㅡ", "으"], ["ㅁ", "음"]],
  ];
  for (const mode of ["Safari", "iPad"]) {
    const f = directFixture();
    strokes(f, mode, firstWord);
    f.key(" ", 32);
    strokes(f, mode, secondWord);
    f.trigger("blur");
    assert.deepEqual(f.chunks, ["비", "번", " ", "설", "정", "했", "음"]);
  }
});

test("when the browser moves a final consonant, the corrected prefix is sent once", () => {
  const gap = [["ㄱ", "ㄱ"], ["ㅏ", "가"], ["ㅂ", "갑"], ["ㅅ", "값"]];
  for (const variant of ["Safari split", "Safari combined", "iPad combined", "iPad new syllable only"]) {
    const f = directFixture();
    const mode = variant.split(" ")[0];
    strokes(f, mode, [gap]);
    if (variant === "Safari split") {
      safariStroke(f, "갑", true);
      safariStroke(f, "사");
    } else if (mode === "Safari") safariStroke(f, "갑사", true);
    else ipadStroke(f, "ㅏ", variant === "iPad combined" ? "갑사" : "사", true);
    f.key(" ", 32);
    assert.equal(f.chunks.join(""), "갑사 ", variant);
  }
});

test("Backspace removes one jamo locally and sends a single DEL once there is no preedit", () => {
  for (const mode of ["Safari", "iPad", "iPad keyCode 0", "bare"]) {
    const f = directFixture();
    if (mode === "bare") raw(f, "ㅎㅏㄴ");
    else strokes(f, mode, [han]);
    f.key("Backspace", 8);
    assert.equal(f.view.textContent, "하");
    assert.deepEqual(f.chunks, []);
    f.term.reset();
    f.key("Backspace", 8);
    assert.deepEqual(f.chunks, ["하", "\x7f"]);
  }
  const f = directFixture();
  strokes(f, "Safari", [han]);
  f.edit("insertReplacementText", "하", 0, 1);
  f.key("Unidentified", 8); // WebKit already applied the edit before keydown.
  assert.equal(f.view.textContent, "하");
  f.key("Backspace", 8);
  assert.equal(f.view.textContent, "ㅎ");
  f.key("Backspace", 8);
  assert.equal(f.classes.has("active"), false);
  f.key("Backspace", 8);
  assert.deepEqual(f.chunks, ["\x7f"]);
});

test("English, controls and native clipboard paste follow buffered Hangul", () => {
  const f = directFixture();
  for (const char of "abc") f.key(char, char.toUpperCase().charCodeAt(0));
  strokes(f, "Safari", [han, geul]);
  f.key(" ", 32);
  for (const char of "test") f.key(char, char.toUpperCase().charCodeAt(0));
  assert.equal(f.chunks.join(""), "abc한글 test");
  for (const [key, code, mods, bytes] of [
    ["Tab", 9, {}, "\t"], ["ArrowLeft", 37, {}, "\x1b[D"], ["Escape", 27, {}, "\x1b"],
    ["c", 67, { ctrlKey: true }, "\x03"],
  ]) {
    const f = directFixture();
    strokes(f, "iPad", [han]);
    f.key(key, code, mods);
    assert.equal(f.chunks.join(""), "한" + bytes);
  }
  const pasted = directFixture();
  strokes(pasted, "iPad", [han]);
  const allowDefault = pasted.trigger("paste", { clipboardData: { getData: () => "한글 문장" } }, pasted.root);
  if (allowDefault) pasted.edit("insertFromPaste", "한글 문장");
  pasted.tick();
  assert.deepEqual(pasted.chunks, ["한", "한글 문장"]);
});

test("229 before the DOM edit does not echo a claimed Hangul edit or drop adjacent punctuation", () => {
  const f = directFixture();
  for (const [index, [, data]] of han.entries()) safariStroke(f, data, index > 0, "before");
  safariStroke(f, ".", false, "before");
  f.trigger("blur");
  assert.deepEqual(f.chunks, ["한", "."]);
  const normal = directFixture();
  normal.trigger("keydown", { key: "Process", keyCode: 229 });
  normal.edit("insertText", "日本");
  normal.tick();
  assert.deepEqual(normal.chunks, ["日本"]);
});

test("native IME commits literal jamo as a unit and stays separate from fallback keystrokes", () => {
  for (const word of ["ㅋㅋ", "ㄱㅅ"]) {
    const f = directFixture();
    f.trigger("keydown", { key: word[0], keyCode: 65 });
    f.trigger("compositionstart");
    f.edit("insertCompositionText", word, 0, 0, { isComposing: true });
    f.trigger("compositionupdate", { data: word });
    f.trigger("compositionend");
    f.tick();
    assert.deepEqual(f.chunks, [word]);
    assert.deepEqual(f.traces, []);
  }
});

for (const [preview, committed, appended] of [
  ["한", "한", "."], ["한", "한", " "],
  ["ㅋ", "ㅋㅋ", ""], ["ㄱ", "ㄱㅅ", ""], ["にほん", "日本", ""], ["니", "닌", ""],
]) {
  test("native FIFO sends " + JSON.stringify(committed + appended) + " before Enter", () => {
    const f = directFixture();
    f.trigger("compositionstart");
    if (appended) f.edit("insertCompositionText", preview, 0, 0, { isComposing: true });
    f.trigger("compositionupdate", { data: preview });
    f.trigger("compositionend", { data: committed });
    f.trigger("keydown", { key: "Process", keyCode: 229, isComposing: false });
    f.edit("insertText", appended || committed);
    f.trigger("keyup", { key: "Process", keyCode: 229, isComposing: false });
    f.tick();
    assert.equal(f.chunks.join(""), committed + appended);
    f.key("Enter", 13);
    assert.equal(f.chunks.join(""), committed + appended + "\r");
  });
}

test("native pending commit ends at the next direct insertion with its own keydown", () => {
  for (const tail of [["ㅏ", "ㄴ"], ["ㅏㄴ"]]) {
    const f = directFixture();
    f.trigger("compositionstart");
    f.edit("insertCompositionText", "앞", 0, 0, { isComposing: true });
    f.trigger("compositionupdate", { data: "앞" });
    f.trigger("compositionend");
    ipadStroke(f, "ㅎ", "ㅎ", false, 71);
    f.tick();
    for (const data of tail) f.edit("insertText", data);
    f.key("Enter", 13);
    assert.deepEqual(f.chunks, ["앞", "한", "\r"]);
  }
});

test("a late native final insertion stays in the FIFO before an identical direct key", () => {
  const f = directFixture();
  f.trigger("compositionstart");
  f.trigger("compositionupdate", { data: "ㄱ" });
  f.trigger("compositionend");
  f.trigger("keydown", { key: "Process", keyCode: 229 });
  f.edit("insertText", "ㄱ"); // Supplies the pending native update.
  f.trigger("keyup", { key: "Process", keyCode: 229 });
  f.tick();
  f.edit("insertText", "ㄱ"); // A separate direct key at the new caret.
  f.edit("insertText", "ㅏ");
  f.key("Enter", 13);
  f.tick();
  assert.deepEqual(f.chunks, ["ㄱ", "가", "\r"]);
});

test("native final data and preview each take precedence over a matching jamo keydown", () => {
  for (const [preview, end, inserted] of [["ㅋ", "ㄱ", "ㄱ"], ["ㄱ", "ㅋ", "ㄱ"]]) {
    const f = directFixture();
    f.trigger("compositionstart");
    f.trigger("compositionupdate", { data: preview });
    f.trigger("compositionend", { data: end });
    ipadStroke(f, inserted, inserted, false, 82);
    assert.deepEqual(f.chunks, [inserted]);
    assert.equal(f.classes.has("active"), false);
    assert.deepEqual(f.traces, []);
  }
});

for (const screenReader of [false, true]) {
  test("direct keyup preserves a jamo without a DOM edit during native commit, screenReader=" + screenReader, () => {
    for (const [keypress, timer] of [[false, "after"], [true, "after"], [true, "during"], [true, "last"]]) {
      const f = directFixture(true, screenReader);
      f.trigger("compositionstart");
      f.edit("insertCompositionText", "앞", 0, 0, { isComposing: true });
      f.trigger("compositionupdate", { data: "앞" });
      f.trigger("compositionend", { data: "앞" });
      const key = { key: "ㅎ", keyCode: 71 };
      f.trigger("keydown", key);
      if (timer === "during") f.tick();
      if (keypress) f.trigger("keypress", { ...key, charCode: "ㅎ".charCodeAt(0) });
      f.trigger("keyup", key);
      assert.deepEqual(f.chunks, ["앞"]);
      assert.equal(f.view.textContent, "ㅎ");
      assert.equal(f.classes.has("active"), true);
      if (timer === "after") f.tick();
      f.key("ㅏ", 75);
      f.key("ㄴ", 83);
      f.tick();
      f.key("Enter", 13);
      assert.deepEqual(f.chunks, ["앞", "한", "\r"]);
    }
  });

  test("a separate matching key after a late native insertion starts direct input, screenReader=" + screenReader, () => {
    for (const nativeText of ["ㄱ", "그"]) {
      const f = directFixture(true, screenReader);
      f.trigger("compositionstart");
      f.trigger("compositionupdate", { data: "ㄱ" });
      f.trigger("compositionend", { data: nativeText });
      f.trigger("keydown", { key: "Process", keyCode: 229 });
      f.edit("insertText", nativeText);
      f.trigger("keyup", { key: "Process", keyCode: 229 });
      ipadStroke(f, "ㄱ", "ㄱ", false, 82);
      assert.deepEqual(f.chunks, [nativeText]);
      assert.equal(f.view.textContent, "ㄱ");
      f.edit("insertText", "ㅏ");
      f.key("Enter", 13);
      assert.deepEqual(f.chunks, [nativeText, "가", "\r"]);
    }
  });
}

test("Safari replacements after the native fallback preserve the following syllable", () => {
  for (const tickBeforeKey of [false, true]) {
    const f = directFixture();
    f.trigger("compositionstart");
    f.edit("insertCompositionText", "앞", 0, 0, { isComposing: true });
    f.trigger("compositionupdate", { data: "앞" });
    f.trigger("compositionend", { data: "앞" });
    f.edit("insertText", "ㅎ");
    if (tickBeforeKey) {
      f.tick();
      f.key("ㅎ", 229);
    } else {
      f.trigger("keydown", { key: "ㅎ", keyCode: 229 });
      f.trigger("keyup", { key: "ㅎ", keyCode: 229 });
    }
    f.tick();
    safariStroke(f, "하", true);
    safariStroke(f, "한", true);
    assert.equal(f.view.textContent, "한");
    f.key("Enter", 13);
    assert.equal(f.chunks.join(""), "ㅎ앞ㅎ한\r");
  }
});

test("screen reader mode keeps direct input and cursor preview", () => {
  for (const enabled of [false, true]) {
    const f = directFixture(true, enabled);
    strokes(f, "iPad", [han, geul]);
    assert.equal(f.view.textContent, "글");
    assert.equal(f.view.style.left, "24px");
    assert.equal(f.view.style.top, "32px");
    assert.equal(f.classes.has("active"), true);
    f.key("Enter", 13);
    assert.deepEqual(f.chunks, ["한", "글", "\r"]);
  }
});

test("disposing a terminal discards local preedit and pending 229 callbacks", () => {
  const old = directFixture(), current = directFixture();
  old.trigger("keydown", { key: "Process", keyCode: 229 });
  raw(old, "ㅎㅏㄴ");
  old.term.dispose();
  old.tick();
  assert.deepEqual(old.chunks, []);
  assert.equal(old.classes.has("active"), false);
  current.key("Enter", 13);
  assert.deepEqual(current.chunks, ["\r"]);
});

test("diagnostics report once per terminal with event classifications and no input text", () => {
  const f = directFixture();
  const letters = [...han, ...geul];
  [71, 75, 83, 82, 77, 70].forEach((code, i) => ipadStroke(f, ...letters[i], i % 3 > 0, code));
  f.key("Enter", 13);
  strokes(f, "Safari", [geul]);
  f.trigger("blur");
  assert.equal(f.traces.length, 1);
  assert.deepEqual(f.traces[0].slice(0, 3), [
    { e: "keydown", inputType: "", keyCode: null, isComposing: false, kind: "jamo" },
    { e: "keypress", inputType: "", keyCode: null, isComposing: false, kind: "jamo" },
    { e: "input", inputType: "insertText", keyCode: null, isComposing: false, kind: "jamo" },
  ]);
  assert.ok(f.traces[0].every(({ keyCode }) => keyCode === null));
  assert.ok(!/[ㄱ-ㅎㅏ-ㅣ가-힣]/.test(JSON.stringify(f.traces)));

  const sentinels = directFixture();
  ipadStroke(sentinels, "ㅎ", "ㅎ");
  safariStroke(sentinels, "하", true);
  sentinels.key("Enter", 13);
  assert.deepEqual([...new Set(sentinels.traces[0].map(({ keyCode }) => keyCode))], [0, null, 229]);
});
