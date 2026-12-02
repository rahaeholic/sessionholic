"use strict";

// xterm 6.0.0 compatibility: preserve queued composition commits under load.
// Based on the FIFO/range approach discussed in xtermjs/xterm.js #6089/#6090.
// xterm.js is Copyright (c) 2014-2026 The xterm.js authors, MIT licensed;
// its bundled license remains in vendor/xterm-LICENSE. Native IME events and
// candidate rendering stay with xterm. The direct-input fallback uses only
// reported Hangul text and never infers letters from physical key codes.
(function (root) {
  const installed = new WeakMap();
  const initials = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ";
  const vowels = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ";
  const finals = " ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ";
  const vowelPairs = { "ㅗㅏ": "ㅘ", "ㅗㅐ": "ㅙ", "ㅗㅣ": "ㅚ", "ㅜㅓ": "ㅝ", "ㅜㅔ": "ㅞ", "ㅜㅣ": "ㅟ", "ㅡㅣ": "ㅢ" };
  const finalPairs = { "ㄱㅅ": "ㄳ", "ㄴㅈ": "ㄵ", "ㄴㅎ": "ㄶ", "ㄹㄱ": "ㄺ", "ㄹㅁ": "ㄻ", "ㄹㅂ": "ㄼ", "ㄹㅅ": "ㄽ",
    "ㄹㅌ": "ㄾ", "ㄹㅍ": "ㄿ", "ㄹㅎ": "ㅀ", "ㅂㅅ": "ㅄ" };
  const split = Object.fromEntries(Object.entries({ ...vowelPairs, ...finalPairs }).map(([pair, char]) => [char, pair]));
  const jamo = /^[\u3131-\u318e]$/;
  const syllable = /^[가-힣]$/;
  const hangul = /^[\u3131-\u318e가-힣]+$/;
  function decompose(text) {
    const code = text.charCodeAt(0) - 0xac00;
    if (syllable.test(text)) return [initials[Math.floor(code / 588)], vowels[Math.floor(code / 28) % 21], finals[code % 28].trim()];
    if (text && vowels.includes(text)) return ["", text, ""];
    return [text, "", ""];
  }
  function compose(initial, vowel, final = "") {
    if (!initial || !vowel) return initial || vowel;
    return String.fromCharCode(0xac00 + initials.indexOf(initial) * 588 + vowels.indexOf(vowel) * 28 +
      (final ? finals.indexOf(final) : 0));
  }
  function appendJamo(text, next) {
    if (!text) return ["", next];
    const [initial, vowel, final] = decompose(text);
    if (vowels.includes(next)) {
      if (final) {
        const pair = split[final];
        return [compose(initial, vowel, pair?.[0]), compose(pair?.[1] || final, next)];
      }
      if (!vowel && initials.includes(initial)) return ["", compose(initial, next)];
      const combined = vowelPairs[vowel + next];
      if (combined) return ["", compose(initial, combined)];
    } else if (initial && vowel) {
      const combined = final ? finalPairs[final + next] : finals.includes(next) && next;
      if (combined) return ["", compose(initial, vowel, combined)];
    }
    return [text, next];
  }
  function removeJamo(text) {
    const [initial, vowel, final] = decompose(text);
    if (final) return compose(initial, vowel, split[final]?.[0]);
    if (vowel) return compose(initial, split[vowel]?.[0] || "");
    return split[initial]?.[0] || "";
  }

  function installDirect(term, helper, field, clock, flushNative, routeNativeInsertion, report) {
    const core = term._core, view = helper._compositionView, pasteTarget = term.element;
    if (typeof core._inputEvent !== "function" || typeof helper._handleAnyTextareaChanges !== "function" ||
        typeof helper.updateCompositionElements !== "function" || typeof field.addEventListener !== "function" ||
        !pasteTarget || !view?.classList || typeof field.setRangeText !== "function") return null;

    const inputEvent = core._inputEvent, positionView = helper.updateCompositionElements;
    const send = (text) => { if (text && !disposed) helper._coreService.triggerDataEvent(text, true); };
    let pending = "", keyJamo = "", browserSyllable = false, replacing = false;
    let range = null, backspaceEdit = false, disposed = false, revision = 0;
    let editedBeforeKey = false, directKeyDuringCommit = null, safariReplacementStart = null;
    let trace = report && [], usedFallback = false;
    const watches = new Set();
    const native = (event) => event.isComposing || helper.isComposing;
    const enabled = () => !field.readOnly;
    const inProgress = () => !!(pending || keyJamo);
    function reportTrace() {
      if (!usedFallback || !trace?.length) return;
      const events = trace;
      trace = null;
      report(events);
    }
    function record(type, event = {}, text = "") {
      if (!trace) return;
      const inputType = ["insertText", "insertReplacementText", "deleteContentBackward", "insertFromPaste"].includes(event.inputType)
        ? event.inputType : event.inputType ? "other" : "";
      // Keep only IME sentinel codes. Glyph and physical key codes can both reveal text.
      const keyCode = event.keyCode === 0 || event.keyCode === 229 ? event.keyCode : null;
      trace.push({ e: type, inputType, keyCode,
        isComposing: !!event.isComposing, kind: jamo.test(text) ? "jamo" : hangul.test(text) ? "hangul" : text ? "other" : "none" });
      if (trace.length >= 24) reportTrace();
    }
    // Use xterm's cursor geometry on render without changing its native IME state.
    helper.updateCompositionElements = function (...args) {
      if (!inProgress() || this._isComposing) return positionView.apply(this, args);
      this._isComposing = true;
      try { return positionView.call(this, true); }
      finally { this._isComposing = false; }
    };
    function preview() {
      const text = keyJamo ? appendJamo(pending, keyJamo)[1] : pending;
      view.textContent = text;
      if (text) {
        if (term.options.scrollOnUserInput && core.buffer.ybase !== core.buffer.ydisp) term.scrollToBottom();
        view.classList.add("active");
        helper.updateCompositionElements();
      } else view.classList.remove("active");
    }
    function settleKey() {
      if (!keyJamo) return;
      usedFallback = true;
      const [commit, next] = appendJamo(pending, keyJamo);
      pending = next;
      keyJamo = "";
      browserSyllable = replacing = false;
      if (commit) range = null;
      send(commit);
    }
    function beginKey(key) {
      settleKey();
      keyJamo = key;
      preview();
    }
    function flush(clearField = true, type) {
      if (type && (inProgress() || trace?.length)) record(type);
      if (inProgress()) {
        settleKey();
        const text = pending;
        pending = "";
        if (clearField && !helper.isComposing && !helper._isSendingComposition) field.value = "";
        preview();
        send(text);
      }
      range = null;
      browserSyllable = replacing = backspaceEdit = editedBeforeKey = false;
      directKeyDuringCommit = safariReplacementStart = null;
      reportTrace();
    }
    function erase(updateField) {
      const next = removeJamo(pending);
      if (updateField && range && field.value.slice(range.start, range.end) === range.text) {
        field.setRangeText(next, range.start, range.end, "end");
        range = next ? { start: range.start, end: range.start + next.length, text: next } : null;
      } else range = null;
      pending = next;
      if (!pending) browserSyllable = false;
      preview();
    }

    // xterm's 229 watcher would otherwise resend the textarea edits claimed by
    // this adapter. Preserve its other edits and the native composition FIFO.
    helper._handleAnyTextareaChanges = function () {
      if (inProgress()) return;
      const before = field.value, generation = revision;
      const timer = clock.setTimeout(() => {
        watches.delete(timer);
        if (disposed || revision !== generation || helper.isComposing || helper._isSendingComposition) return;
        const after = field.value, inserted = after.replace(before, "");
        helper._dataAlreadySent = inserted;
        if (after.length > before.length) send(inserted);
        else if (after.length < before.length) send("\x7f");
        else if (after !== before) send(after);
      }, 0);
      watches.add(timer);
    };
    core._inputEvent = function (event) {
      if (disposed) return false;
      const directKey = directKeyDuringCommit?.key;
      const replacementStart = safariReplacementStart;
      directKeyDuringCommit = safariReplacementStart = null;
      if (!enabled() || native(event)) return inputEvent.call(this, event);
      const data = event.data || "", type = event.inputType;
      const offset = field.selectionEnd - data.length;
      const safariReplacement = type === "insertReplacementText" && offset === replacementStart && hangul.test(data);
      if (helper._isSendingComposition) {
        // Keep xterm's native edits in the FIFO unless a distinct key and its
        // DOM insertion both establish that direct Hangul input has started.
        const route = type === "insertText" && data
          ? routeNativeInsertion(offset, data, jamo.test(data) && data === directKey) : "native";
        if (route !== "direct") {
          // The first unkeyed edit follows the native fallback. If Safari
          // subsequently replaces that same jamo, keep the resulting syllable.
          if ((route === "unkeyed" && jamo.test(data)) || safariReplacement) safariReplacementStart = offset;
          return inputEvent.call(this, event);
        }
      }
      if (type === "deleteContentBackward" && inProgress()) {
        revision++;
        record("input", event);
        if (keyJamo) replacing = true; // WebKit will insert the revised syllable for this key.
        else {
          erase(false);
          backspaceEdit = true;
        }
        return false;
      }
      const replacement = replacing || type === "insertReplacementText";
      const bareRun = type === "insertText" && !replacement && data.length > 1 && inProgress() && !/[가-힣]/.test(data);
      const koreanEdit = (type === "insertText" && (data.length === 1 || replacing || bareRun) ||
        type === "insertReplacementText" && (inProgress() || safariReplacement)) && hangul.test(data);
      if (koreanEdit) {
        usedFallback = true;
        editedBeforeKey = true;
        revision++;
        record("input", event, data);
        const previous = pending;
        const key = keyJamo;
        keyJamo = "";
        let commit = "";
        if (!bareRun && (replacement || !jamo.test(data) || browserSyllable)) {
          if (!replacement) commit = previous;
          else if (replacing && key && data.length === 1) {
            // Some WebKit sequences insert only the syllable after the moved
            // final. If both syllables arrive, the browser supplies the prefix.
            const [prefix, next] = appendJamo(previous, key);
            if (next === data) commit = prefix;
          }
          commit += data.slice(0, -1);
          pending = data.slice(-1);
          browserSyllable = replacement || syllable.test(data);
        } else {
          browserSyllable = false;
          for (const char of data) {
            const [prefix, next] = appendJamo(pending, char);
            commit += prefix;
            pending = next;
          }
        }
        replacing = false;
        backspaceEdit = replacement && !!previous && pending !== previous && pending === removeJamo(previous);
        const end = field.selectionEnd;
        let start = end - data.length;
        if (!commit && !replacement && !browserSyllable && range?.end === start) start = range.start;
        range = start >= 0 ? { start, end, text: field.value.slice(start, end) } : null;
        send(commit);
        preview();
        return false;
      }
      if (type === "insertText" && data && inProgress()) {
        revision++;
        record("input", event, data);
        flush(false);
        send(data);
        return false;
      }
      return inputEvent.call(this, event);
    };
    function keyEvent(event, next) {
      if (disposed) return false;
      const type = event.type;
      if (type === "keydown") {
        directKeyDuringCommit = null;
        if (event.keyCode !== 229) safariReplacementStart = null;
      }
      if (!enabled() || native(event)) return next(event);
      const key = type === "keypress" && event.charCode ? String.fromCharCode(event.charCode) : event.key || "";
      const chord = event.ctrlKey || event.metaKey || event.altKey;
      const backspace = key === "Backspace" || event.keyCode === 8;
      const waitingKey = directKeyDuringCommit;
      if ((type === "keypress" && key === waitingKey?.key) ||
          (type !== "keyup" && event.keyCode === 229 && safariReplacementStart !== null && !backspace)) {
        next(event);
        return false;
      }
      if (type === "keyup" && waitingKey &&
          (key === waitingKey.key || waitingKey.code && event.keyCode === waitingKey.code)) {
        directKeyDuringCommit = null;
        // A released direct key can arrive without a DOM edit. The native
        // portion still owns the current textarea; commit it before the jamo.
        flushNative();
        revision++;
        beginKey(waitingKey.key);
      }
      if (helper._isSendingComposition) {
        if (next(event) === false) return false;
        if (type === "keydown" && !chord && event.keyCode !== 229 && jamo.test(key)) {
          directKeyDuringCommit = { key, code: event.keyCode };
          return false;
        }
        return true;
      }
      const modifier = /^(Shift|Control|Alt|Meta|CapsLock|AltGraph)$/.test(key);
      const unknown = event.keyCode === 0 && (!key || key === "Unidentified" || key === "Process");
      if (type === "keyup") {
        if (inProgress()) record(type, event, key);
        settleKey();
        backspaceEdit = editedBeforeKey = false;
        return next(event);
      }
      if (type === "keydown" && event.keyCode !== 229) editedBeforeKey = false;
      if (type === "keydown" && !modifier && (chord || event.keyCode !== 229 && !unknown && !jamo.test(key) && !backspace)) {
        if (inProgress() || trace?.length) record(type, event, key.length === 1 ? key : "");
        flush();
      }
      if (next(event) === false) return false;
      if (modifier || chord) return true;
      // Safari also echoes the editor's own data as a key after the input.
      if (event.keyCode === 229 && editedBeforeKey && !backspace) {
        record(type, event, key);
        backspaceEdit = false;
        return false;
      }
      if (event.keyCode === 229 && !backspace && !jamo.test(key)) {
        if (inProgress()) record(type, event);
        backspaceEdit = false;
        return true;
      }
      if (type === "keydown" && backspace && (inProgress() || backspaceEdit)) {
        record(type, event);
        settleKey();
        if (!backspaceEdit) erase(true);
        backspaceEdit = false;
        event.preventDefault();
        return false;
      }
      if (!jamo.test(key) || (type !== "keydown" && type !== "keypress")) {
        if (type === "keypress" && inProgress()) flush();
        return true;
      }
      revision++;
      if (type === "keydown" || !keyJamo) beginKey(key);
      record(type, event, key);
      // Returning false bypasses xterm without cancelling WebKit's DOM edit.
      return false;
    }
    const blur = () => flush(true, "blur");
    const paste = (event) => {
      flush(true, "paste");
      // xterm handles clipboardData itself but does not cancel the DOM paste.
      if (enabled() && !term.options.screenReaderMode && event.clipboardData) event.preventDefault();
    };
    field.addEventListener("blur", blur, true);
    pasteTarget.addEventListener("paste", paste, true);
    return {
      keyEvent, flush,
      nativeStart() {
        revision++;
        keyJamo = "";
        if (!usedFallback && trace) trace.length = 0;
        flush(false);
      },
      dispose() {
        disposed = true;
        for (const timer of watches) clock.clearTimeout(timer);
        watches.clear();
        field.removeEventListener("blur", blur, true);
        pasteTarget.removeEventListener("paste", paste, true);
        if (inProgress()) {
          pending = keyJamo = "";
          preview();
        }
        reportTrace();
      },
    };
  }

  function install(term, clock = { setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: (id) => clearTimeout(id) }, report) {
    if (installed.has(term)) return true;
    const helper = term?._core?._compositionHelper, field = term?.textarea;
    if (!helper || helper._textarea !== field || typeof helper._isSendingComposition !== "boolean" ||
        typeof helper.compositionstart !== "function" || typeof helper.keydown !== "function" || typeof helper._finalizeComposition !== "function" ||
        !helper._compositionPosition || typeof helper._coreService?.triggerDataEvent !== "function") return false;
    const start = helper.compositionstart, keydown = helper.keydown, pending = [];
    let sentUpTo = 0, disposed = false, compositionEndData = "";
    // The vendor's compositionend listener calls the helper without the event.
    const noteCompositionEnd = (event) => { compositionEndData = event.data || ""; };
    field.addEventListener?.("compositionend", noteCompositionEnd, true);
    const markPending = () => { helper._isSendingComposition = pending.length > 0; };
    function emit(from, end) {
      if (disposed) return;
      const value = field.value, lo = Math.min(value.length, Math.max(0, from, sentUpTo));
      const hi = Math.min(value.length, Math.max(lo, end));
      const text = value.slice(lo, hi);
      sentUpTo = Math.max(sentUpTo, hi);
      if (text) helper._coreService.triggerDataEvent(text, true);
    }
    function send(commit) {
      const index = pending.indexOf(commit);
      if (index < 0 || disposed) return;
      pending.splice(index, 1); clock.clearTimeout(commit.timer); markPending();
      // Once another composition begins, its start is this commit's end. Do
      // not read through into that newer preedit while draining synchronously.
      const end = commit.end ?? field.value.length;
      emit(commit.start + commit.alreadySent, end);
    }
    const flush = () => { for (const commit of [...pending]) send(commit); };
    function routeInsertion(offset, data, hasKey) {
      const last = pending[pending.length - 1];
      if (!Number.isInteger(offset) || offset < last.start) return "native";
      const matches = data === last.endData || data === last.preview || data === last.nativeTail;
      if (offset < last.caret || (offset === last.caret && matches && !last.editComplete)) {
        if (matches) {
          last.caret = Math.max(last.caret, offset + data.length);
          last.editComplete = true;
        }
        return "native";
      }
      if (!hasKey) return matches ? "native" : "unkeyed";
      last.end = offset;
      flush();
      return "direct";
    }
    const direct = installDirect(term, helper, field, clock, flush, routeInsertion, report);
    const flushInput = () => { flush(); direct?.flush(); };
    helper.keydown = function (event) {
      // Native IME state is authoritative even when a browser supplies a real
      // letter keyCode rather than 229 for a vowel inside the same syllable.
      if (disposed || event.isComposing) return false;
      return keydown.call(this, event);
    };
    helper.compositionstart = function (...args) {
      if (disposed) return;
      compositionEndData = "";
      direct?.nativeStart();
      start.apply(this, args);
      const position = this._compositionPosition;
      if (pending.length) pending[pending.length - 1].end = position.start;
      sentUpTo = Math.min(sentUpTo, position.start);
      position.end = position.start;
    };
    helper._finalizeComposition = function (wait) {
      if (disposed) return;
      this._compositionView.classList.remove("active"); this._isComposing = false;
      const position = this._compositionPosition;
      if (!wait) {
        // Enter/control keys must follow every already committed syllable.
        // selectionEnd is current even if compositionupdate's timer is late.
        const end = Math.max(position.end, field.selectionEnd ?? field.value.length);
        flush(); emit(position.start, end); markPending();
        return;
      }
      const caret = field.selectionEnd ?? field.value.length;
      const edited = field.value.slice(position.start, caret);
      const preview = this._compositionView.textContent || "";
      const endData = compositionEndData;
      compositionEndData = "";
      const nativeText = endData || preview;
      const nativeTail = nativeText.startsWith(edited) ? nativeText.slice(edited.length) : "";
      const commit = { start: position.start, caret, endData, preview, nativeTail, end: null,
        editComplete: !!nativeText && edited === nativeText,
        alreadySent: (this._dataAlreadySent || "").length, timer: null };
      pending.push(commit); markPending();
      commit.timer = clock.setTimeout(() => send(commit), 0);
    };
    const dispose = () => {
      disposed = true;
      field.removeEventListener?.("compositionend", noteCompositionEnd, true);
      direct?.dispose();
      for (const commit of pending.splice(0)) clock.clearTimeout(commit.timer);
      markPending();
    };
    // Reset changes only the displayed terminal, not the native session. Flush
    // committed input first, keeping an active IME and its textarea intact.
    if (typeof term.reset === "function") {
      const reset = term.reset;
      term.reset = function (...args) { flush(); direct?.flush(true, "reset"); return reset.apply(this, args); };
    }
    if (typeof term.dispose === "function") {
      const originalDispose = term.dispose;
      term.dispose = function (...args) { dispose(); return originalDispose.apply(this, args); };
    }
    installed.set(term, { flush: flushInput, direct });
    return true;
  }
  const api = {
    install,
    flush: (term) => installed.get(term)?.flush(),
    keyEvent: (term, event, next) => installed.get(term)?.direct?.keyEvent(event, next) ?? next(event),
    composing: (term) => term?._core?._compositionHelper?.isComposing === true,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else if (root) root.SessionholicTerminalIme = api;
})(typeof window !== "undefined" ? window : null);
