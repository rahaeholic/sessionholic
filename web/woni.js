(() => {
  const $ = (id) => document.getElementById(id);
  const dialog = $("woni-dialog"), open = $("woni-open"), input = $("woni-input");
  const messages = $("woni-messages"), status = $("woni-status"), form = $("woni-form");
  const fileInput = $("woni-files"), attach = $("woni-attach"), filesBox = $("woni-attachments");
  const send = $("woni-send"), mic = $("woni-mic");
  const chatTab = $("woni-chat-tab"), workTab = $("woni-work-tab"), work = $("woni-work");
  const filterBox = $("woni-filter"), replyBox = $("woni-reply"), original = $("woni-original");
  const replyPicks = $("woni-reply-suggestions");
  let api, services = {}, timer, reading = false, sending = false, pending = null, epoch = 0;
  const resending = new Set();  // failed asks being resent (one request each)
  let attachments = [], uploading = false, uploadAbort = null, composing = false, compositionEndedAt = 0, authEpoch = 0;
  let replyTarget = null, filter = null, view = "chat", latestData = null, workData = null, workError = "";
  let mobileNavigation, activityBar;
  let archiveStale = false, archiveRevision = null;
  let pendingState = "uncertain";
  let sendRejection = "", restoredDecisionId = null;
  const rejectedDrafts = new Map();
  let enabled = false, focusId = null;
  // 개발 진행(/api/woni/progress)과 판단 확인함(/api/woni/judgment-queue)의 화면 상태. 둘 다 그 화면이 열려 있을 때만 읽는다.
  let progress = null, progressError = "", progressAt = 0, progressGen = 0, progressLoading = null, progressKey = null;
  let judgmentSummary = null, proposalCount = 0, judgmentSummaryAt = 0, judgmentSummaryGen = 0, judgmentEntryKey = null;
  let judgmentPast = false, judgmentCompany = "", judgmentDays = 0, judgmentPage = null, judgmentLoading = false, judgmentReadError = "";
  let judgmentGen = 0, judgmentCompleted = 0, judgmentProcessedFrom = 0, judgmentPending = null, judgmentSaving = false, judgmentSaveError = "";
  let judgmentExpanded = false, judgmentForm = null, principleSaving = null, principleError = "", judgmentKey = null;
  let judgmentPassage = null;  // 녹취 근거의 앞뒤 문맥: { key, loading, error, data }
  // The open message menu stays on its message when the conversation redraws.
  let menuKey = null;
  const foldOpen = new Set();  // 펼친 접는 구역 "chatId:번호": 다시 그려도 펼친 채로 둔다
  // Ryan One 1.40.0 ("여러개를 병렬로 지시하니까 이전 대화 찾기가 어렵네"): /api/woni holds Woni's latest 60 chats
  // (latestData, which the read mark and badges use). Earlier pages and an opened stream are kept apart and merged
  // by seq, Woni's position in its whole list, only to draw and to find a chat.
  const findBox = $("woni-find"), findOpen = $("woni-find-open");
  const chatIdPattern = /^[A-Za-z0-9_-]{1,100}$/, streamPattern = /^[a-z0-9-]{1,40}$/;
  let olderChats = [], streamChats = [], streamChatsFor = null, streamHasMore = false;
  let olderLoading = false, olderError = "", olderRetry = null, olderGen = 0, streamBackTo = null;
  // highlight: the row a jump marked for a moment ({ id, part }); shownRows: the rows drawn last, to find a row's place.
  let highlight = null, highlightTimer = 0, shownRows = [];
  const pendingKey = "sessionholic:woni:pending";
  const seenKey = "sessionholic:woni:seen";
  let seen = null, unread = new Set();
  // Woni's shared read mark: answers finished at or before it were seen in the Woni app or a board.
  let readThrough = null, serverRead = 0, readPosting = 0;
  // Ryan 2026-11-11 ("최근작업흐름에 옆에 1이 뜨는데 클릭해도 안 없어지는데"): one mark cannot pass an older unread answer of
  // another stream, so a stream opened alone gets its own mark ({stream: time}). Sent only to a Woni server that keeps them
  // (streamMarks): an older one would take the stream's time as everything read.
  let streamRead = Object.create(null), streamMarks = false, streamPosting = Object.create(null);
  const maxFile = 100 * 1024 * 1024, maxFiles = 10;
  const answerTimeFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  // Ryan 2026-11-10 (ChatGPT dots): Woni is the only speaker, so its messages carry no name.
  // Ryan 2026-11-10 17:25 ("원이 답변 시간도 표시", reversing the 00:26 no-time choice): Woni's answer shows its
  // finish time small at the bubble's end, as Ryan's sent time sits beside his. A centered line marks a new day
  // or a message Woni started (that line already has its time, so the alert bubble has none).
  const clockFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", hour: "numeric", minute: "2-digit", hour12: true });
  const dayKeyFormat = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });
  const weekdayFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", weekday: "long" });
  const shortWeekdayFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", weekday: "short" });

  function loadSeen() {
    try {
      const value = JSON.parse(sessionStorage.getItem(seenKey) || "null");
      seen = value && value.seen && typeof value.seen === "object" && !Array.isArray(value.seen) ? value.seen : null;
      unread = new Set(Array.isArray(value?.unread) ? value.unread.filter((id) => typeof id === "string") : []);
    } catch (_) { seen = null; unread = new Set(); }
    badge();
  }
  function saveSeen() {
    try { sessionStorage.setItem(seenKey, JSON.stringify({ seen, unread: [...unread] })); } catch (_) {}
  }
  function badge() {
    const count = unread.size, node = $("woni-unread");
    node.hidden = !count; node.textContent = count > 99 ? "99+" : String(count);
    open.setAttribute("aria-label", count ? `원이 열기, 새 답변 ${count}개` : "원이 열기");
  }
  function finishedAt(chat) {
    const at = Number(chat.finishedAt) > 0 ? Number(chat.finishedAt) : Number(chat.createdAt);
    return Number.isFinite(at) ? at : 0;
  }
  function readAt(chat) { return Math.max(readThrough ?? 0, Number(streamRead[chat?.stream]) || 0); }
  function takeStreamMarks(marks) {
    if (!marks || typeof marks !== "object" || Array.isArray(marks)) return;
    streamMarks = true;
    for (const [slug, at] of Object.entries(marks)) {
      if (streamPattern.test(slug) && Number.isFinite(at)) streamRead[slug] = Math.max(Number(streamRead[slug]) || 0, at);
    }
    for (const slug of Object.keys(streamRead)) if (streamRead[slug] <= (readThrough ?? 0)) delete streamRead[slug];
  }
  function observeReplies(data) {
    const chats = Array.isArray(data.chats) ? data.chats : [];
    const first = seen === null, next = Object.create(null), visible = dialog.open && view === "chat" && !document.hidden;
    // With Woni's shared mark an answer read in the Woni app is not new here; older Woni servers keep the per-tab baseline.
    const shared = typeof data.readThrough === "number" && Number.isFinite(data.readThrough);
    if (shared) { serverRead = Math.max(serverRead, data.readThrough); readThrough = Math.max(readThrough ?? 0, data.readThrough); takeStreamMarks(data.streamRead); }
    if (shared) unread = new Set();
    let arrived = false;
    for (const chat of chats) {
      if (typeof chat.id !== "string" || !/^[A-Za-z0-9_-]{1,100}$/.test(chat.id)) continue;
      const complete = chat.status === "complete" && !!chat.answer && chat.kind !== "alert";
      const shown = visible && (!filter || chat.stream === filter.id);
      next[chat.id] = complete;
      if (shared) {
        if (complete && !shown && finishedAt(chat) > readAt(chat)) {
          unread.add(chat.id);
          if (!first && seen[chat.id] !== true) arrived = true;
        }
        continue;
      }
      if (!first && complete && seen[chat.id] !== true) {
        if (!shown) { unread.add(chat.id); arrived = true; }
      }
      if (shown) unread.delete(chat.id);
    }
    for (const id of unread) if (!Object.prototype.hasOwnProperty.call(next, id)) unread.delete(id);
    seen = next; badge(); saveSeen();
    if (shared && visible) markVisibleRead();
    if (arrived && !document.hidden) services.toast?.("원이의 새 답변이 도착했어요. 원이 버튼에서 확인해 주세요.");
  }
  function markVisibleRead() {
    if (!latestData || document.hidden || view !== "chat") return;
    for (const chat of latestData.chats || []) if (!filter || chat.stream === filter.id) unread.delete(chat.id);
    badge(); saveSeen();
    if (readThrough === null) return;
    // Advance through answers in finish order; stop before an unread one hidden by a stream filter
    // (an answer its own stream's mark already covers is read, so it does not stop the walk).
    let through = readThrough;
    const finished = (latestData.chats || []).filter((chat) => !["queued", "running"].includes(chat.status))
      .map((chat) => [finishedAt(chat), !filter || chat.stream === filter.id || finishedAt(chat) <= (Number(streamRead[chat.stream]) || 0)])
      .sort((a, b) => a[0] - b[0]);
    for (const [at, shown] of finished) { if (at <= through) continue; if (!shown) break; through = at; }
    readThrough = through;
    if (through > serverRead && through > readPosting) postRead(through);
    // The stream on screen: everything in it that has finished is read, whatever other streams still hold.
    if (!filter || !streamMarks || !streamPattern.test(filter.id)) return;
    const mark = Math.max(0, ...loadedChats().filter((chat) => chat.stream === filter.id && !["queued", "running"].includes(chat.status)).map(finishedAt));
    if (mark > readAt({ stream: filter.id }) && mark > (Number(streamPosting[filter.id]) || 0)) postRead(mark, filter.id);
  }
  async function postRead(through, stream = null) {
    if (!api) return;
    const current = authEpoch;
    if (stream) streamPosting[stream] = through; else readPosting = through;
    try {
      const result = await api("/api/woni/read", { method: "POST", body: stream ? { through, stream } : { through } });
      if (current !== authEpoch) return;
      if (typeof result?.readThrough === "number") { serverRead = Math.max(serverRead, result.readThrough); readThrough = Math.max(readThrough ?? 0, result.readThrough); }
      takeStreamMarks(result?.streamRead);
      // The menu's new-answer counts come from the stream list: read it again now rather than within the minute.
      loadStreams();
    } catch (_) { /* the next check while the chat is open records it again */ }
    finally {
      if (stream) { if (streamPosting[stream] === through) delete streamPosting[stream]; }
      else if (readPosting === through) readPosting = 0;
    }
  }
  // Woni's 👉 line holds tap-to-send replies; the 🔊 line is for listening only. Neither is shown as answer text.
  function suggestedReplies(answer) {
    const line = String(answer || "").split("\n").find((item) => /^\s*👉/u.test(item));
    return line ? line.replace(/^\s*👉\uFE0F?/u, "").split("|").map((item) => item.trim()).filter(Boolean).slice(0, 3) : [];
  }
  function visibleAnswer(answer) {
    return String(answer || "").replace(/^[ \t]*(?:👉|🔊).*$/gmu, "").replace(/\n{3,}/g, "\n\n").trim();
  }
  // 답을 본문과 접는 구역으로 나눈다(라이언 2026-12-17 "참고했던 것들은 접어 놓고 보고 싶을 때만 펼쳐서", 원이 앱과 같은 규칙).
  // 줄 맨 앞 '▸ 제목'부터 다음 '▸'까지가 한 구역. '▸'이 없는 예전 답은 끝 두 문단 안의 '배울 개념·참고로·근거는' 문단부터 접는다.
  function answerLayers(text) {
    const paragraphs = (value) => String(value || "").split(/\n\s*\n/).map((item) => item.trim()).filter(Boolean);
    let body = [];
    const folds = [];
    for (const line of String(text || "").split("\n")) {
      // 제목은 30자 이하이고 문장 끝 부호로 끝나지 않는 줄만. '▸'으로 시작하는 보통 문장·목록은 본문에 남긴다.
      const head = line.match(/^\s*▸\s*(.{1,30}?)\s*$/u);
      if (head && !/[.?!。]$/u.test(head[1])) folds.push({ title: head[1], head: line, lines: [] });
      else if (folds.length) folds[folds.length - 1].lines.push(line);
      else body.push(line);
    }
    // 내용 없는 구역은 버리지 않고 그 줄을 본문 쪽에 되돌린다(글이 조용히 사라지지 않게).
    const kept = [];
    for (const fold of folds) {
      const parts = paragraphs(fold.lines.join("\n"));
      if (parts.length) kept.push({ title: fold.title, parts });
      else if (kept.length) kept[kept.length - 1].parts.push(fold.head.trim());
      else body.push(fold.head);
    }
    const bodyParts = paragraphs(body.join("\n"));
    if (folds.length) return { body: bodyParts, folds: kept };
    const cut = bodyParts.findIndex((part) => /^(?:#{1,6}\s*)?(배울 개념|참고로|근거는|확인한 자료)/u.test(part));
    if (cut <= 0 || cut < bodyParts.length - 2) return { body: bodyParts, folds: [] };
    const rest = bodyParts.slice(cut), learning = /^(?:#{1,6}\s*)?배울 개념/u.test(rest[0]);
    const parts = learning ? [rest[0].split("\n").slice(1).join("\n").trim(), ...rest.slice(1)].filter(Boolean) : rest;
    return { body: bodyParts.slice(0, cut), folds: [{ title: learning ? "배울 개념" : "참고", parts }] };
  }
  // 원이 답 본문: 첫 문단(결론)은 굵게, 접는 구역은 제목만 보이는 <details>로.
  function renderAnswer(content, text, chatId = "") {
    const layers = answerLayers(text);
    MessageFormat.render(content, layers.body.join("\n\n"));
    if (layers.body.length > 1) content.classList?.add("has-headline");
    layers.folds.forEach((fold, index) => {
      const details = el("details", "woni-answer-fold"), summary = el("summary", "", fold.title), inner = el("div", "woni-answer-fold-body");
      MessageFormat.render(inner, fold.parts.join("\n\n"));
      const key = `${chatId}:${index}`;
      if (chatId && foldOpen.has(key)) details.open = true;
      details.addEventListener("toggle", () => { if (details.open) foldOpen.add(key); else foldOpen.delete(key); });
      details.append(summary, inner);
      content.append(details);
    });
  }
  // target: the Woni answer being replied to. A suggestion tapped while replying to that answer goes as a reply to it.
  async function sendSuggestion(text, target = null) {
    if (restoredDecisionId || (replyTarget && (input.value || attachments.length))) {
      status.textContent = "작성 중인 답장을 먼저 보내거나 지워 주세요.";
      return;
    }
    if (pending || sending || uploading) { status.textContent = "이전 메시지의 전송 여부를 먼저 확인해 주세요."; return; }
    const reply = target ? { id: target.id, part: target.part } : null;
    savePending({ text, requestId: crypto.randomUUID(), ...(reply ? { replyTo: reply } : {}) });
    // The reply bar closes only when it was on this answer; a bar on another message stays for the composer.
    if (reply && replyTarget?.id === reply.id && replyTarget.part === reply.part) replyBox.hidden = true;
    leaveStream();
    const result = sendPending(); messages.scrollTop = messages.scrollHeight;
    await result;
  }

  // 누르면 곧바로 동작하는 선택지 줄을 공통 블록(choice, 화면 전용 x_instant·x_plain)으로 그린다. 서버가 주는 블록이 아니라
  // 원이의 기존 데이터(👉 줄, 저장한 빠른 답장, decisionReplies)를 화면에서 바꾼 것이라 동작은 onPick(그 항목)이 그대로 맡는다.
  // 선택지 id는 순번이다(같은 글이 두 번 있어도 섞이지 않는다). items: [{ label, recommended?, effect? }]
  function pickBlock(id, name, items, chips) {
    return { v: 1, type: "choice", id, status: "open", question: name, fallback: name, x_instant: true, x_plain: true, x_chips: chips,
      options: items.map((item, index) => ({ id: String(index), label: item.label,
        ...(item.recommended ? { recommended: true } : {}), ...(item.effect ? { effect: item.effect } : {}) })) };
  }
  function pickList(id, name, items, onPick, chips = true) {
    if (typeof AgentBlocks === "undefined") {  // 공통 블록 파일을 받지 못한 화면: 예전 모양의 버튼으로 같은 동작을 한다
      const box = el("div", "woni-suggestions"); box.setAttribute("aria-label", name);
      box.append(...items.map((item) => action(item.label, () => onPick(item))));
      return box;
    }
    const box = AgentBlocks.render([pickBlock(id, name, items, chips)], { onAction: ({ values }) => {
      const item = items[Number(values?.selected?.[0])];
      if (item) return onPick(item);
    } });
    box.className += " woni-picks";
    return box;
  }
  const textPicks = (texts) => texts.map((label) => ({ label }));

  function savedPending() {
    try { return JSON.parse(sessionStorage.getItem(pendingKey) || "null"); } catch (_) { return null; }
  }
  function savePending(value) {
    pending = value;
    try { if (value) sessionStorage.setItem(pendingKey, JSON.stringify(value)); else sessionStorage.removeItem(pendingKey); } catch (_) {}
  }
  function hasDraft() {
    return !!input.value || !!attachments.length || uploading || !!pending || !!replyTarget || rejectedDrafts.size > 0;
  }
  function restoreRejectedDraft(request, files) {
    input.value = request.text;
    attachments = files;
    const reply = request.replyTo;
    restoredDecisionId = reply?.decisionVersion ? reply.id : null;
    if (reply && !restoredDecisionId) {
      const chat = loadedChats().find((item) => item.id === reply.id);
      showChatReply(reply.id, reply.part, chat);
    }
  }
  function clearRestoredDecisionIfEmpty() {
    if (!input.value && !attachments.length) restoredDecisionId = null;
  }
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function action(label, fn) {
    const button = el("button", "", label); button.type = "button"; button.addEventListener("click", fn); return button;
  }
  const agentItems = [
    ["chat", "원이", "M20 11.5a8 8 0 0 1-8 8 8.6 8.6 0 0 1-3.4-.7L4 20l1.2-3.9A8 8 0 1 1 20 11.5ZM8.5 11.5h7"],
    ["gideon", "기디언", "m8 8-4 4 4 4M16 8l4 4-4 4M13.5 5l-3 14"],
    ["board", "하던일", "M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"],
    ["tasks", "할 일", "m3 7 2 2 4-4m-6 9 2 2 4-4m3-4h9m-9 7h9"],
    ["notes", "기록", "M5 9v6m4-9v12m3-15v18m3-15v12m4-9v6"],
  ];
  function makeAgentNav(active, select) {
    const nav = el("nav", "agent-mobile-nav"); nav.setAttribute("aria-label", "하던일 화면 이동");
    for (const [key, name, path] of agentItems) {
      const item = action(name, () => select(key)); item.dataset.destination = key;
      item.innerHTML = `<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg><span>${name}</span>`;
      if (key === active) item.setAttribute("aria-current", "page");
      nav.append(item);
    }
    return nav;
  }
  // The board's own Gideon entry button: missing or hidden means this screen cannot open Gideon.
  function gideonLaunch() {
    const target = document.querySelector?.(".gideon-launch");
    return target && !target.hidden ? target : null;
  }
  function openGideonPanel() {
    const target = gideonLaunch();
    if (!target) { notify("이 화면에서는 기디언을 열 수 없어요."); return; }
    dialog.close(); target.click();
  }
  // Gideon's own integration opens one task (SessionholicGideon.openTask). The hash is not touched: a fragment
  // navigation fires the board's popstate first, which would close the open conversation or arm the Android exit guard.
  // In a split pane each frame has its own Gideon, so this is always this frame's API.
  const gideonTaskPattern = /^[A-Za-z0-9_.:-]{1,64}$/, gideonHashPattern = /^#gideon(?:\/([A-Za-z0-9_.:-]{1,64}))?$/;
  function openGideonTask(id) {
    if (!gideonLaunch()) { notify("이 화면에서는 기디언을 열 수 없어요."); return; }
    const gideon = globalThis.SessionholicGideon;
    if (typeof gideon?.openTask !== "function") { openGideonPanel(); return; }  // an older Gideon: its list, without the task
    dialog.close(); gideon.openTask(id || null);
  }
  // A #gideon link in an answer that points at this board opens in this tab; any other link keeps its new tab.
  // Where Gideon cannot open here, the link keeps its new tab too.
  messages.addEventListener("click", (event) => {
    const link = event?.target?.closest?.("a[href]");
    if (!link || event.defaultPrevented || event.button > 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    let url;
    try { url = new URL(link.href, globalThis.location.href); } catch (_) { return; }
    const match = gideonHashPattern.exec(url.hash);
    if (url.origin !== globalThis.location.origin || !match || !gideonLaunch()) return;
    if (!["/", "/pane", globalThis.location.pathname].includes(url.pathname) || url.search) return;
    event.preventDefault(); openGideonTask(match[1]);
  });
  function answerTime(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) return null;
    const date = new Date(seconds * 1000);
    if (!Number.isFinite(date.getTime())) return null;
    const text = answerTimeFormat.format(date);
    const node = el("time", "woni-message-time", text);
    node.dateTime = date.toISOString(); node.setAttribute("aria-label", `답변 시각 ${text}`);
    return node;
  }
  function validSeconds(seconds) { return typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0; }
  function clockLabel(seconds) { return validSeconds(seconds) ? clockFormat.format(new Date(seconds * 1000)) : ""; }
  function dayNumber(seconds) {
    const [y, m, d] = dayKeyFormat.format(new Date(seconds * 1000)).split("-").map(Number);
    return Math.round(Date.UTC(y, m - 1, d) / 86400000);
  }
  function dayLabel(seconds, now = Date.now() / 1000) {
    const date = new Date(seconds * 1000), days = dayNumber(now) - dayNumber(seconds);
    if (days <= 0) return "오늘";
    if (days === 1) return "어제";
    if (days < 7) return weekdayFormat.format(date);
    const [y, m, d] = dayKeyFormat.format(date).split("-").map(Number);
    const sameYear = String(y) === dayKeyFormat.format(new Date(now * 1000)).slice(0, 4);
    return `${sameYear ? "" : `${y}년 `}${m}월 ${d}일 (${shortWeekdayFormat.format(date)})`;
  }
  // Ryan 2026-11-11 08:10 ("답이 가장 최신으로 왔으면 … 위에 온 답변을 내가 놓치게 되잖아"): Woni works on several
  // asks at once, so the list is drawn in rows, not chats. Ryan's ask is a row at createdAt, Woni's finished
  // answer (or failure) a row at finishedAt, a Woni alert only an answer row. An answer right after its own ask
  // is drawn with it as now ('merged'); one with other rows between is 'detached': it sits at its own time
  // (usually the bottom) quoting the ask, and the ask gets a link down to it. A working chat has only its ask row.
  // chats: oldest first (Woni's list order). Rows: { kind: question|answer|merged, id, at, detached, key }.
  function chatRows(chats) {
    const list = (Array.isArray(chats) ? chats : []).filter((chat) => typeof chat?.id === "string" && chat.id);
    const bySeq = list.every((chat) => Number.isInteger(chat.seq));
    const rows = []; let last = 0;
    list.forEach((chat, index) => {
      const order = bySeq ? chat.seq : index, alert = chat.kind === "alert";
      const finished = !["queued", "running"].includes(chat.status) && (!!chat.answer || ["failed", "interrupted"].includes(chat.status));
      const created = Number(chat.createdAt), done = Number(chat.finishedAt);
      // A missing time is not 0 (that would lift the row to the top): the ask without one takes its answer's time,
      // else the row before it; an answer is never before its ask.
      const asked = validSeconds(created) ? created : finished && validSeconds(done) ? done : last;
      if (!alert) rows.push({ kind: "question", id: chat.id, at: asked, order, part: 0 });
      if (alert || finished) rows.push({ kind: "answer", id: chat.id, at: Math.max(validSeconds(done) ? done : asked, asked), order, part: 1 });
      last = Math.max(last, asked);
    });
    // Time, then Woni's order, then a chat's own ask before its answer: the same list always gives the same rows.
    rows.sort((a, b) => a.at - b.at || a.order - b.order || a.part - b.part);
    const out = [];
    for (const row of rows) {
      const before = out.at(-1), own = row.kind === "answer" && before?.id === row.id && before.kind === "question";
      if (own) { before.kind = "merged"; before.key = `${row.id}:merged`; continue; }
      out.push({ kind: row.kind, id: row.id, at: row.at, detached: false, key: `${row.id}:${row.kind}` });
    }
    // Both halves of an ask whose answer went below other rows are marked: the ask shows the link, the answer the quote.
    const asks = new Map(out.filter((row) => row.kind === "question").map((row) => [row.id, row]));
    for (const row of out) if (row.kind === "answer" && asks.has(row.id)) { row.detached = true; asks.get(row.id).detached = true; }
    return out;
  }
  // The row a jump lands on: the ask (an alert has only its answer), or the answer when asked for and apart.
  function rowFor(rows, id, part = "question") {
    const own = rows.filter((row) => row.id === id);
    return own.find((row) => row.kind === part || row.kind === "merged") || own[0] || null;
  }
  // The bottom answer row (the answer that finished last) of the rows on screen carries the 👉 suggestions
  // (a stream shows its own bottom answer's, as in the Ryan One app).
  function latestRowId(rows) {
    return rows.filter((row) => row.kind !== "question").at(-1)?.id || null;
  }
  function latestAnswerId(chats) { return latestRowId(chatRows(chats)); }
  // What a message Woni started is (the publisher names it in chat.notice); an unnamed or unknown one is a plain 알림.
  const noticeLabels = new Map([["decision", "결정 필요"], ["deployed", "배포 완료"], ["result", "작업 결과"], ["todo", "할 일 알림"]]);
  function noticeLabel(chat) { return noticeLabels.get(chat?.notice) || "알림"; }
  const decisionResolved = (chat) => chat?.notice === "decision" && chat.noticeState === "resolved";
  // The small badge after an alert's time; only a decision needing an answer takes the accent colour, and a resolved
  // one says so next to it.
  function noticeBadges(chat) {
    const decision = chat?.notice === "decision", resolved = decisionResolved(chat);
    const badge = el("span", `woni-notice-badge${decision ? " is-decision" : ""}${resolved ? " is-resolved" : ""}`, noticeLabel(chat));
    return resolved ? [badge, el("span", "woni-notice-state", " 처리됨")] : [badge];  // the space keeps the two words apart for text and screen readers
  }
  function noticeDivider(text, chat) {
    const line = el("p", "woni-divider", chat ? `${text} ` : text);
    if (chat) line.append(...noticeBadges(chat));
    return line;
  }
  // Under an alert that names a Gideon task: opens that task in this tab. A decision asks for the decision (or its
  // progress once resolved), any other notice shows the result.
  function gideonOpenButton(chat) {
    if (typeof chat?.gideonTaskId !== "string" || !gideonTaskPattern.test(chat.gideonTaskId)) return null;
    const decision = chat.notice === "decision";
    const label = !decision ? "기디언에서 결과 보기" : decisionResolved(chat) ? "기디언에서 진행 보기" : "기디언에서 결정 열기";
    const node = action(label, () => openGideonTask(chat.gideonTaskId));
    node.className = "woni-gideon-open"; node.dataset.gideonTask = chat.gideonTaskId;
    return node;
  }
  // Row key -> { text, chat }: the first row of a day shows the day, a message Woni started shows its time (and its chat,
  // which draws the notice badge).
  function timeDividers(rows, chats, now = Date.now() / 1000) {
    const out = new Map(); let lastDay = null;
    for (const row of rows) {
      const at = row.at;
      if (!validSeconds(at)) continue;
      const day = dayNumber(at), newDay = day !== lastDay, alert = chats.get(row.id)?.kind === "alert";
      lastDay = day;
      if (alert) out.set(row.key, { text: `${newDay ? dayLabel(at, now) + " " : ""}${clockLabel(at)}`, chat: chats.get(row.id) });
      else if (newDay) out.set(row.key, { text: dayLabel(at, now) });
    }
    return out;
  }
  // Woni's answer time: the clock only (a day line above already names the day). An answer finished on another
  // day than its question (the day line follows the question) also says that day, as in the app: '11/9 오후 9:31'.
  function answerClock(chat) {
    const at = Number(chat?.finishedAt);
    if (!chat || chat.kind === "alert" || !chat.answer || !validSeconds(at)) return "";
    const asked = Number(chat.createdAt), clock = clockLabel(at);
    if (!validSeconds(asked) || dayNumber(asked) === dayNumber(at)) return clock;
    const [, m, d] = dayKeyFormat.format(new Date(at * 1000)).split("-").map(Number);
    return `${m}/${d} ${clock}`;
  }
  // Ryan 2026-11-10 ("토스트가 채팅창을 가려서 거슬림 … 더 빨리"): 2.5 seconds, 3.5 for more than 40 characters,
  // 5 when the notice offers an undo (none does in this window yet; the app's do).
  function toastMs(text, undo = false) {
    if (undo) return 5000;
    return [...String(text || "")].length > 40 ? 3500 : 2500;
  }
  // The board's toast sits under the modal window, so while it is open the same words also show inside it,
  // just above the composer (it moves up as the composer grows) instead of over the chat's last lines.
  let noticeTimer = 0;
  function notify(text) {
    services.toast?.(text);
    if (!dialog.open) return;
    const node = $("woni-notice"); node.textContent = text; node.hidden = false;
    clearTimeout(noticeTimer); noticeTimer = setTimeout(() => { node.hidden = true; }, toastMs(text));
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); notify("복사했어요."); }
    catch (_) { notify("복사하지 못했어요. 글자를 길게 눌러 선택해 주세요."); }
  }
  function setView(value) {
    view = value; const isChat = value === "chat";
    dialog.dataset.view = value;
    messages.hidden = !isChat; form.hidden = !isChat; work.hidden = value !== "work";
    tasksBox.hidden = value !== "tasks"; notesBox.hidden = value !== "notes"; findBox.hidden = value !== "find";
    judgmentBox.hidden = value !== "judgment";
    filterBox.hidden = !isChat || !filter;
    for (const [tab, name] of [[chatTab, "chat"], [tasksTab, "tasks"], [notesTab, "notes"], [workTab, "work"], [findOpen, "find"]]) tab.setAttribute("aria-pressed", String(value === name));
    original.hidden = true;
    if (mobileNavigation) for (const item of mobileNavigation.children) {
      if (item.dataset.destination === (["work", "find", "judgment"].includes(value) ? "chat" : value)) item.setAttribute("aria-current", "page");
      else item.setAttribute("aria-current", "false");
    }
    renderStatus();
    if (isChat && dialog.open) markVisibleRead();
    if (value === "work") { renderWork(); refresh(); loadProgress(); loadJudgmentSummary(); }
    if (value === "judgment") { renderJudgment(); loadJudgment(); }
    if (value === "tasks") { renderTasks(); loadTasks(); }
    if (value === "notes") { renderNotes(); if (!notes && !notesLoading) loadNotes(); }
    if (value === "find") { renderFind(); loadStreams(); }
    renderSide();
  }
  function showChatReply(id, part, chat) {
    // The reply bar quotes the answer as shown: the 👉 and 🔊 lines are left out (the 👉 ones come back as buttons below it).
    const answer = part === "answer";
    const excerpt = chat ? (answer ? visibleAnswer(chat.answer) || chat.answer : chat.text) || "" : "이전 메시지";
    replyTarget = { id, part, excerpt, suggestions: answer ? suggestedReplies(chat?.answer) : [] };
    replyBox.hidden = false;
    $("woni-reply-label").textContent = `${answer ? "원이 답변" : "라이언 메시지"}에 답글 · ${replyTarget.excerpt}`;
    renderReplyPicks();
  }
  function setReply(chat, part) {
    if (pending) { status.textContent = "이전 메시지의 전송 여부를 먼저 확인해 주세요."; return; }
    showChatReply(chat.id, part, chat);
    setView("chat"); input.focus?.();
  }
  // Ryan 2026-11-10: "이전 답변에 답글 남길 때도 추천답변 뜨게 해줘" (same as Ryan One app 1.38.1).
  // Replying to an earlier Woni answer shows its 👉 suggestions under the reply bar; a tap sends one as a reply to it.
  // The latest answer already has them under its bubble, so they are not repeated here.
  function renderReplyPicks() {
    const target = replyTarget, latest = shownRows.length ? latestRowId(shownRows) : latestAnswerId(latestData?.chats);
    const picks = target?.part === "answer" && !pending && !replyBox.hidden && target.id !== latest ? target.suggestions || [] : [];
    const revision = JSON.stringify([picks.length ? target.id : null, picks]);
    if (replyPicks.dataset.revision === revision) return;
    replyPicks.dataset.revision = revision;
    replyPicks.replaceChildren(...(picks.length ? [pickList(`reply:${target.id}`, "이 답의 추천 답장", textPicks(picks), (item) => sendSuggestion(item.label, target))] : []));
    replyPicks.hidden = !picks.length;
  }
  async function showOriginal(id) {
    const current = epoch;
    original.hidden = false; original.replaceChildren(el("p", "", "원문을 불러오고 있어요."));
    try {
      const chat = loadedChats().find((item) => item.id === id) || await api(`/api/woni/chat?${new URLSearchParams({ id })}`);
      if (current !== epoch || !dialog.open) return;
      const block = el("div", "", [chat.text, chat.answer].filter(Boolean).join("\n\n"));
      original.replaceChildren(el("strong", "", "원문"), block, action("답글 달기", () => setReply(chat, chat.answer ? "answer" : "question")), action("닫기", () => { original.hidden = true; }));
    } catch (_) { if (current === epoch && dialog.open) original.replaceChildren(el("p", "", "원문을 불러오지 못했어요."), action("닫기", () => { original.hidden = true; })); }
  }
  // The ask's first line for a detached answer's quote (the line is cut to one row by style.css).
  function firstLine(chat) {
    const line = String(chat?.text || "").split("\n").map((item) => item.trim()).find(Boolean);
    return line || (chat?.attachments?.length ? "첨부 파일" : "질문");
  }
  // Under an ask whose answer is further down: '답은 아래에 · 오후 8:32 ↓', a tap goes to that answer.
  function answerLink(chat) {
    const at = answerClock(chat) || clockLabel(Number(chat.finishedAt));
    const link = el("button", "woni-answer-link", `답은 아래에${at ? ` · ${at}` : ""} ↓`);
    link.type = "button"; link.setAttribute("aria-label", "답으로 이동");
    link.addEventListener("click", () => jumpTo(chat.id, "answer", true));
    return link;
  }
  // tagFor: the chat whose stream name goes under this Woni bubble (also under a working or failed one, which has no menu).
  // askOf: a detached answer's chat, quoted above the bubble. link: the line under an ask whose answer went below.
  // after: a node right under the bubble text (an answer's common blocks).
  function row(role, text, files = [], chat = null, tagFor = null, { askOf = null, link = null, after = null, fold = false } = {}) {
    // The speaker name stays for screen readers only; the bubble side and colour show who is talking.
    const article = el("article", `woni-message ${role}`), label = el("span", "sr-only", role === "user" ? "라이언" : "원이");
    if (chat?.kind === "alert") article.dataset.announcement = "true";
    const content = el("div", "woni-message-body");
    if (role === "user" && chat?.replyTo) {
      const quote = el("button", "woni-message-quote", `↩ ${chat.replyTo.who || "원문"} · ${chat.replyTo.excerpt || "원문 보기"}`);
      quote.type = "button"; quote.addEventListener("click", () => showOriginal(chat.replyTo.id));
      article.append(quote);
    }
    if (askOf) {
      // The same quote as a reply's, one line: it goes back up to the ask this answer belongs to.
      const quote = el("button", "woni-message-quote is-ask", `↩ 라이언 · ${firstLine(askOf)}`);
      quote.type = "button"; quote.setAttribute("aria-label", "원래 질문으로 이동");
      quote.addEventListener("click", () => jumpTo(askOf.id, "question", true));
      article.append(quote);
    }
    // 접기·굵은 결론은 끝난 원이 답에만(진행 중·실패 말풍선은 예전처럼 그대로).
    if (role === "assistant" && typeof MessageFormat !== "undefined") { if (fold) renderAnswer(content, text, chat?.id || ""); else MessageFormat.render(content, text); }
    else content.textContent = text;
    article.append(label);
    const sent = role === "user" ? clockLabel(Number(chat?.createdAt)) : "";
    if (sent) {
      const line = el("div", "woni-message-line"), time = el("time", "woni-sent-time", sent);
      time.dateTime = new Date(Number(chat.createdAt) * 1000).toISOString(); time.setAttribute("aria-label", `보낸 시각 ${sent}`);
      line.append(time, content); article.append(line);
    } else article.append(content);
    if (after) { article.append(after); if (!String(text || "").trim()) content.hidden = true; }
    if (link) article.append(link);
    const gideon = role === "assistant" && chat?.kind === "alert" ? gideonOpenButton(chat) : null;
    if (gideon) article.append(gideon);
    const answered = role === "assistant" ? answerClock(chat) : "";
    if (answered) {
      const time = el("time", "woni-answer-time", answered);
      time.dateTime = new Date(Number(chat.finishedAt) * 1000).toISOString(); time.setAttribute("aria-label", `답한 시각 ${answered}`);
      article.append(time);
    }
    const tag = tagFor && streamTag(tagFor);
    if (tag) article.append(tag);
    if (files.length) {
      const list = el("div", "woni-message-files");
      for (const file of files) list.append(el("span", "woni-message-file", file.name || "첨부 파일"));
      article.append(list);
    }
    if (chat?.id) {
      // Reply, copy, stream and the answer time are one tap away instead of under every message.
      const key = `${chat.id}:${role}`, part = role === "user" ? "question" : "answer";
      const actions = el("div", "woni-message-actions");
      actions.append(action("답글", () => { menuKey = null; setReply(chat, part); }));
      actions.append(action("복사", () => { copyText(role === "user" ? chat.text || "" : visibleAnswer(chat.answer) || chat.answer || ""); }));
      if (chat.stream && chat.streamTitle) actions.append(action(`이 흐름만 보기 · ${chat.streamTitle}`, () => openStream(chat.stream, chat.streamTitle)));
      if (role === "assistant" && chat.answer) {
        const time = answerTime(chat.finishedAt);
        if (time) actions.append(time);
      }
      article.append(actions);
      if (menuKey === key) article.className += " is-open";
      content.setAttribute("aria-expanded", String(menuKey === key));
      article.addEventListener("click", (event) => {
        // 블록 안(입력칸·선택·표)을 누른 것은 메뉴를 열지 않는다: 다시 그리면 입력 중인 칸의 초점이 빠진다.
        if (event?.target?.closest?.("a, button, .agent-blocks, summary, details")) return;  // 접는 구역을 펼칠 때 메뉴를 열지 않는다
        if (globalThis.getSelection?.()?.toString()) return;  // dragging to select text is not a tap
        menuKey = menuKey === key ? null : key;
        if (latestData) show(latestData);
      });
    }
    if (chat?.id) article.dataset.chatId = chat.id;
    return article;
  }
  function canAttach() {
    // While a first decision reply is in flight, new files belong to the next draft.
    return (!pending && !sending) || (pendingState === "sending" && sending && !!pending?.replyTo?.decisionVersion);
  }
  function renderAttachments() {
    const editable = canAttach();
    const sentIds = new Set(pending?.attachments || []);
    const draftFiles = pending && editable ? attachments.filter((item) => !sentIds.has(item.id)) : attachments;
    const nodes = draftFiles.map((item) => {
      const chip = el("span", "woni-file");
      let detail = item.state === "uploading" ? ` · 올리는 중 ${Math.round((item.progress || 0) * 100)}%`
        : item.state === "waiting" ? " · 대기 중" : item.state === "failed" ? " · 실패" : "";
      chip.append(el("span", "woni-file-name", item.name + detail));
      if (item.state === "failed") {
        const retry = el("button", "woni-file-remove", "다시 올리기");
        retry.type = "button"; retry.addEventListener("click", () => { item.state = "waiting"; uploadFiles(); });
        chip.append(retry);
      }
      const remove = el("button", "woni-file-remove", "×");
      remove.type = "button"; remove.disabled = !editable || item.state === "uploading";
      remove.setAttribute("aria-label", `${item.name} 첨부 제거`);
      remove.addEventListener("click", () => {
        attachments = attachments.filter((one) => one !== item);
        clearRestoredDecisionIfEmpty();
        renderAttachments();
      });
      chip.append(remove); return chip;
    });
    filesBox.replaceChildren(...nodes);
    filesBox.hidden = (!!pending && !editable) || !nodes.length;
    quick.disabled = !!pending || sending || uploading;
    attach.disabled = !editable || attachments.length >= maxFiles;
    send.disabled = sending || uploading || !!pending;
    send.textContent = sending ? "전송 중…" : pending ? (pendingState === "uncertain" ? "전송 확인 필요" : "확인 중…") : "보내기";
  }
  async function uploadFiles() {
    if (uploading || !services.upload) return;
    uploading = true; uploadAbort = new AbortController();
    const current = authEpoch;
    try {
      while (attachments.some((item) => item.state === "waiting")) {
        const item = attachments.find((one) => one.state === "waiting");
        item.state = "uploading"; item.progress = 0; renderAttachments();
        try {
          const result = await services.upload(item.file, (ratio) => { item.progress = ratio; renderAttachments(); }, uploadAbort.signal);
          if (current !== authEpoch) return;
          Object.assign(item, result, { state: "ready", file: null });
        } catch (error) {
          if (current !== authEpoch) return;
          item.state = "failed";
          status.textContent = error.message || "파일을 올리지 못했어요. 다시 올리거나 제거해 주세요.";
        }
        renderAttachments();
      }
    } finally { uploading = false; uploadAbort = null; renderAttachments(); }
  }
  function addFiles(files) {
    if (!canAttach()) { status.textContent = "먼저 이전 메시지의 전송 여부를 확인해 주세요."; return; }
    const selected = Array.from(files || []);
    if (attachments.length + selected.length > maxFiles) { status.textContent = `첨부는 한 번에 ${maxFiles}개까지예요.`; return; }
    for (const file of selected) {
      if (!file.size || file.size > maxFile) { status.textContent = `${file.name || "파일"}: 100MB 이하의 파일을 선택해 주세요.`; continue; }
      attachments.push({ name: file.name || "첨부 파일", file, state: "waiting" });
    }
    renderAttachments(); uploadFiles();
  }
  async function showWorkerResult(batch, task) {
    const current = epoch;
    original.hidden = false; original.replaceChildren(el("p", "", "작업 결과를 불러오고 있어요."));
    try {
      const query = new URLSearchParams({ batch: String(batch.id), n: String(task.n) });
      const result = await api(`/api/woni/worker-result?${query}`);
      if (current !== epoch || !dialog.open) return;
      original.replaceChildren(el("strong", "", task.title || "작업 결과"), el("div", "", result.text || "결과가 없어요."),
        ...(result.truncated ? [el("p", "", "결과의 앞부분만 표시합니다.")] : []), action("닫기", () => { original.hidden = true; }));
    } catch (_) { if (current === epoch && dialog.open) original.replaceChildren(el("p", "", "작업 결과를 불러오지 못했어요."), action("닫기", () => { original.hidden = true; })); }
  }
  // 2026-11-21 라이언 "원이·기디언 같은 디자인시스템": 작업도 기디언과 같은 한 줄 행(상태 점 · 제목 · 시각, 둘째 줄 지금 상태).
  function workTime(item) {
    const at = Number(item.finishedAt) || Number(item.updatedAt) || Number(item.createdAt) || 0;
    if (!validSeconds(at)) return "";
    return dayKeyFormat.format(new Date(at * 1000)) === dayKeyFormat.format(new Date()) ? clockLabel(at)
      : `${Number(dayKeyFormat.format(new Date(at * 1000)).slice(5, 7))}/${Number(dayKeyFormat.format(new Date(at * 1000)).slice(8, 10))}`;
  }
  const archivePanel = el("section", "woni-archive-card"), workActivity = el("div", "woni-work-activity");
  const delegatedPanel = el("section", "woni-delegated");
  delegatedPanel.setAttribute("aria-label", "원이에게 맡긴 일");
  archivePanel.hidden = true;
  const progressPanel = el("section", "woni-progress"), judgmentEntry = el("button", "woni-judgment-entry");
  progressPanel.setAttribute("aria-label", "개발 진행"); progressPanel.hidden = true; judgmentEntry.type = "button";
  work.append(progressPanel, judgmentEntry, delegatedPanel, archivePanel, workActivity);
  // 2026-11-30 라이언 "웹에서도 원이의 맡긴 일을 앱과 같은 형태로": 라이언원 1.60.26과 같은 결과 중심 카드.
  // 접힌 카드는 결과 한 줄, 펼치면 결과·다음에 할 일, 원이의 작업 기록·하위 작업은 '작업 기록 보기' 뒤, 끝난 일은 아래 접힌 묶음.
  const delegatedOpen = new Set(), delegatedDetails = new Set();
  let delegatedClosedShown = false, delegatedRevision = null;
  const delegatedLabels = { decision: "결정 필요", blocked: "확인 중", running: "진행 중", complete: "완료", stopped: "중단" };
  const delegatedClosed = (row) => row.status === "complete" || row.status === "stopped";
  const clarifyReply = { label: "쉽게 다시 정리해 줘",
    draft: "작업은 그대로 두고, 지금 내가 결정할 것과 각 선택을 하면 달라지는 점을 쉬운 말로 정리해 줘. 가능하면 추천과 이유도 알려줘." };
  function delegatedDecision(row) {
    const replies = row.decisionReplies || [];
    if (replies.length) return { question: row.result || "", replies: [...replies, clarifyReply] };
    return { question: row.result || "원이에게 결정할 내용을 다시 정리해 달라고 할 수 있어요.",
      replies: [clarifyReply, { label: "일단 보류해 줘", draft: "이 건은 결정을 보류할게. 새 조치는 시작하지 말아 줘." }] };
  }
  function nextCheckLabel(at) {
    if (!validSeconds(Number(at))) return "";
    const date = new Date(Number(at) * 1000), day = dayKeyFormat.format(date);
    return `다음 확인 ${Number(day.slice(5, 7))}/${Number(day.slice(8, 10))} ${clockLabel(Number(at))}`;
  }
  function replyToDelegated(row, draft) {
    const reuseDraft = restoredDecisionId === row.id;
    const conflictsWithDraft = reuseDraft ? draft && draft !== input.value : input.value.trim() || attachments.length;
    if (uploading || pending || replyTarget || conflictsWithDraft) {
      notify("작성 중인 대화를 먼저 정리해 주세요.");
      return;
    }
    if (!reuseDraft) input.value = draft || "";
    replyTarget = { id: row.id, part: "question", decisionVersion: row.decisionVersion, excerpt: row.title || "맡긴 일", suggestions: [] };
    replyBox.hidden = false;
    $("woni-reply-label").textContent = `맡긴 일 결정에 답장 · ${replyTarget.excerpt}`;
    renderReplyPicks();
    leaveStream(); setView("chat"); input.focus?.();
  }
  function delegatedCard(row, compact) {
    const open = delegatedOpen.has(row.id), details = delegatedDetails.has(row.id);
    const decision = row.status === "decision" ? delegatedDecision(row) : null;
    const card = el("article", "woni-delegated-card"); card.dataset.state = row.status;
    const head = el("button", "woni-delegated-head"); head.type = "button";
    head.setAttribute("aria-expanded", String(open));
    head.append(el("small", "", delegatedLabels[row.status] || "진행 중"), el("strong", "", row.title || "맡긴 일"));
    head.addEventListener("click", () => { if (open) delegatedOpen.delete(row.id); else delegatedOpen.add(row.id); renderDelegated(); });
    card.append(head);
    const headline = decision ? decision.question : (row.result || "").trim() || (row.reason || "").trim();
    if (!open && headline) { const line = el("p", "woni-delegated-headline", headline); line.dataset.lines = compact ? "1" : "2"; card.append(line); }
    const footer = [!decision && !delegatedClosed(row) ? "라이언 할 일 없음" : "", nextCheckLabel(row.nextCheckAt)].filter(Boolean).join(" · ");
    if (footer) card.append(el("small", "woni-delegated-footer", footer));
    if (!open) return card;
    const body = el("div", "woni-delegated-body");
    if (decision) {
      body.append(el("h4", "", "정할 내용"), el("p", "woni-delegated-question", decision.question));
      if (row.reason) body.append(el("h4", "", "왜 결정이 필요한가요?"), el("p", "", row.reason));
      body.append(el("h4", "", "추천 답장"), el("small", "", "고른 답장은 대화 입력창에서 수정한 뒤 보낼 수 있어요."));
      // 고르면 보내지 않고 입력창에 그 답장을 채운다(지금과 같다). 맨 끝 '직접 답장 쓰기'는 빈 답장으로 연다.
      const options = [...decision.replies.map((option) => ({ label: option.label, recommended: option.recommended === true, effect: option.detail, draft: option.draft })),
        { label: "직접 답장 쓰기", draft: "" }];
      body.append(pickList(`decision:${row.id}`, "추천 답장", options, (option) => replyToDelegated(row, option.draft), false));
    } else {
      if (row.result) body.append(el("h4", "", "결과"), el("p", "", row.result));
      if (row.reason) body.append(el("h4", "", delegatedClosed(row) ? "판단" : "다음에 할 일"), el("p", "", row.reason));
    }
    const toggle = action(details ? "작업 기록 접기" : "작업 기록 보기", () => {
      if (details) delegatedDetails.delete(row.id); else delegatedDetails.add(row.id); renderDelegated();
    });
    toggle.setAttribute("aria-expanded", String(details)); body.append(toggle);
    if (details) {
      const log = el("div", "woni-delegated-log");
      if (row.work) log.append(el("p", "", row.work));
      if (row.recovery) log.append(el("p", "", `복구 · ${row.recovery}`));
      const jobs = row.jobs || [], finished = jobs.filter((job) => job.status === "done" || job.status === "cancelled").length;
      for (const job of jobs) {
        if (job.status === "done" || job.status === "cancelled") continue;
        const state = ["failed", "error", "lost", "timeout"].includes(job.status) ? "실행 확인 필요" : job.status === "running" ? "실행 중" : "시작 대기";
        log.append(el("p", "woni-delegated-job", `${job.title || "하위 작업"} · ${state}`));
      }
      if (finished) log.append(el("p", "", `끝난 하위 작업 ${finished}개`));
      body.append(log);
    }
    body.append(action("원래 지시 보기", () => { leaveStream(); jumpTo(row.id); }));
    card.append(body);
    return card;
  }
  function renderDelegated() {
    const data = latestData?.delegatedWork;
    const revision = JSON.stringify([data, [...delegatedOpen], [...delegatedDetails], delegatedClosedShown, archiveStale]);
    if (delegatedRevision === revision) return;
    delegatedRevision = revision;
    delegatedPanel.hidden = !data;
    if (!data) { delegatedPanel.replaceChildren(); return; }
    const rows = data.items || [], rank = { decision: 0, blocked: 1 };
    const openRows = rows.filter((row) => !delegatedClosed(row)).sort((a, b) => (rank[a.status] ?? 2) - (rank[b.status] ?? 2));
    const closedRows = rows.filter(delegatedClosed);
    const summary = [["running", "진행 중"], ["blocked", "확인 중"], ["decision", "결정 필요"]]
      .map(([status, label]) => [label, rows.filter((row) => row.status === status).length]).filter(([, n]) => n).map(([label, n]) => `${label} ${n}건`);
    const nodes = [el("h3", "agent-caption", `맡긴 일${summary.length ? " · " + summary.join(" · ") : ""}`)];
    if (archiveStale) nodes.push(el("p", "woni-status", "이전에 확인한 현황이에요."));
    if (!rows.length) nodes.push(el("p", "agent-empty", "아직 맡긴 일이 없어요."));
    else if (!openRows.length) nodes.push(el("p", "agent-empty", "진행 중인 일이 없어요."));
    for (const row of openRows) nodes.push(delegatedCard(row, false));
    if (closedRows.length) {
      const toggle = el("button", "woni-delegated-closed", `끝난 일 ${closedRows.length}건`); toggle.type = "button";
      toggle.setAttribute("aria-expanded", String(delegatedClosedShown));
      toggle.addEventListener("click", () => { delegatedClosedShown = !delegatedClosedShown; renderDelegated(); });
      nodes.push(toggle);
      if (delegatedClosedShown) for (const row of closedRows) nodes.push(delegatedCard(row, true));
    }
    delegatedPanel.replaceChildren(...nodes);
  }
  function renderArchiveFollowup() {
    const card = latestData?.archiveFollowup;
    const revision = JSON.stringify([card, archiveStale]);
    if (archiveRevision === revision) return;
    archiveRevision = revision;
    archivePanel.hidden = !card;
    if (!card) { archivePanel.replaceChildren(); return; }
    const label = (archiveStale ? "이전 확인 · " : "") + card.status;
    const nodes = [el("h3", "", card.title), el("strong", "", label), el("p", "", card.summary)];
    if (card.evidence) nodes.push(el("small", "", card.evidence));
    if (card.draft && !archiveStale) nodes.push(action("원이 대화에 붙이기", () => {
      if (input.value.trim() || attachments.length || uploading || pending || replyTarget) {
        notify("작성 중인 대화를 먼저 정리해 주세요.");
        return;
      }
      input.value = card.draft;
      leaveStream(); setView("chat"); redraw(); input.focus?.();
    }));
    archivePanel.replaceChildren(...nodes);
  }
  function renderWork() {
    renderProgress(); renderJudgmentEntry();
    renderDelegated();
    renderArchiveFollowup();
    const nodes = [];
    if (workError) nodes.push(el("p", "woni-status", workData ? "연결을 확인하지 못해 이전 작업 현황을 보여 줍니다." : workError));
    if (!workData) { if (!workError) nodes.push(el("p", "woni-status", "작업 현황을 불러오고 있어요.")); workActivity.replaceChildren(...nodes); return; }
    const running = [...(workData.running || []), ...(workData.loose || [])];
    const groups = [["지금", running], ["최근 24시간", workData.recent || []]];
    for (const [title, rows] of groups) {
      if (!rows.length && title !== "지금") continue;
      nodes.push(el("h3", "agent-caption", rows.length ? `${title} ${rows.length}` : title));
      if (!rows.length) { nodes.push(el("p", "agent-empty", "지금 진행 중인 원이 작업이 없어요.")); continue; }
      const group = el("div", "agent-group");
      for (const item of rows) {
        const busy = item.status === "queued" || item.status === "running";
        const state = item.status === "queued" ? "순서를 기다리고 있어요" : item.status === "running" ? (item.progress || "작업하고 있어요")
          : item.status === "complete" ? "답변 완료" : "확인이 필요해요";
        const row = el("button", "agent-row"); row.type = "button";
        row.dataset.state = busy ? "progress" : item.status === "complete" ? "done" : "wait";
        const title = item.streamTitle || item.text || "원이 작업";
        row.append(el("strong", "", title), el("span", "", item.streamTitle && item.text ? `${state} · ${item.text}` : state), el("small", "", workTime(item)));
        row.setAttribute("aria-label", `${title}, ${state}${item.id ? ", 대화에서 이어보기" : ""}`);
        if (item.id) row.addEventListener("click", () => { leaveStream(); jumpTo(item.id); }); else row.disabled = true;
        const wrapper = el("div", "agent-item"); wrapper.append(row);
        const subtasks = [];
        for (const batch of item.batches || []) for (const task of batch.tasks || []) {
          const label = `${task.title || "하위 작업"} · ${{ queued: "대기", waiting: "자리 대기", running: "진행 중", ok: "완료", error: "오류", timeout: "시간 초과", stopped: "중단됨", busy: "시작 못 함" }[task.status] || "상태 확인 필요"}`;
          subtasks.push(task.status === "ok" ? action(label + " · 결과 보기", () => showWorkerResult(batch, task)) : el("span", "agent-empty", label));
        }
        if (subtasks.length) { const box = el("div", "agent-subtasks"); box.append(...subtasks); wrapper.append(box); }
        group.append(wrapper);
      }
      nodes.push(group);
    }
    workActivity.replaceChildren(...nodes);
  }

  // Ryan 2026-11-10: "할일, 시킨일 등. 기록 노트 원문 정도는 볼 필요도 있고" — the Ryan One app's to-do and record
  // screens inside this window. Rules: docs/plan/2026-11-10-woni-panels.md. Inputs and switches stay in place
  // across refreshes; only rows that changed are drawn again.
  const tasksBox = $("woni-tasks"), notesBox = $("woni-notes"), tasksTab = $("woni-tasks-tab"), notesTab = $("woni-notes-tab");
  const tasksBadge = $("woni-tasks-badge");
  const taskRequestsKey = "sessionholic:woni:task-requests";
  const taskKinds = [["mine", "내가 할 일"], ["delegated", "내가 맡긴 일"], ["unassigned", "담당 확인"]];
  const emptyTaskHint = { mine: "라이언이 직접 실행하는 일이 모여요.", delegated: "다른 사람이 실행하고 라이언이 확인하는 일이 모여요.", unassigned: "담당자를 확정할 근거가 부족한 일이 모여요." };
  const uncertainTask = "저장 여부를 확인하지 못했어요. 다시 누르면 같은 요청으로 확인해요.";
  let tasks = null, tasksError = "", tasksAt = 0, tasksGen = 0, taskKind = "mine", taskFilter = "open", taskId = null;
  let taskListScroll = 0, taskRowsKey = "", taskDetailKey = "";
  const taskSaving = new Map();
  let notes = null, notesQuery = "", notesError = "", notesLoading = false, notesGen = 0, notesTimer = 0, notesScroll = 0;
  let note = null, noteBodyText = null, passagesTimer = 0;

  function serverMessage(error, fallback) {
    // A 4xx carries the server's own reason (state changed elsewhere, a Slack record has no transcript);
    // no status means the connection failed and nothing is known.
    return error?.status >= 400 && error.status < 500 && error.message ? error.message : fallback;
  }
  function button(label, className, fn) { const node = action(label, fn); node.className = className; return node; }
  function searchField(label, onInput) {
    const box = el("label", "woni-search"), input = el("input");
    input.type = "search"; input.placeholder = label; input.autocomplete = "off"; input.maxLength = 300;
    input.setAttribute("aria-label", label); input.setAttribute("enterkeyhint", "search");
    input.addEventListener("input", onInput);
    box.append(input); return { box, input };
  }
  function toggle(label, pressed, fn, count) {
    const node = action("", fn); node.setAttribute("aria-pressed", String(pressed));
    node.append(el("span", "", label));
    if (count != null) node.append(el("span", "woni-count", String(count)));
    return node;
  }
  function clock(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "";
    const s = Math.floor(seconds), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), pad = (n) => String(n).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
  }

  const taskKindBox = el("div", "woni-segment woni-kinds"), taskViewBox = el("div", "woni-chips");
  taskKindBox.setAttribute("role", "group"); taskKindBox.setAttribute("aria-label", "할 일 종류");
  taskViewBox.setAttribute("role", "group"); taskViewBox.setAttribute("aria-label", "할 일 보기");
  const taskSearch = searchField("할 일·담당자·프로젝트 찾기", () => renderTasks());
  taskSearch.input.placeholder = "할 일 찾기";  // the full hint stays as its label; a phone row has room for a short one
  const taskTools = el("div", "woni-tools"), taskHint = el("p", "woni-note-hint"), taskRows = el("div", "woni-task-list");
  const taskList = el("div", "woni-pane"), taskDetail = el("div", "woni-pane woni-detail");
  // The switches are made once and only change state, so a keyboard user keeps focus on the one pressed.
  const kindButtons = taskKinds.map(([kind, label]) => toggle(label, kind === taskKind, () => { taskKind = kind; renderTasks(); }, 0));
  const viewButtons = [["open", "남은 일"], ["done", "완료"], ["archived", "보관"]].map(([value, label]) => {
    const node = toggle(label, value === taskFilter, () => { taskFilter = value; renderTasks(); }); node.dataset.view = value; return node;
  });
  taskKindBox.append(...kindButtons); taskViewBox.append(...viewButtons);
  taskTools.append(taskViewBox, taskSearch.box);
  taskList.append(taskKindBox, taskTools, taskHint, taskRows);
  taskDetail.hidden = true;
  tasksBox.append(taskList, taskDetail);

  function allTasks() { return [...(tasks?.actions || []), ...(tasks?.completedActions || []), ...(tasks?.archivedActions || [])]; }
  function findTask(id) { return allTasks().find((item) => item.id === id) || null; }
  function kindOf(task) { return ["delegated", "unassigned"].includes(task.kind) ? task.kind : "mine"; }
  function isDone(task) { return (taskSaving.get(task.id) || task.taskStatus) === "done"; }
  function reopenStatus(task) { return kindOf(task) === "delegated" && task.previousStatus === "reported" ? "reported" : "open"; }
  function attentionClass(text) { return String(text || "").includes("확인 필요") ? " is-attention" : ""; }
  // 대화와 할 일 수가 새로 들어오면 채팅 위 바로가기도 갱신한다.
  let statusRunning = 0;
  function renderStatus() {
    const counts = tasks?.counts || {}, check = (Number(counts.due) || 0) + (Number(counts.followup) || 0);
    if (activityBar) {
      const [running, attention] = activityBar.children;
      running.hidden = !statusRunning; attention.hidden = !check;
      running.textContent = `작업 중 ${statusRunning}건`;
      attention.textContent = `확인할 일 ${check}건`;
      activityBar.hidden = view !== "chat" || !(statusRunning || check);
    }
    const text = pending ? (pendingState === "uncertain" ? "전송 확인이 필요해요." : "메시지를 전달하고 있어요.")
      : sendRejection;
    if (status.textContent !== text) status.textContent = text;
  }
  function taskBadge() {
    renderStatus();
    const counts = tasks?.counts || {}, count = (Number(counts.due) || 0) + (Number(counts.followup) || 0);
    tasksBadge.hidden = !(count > 0); tasksBadge.textContent = count > 99 ? "99+" : String(count);
    tasksBadge.setAttribute("aria-hidden", "true");
    tasksTab.setAttribute("aria-label", count > 0 ? `할 일, 확인 필요 ${count}개` : "할 일");
  }
  function shownTasks() {
    const list = (taskFilter === "done" ? tasks?.completedActions : taskFilter === "archived" ? tasks?.archivedActions : tasks?.actions) || [];
    const query = taskSearch.input.value.trim().toLowerCase();
    // The archive mixes every kind (as in the app); the other views follow the kind switch.
    return list.filter((task) => taskFilter === "archived" || kindOf(task) === taskKind)
      .filter((task) => !query || ["title", "project", "recordTitle", "assignee"].some((key) => String(task[key] || "").toLowerCase().includes(query)));
  }
  // Who handed it to whom (Ryan One 1.46.0, Ryan 2026-11-11 "누가 맡겼는지도, 누구에게 맡긴 건지도 잘 분간해야 돼").
  // The server sends `flow`; an older server only gets the delegated line built here.
  function assigneeOf(task) { const who = String(task.assignee || ""); return who && who !== "담당 미정" ? who : ""; }
  function taskFlow(task) {
    if (task.flow) return String(task.flow);
    return kindOf(task) === "delegated" ? `라이언 → ${assigneeOf(task) || "받을 사람 확인 필요"}` : "";
  }
  function taskLines(task) {
    const kind = kindOf(task), saving = taskSaving.has(task.id), attention = String(task.attention || ""), lines = [], flow = taskFlow(task);
    if (kind === "delegated") lines.push([`woni-task-line${attentionClass(attention)}`, `${flow}${attention ? ` · ${attention}` : ""}`]);
    else if (flow) lines.push(["woni-task-line", flow]);
    if (kind === "unassigned" && task.guessBasis) lines.push(["woni-task-line is-guess", attention.replace(/^담당 확인 · /, "")]);
    if (isDone(task) && !saving && task.autoBasis?.quote) lines.push(["woni-task-auto", `원이 확인 · “${task.autoBasis.quote}”`]);
    lines.push(saving ? ["woni-task-meta is-saving", "저장 중…"] : ["woni-task-meta", [task.project, task.due].filter(Boolean).join(" · ")]);
    return lines.filter(([, text]) => text);
  }
  function taskRow(task) {
    const kind = kindOf(task), done = isDone(task), saving = taskSaving.has(task.id), title = task.title || "제목 없는 할 일";
    const row = el("div", `woni-task${done ? " is-done" : ""}`); row.dataset.taskId = task.id;
    const check = action("", () => setTaskStatus(task, done ? reopenStatus(task) : "done"));
    // Ryan One 1.40.1: a to-do whose owner is unknown can be checked too (finished, or not needed).
    check.className = "woni-check"; check.disabled = saving;
    check.setAttribute("aria-pressed", String(done));
    check.setAttribute("aria-label", done ? `완료 취소: ${title}` : kind === "delegated" ? `결과 확인 완료: ${title}` : `완료 처리: ${title}`);
    const open = button("", "woni-task-open", () => openTask(task.id));
    open.append(el("span", "woni-task-title", title));
    for (const [className, text] of taskLines(task)) open.append(el("span", className, text));
    row.append(check, open); return row;
  }
  function renderTasks() {
    const counts = tasks?.counts || {};
    taskBadge();
    kindButtons.forEach((node, index) => {
      const kind = taskKinds[index][0];
      node.setAttribute("aria-pressed", String(taskKind === kind)); node.children[1].textContent = String(Number(counts[kind]) || 0);
    });
    for (const node of viewButtons) node.setAttribute("aria-pressed", String(taskFilter === node.dataset.view));
    const archive = viewButtons[2];
    archive.hidden = !(Number(counts.archived) > 0 || taskFilter === "archived"); archive.children[0].textContent = `보관 ${Number(counts.archived) || 0}`;
    const rows = shownTasks();
    taskHint.textContent = taskFilter === "archived" ? "녹음한 지 14일이 넘은 일, 담당 확인에서 며칠 지난 일이라 목록과 알림에서 뺐어요(마감이 남은 일은 그대로 둬요). 아직 필요한 일이면 앱에서 열어 '담당 구분 수정'으로 꺼내 주세요."
      : taskFilter === "open" && taskKind === "unassigned" && rows.length ? "누가 할지 모르는 일이에요. 라이언 일로 보이는 것부터 보여줘요. 끝났거나 필요 없으면 체크하세요. 그냥 두면 모르는 일은 3일, 라이언 일로 보이는 일은 7일 뒤 보관으로 옮겨요."
      : taskFilter === "open" && taskKind === "delegated" ? `확인 필요 ${Number(counts.followup) || 0}개 · 완료 보고와 마감이 된 일을 먼저 보여줘요. 홀릭이·뷰링이 같은 에이전트에게 시킨 일은 넣지 않아요.`
      : taskFilter === "done" && Number(counts.autoDone) > 0 ? "'원이 확인' 표시는 끝낸 근거(Slack 글·보낸 메일·원이가 한 일)를 원이가 확인해 체크한 일이에요. 틀리면 열어서 되돌려 주세요." : "";
    taskHint.hidden = !tasks || !taskHint.textContent;
    // Redraw rows only when what they show changed, so a 30-second refresh keeps focus and scroll.
    const key = JSON.stringify([!!tasks, tasksError, tasks?.error || "", taskKind, taskFilter, taskSearch.input.value, [...taskSaving], rows]);
    if (key !== taskRowsKey) {
      taskRowsKey = key;
      const nodes = [];
      if (!tasks) nodes.push(el("p", tasksError ? "woni-note-hint is-error" : "woni-note-hint", tasksError || "할 일을 불러오고 있어요."));
      else {
        if (tasksError) nodes.push(el("p", "woni-note-hint is-error", "연결을 확인하지 못해 이전 할 일을 보여 줍니다."));
        if (tasks.error) nodes.push(el("p", "woni-note-hint is-error", tasks.error));
        if (!rows.length) {
          const empty = el("div", "woni-empty");
          empty.append(el("strong", "", taskSearch.input.value.trim() ? "찾는 할 일이 없어요" : "표시할 일이 없어요"),
            el("p", "", taskFilter === "archived" ? "보관한 일이 없어요." : emptyTaskHint[taskKind]));
          nodes.push(empty);
        }
        nodes.push(...rows.map(taskRow));
      }
      const focus = focusedIn(taskRows, "[data-task-id]");
      taskRows.replaceChildren(...nodes);
      if (focus) taskRows.querySelector?.(`[data-task-id="${CSS.escape(focus.key)}"] .${focus.className}`)?.focus?.({ preventScroll: true });
    }
    if (taskId) renderTaskDetail();
  }
  // Which row control had focus before a redraw: the same control of the same row gets it back.
  function focusedIn(box, rowSelector) {
    const active = globalThis.document?.activeElement, row = active?.closest?.(rowSelector);
    if (!row || !box.contains?.(row)) return null;
    return { key: row.dataset.taskId, className: String(active.className).split(" ")[0] };
  }
  function openTask(id) {
    taskListScroll = tasksBox.scrollTop || 0; taskId = id; taskDetailKey = "";
    taskList.hidden = true; taskDetail.hidden = false;
    renderTaskDetail(); tasksBox.scrollTop = 0;
    taskDetail.children[0]?.focus?.({ preventScroll: true });
  }
  function closeTask() {
    const id = taskId; taskId = null; taskDetailKey = "";
    taskDetail.hidden = true; taskDetail.replaceChildren(); taskList.hidden = false;
    renderTasks(); tasksBox.scrollTop = taskListScroll;
    tasksBox.querySelector?.(`[data-task-id="${CSS.escape(id || "")}"] .woni-task-open`)?.focus?.({ preventScroll: true });
  }
  function renderTaskDetail() {
    const task = findTask(taskId), saving = task ? taskSaving.has(task.id) : false;
    const key = JSON.stringify([task, saving, taskSaving.get(taskId) || ""]);
    if (key === taskDetailKey) return;
    taskDetailKey = key;
    const nodes = [button("할 일", "woni-back", closeTask)];
    if (!task) {
      nodes.push(el("p", "woni-note-hint", tasks ? "목록이 바뀌어 이 할 일을 찾지 못했어요. 뒤로 가서 다시 열어 주세요." : "할 일을 불러오고 있어요."));
      taskDetail.replaceChildren(...nodes); return;
    }
    const kind = kindOf(task), done = isDone(task), attention = String(task.attention || "");
    nodes.push(el("h3", "woni-detail-title", task.title || "제목 없는 할 일"),
      el("p", "woni-detail-meta", [task.project, task.due, done ? "완료" : "남은 일"].filter(Boolean).join(" · ")));
    if (done && task.autoBasis?.quote) {
      const box = el("section", "woni-auto");
      box.append(el("strong", "", "원이가 끝낸 근거를 확인해 완료로 체크했어요"), el("p", "woni-quote", `“${task.autoBasis.quote}”`));
      if (task.autoBasis.source) box.append(el("p", "woni-note-hint", task.autoBasis.source));
      box.append(el("p", "woni-note-hint", "틀렸으면 아래 '완료 되돌리기'를 눌러 주세요. 되돌린 일은 다시 자동으로 체크하지 않아요."));
      nodes.push(box);
    }
    const actions = el("div", "woni-detail-actions");
    const by = String(task.requestedBy || "") || (kind === "delegated" ? "라이언" : "");
    if (by) {
      const to = kind === "unassigned" ? "확인 필요" : kind === "mine" ? "라이언" : assigneeOf(task) || "확인 필요";
      nodes.push(el("p", "woni-group-title", `맡긴 사람: ${by}`), el("p", "woni-group-title", `할 사람: ${to}`));
    }
    if (kind === "delegated") {
      const group = el("section", "woni-group");
      if (attention) group.append(el("p", `woni-note-hint${attentionClass(attention)}`, attention));
      if (task.reportQuote) group.append(el("p", "", `완료 보고 근거: ${task.reportQuote}`));
      nodes.push(group);
    }
    if (kind === "unassigned" && task.guessBasis) {
      const group = el("section", "woni-group");
      group.append(el("p", "woni-group-title", attention.replace(/^담당 확인 · /, "") || "담당 확인"),
        el("p", "woni-note-hint", `추정 근거: ${task.guessBasis}`), el("p", "woni-note-hint", "담당 구분은 Ryan One 앱에서 확정할 수 있어요."));
      nodes.push(group);
    }
    const main = button(saving ? "저장 중…" : done ? "완료 되돌리기" : kind === "delegated" ? "결과 확인 완료" : "완료로 표시",
      done ? "secondary" : "primary", () => setTaskStatus(task, done ? reopenStatus(task) : "done"));
    main.disabled = saving; actions.append(main);
    if (kind === "delegated" && !done && task.taskStatus === "open") {
      const reported = button("완료 보고 받음", "secondary", () => setTaskStatus(task, "reported")); reported.disabled = saving; actions.append(reported);
    }
    if (task.taskStatus === "reported") {
      const wait = button("다시 기다리는 중으로", "quiet", () => setTaskStatus(task, "open")); wait.disabled = saving; actions.append(wait);
    }
    if (actions.children.length) nodes.push(actions);
    const basis = el("section", "woni-group");
    basis.append(el("h4", "woni-group-heading", "근거"));
    if (task.quote) basis.append(el("p", "woni-quote", `“${task.quote}”`));
    if (task.requestQuote) basis.append(el("p", "", `요청 근거: ${task.requestQuote}`));
    const source = [task.recordTitle, task.recordedAt, task.counterpart].filter(Boolean).join(" · ");
    if (source) basis.append(el("p", "woni-note-hint", source));
    if (task.sourceId) basis.append(button("노트 읽기", "secondary woni-wide", () => openNote(task.sourceId, "tasks")));
    if (basis.children.length > 1) nodes.push(basis);
    const controls = () => Array.from(taskDetail.querySelectorAll?.("button") || []);
    const active = globalThis.document?.activeElement, at = taskDetail.contains?.(active) ? controls().indexOf(active) : -1;
    taskDetail.replaceChildren(...nodes);
    if (at >= 0) (controls()[at] || controls()[0])?.focus?.({ preventScroll: true });
  }
  function taskRequests() {
    try { const value = JSON.parse(sessionStorage.getItem(taskRequestsKey) || "{}"); return value && typeof value === "object" && !Array.isArray(value) ? value : {}; }
    catch (_) { return {}; }
  }
  function saveTaskRequests(value) { try { sessionStorage.setItem(taskRequestsKey, JSON.stringify(value)); } catch (_) {} }
  // The app's withTaskStatus: move the item between lists at once; the next read decides the rest.
  function withTaskStatus(data, id, status, event) {
    if (!data || !["open", "reported", "done"].includes(status)) return data;
    const open = data.actions || [], done = data.completedActions || [], archived = data.archivedActions || [];
    const stored = archived.find((item) => item.id === id);
    if (stored && status !== "done") return data;
    const target = [...open, ...done].find((item) => item.id === id) || stored;
    if (!target) return data;
    const updated = { ...target, taskStatus: status, stateEvent: event, previousStatus: target.taskStatus || "open" };
    const restOpen = open.filter((item) => item.id !== id), restDone = done.filter((item) => item.id !== id);
    const counts = { ...(data.counts || {}) }, kind = kindOf(target), isOpen = status !== "done";
    counts[kind] = (Number(counts[kind]) || 0) - (restOpen.length !== open.length ? 1 : 0) + (isOpen ? 1 : 0);
    counts.completed = (Number(counts.completed) || 0) - (restDone.length !== done.length ? 1 : 0) + (isOpen ? 0 : 1);
    if (stored) counts.archived = Math.max(0, (Number(counts.archived) || 0) - 1);
    return { ...data, counts, actions: isOpen ? [updated, ...restOpen] : restOpen, completedActions: isOpen ? restDone : [updated, ...restDone],
      archivedActions: archived.filter((item) => item.id !== id) };
  }
  function statusNotice(task, status) {
    const title = `‘${String(task.title || "").slice(0, 24)}’`;
    if (status === "done") return kindOf(task) === "delegated" ? `${title} 결과 확인 완료` : `${title} 완료`;
    return status === "reported" ? `${title} 완료 보고 · 결과 확인 필요` : `${title} 남은 일로 되돌렸어요`;
  }
  async function setTaskStatus(task, status) {
    if (!api || taskSaving.has(task.id)) return;
    const body = { actionId: task.id, status, expectedEvent: typeof task.stateEvent === "string" ? task.stateEvent : "" };
    // The same change pressed again (after an unknown result) reuses its request ID, so Woni returns the first outcome.
    const payload = JSON.stringify(body), requests = taskRequests(), saved = requests[task.id];
    const requestId = saved?.payload === payload && typeof saved.id === "string" ? saved.id : crypto.randomUUID();
    requests[task.id] = { payload, id: requestId }; saveTaskRequests(requests);
    const current = authEpoch; tasksGen++;  // a list read that left before this change must not undo it
    taskSaving.set(task.id, status); renderTasks();
    let notice = "";
    try {
      const result = await api("/api/woni/task-status", { method: "POST", body: { ...body, requestId } });
      if (current !== authEpoch) return;
      if (!["saved", "unconfirmed"].includes(result?.result)) throw new Error("unknown result");
      const left = taskRequests(); delete left[task.id]; saveTaskRequests(left);
      if (result.result === "unconfirmed") notice = "이전 변경은 저장을 확인하지 못했어요. 현재 상태를 불러왔으니 필요하면 다시 눌러 주세요.";
      else {
        tasks = withTaskStatus(tasks, task.id, result.taskStatus, typeof result.stateEvent === "string" ? result.stateEvent : "");
        notice = statusNotice(task, result.taskStatus);
      }
    } catch (error) {
      if (current !== authEpoch) return;
      // 409 is the board's "outcome unknown" (Woni unreachable or no readable answer): never a verdict on the save.
      notice = error?.status === 409 ? uncertainTask : serverMessage(error, uncertainTask);
    } finally {
      if (current === authEpoch) { taskSaving.delete(task.id); renderTasks(); loadTasks(); }
    }
    if (notice) notify(notice);
  }
  async function loadTasks() {
    if (!api || !enabled) return;
    const current = authEpoch, generation = ++tasksGen; tasksAt = Date.now();
    try {
      const data = await api("/api/woni/tasks");
      if (current !== authEpoch || generation !== tasksGen) return;
      if (!Array.isArray(data?.actions)) throw new Error("not a task list");
      tasks = data; tasksError = "";
    } catch (_) {
      if (current !== authEpoch || generation !== tasksGen) return;
      tasksError = "할 일을 불러오지 못했어요. 잠시 후 다시 확인해 주세요.";
    }
    renderTasks(); renderSide();
  }

  const noteSearch = searchField("이름·원문·요약으로 찾기", () => { clearTimeout(notesTimer); notesTimer = setTimeout(() => loadNotes(), 250); });
  const noteCount = el("p", "woni-note-hint"), noteCards = el("div", "woni-note-list"), noteMore = button("노트 더 보기", "secondary woni-wide", () => loadNotes(true));
  const noteList = el("div", "woni-pane"), noteView = el("div", "woni-pane woni-detail");
  noteList.append(noteSearch.box, noteCount, noteCards, noteMore);
  const noteBack = button("기록", "woni-back", closeNote), noteHead = el("header", "woni-note-head"), noteBody = el("div", "woni-note-body");
  const noteStatus = el("div", "woni-note-status"), noteContinue = button("이어 읽기", "secondary woni-wide", () => readNote(true));
  const transcriptOpen = button("녹취 원문 보기", "secondary woni-wide", () => { if (note) { note.transcript = true; readPassages(); } });
  const passagesBox = el("section", "woni-passages"), passageCaption = el("h4", "woni-group-heading");
  const passageSearch = searchField("이 기록의 원문 찾기", () => { clearTimeout(passagesTimer); passagesTimer = setTimeout(() => readPassages(), 250); });
  const passageList = el("div", "woni-passage-list"), passageStatus = el("div", "woni-note-status");
  const passageMore = button("원문 더 보기", "secondary woni-wide", () => readPassages(true));
  passagesBox.append(passageCaption, passageSearch.box, passageList, passageStatus, passageMore);
  noteView.append(noteBack, noteHead, noteBody, noteStatus, noteContinue, transcriptOpen, passagesBox);
  noteView.hidden = true;
  notesBox.append(noteList, noteView);

  function statusBlock(box, text, error, retry) {
    const nodes = text ? [el("p", error ? "woni-note-hint is-error" : "woni-note-hint", text)] : [];
    if (text && retry) nodes.push(button("다시 시도", "quiet", retry));
    box.replaceChildren(...nodes); box.hidden = !nodes.length;
    box.setAttribute("role", error ? "alert" : "status");
  }
  function renderNotes() {
    noteList.hidden = !!note; noteView.hidden = !note;
    if (note) { renderNote(); return; }
    const items = notes?.items || [];
    noteCount.textContent = items.length ? `정리 노트 ${Number.isFinite(Number(notes.total)) ? Number(notes.total) : items.length}개` : "";
    const nodes = [];
    if (notesError) {
      nodes.push(el("p", "woni-note-hint is-error", notesError), button("다시 시도", "quiet", () => loadNotes()));
    } else if (!notes) nodes.push(el("p", "woni-note-hint", "노트를 불러오고 있어요."));
    else {
      if (notes.error) nodes.push(el("p", "woni-note-hint is-error", notes.error));
      if (!items.length && !notesLoading) {
        const empty = el("div", "woni-empty");
        empty.append(el("strong", "", "찾는 노트가 없어요"), el("p", "", "녹음을 정리하면 이곳에서 바로 읽을 수 있어요."));
        nodes.push(empty);
      }
    }
    for (const item of items) {
      const card = button("", "woni-note-card", () => openNote(item.id, "notes"));
      if (item.recordedAt) card.append(el("span", "woni-note-date", String(item.recordedAt)));
      card.append(el("span", "woni-note-title", item.title || "제목 없는 기록"));
      if (item.preview) card.append(el("span", "woni-note-preview", item.preview));
      nodes.push(card);
    }
    noteCards.replaceChildren(...nodes);
    noteMore.hidden = notes?.nextOffset == null;
    noteMore.disabled = notesLoading; noteMore.textContent = notesLoading ? "불러오는 중…" : "노트 더 보기";
  }
  async function loadNotes(more = false) {
    if (!api) return;
    if (more && (notesLoading || notes?.nextOffset == null)) return;
    const current = authEpoch, generation = ++notesGen, previous = notes;
    if (!more) notesQuery = noteSearch.input.value.trim().slice(0, 300);
    notesLoading = true; notesError = ""; renderNotes();
    try {
      const query = new URLSearchParams({ q: notesQuery, offset: String(more ? previous.nextOffset : 0) });
      const data = await api(`/api/woni/notes?${query}`);
      if (current !== authEpoch || generation !== notesGen) return;
      if (!Array.isArray(data?.items)) throw new Error("not a note list");
      if (more) { const ids = new Set(previous.items.map((item) => item.id)); data.items = [...previous.items, ...data.items.filter((item) => !ids.has(item.id))]; }
      notes = data;
    } catch (error) {
      if (current !== authEpoch || generation !== notesGen) return;
      notesError = serverMessage(error, "노트를 불러오지 못했어요. 연결을 확인하고 다시 시도해 주세요.");
    }
    notesLoading = false; renderNotes();
  }
  function openNote(id, back) {
    if (back === "notes") notesScroll = notesBox.scrollTop || 0;
    note = { id, back, data: null, error: "", loading: false, gen: 0, transcript: false, passages: null, passagesError: "", passagesLoading: false, passagesGen: 0, query: "" };
    noteBodyText = null; passageSearch.input.value = ""; clearTimeout(passagesTimer);
    if (view !== "notes") setView("notes"); else renderNotes();
    notesBox.scrollTop = 0; noteBack.focus?.({ preventScroll: true });
    readNote();
  }
  function closeNote() {
    const back = note?.back; note = null; noteBodyText = null; clearTimeout(passagesTimer);
    if (back === "tasks" || back === "judgment") { setView(back); return; }
    renderNotes(); notesBox.scrollTop = notesScroll;
    if (!notes && !notesLoading) loadNotes();
  }
  function renderNote() {
    const data = note.data;
    noteBack.textContent = note.back === "tasks" ? "할 일" : note.back === "judgment" ? "판단 확인" : "기록";
    const head = [];
    if (data) {
      head.push(el("h3", "woni-detail-title", data.title || "제목 없는 기록"));
      if (data.recordedAt) head.push(el("p", "woni-detail-meta", String(data.recordedAt)));
      if (typeof data.url === "string" && /^https:\/\//.test(data.url)) {
        const link = el("a", "woni-link", "Drive에서 열기"); link.href = data.url; link.target = "_blank"; link.rel = "noopener noreferrer";
        head.push(link);
      }
    }
    noteHead.replaceChildren(...head);
    const text = data ? String(data.text || "") : null;
    if (text !== noteBodyText) {
      noteBodyText = text;
      if (text == null) noteBody.replaceChildren();
      else if (typeof MessageFormat !== "undefined") MessageFormat.render(noteBody, text);  // the same renderer as Woni's answers
      else noteBody.textContent = text;
    }
    noteBody.hidden = !data || !text;
    statusBlock(noteStatus, note.loading ? (data ? "이어서 불러오고 있어요." : "노트를 불러오고 있어요.") : note.error || (data && !text ? "노트 본문이 비어 있어요." : ""),
      !!note.error && !note.loading, note.error ? () => readNote() : null);
    noteContinue.hidden = !data || data.nextOffset == null || !!note.error; noteContinue.disabled = note.loading;
    transcriptOpen.hidden = !data || note.transcript;
    passagesBox.hidden = !note.transcript;
    if (!note.transcript) return;
    const result = note.passages, rows = result?.passages || [];
    const total = Number(result?.total);
    passageCaption.textContent = `${result?.label || "녹취 원문"}${Number.isFinite(total) && result ? ` · ${note.query ? "찾은 구간" : "구간"} ${total}개` : ""}`;
    passageList.replaceChildren(...rows.map((passage) => {
      const row = el("article", "woni-passage"), meta = el("p", "woni-passage-meta", [passage.speaker || "화자 미상", clock(passage.start)].filter(Boolean).join(" · "));
      if (passage.transcriptDoubt) meta.append(el("span", "woni-doubt", "전사 불확실"));
      row.append(meta, el("p", "woni-passage-text", passage.text || ""));
      return row;
    }));
    const empty = result && !rows.length ? (note.query ? "해당 원문이 없어요. 검색어를 바꿔 보세요." : "이 기록에는 볼 수 있는 녹취 원문이 없어요.") : "";
    statusBlock(passageStatus, note.passagesLoading ? "원문을 불러오고 있어요." : note.passagesError || empty, !!note.passagesError && !note.passagesLoading);
    passageMore.hidden = !result || result.nextOffset == null || !!note.passagesError; passageMore.disabled = note.passagesLoading;
    // A record with no transcript at all (a Slack record) has nothing to search in.
    passageSearch.box.hidden = !result && !!note.passagesError && !note.passagesLoading;
  }
  async function readNote(more = false) {
    const target = note;
    if (!target || !api || (more && (target.loading || target.data?.nextOffset == null))) return;
    const current = authEpoch, generation = ++target.gen, previous = target.data;
    target.loading = true; target.error = ""; renderNotes();
    try {
      const query = new URLSearchParams({ id: target.id, offset: String(more ? previous.nextOffset : 0) });
      const data = await api(`/api/woni/note?${query}`);
      if (current !== authEpoch || note !== target || generation !== target.gen) return;
      if (more && data?.revision !== previous.revision) target.error = "읽는 사이 노트가 변경됐어요. 새로고침해 주세요.";
      else target.data = more ? { ...data, text: String(previous.text || "") + String(data?.text || "") } : data;
    } catch (error) {
      if (current !== authEpoch || note !== target || generation !== target.gen) return;
      target.error = serverMessage(error, "노트를 읽지 못했어요. 연결을 확인하고 다시 시도해 주세요.");
    }
    target.loading = false; renderNotes();
  }
  async function readPassages(more = false) {
    const target = note, previous = target?.passages;
    if (!target || !api || (more && (target.passagesLoading || previous?.nextOffset == null))) return;
    if (!more) target.query = passageSearch.input.value.trim().slice(0, 300);
    const current = authEpoch, generation = ++target.passagesGen;
    target.passagesLoading = true; target.passagesError = ""; renderNotes();
    try {
      const query = new URLSearchParams({ id: target.id, format: "passages", q: target.query, offset: String(more ? previous.nextOffset : 0) });
      const data = await api(`/api/woni/transcript?${query}`);
      if (current !== authEpoch || note !== target || generation !== target.passagesGen) return;
      if (!Array.isArray(data?.passages)) throw new Error("no passages");
      if (more && data.revision !== previous.revision) target.passagesError = "읽는 사이 원문이 변경됐어요. 다시 불러와 주세요.";
      else {
        if (more) { const ids = new Set(previous.passages.map((item) => item.id)); data.passages = [...previous.passages, ...data.passages.filter((item) => !ids.has(item.id))]; }
        target.passages = data;
      }
    } catch (error) {
      if (current !== authEpoch || note !== target || generation !== target.passagesGen) return;
      // A record without a transcript (Slack) answers 409 with its own message; it is shown as is.
      target.passagesError = serverMessage(error, "원문을 불러오지 못했어요. 연결 후 다시 시도해 주세요.");
    }
    target.passagesLoading = false; renderNotes();
  }
  function resetPanels() {
    tasks = null; tasksError = ""; tasksAt = 0; tasksGen++; taskKind = "mine"; taskFilter = "open"; taskId = null; taskSaving.clear();
    taskRowsKey = ""; taskDetailKey = ""; taskSearch.input.value = ""; taskDetail.hidden = true; taskDetail.replaceChildren(); taskList.hidden = false;
    notes = null; notesQuery = ""; notesError = ""; notesLoading = false; notesGen++; clearTimeout(notesTimer); clearTimeout(passagesTimer);
    note = null; noteBodyText = null; noteSearch.input.value = ""; passageSearch.input.value = ""; noteBody.replaceChildren();
    renderTasks(); renderNotes();
  }
  renderTasks(); renderNotes();

  // Earlier chats, streams and chat search (Ryan One 1.40.0, assistant/ChatHistory.kt and WoniModel.kt).
  // Parts fetched apart become one list: the same chat from a later part wins, and with seq on every chat they
  // follow Woni's list order (an older Woni server without seq keeps the order they arrived in).
  function mergeChats(...parts) {
    const byId = new Map();
    for (const part of parts) for (const chat of part || []) if (typeof chat?.id === "string" && chat.id) byId.set(chat.id, chat);
    const list = [...byId.values()];
    return list.every((chat) => Number.isInteger(chat.seq)) ? list.sort((a, b) => a.seq - b.seq) : list;
  }
  // Finished chats the new 60-chat window no longer holds (a working one comes back in its new state with a page).
  function slidOut(previous, fetched) {
    const first = fetched[0]?.seq;
    if (!Number.isInteger(first)) return [];
    const ids = new Set(fetched.map((chat) => chat.id));
    return previous.filter((chat) => Number.isInteger(chat.seq) && chat.seq < first && !ids.has(chat.id) && !["queued", "running"].includes(chat.status));
  }
  function mergedChats(windowChats) {
    return mergeChats(olderChats, filter && streamChatsFor === filter.id ? streamChats : [], windowChats);
  }
  function loadedChats() { return mergedChats(Array.isArray(latestData?.chats) ? latestData.chats : []); }
  // Whether Woni holds chats above the first one shown. An older Woni server (no chatsHasMore or seq) has none to give.
  function canLoadOlder(chats) {
    if (filter) return streamChatsFor === filter.id && streamHasMore;
    const first = (chats || loadedChats())[0];
    return latestData?.chatsHasMore === true && Number.isInteger(first?.seq) && first.seq > 0;
  }
  // The line at the top of the list: loading, a failure with its retry, more to fetch, or the start of a stream.
  function olderRow(shown, hasOlder) {
    if (olderLoading) { const line = el("p", "woni-older", "이전 대화를 불러오고 있어요."); line.setAttribute("role", "status"); return [line]; }
    if (olderError) {
      const box = el("div", "woni-older is-error"), text = el("span", "", olderError);
      text.setAttribute("role", "alert");
      box.append(text, button("다시 시도", "quiet", () => { const retry = olderRetry || loadOlder; olderError = ""; olderRetry = null; retry(); }));
      return [box];
    }
    if (hasOlder) return [button("이전 대화 더 보기", "quiet woni-older-more", () => loadOlder())];
    if (filter && streamChatsFor === filter.id && shown) return [el("p", "woni-divider", `이 흐름의 첫 대화 · 모두 ${shown}개`)];
    return [];
  }
  function redraw(keepPlace = false) {
    if (dialog.open && (latestData || pending)) show(latestData || { chats: [], activity: {} }, keepPlace);
  }
  async function loadOlder() {
    if (!api || olderLoading) return;
    const scope = filter, oldest = loadedChats().filter((chat) => !scope || chat.stream === scope.id)[0]?.id;
    if (!oldest) return;
    const query = new URLSearchParams(scope ? { stream: scope.id, before: oldest, limit: "100" } : { before: oldest, limit: "40" });
    const current = authEpoch, generation = ++olderGen;
    olderLoading = true; olderError = ""; olderRetry = null; redraw(true);
    try {
      const page = await api(`/api/woni/chats?${query}`);
      if (current !== authEpoch || generation !== olderGen) return;
      if (!Array.isArray(page?.chats)) throw new Error("not a chat page");
      if (!scope) olderChats = mergeChats(page.chats, olderChats);
      else if (streamChatsFor === scope.id) { streamChats = mergeChats(page.chats, streamChats); streamHasMore = page.hasMore === true; }
      olderLoading = false;
    } catch (error) {
      if (current !== authEpoch || generation !== olderGen) return;
      olderLoading = false; olderError = serverMessage(error, "이전 대화를 불러오지 못했어요.");
    }
    redraw(true);
  }
  // '# 흐름 이름' under Woni's answer (working and failed ones too); not on an alert, a chat with no stream, or inside a stream.
  function streamTag(chat) {
    if (filter || chat.kind === "alert" || !chat.stream || !chat.streamTitle) return null;
    const tag = action("", () => openStream(chat.stream, chat.streamTitle));
    tag.append(el("span", "", `# ${chat.streamTitle}`)); tag.className = "woni-stream-tag"; tag.setAttribute("aria-label", `흐름 ${chat.streamTitle}만 보기`);
    return tag;
  }
  // One stream from its first chat (the stream list, a stream name, '이 흐름만 보기'). from: where its back goes.
  // then: the chat to show once it has arrived. A stream name Woni would refuse is only filtered on this screen.
  async function openStream(slug, title, from = null, then = null) {
    if (typeof slug !== "string" || !slug) return;
    menuKey = null; original.hidden = true;
    filter = { id: slug, title: title || "작업 흐름" }; streamBackTo = from;
    const known = streamPattern.test(slug);
    if (streamChatsFor !== slug) { streamChats = []; streamHasMore = false; streamChatsFor = known ? slug : null; }
    const generation = ++olderGen, current = authEpoch;
    olderLoading = known && !!api; olderError = ""; olderRetry = null;
    setView("chat"); redraw(); messages.scrollTop = messages.scrollHeight;
    // The row or name pressed is gone from view: focus moves to the stream bar, so Esc still reaches this window.
    $("woni-filter-clear").focus?.({ preventScroll: true });
    if (!olderLoading) { if (then) jumpTo(then); return; }
    try {
      const page = await api(`/api/woni/chats?${new URLSearchParams({ stream: slug, limit: "200" })}`);
      if (current !== authEpoch || generation !== olderGen || streamChatsFor !== slug) return;
      if (!Array.isArray(page?.chats)) throw new Error("not a chat page");
      streamChats = page.chats; streamHasMore = page.hasMore === true;
      if (typeof page.streamTitle === "string" && page.streamTitle && filter?.id === slug) filter = { id: slug, title: page.streamTitle };
      olderLoading = false; redraw(true);
      markVisibleRead();  // the stream's earlier answers are on screen now too
      if (then) jumpTo(then);
    } catch (error) {
      if (current !== authEpoch || generation !== olderGen) return;
      olderLoading = false; olderError = serverMessage(error, "이 흐름의 지난 대화를 불러오지 못했어요.");
      olderRetry = () => openStream(slug, filter?.title || title, streamBackTo, then);
      redraw();
    }
  }
  // Leaves a stream without moving (sending, a notification); closeStream also goes back to the stream list it came from.
  function leaveStream() {
    streamBackTo = null;
    if (!filter) return;
    filter = null; olderGen++; olderLoading = false; olderError = ""; olderRetry = null;
  }
  function closeStream() {
    const back = streamBackTo, slug = filter?.id || ""; leaveStream();
    if (back !== "find") { redraw(); input.focus?.({ preventScroll: true }); return; }
    setView("find");  // back on the list, the stream that was opened keeps the focus
    (findList.querySelector?.(`[data-stream="${CSS.escape(slug)}"]`) || findSearch.input).focus?.({ preventScroll: true });
  }
  // Esc or the phone's back: close the stream, or leave the find screen. False when there is nothing to step out of.
  function stepBack() {
    if (!dialog.open) return false;
    if (drawerOpen) { closeDrawer(); return true; }
    if (view === "chat" && filter) { closeStream(); return true; }
    if (view === "find") { setView("chat"); input.focus?.({ preventScroll: true }); return true; }
    return false;
  }
  // Shows a chat already received in place (leaving a stream that hides it) and marks its row for a moment.
  // part: the ask's row (an alert's only row) or, from the link under an ask, its answer's row.
  // paired: pressed from that link or a detached answer's quote; the focus goes to the other one, to come back.
  function jumpTo(id, part = "question", paired = false) {
    const chat = loadedChats().find((item) => item.id === id);
    if (!chat) { setView("chat"); showOriginal(id); return; }
    if (filter && chat.stream !== filter.id) leaveStream();
    if (view !== "chat") setView("chat");
    highlight = { id, part }; clearTimeout(highlightTimer);
    highlightTimer = setTimeout(() => { highlight = null; redraw(); }, 2400);
    redraw();
    const target = rowNode(id, part);
    target?.scrollIntoView?.({ block: "center" });
    const other = paired ? target?.querySelector?.(part === "answer" ? ".woni-message-quote.is-ask" : ".woni-answer-link") : null;
    if (other) other.focus?.({ preventScroll: true });
    // What was pressed (a search result, a work card) is out of view now; the composer takes the focus.
    else if (!messages.contains?.(globalThis.document?.activeElement)) input.focus?.({ preventScroll: true });
  }
  // The first node drawn for a chat's row (its day line is left above it).
  function rowNode(id, part = "question") {
    const key = rowFor(shownRows, id, part)?.key;
    return key ? messages.querySelector?.(`[data-row-key="${CSS.escape(key)}"]`) : null;
  }

  // The find screen: with no words, the streams (latest first); with words, matching streams and chats.
  let streamsData = null, streamsError = "", streamsGen = 0, streamsAt = 0, runKey = "";
  let hits = null, hitsFor = "", hitsError = "", hitsLoading = false, hitsGen = 0, findTimer = 0;
  const findSearch = searchField("대화·흐름 이름으로 찾기", () => { clearTimeout(findTimer); findTimer = setTimeout(() => searchChats(), 300); });
  findSearch.input.maxLength = 100;
  const findList = el("div", "woni-find-list"), findMore = button("더 보기", "secondary woni-wide", () => searchChats(true));
  const findPane = el("div", "woni-pane");
  findPane.append(findSearch.box, findList, findMore);
  findBox.append(findPane);

  function listTime(seconds) {
    if (!validSeconds(seconds)) return "";
    const date = new Date(seconds * 1000), days = dayNumber(Date.now() / 1000) - dayNumber(seconds);
    if (days <= 0) return clockLabel(seconds);
    if (days === 1) return "어제";
    if (days < 7) return weekdayFormat.format(date);
    const [y, m, d] = dayKeyFormat.format(date).split("-").map(Number);
    return String(y) === dayKeyFormat.format(new Date()).slice(0, 4) ? `${m}월 ${d}일` : `${y}. ${m}. ${d}.`;
  }
  // Where the search words sit in a text (any case, overlaps joined), to show them in bold.
  function matchRanges(text, query) {
    const words = String(query || "").trim().toLowerCase().split(/\s+/).filter(Boolean), lower = String(text || "").toLowerCase();
    if (!words.length || !lower) return [];
    const found = [];
    for (const word of words) for (let at = lower.indexOf(word); at >= 0; at = lower.indexOf(word, at + word.length)) found.push([at, at + word.length]);
    const merged = [];
    for (const range of found.sort((a, b) => a[0] - b[0])) {
      const last = merged.at(-1);
      if (last && range[0] <= last[1]) last[1] = Math.max(last[1], range[1]); else merged.push([...range]);
    }
    return merged;
  }
  function highlighted(className, text, query) {
    const node = el("span", className), value = String(text || "");
    let at = 0;
    for (const [start, end] of matchRanges(value, query)) {
      if (start > at) node.append(el("span", "", value.slice(at, start)));
      node.append(el("strong", "woni-match", value.slice(start, end))); at = end;
    }
    if (at < value.length || !value) node.append(el("span", "", value.slice(at)));
    return node;
  }
  // Ryan 2026-11-11 ("새로고침을 안하면 진행중 딱지가 바로바로 안붙는다"): the stream list is read once a minute, so a
  // stream also counts as working while the chats of the 4-second refresh show a queued or running ask in it.
  // When that set of working asks changes, refresh() reads the list again at once (and the badge goes with it).
  function liveRunning() {
    const counts = new Map();
    for (const chat of latestData?.chats || []) {
      if (typeof chat?.stream === "string" && chat.stream && ["queued", "running"].includes(chat.status)) counts.set(chat.stream, (counts.get(chat.stream) || 0) + 1);
    }
    return counts;
  }
  function runningOf(row, live = liveRunning()) { return Math.max(Number(row?.running) || 0, live.get(row?.id) || 0); }
  // The stream open on screen is being read (markVisibleRead), so its count goes at once instead of after the next list.
  function unreadOf(row) { return dialog.open && view === "chat" && filter?.id === row?.id && !document.hidden ? 0 : Number(row?.unread) || 0; }
  function runningKey(chats) {
    return (Array.isArray(chats) ? chats : []).filter((chat) => ["queued", "running"].includes(chat?.status))
      .map((chat) => `${chat.id}:${chat.stream || ""}`).sort().join(",");
  }
  // A stream row's preview: what was asked while it works, otherwise the first line of the last answer.
  function streamPreview(row) {
    if (runningOf(row) > 0) return row.lastText || "";
    if (["failed", "interrupted"].includes(row.lastStatus)) return `답을 받지 못했어요 · ${row.lastText || ""}`;
    return row.lastAnswer || row.lastText || "";
  }
  function streamRow(row, query) {
    const card = button("", "woni-find-row", () => openStream(row.id, row.title, "find"));
    const top = el("span", "woni-find-top");
    top.append(highlighted("woni-find-title", row.title || row.id || "작업 흐름", query), el("span", "woni-find-time", listTime(Number(row.lastAt))));
    const bottom = el("span", "woni-find-bottom");
    bottom.append(el("span", "woni-find-preview", streamPreview(row) || `대화 ${Number(row.count) || 0}개`));
    if (runningOf(row) > 0) bottom.append(el("span", "woni-find-running", "진행 중"));
    if (unreadOf(row) > 0) {
      const unreadCount = el("span", "woni-find-unread");
      unreadCount.append(el("span", "sr-only", "새 답 "), el("span", "", String(unreadOf(row))), el("span", "sr-only", "개"));
      bottom.append(unreadCount);
    }
    card.append(top, bottom); card.dataset.stream = String(row.id || "");
    return card;
  }
  function hitRow(hit, query) {
    const card = button("", "woni-find-row", () => openSearchResult(hit)), top = el("span", "woni-find-top");
    top.append(el("span", "woni-find-stream", hit.streamTitle || (hit.kind === "alert" ? noticeLabel(hit) : "흐름 없음")),
      el("span", "woni-find-time", listTime(Number(hit.createdAt))));
    card.append(top);
    if (hit.question) card.append(highlighted("woni-find-question", `나: ${hit.question}`, query));
    if (hit.snippet) card.append(highlighted("woni-find-snippet", hit.snippet, query));
    card.dataset.chatId = String(hit.id || "");
    return card;
  }
  function findStatus(text, error = false, retry = null) {
    const line = el("p", error ? "woni-note-hint is-error" : "woni-note-hint", text);
    line.setAttribute("role", error ? "alert" : "status");
    return retry ? [line, button("다시 시도", "quiet", retry)] : [line];
  }
  function renderFind() {
    const query = findSearch.input.value.trim(), nodes = [];
    const data = query && hitsFor === query ? hits : null;
    if (!query) {
      const rows = Array.isArray(streamsData?.items) ? streamsData.items : [];
      nodes.push(el("h3", "woni-find-heading", "흐름"));
      if (streamsError) nodes.push(...findStatus(streamsError, true, () => { streamsError = ""; renderFind(); loadStreams(); }));
      else if (!streamsData) nodes.push(...findStatus("흐름 목록을 불러오고 있어요."));
      else nodes.push(el("p", "woni-note-hint", rows.length ? `최근 순 · ${rows.length}개 · 누르면 그 흐름을 처음부터 봐요` : "원이가 일을 흐름별로 나눠 기억해요."));
      nodes.push(...rows.filter((row) => typeof row?.id === "string").map((row) => streamRow(row, "")));
    } else {
      if (hitsLoading) nodes.push(...findStatus("대화를 찾고 있어요."));
      if (hitsError && !hitsLoading) nodes.push(...findStatus(hitsError, true, () => searchChats()));
      if (data) {
        const streams = (Array.isArray(data.streams) ? data.streams : []).filter((row) => typeof row?.id === "string");
        if (streams.length) nodes.push(el("h3", "woni-find-heading", `흐름 ${streams.length}`), ...streams.map((row) => streamRow(row, query)));
        const items = Array.isArray(data.items) ? data.items : [];
        nodes.push(el("h3", "woni-find-heading", `대화 ${Number(data.total) || items.length}건`));
        if (!items.length) {
          const empty = el("div", "woni-empty");
          empty.append(el("strong", "", "찾는 대화가 없어요"), el("p", "", "다른 낱말로 찾아 보세요. 흐름 이름과 원이 답도 함께 찾아요."));
          nodes.push(empty);
        }
        nodes.push(...items.filter((hit) => typeof hit?.id === "string").map((hit) => hitRow(hit, query)));
      }
    }
    findList.replaceChildren(...nodes);
    findMore.hidden = !(data && data.nextOffset != null);
    findMore.disabled = hitsLoading; findMore.textContent = hitsLoading ? "불러오는 중…" : "더 보기";
  }
  async function loadStreams() {
    if (!api) return;
    const current = authEpoch, generation = ++streamsGen;
    try {
      const data = await api("/api/woni/streams");
      if (current !== authEpoch || generation !== streamsGen) return;
      if (!Array.isArray(data?.items)) throw new Error("not a stream list");
      streamsData = data; streamsError = "";
    } catch (error) {
      if (current !== authEpoch || generation !== streamsGen) return;
      streamsError = serverMessage(error, "흐름 목록을 불러오지 못했어요.");
    }
    streamsAt = Date.now();
    if (view === "find") renderFind();
    renderSide();
  }
  async function searchChats(more = false) {
    if (!api) return;
    const query = findSearch.input.value.trim().slice(0, 100);
    if (more && (hitsLoading || hitsFor !== query || hits?.nextOffset == null)) return;
    const current = authEpoch, generation = ++hitsGen, previous = hits;
    clearTimeout(findTimer);
    if (!query) { hits = null; hitsFor = ""; hitsError = ""; hitsLoading = false; renderFind(); return; }
    hitsLoading = true; hitsError = ""; renderFind();
    try {
      const offset = more ? previous.nextOffset : 0;
      const data = await api(`/api/woni/chat-search?${new URLSearchParams({ q: query, offset: String(offset), limit: "20" })}`);
      if (current !== authEpoch || generation !== hitsGen) return;
      if (!Array.isArray(data?.items)) throw new Error("not a search result");
      if (more) { const ids = new Set(previous.items.map((item) => item.id)); data.items = [...previous.items, ...data.items.filter((item) => !ids.has(item.id))]; data.streams = previous.streams; }
      hits = data; hitsFor = query;
    } catch (error) {
      if (current !== authEpoch || generation !== hitsGen) return;
      hitsError = serverMessage(error, "대화를 찾지 못했어요. 연결을 확인해 주세요.");
      if (!more) { hits = null; hitsFor = ""; }
    }
    hitsLoading = false; renderFind();
  }
  // A found chat: in place if it is already here, else fetched up to it; too far back, its stream from the start.
  async function openSearchResult(hit) {
    const id = hit?.id;
    if (typeof id !== "string" || !chatIdPattern.test(id)) return;
    leaveStream();
    const loaded = mergeChats(olderChats, Array.isArray(latestData?.chats) ? latestData.chats : []);
    if (loaded.some((chat) => chat.id === id)) { jumpTo(id); return; }
    const oldest = loaded[0]?.id, current = authEpoch, generation = ++olderGen;
    olderLoading = true; olderError = ""; olderRetry = null;
    setView("chat"); redraw();
    try {
      const page = await api(`/api/woni/chats?${new URLSearchParams({ through: id, ...(oldest ? { before: oldest } : {}) })}`);
      if (current !== authEpoch || generation !== olderGen) return;
      olderLoading = false;
      if (page?.tooFar === true) {
        if (typeof hit.stream === "string" && streamPattern.test(hit.stream)) openStream(hit.stream, hit.streamTitle || "작업 흐름", null, id);
        else { redraw(); showOriginal(id); }
        return;
      }
      if (!Array.isArray(page?.chats)) throw new Error("not a chat page");
      olderChats = mergeChats(olderChats, page.chats);
      jumpTo(id);
    } catch (_) {
      if (current !== authEpoch || generation !== olderGen) return;
      olderLoading = false; redraw(); showOriginal(id);  // the chat itself still opens in the original window
    }
  }
  function resetHistory() {
    olderChats = []; streamChats = []; streamChatsFor = null; streamHasMore = false; olderGen++;
    olderLoading = false; olderError = ""; olderRetry = null; streamBackTo = null; highlight = null; clearTimeout(highlightTimer);
    streamsData = null; streamsError = ""; streamsGen++; hits = null; hitsFor = ""; hitsError = ""; hitsLoading = false; hitsGen++;
    clearTimeout(findTimer); findSearch.input.value = ""; findList.replaceChildren(); findMore.hidden = true; findBox.hidden = true;
  }
  renderFind();

  // Ryan 2026-11-10 ("햄버거 버튼 누르면 옆으로 화면이 밀리면서 사이드 메뉴가 좀 더 큼지막하게"), as Ryan One 1.42.0:
  // one menu with the screens, the five latest streams, '오늘 정리 부탁', refresh and the board settings.
  // From 900px wide it stays open on the left; narrower, ≡ pushes the window right and slides it in (style.css).
  const side = $("woni-side"), main = $("woni-main"), menuButton = $("woni-menu"), scrim = $("woni-scrim");
  mobileNavigation = makeAgentNav("chat", (next) => {
    if (next === "gideon") openGideonPanel();
    else if (next === "board") dialog.close();
    else if (next !== view) setView(next);
  });
  main.append(mobileNavigation);
  activityBar = el("div", "woni-activity-strip"); activityBar.hidden = true;
  activityBar.setAttribute("aria-label", "원이의 현재 작업과 확인할 일");
  activityBar.append(action("작업 중", () => setView("work")), action("확인할 일", () => setView("tasks")));
  main.insertBefore(activityBar, messages);

  // ── 개발 진행 · 판단 확인 (라이언원 1.60.54 ui/WoniProgress.kt, ui/JudgmentScreen.kt, assistant/JudgmentQueue.kt) ──
  // 진행 카드는 작업 현황 맨 위, 판단 확인함은 메뉴의 한 화면이다. 둘 다 SSH 한 번에 기디언 동기화·판단 전체 집계가 따라오므로
  // 4초 새로고침에 매달지 않고, 그 화면을 열 때와 30초(판단 수는 1분)마다, 쓰기 뒤에만 읽는다.
  const etaClock = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", hour: "numeric", minute: "2-digit", hourCycle: "h23" });
  const reviewFixPrefix = /^사후 검토 결함 수정\s+\d+[a-z]?(?:\([^)]{1,45}\))?\/\d+\s+[\w.-]+:\s*/;
  function shortTitle(title) { const text = String(title || ""); return text.replace(reviewFixPrefix, "").trim() || text; }
  function minutesText(minutes) {
    return minutes < 60 ? `${minutes}분` : minutes % 60 === 0 ? `${Math.floor(minutes / 60)}시간` : `${Math.floor(minutes / 60)}시간 ${minutes % 60}분`;
  }
  function waitText(at, now) {
    if (!validSeconds(at)) return "";
    const minutes = Math.floor(Math.max(0, now - at) / 60);
    return minutes < 60 ? `${minutes}분째` : minutes < 48 * 60 ? `${Math.floor(minutes / 60)}시간째` : `${Math.floor(minutes / 1440)}일째`;
  }
  // 등급별 과거 중간값으로 '20:18쯤 끝날 듯 (약 12분 남음)', 지났으면 '보통보다 13분 더'. 표본이 없는 작업은 null.
  function etaLines(eta, now) {
    if (!eta || !validSeconds(eta.at) || !validSeconds(eta.started_at) || !(eta.median_minutes > 0)) return null;
    const median = eta.median_minutes, elapsed = Math.round(Math.max(0, now - eta.started_at) / 60);
    const headline = now < eta.at ? `${etaClock.format(new Date(eta.at * 1000))}쯤 끝날 듯 (약 ${minutesText(Math.max(1, Math.round((eta.at - now) / 60)))} 남음)`
      : `보통보다 ${minutesText(Math.max(1, elapsed - median))} 더 걸리고 있어요`;
    return { headline, elapsed: `${minutesText(elapsed)}째 · 보통 ${minutesText(median)}`,
      basis: `근거: 지난 ${eta.label} ${eta.samples}건(자동 사후 검토 제외)이 끝나기까지 걸린 시간의 중간값 ${median}분. ` +
        `절반은 ${eta.p25_minutes}~${eta.p75_minutes}분 사이였어요. 그래서 '쯤'으로만 보여 줘요.` };
  }
  // 기디언 작업 상세가 부르는 '예상 끝'(앱 GideonTask.kt의 ProgressEtaLines): 작업 중 묶음에 있고 같은 등급 표본이 있을 때만.
  async function progressEta(id) {
    if (typeof id !== "string" || !gideonTaskPattern.test(id) || !enabled || !api) return null;
    const view = await loadProgress();
    const row = (view?.working || []).find((item) => item.id === id);
    return row ? etaLines(row.eta, Date.now() / 1000) : null;
  }
  function loadProgress(force = false) {
    if (!api || !enabled) return Promise.resolve(progress);
    if (progressLoading) return progressLoading;
    if (!force && Date.now() - progressAt < 30000) return Promise.resolve(progress);
    const current = authEpoch, gen = ++progressGen;
    progressLoading = (async () => {
      try {
        const data = await api("/api/woni/progress");
        if (current === authEpoch && gen === progressGen) { progress = data?.progress || null; progressError = ""; }
      } catch (error) {
        if (current === authEpoch && gen === progressGen) progressError = serverMessage(error, "개발 진행을 확인하지 못했어요.");
      } finally {
        if (gen === progressGen) { progressAt = Date.now(); progressLoading = null; }
        if (current === authEpoch && dialog.open && view === "work") renderProgress();
      }
      return progress;
    })();
    return progressLoading;
  }
  function progressRow(row, state, detail, warn = false) {
    const title = shortTitle(row.title) || "기디언 작업";
    const node = el("button", "agent-row"); node.type = "button"; node.dataset.state = state;
    if (warn) node.dataset.warn = "true";
    node.append(el("strong", "", title));
    if (detail) node.append(el("span", "", detail));
    node.setAttribute("aria-label", `${title}${detail ? `, ${detail}` : ""}, 기디언에서 열기`);
    node.addEventListener("click", () => openGideonTask(row.id));
    return node;
  }
  function progressSection(title, note, rows, more = null) {
    const head = el("div", "woni-progress-section"); head.append(el("h4", "", title));
    if (note) head.append(el("small", "", note));
    const group = el("div", "agent-group"); group.append(...rows);
    if (more) group.append(more);
    return [head, group];
  }
  function renderProgress() {
    const now = Date.now() / 1000;
    const key = JSON.stringify([progress, progressError, Math.floor(now / 30)]);
    if (key === progressKey) return;
    progressKey = key;
    progressPanel.hidden = !progress && !progressError;
    const head = el("div", "woni-progress-head"), title = el("h3", "agent-caption", "개발 진행");
    head.append(title);
    if (!progress) {
      progressPanel.replaceChildren(...(progressError ? [head, el("p", "agent-empty", progressError)] : []));
      return;
    }
    head.append(el("small", "", `${validSeconds(progress.at) ? etaClock.format(new Date(progress.at * 1000)) + " 기준" : ""}${progressError ? " · 이전 확인" : ""}`),
      button("기디언 열기", "woni-progress-open", openGideonPanel));
    const counts = progress.counts || {}, decisions = progress.decisions || [], working = progress.working || [], stalled = progress.stalled || [];
    const unread = counts.done == null;
    const grid = el("div", "woni-progress-counts"); grid.setAttribute("role", "group");
    grid.setAttribute("aria-label", `내 결정 ${counts.decision || 0}, 작업 중 ${counts.working || 0}, 멈춘 듯 ${counts.stalled || 0}, ` +
      (unread ? "끝남과 실패는 읽지 못함" : `지난 24시간 끝남 ${counts.done} 실패 ${counts.failed ?? 0}`));
    for (const [label, value, strong] of [["내 결정", String(counts.decision || 0), counts.decision > 0], ["작업 중", String(counts.working || 0), false],
      ["멈춘 듯", String(counts.stalled || 0), counts.stalled > 0], ["끝남/실패", unread ? "–" : `${counts.done}/${counts.failed ?? 0}`, counts.failed > 0]]) {
      const cell = el("div", "woni-progress-count"); if (strong) cell.dataset.strong = "true";
      cell.append(el("strong", "", value), el("span", "", label)); cell.setAttribute("aria-hidden", "true");
      grid.append(cell);
    }
    const nodes = [head, grid, el("p", "woni-progress-note", "끝남·실패는 지난 24시간 기준이에요.")];
    if (decisions.length) {
      const more = decisions.length > 2 ? button(`${decisions.length - 2}건 더 보기`, "woni-progress-more", openGideonPanel) : null;
      nodes.push(...progressSection("내 결정이 필요해요", "오래된 순", decisions.slice(0, 2).map((row) => progressRow(row, "wait",
        [row.reason, waitText(row.since, now) && `${waitText(row.since, now)} 기다림`].filter(Boolean).join(" · "))), more));
    }
    if (working.length) nodes.push(...progressSection("작업 중", null, working.slice(0, 2).map((row) => {
      const eta = etaLines(row.eta, now);
      return progressRow(row, "progress", [row.reason, eta?.elapsed, eta?.headline].filter(Boolean).join(" · "));
    })));
    if (stalled.length) nodes.push(...progressSection("멈춘 듯해요", "진전 없음", stalled.slice(0, 3).map((row) =>
      progressRow(row, "wait", `${row.reason ? `‘${row.reason}’이지만 ` : ""}${waitText(row.last_progress_at, now) || "오래"} 진전이 없어요`, true))));
    const recent = progress.recent;
    if (recent) nodes.push(el("p", "woni-progress-note",
      `지난 24시간 · 끝남 ${recent.done} · 고칠 게 남음 ${recent.findings} · 취소 ${recent.cancelled} · 실패 ${recent.failed}`));
    progressPanel.replaceChildren(...nodes);
  }

  const judgmentBox = el("div", "woni-panel woni-judgment"); judgmentBox.setAttribute("aria-label", "판단 확인"); judgmentBox.hidden = true;
  main.insertBefore(judgmentBox, original);
  const judgmentPane = el("div", "woni-pane");
  const judgmentTabs = el("div", "woni-segment"); judgmentTabs.setAttribute("role", "group"); judgmentTabs.setAttribute("aria-label", "판단 목록");
  const judgmentTabButtons = [[false, "확인할 판단"], [true, "지난 판단"]].map(([past, label]) => toggle(label, past === judgmentPast, () => {
    if (!judgmentControls() || judgmentPast === past) return;
    judgmentPast = past; judgmentDays = 0; judgmentProcessedFrom = judgmentCompleted; loadJudgment();
  }));
  judgmentTabs.append(...judgmentTabButtons);
  function judgmentSelect(label, onChange) {
    const select = el("select", "woni-select"); select.setAttribute("aria-label", label);
    select.addEventListener("change", () => onChange(select.value));
    return select;
  }
  const companySelect = judgmentSelect("회사", (value) => {
    if (value === judgmentCompany || !judgmentControls()) { companySelect.value = judgmentCompany; return; }
    judgmentCompany = value; judgmentProcessedFrom = judgmentCompleted; loadJudgment();
  });
  const periodSelect = judgmentSelect("기간", (value) => {
    if (Number(value) === judgmentDays || !judgmentControls()) { periodSelect.value = String(judgmentDays); return; }
    judgmentDays = Number(value); judgmentProcessedFrom = judgmentCompleted; loadJudgment();
  });
  const judgmentFilters = el("div", "woni-judgment-filters"); judgmentFilters.append(companySelect, periodSelect);
  const judgmentContent = el("div", "woni-judgment-content");
  // The correction field is made once, so a redraw keeps what was typed and the caret.
  const judgmentText = el("textarea", "woni-judgment-text"); judgmentText.rows = 3; judgmentText.maxLength = 400;
  judgmentText.addEventListener("input", () => { const save = judgmentContent.querySelector?.(".woni-judgment-save"); if (save) save.disabled = judgmentForm?.action === "correct" && !judgmentText.value.trim(); });
  judgmentPane.append(el("h3", "woni-detail-title", "판단 확인"), judgmentTabs, judgmentFilters, judgmentContent);
  judgmentBox.append(judgmentPane);

  function judgmentControls() { return !judgmentLoading && !judgmentSaving && !judgmentPending && !principleSaving; }
  function takeJudgmentSummary(page) {
    if (!page?.recent) return;
    judgmentSummary = page.recent; proposalCount = (page.principleProposals || []).length; judgmentSummaryAt = Date.now();
    renderJudgmentEntry(); renderSide();
  }
  async function loadJudgmentSummary() {
    if (!api || !enabled) return;
    const current = authEpoch, gen = ++judgmentSummaryGen; judgmentSummaryAt = Date.now();
    try {
      const page = await api(`/api/woni/judgment-queue?${new URLSearchParams({ grouped: "1", bucket: "recent", limit: "0" })}`);
      if (current === authEpoch && gen === judgmentSummaryGen) takeJudgmentSummary(page);
    } catch (_) { /* 확인함을 열면 연결 오류와 다시 읽기를 보여 준다. */ }
  }
  async function loadJudgment() {
    if (!api || !enabled) return;
    const current = authEpoch, gen = ++judgmentGen;
    judgmentLoading = true; judgmentReadError = ""; renderJudgment();
    try {
      const query = new URLSearchParams({ grouped: "1", bucket: judgmentPast ? "past" : "recent", company: judgmentCompany, days: String(judgmentDays), limit: "1" });
      const page = await api(`/api/woni/judgment-queue?${query}`);
      if (current !== authEpoch || gen !== judgmentGen) return;
      if (judgmentPage && judgmentPage.day !== page?.day) judgmentProcessedFrom = judgmentCompleted;  // 날짜가 바뀌면 처리 수를 새로 센다
      if (judgmentPage?.cards?.[0]?.id !== page?.cards?.[0]?.id) { judgmentExpanded = false; judgmentForm = null; }
      judgmentPage = page; takeJudgmentSummary(page);
    } catch (error) {
      if (current !== authEpoch || gen !== judgmentGen) return;
      judgmentPage = null; judgmentReadError = serverMessage(error, "판단을 불러오지 못했어요. 연결을 확인해 주세요.");
    } finally {
      if (current === authEpoch && gen === judgmentGen) { judgmentLoading = false; renderJudgment(); }
    }
  }
  // 묶인 판단(memberIds)마다 한 번씩 보낸다. 요청 ID는 누를 때 정해 두고 '같은 판단 다시 시도'에서 그대로 쓴다(원이가 같은 교정으로 본다).
  function judgmentSubmission(card, action, text = "") {
    const base = crypto.randomUUID();
    return { day: judgmentPage.day, card, action, text, requestIds: card.memberIds.map((_, index) => `${base}-${index}`), saved: new Set() };
  }
  async function submitJudgment(submission) {
    if (!api || judgmentSaving || (judgmentPending && judgmentPending !== submission)) return;
    judgmentPending = submission; judgmentSaving = true; judgmentSaveError = ""; judgmentForm = null; renderJudgment();
    const current = authEpoch, members = submission.card.memberIds;
    let refusal = "", unknown = false;
    for (const [index, id] of members.entries()) {
      if (submission.saved.has(id)) continue;
      try {
        const result = submission.action === "later"
          ? await api("/api/woni/judgment-queue", { method: "POST", body: { day: submission.day, id } })
          : await api("/api/woni/learned-memory", { method: "POST", body: { requestId: submission.requestIds[index], id, change: submission.action, text: submission.text } });
        if (current !== authEpoch) return;
        if (submission.action === "later" ? result?.snoozed !== 1 : result?.saved !== true) throw new Error("unknown result");
        submission.saved.add(id);
      } catch (error) {
        if (current !== authEpoch) return;
        // 409와 연결 실패는 저장 여부를 모른다: 남은 것은 다음 누름에서 같은 요청으로 보낸다.
        if (error?.status >= 400 && error.status < 500 && error.status !== 409 && error.message) refusal ||= error.message;
        else { unknown = true; break; }
      }
    }
    judgmentSaving = false;
    const saved = submission.saved.size;
    if (unknown) judgmentSaveError = "저장 결과를 확인하지 못했어요. 같은 판단을 다시 시도할 수 있어요.";
    else {
      judgmentPending = null;
      if (refusal) judgmentSaveError = saved ? `${members.length}건 중 ${saved}건을 저장했어요. 나머지는 목록을 다시 확인해 주세요.` : refusal;
      else { judgmentCompleted++; notify(submission.action === "later" ? "오늘은 넘겼어요." : "판단을 저장했어요."); }
    }
    renderJudgment();
    if (!unknown) loadJudgment();
  }
  async function decidePrinciple(proposal, approved) {
    if (!api || principleSaving || judgmentSaving) return;
    principleSaving = proposal.id; principleError = ""; renderJudgment();
    const current = authEpoch, unknown = "결정 결과를 확인하지 못했어요. 목록을 새로고침해 주세요.";
    try {
      const result = await api("/api/woni/principle-proposal", { method: "POST", body: { id: proposal.id, approved } });
      if (current !== authEpoch) return;
      if (result?.id !== proposal.id) throw new Error("unknown result");
      notify(approved ? "원칙에 넣었어요." : "넣지 않기로 했어요.");
    } catch (error) {
      if (current !== authEpoch) return;
      principleError = error?.status === 409 ? unknown : serverMessage(error, unknown);
    } finally {
      if (current === authEpoch) { principleSaving = null; renderJudgment(); loadJudgment(); }
    }
  }
  function renderJudgmentEntry() {
    const key = JSON.stringify([judgmentSummary, proposalCount]);
    if (key === judgmentEntryKey) return;
    judgmentEntryKey = key;
    const counts = Object.entries(judgmentSummary?.companyCounts || {}).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]);
    const lines = [el("strong", "", judgmentSummary ? `확인할 판단 ${judgmentSummary.total}건` : "판단 확인")];
    if (counts.length) lines.push(el("span", "", counts.slice(0, 4).map(([name, n]) => `${name} ${n}`).join(" · ") + (counts.length > 4 ? ` 외 ${counts.length - 4}곳` : "")));
    if (proposalCount > 0) lines.push(el("span", "woni-judgment-entry-proposal", `원칙 수정안 ${proposalCount}건이 승인을 기다려요`));
    judgmentEntry.replaceChildren(...lines);
  }
  judgmentEntry.addEventListener("click", () => setView("judgment"));
  const evidenceLabels = { transcript: "녹취", summary: "기록 요약", chat: "원이 대화", gmail: "메일", slack: "Slack", gideon: "기디언" };
  function evidenceSource(card) {
    const evidence = card.evidence || {}, label = evidenceLabels[evidence.source] || "기록", id = evidence.sourceId;
    if (!id) return null;
    if (["gmail", "slack"].includes(evidence.source) && /^https:\/\//.test(evidence.sourceUrl || "")) {
      const link = el("a", "secondary woni-wide woni-source-link", `${label} 원문 열기`);
      link.href = evidence.sourceUrl; link.target = "_blank"; link.rel = "noopener noreferrer";
      return link;
    }
    if (evidence.source === "gideon") return gideonTaskPattern.test(id) ? button(`${label} 원문 열기`, "secondary woni-wide", () => openGideonTask(id)) : null;
    if (evidence.source === "chat") return chatIdPattern.test(id) ? button(`${label} 원문 열기`, "secondary woni-wide", () => { leaveStream(); jumpTo(id); }) : null;
    return button(`${label} 원문 열기`, "secondary woni-wide", () => openNote(id, "judgment"));
  }
  // 녹취 근거는 그 구간과 앞뒤 한 마디를 바로 보여 준다(앱 NoteSheet openEvidence, /api/woni/transcript?evidenceId&context=1).
  function passageBox(card) {
    const evidence = card.evidence || {};
    if (evidence.source !== "transcript" || !evidence.sourceId || !evidence.evidenceId) return null;
    const key = `${evidence.sourceId}:${evidence.evidenceId}`, state = judgmentPassage?.key === key ? judgmentPassage : null;
    if (!state) return button("녹취 앞뒤 보기", "quiet", () => loadPassage(key, evidence));
    if (state.loading) return el("p", "woni-note-hint", "녹취 구간을 불러오고 있어요…");
    if (state.error) return el("p", "woni-note-hint is-error", state.error);
    const list = el("div", "woni-judgment-passage");
    const rows = Array.isArray(state.data?.context) && state.data.context.length ? state.data.context : [state.data || {}];
    for (const row of rows) {
      const line = el("p", row.id === evidence.evidenceId ? "is-target" : "", `${row.speaker ? `${row.speaker} · ` : ""}${row.text || ""}`);
      list.append(line);
    }
    return list;
  }
  async function loadPassage(key, evidence) {
    if (!api) return;
    const current = authEpoch;
    judgmentPassage = { key, loading: true }; renderJudgment();
    try {
      const data = await api(`/api/woni/transcript?${new URLSearchParams({ id: evidence.sourceId, evidenceId: evidence.evidenceId, context: "1" })}`);
      if (current === authEpoch && judgmentPassage?.key === key) judgmentPassage = { key, data };
    } catch (error) {
      if (current === authEpoch && judgmentPassage?.key === key) judgmentPassage = { key, error: serverMessage(error, "녹취 구간을 불러오지 못했어요.") };
    }
    if (current === authEpoch) renderJudgment();
  }
  function proposalCard(proposal, controls) {
    const box = el("section", "woni-group woni-principle");
    box.append(el("small", "woni-principle-label", `원이가 틀린 예측 ${proposal.misses}건에서 만든 원칙안`), el("p", "woni-principle-text", proposal.text));
    if (proposal.reason) box.append(el("p", "woni-note-hint woni-principle-reason", proposal.reason));
    box.append(el("p", "woni-principle-replay", `과거 선택 ${proposal.replay.n}건으로 다시 채점: ${proposal.replay.before} → ${proposal.replay.after}, 새로 틀린 것 없음`));
    if (proposal.smallSample) box.append(el("p", "woni-note-hint", "아직 표본이 적어요"));
    if (principleSaving === proposal.id) box.append(el("p", "woni-note-hint", "결정을 저장하고 있어요…"));
    const actions = el("div", "woni-detail-actions");
    const yes = button("원칙에 넣기", "primary", () => decidePrinciple(proposal, true)), no = button("넣지 않기", "secondary", () => decidePrinciple(proposal, false));
    yes.disabled = no.disabled = !controls;
    actions.append(yes, no); box.append(actions);
    return box;
  }
  function judgmentFormBox(card) {
    const withdraw = judgmentForm.action === "withdraw";
    const box = el("section", "woni-group woni-judgment-form");
    const label = el("label", "woni-group-heading", withdraw ? "철회 이유 (선택)" : "고친 판단");
    judgmentText.id = "woni-judgment-text"; label.htmlFor = "woni-judgment-text";
    const actions = el("div", "woni-detail-actions");
    const save = button(withdraw ? "철회" : "교정 저장", "primary woni-judgment-save", () => {
      const text = judgmentText.value.trim();
      if (!withdraw && !text) return;
      submitJudgment(judgmentSubmission(card, judgmentForm.action, text));
    });
    save.disabled = !withdraw && !judgmentText.value.trim();
    actions.append(save, button("취소", "quiet", () => { judgmentForm = null; renderJudgment(); }));
    box.append(el("p", "woni-group-title", withdraw ? "판단 철회" : "판단 고치기"), label, judgmentText, actions);
    return box;
  }
  function renderJudgment() {
    if (judgmentBox.hidden && view !== "judgment") return;
    const page = judgmentPage, card = page?.cards?.[0] || null, controls = judgmentControls();
    const key = JSON.stringify([page, judgmentLoading, judgmentReadError, judgmentSaving, judgmentSaveError, judgmentPending && [judgmentPending.card.id, judgmentPending.action],
      judgmentExpanded, judgmentForm, judgmentPassage, principleSaving, principleError, judgmentCompleted, judgmentProcessedFrom, judgmentPast, judgmentCompany, judgmentDays]);
    if (key === judgmentKey) return;
    judgmentKey = key;
    judgmentTabButtons.forEach((node, index) => { node.setAttribute("aria-pressed", String((index === 1) === judgmentPast)); node.disabled = !controls; });
    const companies = ["", ...(page?.companies || [])];
    if (judgmentCompany && !companies.includes(judgmentCompany)) companies.push(judgmentCompany);
    companySelect.replaceChildren(...companies.map((name) => { const option = el("option", "", name || "전체 회사"); option.value = name; return option; }));
    companySelect.value = judgmentCompany;
    const periods = judgmentPast ? [["0", "전체 기간"], ["30", "최근 30일"], ["90", "최근 90일"]] : [["0", "최근 14일"], ["7", "최근 7일"]];
    periodSelect.replaceChildren(...periods.map(([value, label]) => { const option = el("option", "", label); option.value = value; return option; }));
    periodSelect.value = String(judgmentDays);
    companySelect.disabled = periodSelect.disabled = !controls;
    const nodes = [], proposals = page?.principleProposals || [];
    if (proposals.length || principleError) {
      nodes.push(el("h4", "woni-find-heading", "원칙으로 올릴까요?"));
      if (principleError) { const error = el("p", "woni-note-hint is-error", principleError); error.setAttribute("role", "alert"); nodes.push(error); }
      for (const proposal of proposals) nodes.push(proposalCard(proposal, controls));
    }
    const remaining = Number(page?.total) || 0, processed = Math.max(0, judgmentCompleted - judgmentProcessedFrom);
    if (judgmentLoading || judgmentSaving) nodes.push(el("p", "woni-note-hint", judgmentSaving ? "저장하고 있어요…" : "판단을 불러오고 있어요…"));
    else if (page) {
      const count = el("p", "woni-judgment-count", `처리 ${processed}건 · 남은 ${remaining}건`); count.setAttribute("role", "status");
      nodes.push(count);
      if (processed + remaining > 0) {
        const bar = el("div", "woni-judgment-bar"), fill = el("span", "");
        bar.setAttribute("role", "progressbar"); bar.setAttribute("aria-label", "처리한 판단");
        bar.setAttribute("aria-valuemin", "0"); bar.setAttribute("aria-valuemax", String(processed + remaining)); bar.setAttribute("aria-valuenow", String(processed));
        fill.style = `transform: scaleX(${(processed / (processed + remaining)).toFixed(3)})`;
        bar.append(fill); nodes.push(bar);
      }
    }
    const error = judgmentSaving ? "" : judgmentSaveError || judgmentReadError;
    if (error) {
      const box = el("section", "woni-group woni-judgment-error"); box.setAttribute("role", "alert");
      box.append(el("p", "", error));
      if (judgmentPending && judgmentPending.card.id !== card?.id) box.append(el("p", "woni-note-hint", judgmentPending.card.text));
      const actions = el("div", "woni-detail-actions");
      if (judgmentPending) { const pending = judgmentPending; actions.append(button("같은 판단 다시 시도", "secondary", () => submitJudgment(pending))); }
      // 결과를 모르는 판단이 남아 있으면 오류와 '같은 판단 다시 시도'를 그대로 둔다(앱처럼). 그것을 풀어야 다른 버튼이 다시 열린다.
      const reload = button("목록 새로고침", "quiet", () => { if (!judgmentPending) judgmentSaveError = ""; loadJudgment(); }); reload.disabled = judgmentLoading;
      actions.append(reload); box.append(actions); nodes.push(box);
    }
    if (!card && !judgmentLoading && !error && page) {
      nodes.push(el("p", "woni-group-title", "남은 판단이 없어요"),
        el("p", "woni-note-hint", judgmentPast || judgmentCompany || judgmentDays ? "회사나 기간을 바꿔 볼 수 있어요." : "14일이 넘은 기록은 지난 판단에서 볼 수 있어요."));
    }
    if (card) {
      const box = el("section", "woni-group woni-judgment-card");
      const dates = card.oldestDay === card.day ? card.day : `${card.oldestDay} ~ ${card.day}`;
      box.append(el("small", "woni-principle-label", card.company || "회사 미분류"),
        el("p", "woni-note-hint", card.size > 1 ? `${card.size}건 같은 판단 · ${dates}` : dates), el("h4", "woni-judgment-text-title", card.text));
      const quote = String(card.evidence?.quote || "").trim();
      if (quote) box.append(el("p", "woni-judgment-quote", `“${quote}”`));
      const more = button(judgmentExpanded ? "근거 접기" : "근거 펼치기", "quiet", () => { judgmentExpanded = !judgmentExpanded; renderJudgment(); });
      more.setAttribute("aria-expanded", String(judgmentExpanded)); box.append(more);
      if (judgmentExpanded) {
        const evidence = el("div", "woni-judgment-evidence");
        evidence.append(el("p", "woni-note-hint", [evidenceLabels[card.evidence?.source] || "기록", card.company, card.day].filter(Boolean).join(" · ")),
          el("p", "woni-quote", quote || "표시할 근거가 없어요."));
        const source = evidenceSource(card); if (source) evidence.append(source);
        const passage = passageBox(card); if (passage) evidence.append(passage);
        box.append(evidence);
      }
      nodes.push(box);
      if (judgmentForm?.cardId === card.id) nodes.push(judgmentFormBox(card));
      else {
        const actions = el("div", "woni-detail-actions");
        const openForm = (action) => { judgmentForm = { cardId: card.id, action }; judgmentText.value = ""; renderJudgment(); judgmentText.focus?.({ preventScroll: false }); };
        const confirm = button("맞아요", "primary", () => submitJudgment(judgmentSubmission(card, "confirm")));
        const edit = button("고쳐요", "secondary", () => openForm("correct")), withdraw = button("아니에요", "secondary", () => openForm("withdraw"));
        const later = button("나중에", "quiet", () => submitJudgment(judgmentSubmission(card, "later")));
        for (const node of [confirm, edit, withdraw, later]) node.disabled = !controls;
        actions.append(confirm, edit, withdraw, later); nodes.push(actions);
      }
    }
    const active = globalThis.document?.activeElement, at = judgmentContent.contains?.(active) && active !== judgmentText
      ? Array.from(judgmentContent.querySelectorAll?.("button") || []).indexOf(active) : -1;
    judgmentContent.replaceChildren(...nodes);
    if (at >= 0) (Array.from(judgmentContent.querySelectorAll?.("button") || [])[at])?.focus?.({ preventScroll: true });
  }
  function resetJudgment() {
    progress = null; progressError = ""; progressAt = 0; progressGen++; progressLoading = null; progressKey = null;
    progressPanel.replaceChildren(); progressPanel.hidden = true;
    judgmentSummary = null; proposalCount = 0; judgmentSummaryAt = 0; judgmentSummaryGen++; judgmentEntryKey = null; renderJudgmentEntry();
    judgmentPast = false; judgmentCompany = ""; judgmentDays = 0; judgmentPage = null; judgmentLoading = false; judgmentReadError = "";
    judgmentGen++; judgmentCompleted = 0; judgmentProcessedFrom = 0; judgmentPending = null; judgmentSaving = false; judgmentSaveError = "";
    judgmentExpanded = false; judgmentForm = null; principleSaving = null; principleError = ""; judgmentKey = null; judgmentPassage = null;
    judgmentText.value = ""; judgmentContent.replaceChildren();
  }
  renderJudgmentEntry();
  const todayAsk = "지금 하던일에서 진행 중인 작업과 내가 챙길 일을 정리해 줘.";  // the app's '오늘 정리 부탁'
  const sideScreens = [["chat", "대화"], ["tasks", "할 일"], ["notes", "기록"], ["work", "작업 현황"], ["judgment", "판단 확인"], ["find", "대화 찾기"]];
  let drawerOpen = false, sideKey = "";
  function sideItem(key, label, fn, extra = null) {
    const node = button("", "woni-side-item", fn); node.dataset.side = key;
    node.append(el("span", "woni-side-label", label));
    if (extra) node.append(extra);
    return node;
  }
  function sideCount(text, label) {
    const count = el("span", "woni-side-count"); count.append(el("span", "sr-only", label), el("span", "", text));
    return count;
  }
  function renderSide(force = false) {
    const counts = tasks?.counts || {}, due = (Number(counts.due) || 0) + (Number(counts.followup) || 0);
    const streams = (Array.isArray(streamsData?.items) ? streamsData.items : []).filter((row) => typeof row?.id === "string" && row.id).slice(0, 5);
    const busy = !!pending || sending || uploading, live = liveRunning();
    // Redrawn only when what it shows changed, so the 4-second refresh keeps focus and hover.
    const judgmentTotal = judgmentSummary ? Number(judgmentSummary.total) || 0 : 0;
    const key = JSON.stringify([view, filter?.id || "", due, judgmentTotal, busy, streamsError, !!streamsData, streams.map((row) => [row.id, row.title, runningOf(row, live), unreadOf(row)])]);
    if (key === sideKey && !force) return;
    sideKey = key;
    const nodes = [el("p", "woni-side-heading", "화면")];
    for (const [name, label] of sideScreens) {
      const count = name === "tasks" ? due : name === "judgment" ? judgmentTotal : 0;
      const item = sideItem(`view:${name}`, label, () => goSide(name), count > 0 ? sideCount(count > 99 ? "99+" : String(count), name === "judgment" ? "확인할 판단 " : "확인 필요 ") : null);
      if (view === name && !(name === "chat" && filter)) item.setAttribute("aria-current", "page");
      nodes.push(item);
    }
    nodes.push(el("p", "woni-side-heading", "최근 작업 흐름"));
    if (!streamsData) nodes.push(el("p", "woni-side-note", streamsError || "흐름을 불러오고 있어요."));
    else if (!streams.length) nodes.push(el("p", "woni-side-note", "아직 흐름이 없어요."));
    for (const row of streams) {
      const extra = runningOf(row, live) > 0 ? el("span", "woni-side-running", "진행 중")
        : unreadOf(row) > 0 ? sideCount(String(unreadOf(row)), "새 답 ") : null;
      const item = sideItem(`stream:${row.id}`, row.title || "작업 흐름", () => { closeDrawer(false); openStream(row.id, row.title); }, extra);
      item.className += " is-stream";
      if (view === "chat" && filter?.id === row.id) item.setAttribute("aria-current", "true");
      nodes.push(item);
    }
    if (streamsData && Number(streamsData.total) > streams.length) nodes.push(sideItem("streams:all", "모든 흐름 보기", () => goSide("find")));
    nodes.push(el("p", "woni-side-heading", "바로 하기"));
    const today = sideItem("do:today", "오늘 정리 부탁", () => { closeDrawer(false); setView("chat"); input.focus?.({ preventScroll: true }); sendSuggestion(todayAsk); });
    today.disabled = busy;
    nodes.push(today, sideItem("do:refresh", "새로고침", reloadAll), sideItem("do:gideon", "기디언 열기", openGideonPanel),
      sideItem("do:settings", "하던일 설정", () => { dialog.close(); globalThis.document?.getElementById?.("settings")?.click?.(); }));
    const active = globalThis.document?.activeElement, at = side.contains?.(active) ? active.dataset?.side : null;
    side.replaceChildren(...nodes);
    if (at) nodes.find((node) => node.dataset?.side === at)?.focus?.({ preventScroll: true });
  }
  // The item pressed in a narrow drawer slides out of reach, so the focus goes to the composer, the find field,
  // or (for a panel, which has no field of its own) back to ≡.
  function goSide(name) {
    closeDrawer(name !== "chat" && name !== "find");
    if (name === "chat") { leaveStream(); setView("chat"); redraw(); input.focus?.({ preventScroll: true }); return; }
    setView(name);
    if (name === "find") findSearch.input.focus?.({ preventScroll: true });
  }
  function reloadAll() {
    closeDrawer();
    refresh(); loadStreams();
    if (view === "tasks") loadTasks();
    if (view === "notes" && !note) loadNotes();
    if (view === "work") { loadProgress(true); loadJudgmentSummary(); }
    if (view === "judgment") loadJudgment();
    notify("새로 불러오고 있어요.");
  }
  // The drawer of a narrow window: the window's own content is pushed right and cannot be reached until it closes.
  function openDrawer() {
    drawerOpen = true; dialog.dataset.drawer = "open"; menuButton.setAttribute("aria-expanded", "true");
    main.inert = true; renderSide(true); loadStreams();
    // ≡ itself is now out of reach: the current screen or stream (else the first item) takes the focus.
    (side.querySelector?.("[aria-current]") || side.querySelector?.(".woni-side-item"))?.focus?.({ preventScroll: true });
  }
  function closeDrawer(returnFocus = true) {
    if (!drawerOpen) return;
    drawerOpen = false; dialog.dataset.drawer = "closed"; menuButton.setAttribute("aria-expanded", "false");
    main.inert = false;
    if (returnFocus) menuButton.focus?.({ preventScroll: true });
  }
  menuButton.addEventListener("click", () => { if (drawerOpen) closeDrawer(); else openDrawer(); });
  scrim.addEventListener("click", () => closeDrawer());
  // A window widened past 900px shows the menu beside the chat; a drawer left open would keep the chat inert.
  globalThis.matchMedia?.("(min-width: 900px)")?.addEventListener?.("change", (event) => { if (event.matches) closeDrawer(false); });
  function touchDevice() { return !!globalThis.matchMedia?.("(pointer: coarse)")?.matches; }

  // keepPlace: chats were added above the ones being read, so the view stays on them instead of jumping.
  function show(data, keepPlace = false) {
    latestData = data;
    const chats = Array.isArray(data.chats) ? data.chats : [];
    if (pending && chats.some((chat) => chat.id === pending.requestId)) {
      const ids = new Set(pending.attachments || []);
      attachments = attachments.filter((item) => !ids.has(item.id));
      if (pending.replyTo && replyTarget && pending.replyTo.id === replyTarget.id && pending.replyTo.part === replyTarget.part) {
        replyTarget = null; replyBox.hidden = true;
      }
      savePending(null); renderAttachments();
    }
    const allChats = mergedChats(chats), visibleChats = filter ? allChats.filter((chat) => chat.stream === filter.id) : allChats;
    const now = Date.now() / 1000, hasOlder = canLoadOlder(allChats);
    const revision = JSON.stringify([visibleChats, dayNumber(now), filter?.id, streamChatsFor, hasOlder,
      olderLoading, olderError, highlight, menuKey, [...rejectedDrafts.keys()], pending, [...blockActs].map(([key, act]) => [key, act.phase]),
      pending && [pendingState, sending, attachments, replyTarget,
        allChats.find((chat) => chat.id === pending.replyTo?.id)]]);
    if (!messages.dataset.loaded || messages.chatRevision !== revision) {
      drawChatRows(visibleChats, now, hasOlder, keepPlace);
      messages.chatRevision = revision;
    }
    filterBox.hidden = view !== "chat" || !filter;
    const filterLabel = $("woni-filter-label"), label = filter ? `흐름: ${filter.title}` : "";
    if (filterLabel.textContent !== label) filterLabel.textContent = label;
    renderReplyPicks();
    const running = data.activity?.running || 0;
    statusRunning = running; renderStatus();
    renderSide();
  }
  function drawChatRows(visibleChats, now, hasOlder, keepPlace) {
    // 답변 행이 기존 블록을 옮기기 전에 초점과 선택 범위를 저장한다.
    const active = globalThis.document?.activeElement;
    const focused = active?.closest?.(".agent-blocks") ? active : null;
    const selectionStart = focused?.selectionStart, selectionEnd = focused?.selectionEnd;
    const selectionDirection = focused?.selectionDirection;
    const atEnd = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 80;
    const oldHeight = messages.scrollHeight, oldTop = messages.scrollTop;
    const nodes = olderRow(visibleChats.length, hasOlder);
    // Rows, not chats (chatRows): a stream shows its own chats by the same rule, so an answer apart in the whole
    // list may sit right under its ask there. The 👉 suggestions go under the bottom answer of the rows shown.
    const rows = chatRows(visibleChats), byId = new Map(visibleChats.map((chat) => [chat.id, chat]));
    const dividers = timeDividers(rows, byId, now), latestId = latestRowId(rows);
    const found = highlight && rowFor(rows, highlight.id, highlight.part)?.key;
    shownRows = rows;
    for (const item of rows) {
      const chat = byId.get(item.id);
      const divider = dividers.get(item.key);
      if (divider) nodes.push(noticeDivider(divider.text, divider.chat));
      const first = nodes.length;
      if (item.kind !== "answer") askRow(nodes, chat, item);
      if (item.kind !== "question") answerRow(nodes, chat, item, latestId);
      if (nodes[first]) nodes[first].dataset.rowKey = item.key;
      if (found === item.key) for (const node of nodes.slice(first)) if (node.className.startsWith("woni-message ")) node.className += " is-found";
    }
    // An empty chat says what Woni is for and offers the same first ask as the menu.
    if (!visibleChats.length && !pending && !rejectedDrafts.size && !filter && !olderLoading) {
      const welcome = el("div", "woni-welcome");
      const ask = action("오늘 정리 부탁", () => sendSuggestion(todayAsk));
      welcome.append(el("strong", "", "무엇을 도와드릴까요?"), el("p", "", "하던 일 정리, 할 일 확인, 기록 찾기를 원이에게 맡겨 보세요."), ask);
      nodes.push(welcome);
    }
    for (const { request, files } of rejectedDrafts.values()) {
      const outgoing = row("user", request.text, files);
      const indicator = el("div", "woni-send-status", "전송되지 않았어요.");
      indicator.append(action("입력창에 복원", () => {
        if (input.value || attachments.length || replyTarget || pending || sending || uploading) {
          notify("작성 중인 대화를 먼저 정리해 주세요.");
          return;
        }
        if (!rejectedDrafts.delete(request.requestId)) return;
        restoreRejectedDraft(request, files);
        renderAttachments(); redraw(); input.focus?.();
      }));
      outgoing.append(indicator); nodes.push(outgoing);
    }
    if (pending) {
      const sentFiles = (pending.attachments || []).map((id) => attachments.find((item) => item.id === id) || { name: "첨부 파일" });
      const outgoing = row("user", pending.text, sentFiles);
      if (pending.replyTo) {
        const own = replyTarget?.id === pending.replyTo.id ? replyTarget.excerpt : "";
        const quoted = loadedChats().find((chat) => chat.id === pending.replyTo.id);
        const excerpt = own || (!quoted ? "" : pending.replyTo.part === "answer" ? visibleAnswer(quoted.answer || "") || quoted.answer : quoted.text);
        outgoing.append(el("div", "woni-send-status", `↩ 답글 · ${excerpt || "이전 메시지"}`));
      }
      const message = sending ? "전송 중…" : pendingState === "checking" ? "전달됨 · 대화 확인 중…" : "전송 여부를 확인하지 못했어요.";
      const indicator = el("div", "woni-send-status", message);
      indicator.setAttribute("role", "status");
      if (pendingState === "uncertain" && !sending) indicator.append(action("다시 보내기", () => sendPending({ retry: true })));
      outgoing.append(indicator); nodes.push(outgoing);
    }
    messages.replaceChildren(...nodes);
    if (focused?.isConnected && globalThis.document.activeElement !== focused) {
      focused.focus?.({ preventScroll: true });
      if (typeof selectionStart === "number" && typeof selectionEnd === "number") {
        focused.setSelectionRange?.(selectionStart, selectionEnd, selectionDirection);
      }
    }
    if (atEnd || !messages.dataset.loaded) messages.scrollTop = messages.scrollHeight;
    else messages.scrollTop = keepPlace ? oldTop + messages.scrollHeight - oldHeight : oldTop;
    messages.dataset.loaded = "1";
  }
  // A working answer shows quiet dots, a failed one the failure colour (style.css); the class stays as before.
  function stateRow(state, node) { node.dataset.state = state; return node; }
  // Ryan's ask. While Woni works on it, what it is doing stays right under it (as before); once its answer has
  // gone below other rows, a link down to it takes that place.
  function askRow(nodes, chat, item) {
    if (chat.text || chat.attachments?.length) nodes.push(row("user", chat.text || "", chat.attachments || [], chat, null, { link: item.detached ? answerLink(chat) : null }));
    if (item.kind !== "question" || item.detached) return;
    if (chat.answer) nodes.push(answerBubble(chat));
    if (["queued", "running"].includes(chat.status)) nodes.push(stateRow("working", row("assistant", chat.progress || "생각하고 있어요…", [], null, chat.answer ? null : chat)));
  }
  // Woni's answer, an alert or a failure; a detached one quotes the ask above its bubble.
  function answerRow(nodes, chat, item, latestId) {
    const askOf = item.detached ? chat : null, failed = ["failed", "interrupted"].includes(chat.status);
    if (chat.answer && !failed) nodes.push(answerBubble(chat, askOf));
    const replies = chat.answer && !failed && chat.id === latestId && !pending ? suggestedReplies(chat.answer) : [];
    if (replies.length) {
      // A suggestion always goes as a reply to this answer (Ryan One app 1.44.0): the answer that finished last can be
      // many asks back, so the reply tells Woni which work it follows instead of a guess from the last few chats.
      nodes.push(pickList(`suggest:${chat.id}`, "추천 답장", textPicks(replies), (item) => sendSuggestion(item.label, { id: chat.id, part: "answer" })));
    }
    // An alert has no ask row, so one still being made shows its working line here (as before).
    else if (["queued", "running"].includes(chat.status)) nodes.push(stateRow("working", row("assistant", chat.progress || "생각하고 있어요…", [], null, chat.answer ? null : chat)));
    // A failure says in Woni's own words what stopped it (Ryan 2026-11-11: after a restart it showed only '완료하지 못했어요'):
    // e.g. '9시 43분 원이 서버 재시작 때 이 작업도 멈췄어요. 그전까지 도구를 12번 썼어요. 다시 보내면 같은 세션에서 이어서 해요.'
    // '다시 보내기' resends it once as the app does; Woni continues a stopped one in its own session.
    else if (failed) {
      nodes.push(stateRow("failed", row("assistant", chat.answer || "답변을 완료하지 못했어요. 원이 앱에서 상태를 확인해 주세요.", [], chat.answer ? chat : null, chat, { askOf })));
      if (chat.kind !== "alert" && chat.text) {
        const box = el("div", "woni-suggestions"); box.setAttribute("aria-label", "다시 보내기");
        if (chat.retriedBy) box.append(el("span", "woni-retried", "다시 보냈어요. 아래 답을 확인해 주세요."));
        else box.append(action("다시 보내기", (event) => resend(chat, event?.currentTarget)));
        nodes.push(box);
      }
    }
  }
  // 공통 블록(원이 woni_show_blocks): 블록이 실린 답은 글을 body(블록 대체 글을 뺀 답)로, 블록은 그 아래에 그린다.
  // 블록 파일을 받지 못한 화면이나 블록이 없는 답은 지금처럼 answer(대체 글까지 담은 완전한 글)만 보인다.
  // blockNodes: 대화별로 그려 둔 블록 묶음(4초 갱신으로 다시 그려도 입력하던 값·열어 둔 탭이 남게 노드를 재사용하고, 바뀐 블록만 고친다).
  // blockActs: 블록("대화 id:블록 id")별 조작 상태 — "sending" 보내는 중 · "uncertain" 결과 불명(같은 request_id·같은 본문으로만
  // 다시 보낸다) · "done" 서버가 돌려준 블록으로 바꿈(대화가 따라올 때까지 그 블록을 유지한다). 하던일 홀릭이·뷰링이 창과 같은 규칙.
  const blockNodes = new Map(), blockActs = new Map();
  function hasBlocks(chat) {
    return typeof AgentBlocks !== "undefined" && Array.isArray(chat?.blocks) && chat.blocks.length > 0 && typeof chat.body === "string";
  }
  function answerBubble(chat, askOf = null) {
    if (!hasBlocks(chat)) return row("assistant", visibleAnswer(chat.answer) || chat.answer, [], chat, chat, { askOf, fold: true });
    const json = JSON.stringify(chat.blocks);
    let entry = blockNodes.get(chat.id);
    if (!entry || entry.json !== json) {
      const changed = entry ? AgentBlocks.changed(entry.blocks, chat.blocks) : null;
      if (changed && changed.every((block) => AgentBlocks.update(entry.box, block))) {
        entry.json = json; entry.blocks = chat.blocks;
      } else {
        entry = { json, blocks: chat.blocks, box: AgentBlocks.render(chat.blocks, { onAction: (event) => blockAction(chat.id, event) }) };
        blockNodes.set(chat.id, entry);
      }
      // 다시 그린 블록에 진행 중인 조작 상태를 되살린다: 서버가 돌려준 블록이 있으면 그것으로, 보내는 중·불명이면 잠근다.
      for (const [key, act] of blockActs) {
        if (!key.startsWith(`${chat.id}:`)) continue;
        const id = act.body.block_id;
        const done = act.phase === "done" ? act : act.previousDone;
        if (done && JSON.stringify(AgentBlocks.find(chat.blocks, id)) !== done.pressed) {
          if (act.phase === "done") { blockActs.delete(key); continue; }
          delete act.previousDone;
        }
        if (act.phase === "done") AgentBlocks.update(entry.box, act.block); else AgentBlocks.lock(entry.box, id);
      }
    }
    const node = row("assistant", visibleAnswer(chat.body), [], chat, chat, { askOf, after: entry.box, fold: true });
    for (const [key, act] of blockActs) {
      if (!key.startsWith(`${chat.id}:`) || act.phase === "done") continue;
      const line = el("div", "woni-send-status agent-action-line", act.phase === "sending" ? "보내는 중…" : "눌렀는지 확인하지 못했어요.");
      line.setAttribute("role", "status");
      if (act.phase === "uncertain") line.append(action("다시 시도", () => blockAction(chat.id, null, key)));
      node.append(line);
    }
    return node;
  }
  // 블록 조작을 보낸다. 요청 ID는 누를 때 한 번만 만들고, 결과가 불명이면 같은 ID·같은 본문으로만 다시 보낸다(retryKey).
  // 원이는 그 조작을 '[화면 조작] …' 글로 이 답에 단 답글처럼 받아 이어 간다.
  async function blockAction(chatId, event, retryKey = null) {
    const key = retryKey || `${chatId}:${event.blockId}`, blockId = key.slice(chatId.length + 1);
    const chat = loadedChats().find((item) => item.id === chatId);
    // 잠금을 풀되 입력은 남긴다. 할 일은 더 새 조회가 오기 전까지만 직전 성공 응답을 유지한다.
    const release = (act = null, accepted = false) => {
      const entry = blockNodes.get(chatId);
      const latestChat = loadedChats().find((item) => item.id === chatId);
      // 본문만 내려온 동안 접수된 조작은 잠금만 풀고 체크 표시를 둔다.
      const source = latestChat && (accepted || hasBlocks(latestChat)) ? latestChat : entry;
      const latest = AgentBlocks.find(source?.blocks, blockId);
      let done = act?.previousDone;
      if (done && source && JSON.stringify(latest) !== done.pressed) done = null;
      if (act) {
        if (done) blockActs.set(key, done);
        else blockActs.delete(key);
      }
      if (!entry) return;
      const block = done?.block ?? latest;
      if (block?.type === "tasks") AgentBlocks.update(entry.box, block); else AgentBlocks.unlock(entry.box, blockId);
    };
    if (retryKey && blockActs.get(key)?.phase !== "uncertain") return;
    if (!api || !chat || blockActs.get(key)?.phase === "sending") { if (!blockActs.has(key)) release(); return; }
    // 진행 블록의 중지는 원이가 받지 않는다(원이가 만든 진행 블록은 중지 버튼이 꺼져 온다).
    if (event && event.action === "stop") { release(); notify("이 진행은 화면에서 멈출 수 없어요. 원이에게 말로 알려 주세요."); return; }
    // 새로 누른 조작은 새 요청 ID·본문으로 보낸다. 결과 불명(uncertain)인 기록만 같은 ID·본문으로 다시 보낸다.
    const prior = blockActs.get(key);
    const act = prior?.phase === "uncertain" ? prior : { pressed: JSON.stringify(AgentBlocks.find(chat.blocks, event.blockId)),
      body: { request_id: crypto.randomUUID(), chat_id: chatId, block_id: event.blockId, action: event.action,
        ...(event.values && Object.keys(event.values).length ? { values: event.values } : {}) } };
    if (prior?.phase === "done" && prior.block?.type === "tasks") act.previousDone = prior;
    const current = authEpoch;
    act.phase = "sending"; blockActs.set(key, act); redraw();
    try {
      const result = await api("/api/woni/action", { method: "POST", body: act.body });
      if (current !== authEpoch) return;
      if (typeof result?.ok !== "boolean") { act.phase = "uncertain"; return; }  // 본문 유실 등: 확정이 아니다
      if (result.block && typeof result.block === "object") {
        act.phase = "done"; act.block = result.block;
        delete act.previousDone;
        const box = blockNodes.get(chatId)?.box;
        if (box) AgentBlocks.update(box, result.block);
      } else release(act, result.ok);
      if (!result.ok) notify("처리되지 않았어요. 블록 상태를 확인해 주세요.");
    } catch (error) {
      if (current !== authEpoch) return;
      // 확정 거절(400·404 등, 원이 쓰기와 같은 기준: 408·409·429·보안 갱신은 아니다)은 알리고 버튼을 되살린다. 그 밖은 결과 불명.
      const code = Number(error?.status);
      if (!error?.unauthorized && code >= 400 && code < 500 && ![408, 409, 429].includes(code) && error?.code !== "csrf_expired") {
        release(act); notify(`처리하지 못했어요. ${error?.message || ""}`.trim());
      } else act.phase = "uncertain";
    } finally {
      if (current === authEpoch) { redraw(); refresh(); }
    }
  }
  // Resends a failed or stopped ask once (retryOf): Woni links it to the failed one, so another tap returns that resend.
  async function resend(chat, button) {
    if (sending || resending.has(chat.id)) return;
    if (chat.errorKind !== "interrupted" && Number(chat.toolsRan) > 0 &&
        !globalThis.confirm?.("이전 시도에서 원이가 작업을 실행했을 수 있어요. 다시 보내면 답변 전송·할 일 변경 같은 작업이 한 번 더 실행될 수 있어요. 다시 보낼까요?")) return;
    const ids = (chat.attachments || []).map((file) => file?.id).filter((id) => typeof id === "string");
    const decisionVersion = chat.replyTo?.decisionVersion;
    const reply = chat.replyTo?.id ? { id: chat.replyTo.id, part: chat.replyTo.part,
      ...(Number.isInteger(decisionVersion) && decisionVersion > 0 ? { decisionVersion } : {}) } : null;
    const body = { text: chat.text, requestId: crypto.randomUUID(), retryOf: chat.id, ...(ids.length ? { attachments: ids } : {}), ...(reply ? { replyTo: reply } : {}) };
    resending.add(chat.id); if (button) button.disabled = true;
    try {
      await api("/api/woni", { method: "POST", body, csrfRetry: false });
      status.textContent = "다시 보냈어요.";
    } catch (_) {
      status.textContent = "다시 보냈는지 확인하지 못했어요. 잠시 뒤 목록을 확인해 주세요.";
    } finally {
      resending.delete(chat.id); if (button) button.disabled = false;
      refresh();
    }
  }
  function scheduleRefresh(immediate = false) {
    clearTimeout(timer);
    if (!enabled || document.hidden || reading) return;
    const delay = dialog.open ? 4000 : runKey ? 6000 : 30000;
    timer = setTimeout(refresh, immediate ? 0 : delay);
  }
  async function refresh() {
    clearTimeout(timer);
    if (!enabled || document.hidden || reading || !api) return;
    reading = true; const current = authEpoch;
    try {
      const data = await api("/api/woni");
      if (current !== authEpoch || !enabled) return;
      // A finished chat pushed out of the 60-chat window stays as an earlier chat, so the list keeps no gap.
      const left = slidOut(latestData?.chats || [], Array.isArray(data?.chats) ? data.chats : []);
      if (left.length) olderChats = mergeChats(olderChats, left);
      latestData = data; archiveStale = false; observeReplies(data);
      const key = runningKey(data?.chats), started = key !== runKey; runKey = key;
      if (dialog.open && !document.hidden) {
        show(data);
        // The to-do list is read when its tab opens and every 30 seconds while it stays open.
        if (view === "tasks" && Date.now() - tasksAt >= 30000) loadTasks();
        // The menu's latest streams are read on opening, once a minute while the window stays open, and at once when an
        // ask starts, gets its stream or ends (the badge, the order and the new-answer count follow without a reload).
        if (started || Date.now() - streamsAt >= 60000) loadStreams();
        if (focusId) {
          const id = focusId; focusId = null;
          if (loadedChats().some((chat) => chat.id === id)) rowNode(id)?.scrollIntoView?.({ block: "center" });
          else showOriginal(id);
        }
      }
      if (current === authEpoch && dialog.open && !document.hidden && view === "work") {
        if (Date.now() - progressAt >= 30000) loadProgress();
        if (Date.now() - judgmentSummaryAt >= 60000) loadJudgmentSummary();
        try {
          const result = await api("/api/woni/activity");
          if (current === authEpoch && dialog.open) { workData = result; workError = ""; }
        } catch (_) { if (current === authEpoch && dialog.open) workError = "작업 현황을 확인하지 못했어요."; }
        if (current === authEpoch && dialog.open && view === "work") renderWork();
      }
    } catch (_) {
      if (current === authEpoch && dialog.open) {
        archiveStale = true;
        status.textContent = "원이에 연결하지 못했어요. 잠시 후 다시 확인해 주세요.";
        if (view === "work") { workError = "작업 현황을 확인하지 못했어요."; renderWork(); }
      }
    } finally {
      reading = false;
      scheduleRefresh(current !== authEpoch);
    }
  }
  document.addEventListener("visibilitychange", refresh);
  function openPanel(next = "chat", allowNative = true) {
    if (dialog.open) { setView(next); return; }
    pending = savedPending();
    if (allowNative && !hasDraft() && !sending) {
      try {
        const host = window.RyanOneHost;
        if ((host?.version === 1 || host?.version === 2) && host.openWoni?.(focusId || "") === true) {
          focusId = null;
          return;
        }
      } catch (_) { /* The normal web composer remains available if the host cannot navigate. */ }
    }
    if (pending) {
      if (!attachments.length) attachments = (pending.attachments || []).map((id) => ({ id, name: "첨부 파일", state: "ready" }));
      if (pending.replyTo && !replyTarget) {
        replyTarget = { ...pending.replyTo, excerpt: "대상 메시지" };
      }
      replyBox.hidden = true;
    }
    document.querySelector?.(".gideon-dialog[open]")?.close();
    renderAttachments(); dialog.showModal(); setView(next);
    loadTasks();  // once on opening, for the count on the to-do tab
    loadStreams();  // the menu's latest streams
    if (latestData || pending) show(latestData || { chats: [], activity: {} });
    if (next === "chat") {
      markVisibleRead();
      if (!touchDevice()) input.focus({ preventScroll: true });
    }
    refresh();
  }
  open.addEventListener("click", () => openPanel());
  $("woni-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => { closeQuick(); closeDrawer(false); services.voice?.stop(input); epoch++; scheduleRefresh(); });
  chatTab.addEventListener("click", () => setView("chat"));
  workTab.addEventListener("click", () => setView("work"));
  tasksTab.addEventListener("click", () => setView("tasks"));
  notesTab.addEventListener("click", () => setView("notes"));
  // '전체 대화' shows every chat here; only Esc or back returns to the stream list a stream was opened from.
  $("woni-filter-clear").addEventListener("click", () => { leaveStream(); redraw(); });
  findOpen.addEventListener("click", () => {
    if (view === "find") { setView("chat"); return; }
    setView("find"); findSearch.input.focus?.({ preventScroll: true });
  });
  // Esc and the phone's back (app.js sends a cancelable "cancel") step back out of the menu drawer, a stream or the
  // find screen first, in that order; with nothing left, they close the window.
  // Esc is taken at keydown: Chrome stops honouring a second cancel in a row without a click in between.
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !event.isComposing && stepBack()) event.preventDefault();
  });
  dialog.addEventListener("cancel", (event) => { if (stepBack()) event.preventDefault(); });
  // Reaching the top of the list fetches the chats before it. A failure waits for '다시 시도' (no automatic repeat).
  messages.addEventListener("scroll", () => {
    if (view !== "chat" || !messages.dataset.loaded || olderLoading || olderError || messages.scrollTop > 120) return;
    if (canLoadOlder()) loadOlder();
  });
  $("woni-reply-clear").addEventListener("click", () => {
    if (pending) { status.textContent = "이전 메시지의 전송 여부를 먼저 확인해 주세요."; return; }
    replyTarget = null; replyBox.hidden = true; renderReplyPicks();
  });
  const quick = $("woni-quick"), quickOptions = $("woni-quick-options");
  function closeQuick() {
    quickOptions.hidden = true;
    quickOptions.replaceChildren();
    quick.setAttribute("aria-expanded", "false");
  }
  quick.addEventListener("click", () => {
    if (!quickOptions.hidden) { closeQuick(); return; }
    const replies = quickReplies();
    if (replies.length) quickOptions.replaceChildren(pickList("quick", "빠른 답장 · 누르면 바로 전송", textPicks(replies), (item) => {
      closeQuick();
      quick.focus();
      return sendSuggestion(item.label, replyTarget);
    }));
    else quickOptions.replaceChildren(el("span", "", "하던일 설정에서 문구를 추가해 주세요."));
    quickOptions.hidden = false;
    quick.setAttribute("aria-expanded", "true");
    quickOptions.querySelector("button")?.focus();
  });
  attach.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => { addFiles(fileInput.files); fileInput.value = ""; });
  input.addEventListener("paste", (event) => {
    const files = Array.from(event.clipboardData?.files || []);
    if (files.length) { event.preventDefault(); addFiles(files); }
  });
  input.addEventListener("input", (event) => {
    clearRestoredDecisionIfEmpty();
    services.voice?.typed(input, event);
  });
  input.addEventListener("compositionstart", () => { composing = true; });
  input.addEventListener("compositionend", () => { composing = false; compositionEndedAt = Date.now(); });
  // The board's rule (app.js terminal draft): on a computer Enter sends and Shift+Enter keeps a newline; a phone's
  // Enter is a newline (its send button sends). Cmd/Ctrl+Enter sends everywhere. The Enter that commits Korean
  // composition (isComposing or 229) neither sends nor is held back; macOS Chrome then repeats it once composition
  // has ended, and that one sends. Only the shortcut keeps its old 80ms guard after composition.
  if (touchDevice() && $("woni-hint")) $("woni-hint").textContent = "보내기 버튼으로 보내요";
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const shortcut = event.metaKey || event.ctrlKey;
    if (!shortcut && (event.shiftKey || event.altKey || touchDevice())) return;
    if (event.isComposing || composing || event.keyCode === 229) { if (shortcut) event.preventDefault(); return; }
    event.preventDefault();
    if (shortcut && Date.now() - compositionEndedAt < 80) return;
    form.requestSubmit();
  });
  mic.addEventListener("click", () => services.voice?.toggle(input, (text) => { status.textContent = text; },
    () => JSON.stringify([replyTarget?.id, replyTarget?.part, replyTarget?.decisionVersion, attachments.map(item => item.id)])));
  async function sendPending({ retry = false } = {}) {
    if (!pending || sending) return;
    const request = pending, current = authEpoch;
    sendRejection = "";
    sending = true; pendingState = retry ? "retrying" : "sending"; renderAttachments();
    show(latestData || { chats: [], activity: {} });
    try {
      await api("/api/woni", { method: "POST", body: request, csrfRetry: false });
      if (current === authEpoch && pending?.requestId === request.requestId) pendingState = "checking";
    } catch (error) {
      if (current !== authEpoch || pending?.requestId !== request.requestId) return;
      const { status: httpStatus, code, message } = error || {};
      // The shared API supplies a generic message if a response has no server error text.
      // A refusal of a retry only describes that attempt. The original may already be saved.
      const refused = !retry && httpStatus >= 400 && httpStatus < 500 && httpStatus !== 408 && httpStatus !== 409 &&
        code !== "csrf_expired" && typeof message === "string" && message.trim() &&
        message !== `요청을 완료하지 못했습니다 (${httpStatus}).`;
      if (!refused) {
        pendingState = "uncertain";
      } else {
        savePending(null);
        sendRejection = message;
        const sentIds = new Set(request.attachments || []);
        const rejectedFiles = attachments.filter((item) => sentIds.has(item.id));
        const nextFiles = attachments.filter((item) => !sentIds.has(item.id));
        if (replyTarget && request.replyTo?.id === replyTarget.id && request.replyTo.part === replyTarget.part) {
          replyTarget = null; replyBox.hidden = true;
        }
        if (input.value || nextFiles.length || uploading || replyTarget) {
          attachments = nextFiles;
          rejectedDrafts.set(request.requestId, { request, files: rejectedFiles });
        } else restoreRejectedDraft(request, rejectedFiles);
      }
    } finally {
      if (current === authEpoch) {
        sending = false; renderAttachments();
        if (dialog.open) show(latestData || { chats: [], activity: {} });
        refresh();
      }
    }
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (services.voice?.busy?.(input) || pending || sending || uploading || composing) return;
    if (attachments.some((item) => item.state !== "ready")) { status.textContent = "첨부를 다시 올리거나 제거해 주세요."; return; }
    const text = input.value.trim() ? input.value : attachments.length ? "첨부한 파일을 확인해 줘" : "";
    if (!text) return;
    if (restoredDecisionId && (replyTarget?.id !== restoredDecisionId || !replyTarget.decisionVersion)) {
      status.textContent = "맡긴 일의 최신 결정 카드에서 답장을 눌러 다시 연결해 주세요.";
      return;
    }
    const ids = attachments.map((item) => item.id);
    const reply = replyTarget ? { id: replyTarget.id, part: replyTarget.part,
      ...(replyTarget.decisionVersion ? { decisionVersion: replyTarget.decisionVersion } : {}) } : null;
    savePending({ text, requestId: crypto.randomUUID(), ...(ids.length ? { attachments: ids } : {}), ...(reply ? { replyTo: reply } : {}) });
    input.value = ""; restoredDecisionId = null; replyBox.hidden = true; leaveStream(); renderReplyPicks();
    services.voice?.stop(input);
    const result = sendPending(); messages.scrollTop = messages.scrollHeight;
    await result;
  });
  function setAvailable(value) {
    const changed = enabled !== value;
    enabled = value; open.hidden = !enabled;
    if (changed) document.dispatchEvent?.(new Event("woni-availability"));
  }
  window.SessionholicWoni = {
    makeAgentNav,
    get available() { return enabled; },
    openSection(next) { if (enabled) openPanel(["chat", "tasks", "notes"].includes(next) ? next : "chat", false); },
    hasDraft,
    async check(call, helpers = {}) {
      api = call; services = helpers; mic.hidden = !services.voice?.supported(); const current = authEpoch;
      try {
        const data = await api("/api/woni?availability=1");
        if (current === authEpoch) {
          setAvailable(!!data.enabled);
          if (enabled) { loadSeen(); if (focusId) open.click(); refresh(); }
        }
      } catch (_) { if (current === authEpoch) setAvailable(false); }
    },
    openFromNotification(id) {
      if (typeof id !== "string" || !/^[A-Za-z0-9_-]{1,100}$/.test(id)) return false;
      focusId = id; leaveStream();
      if (enabled) { open.click(); refresh(); }
      return true;
    },
    lock() {
      setAvailable(false); epoch++; authEpoch++; clearTimeout(timer); uploadAbort?.abort(); services.voice?.stop(input);
      closeDrawer(false);
      if (dialog.open) dialog.close(); messages.replaceChildren(); delete messages.dataset.loaded;
      input.value = ""; attachments = []; replyTarget = null; replyBox.hidden = true; replyPicks.replaceChildren(); replyPicks.hidden = true;
      delete replyPicks.dataset.revision; messages.chatRevision = null;
      filter = null; latestData = null; workData = null; resetHistory();
      pending = null; pendingState = "uncertain"; sendRejection = ""; restoredDecisionId = null; rejectedDrafts.clear();
      blockNodes.clear(); blockActs.clear(); foldOpen.clear();  // 잠그면 블록 노드·조작 상태도 버린다(늦은 응답이 남기지 않게)
      sending = false; seen = null; unread.clear(); badge();
      readThrough = null; serverRead = 0; readPosting = 0; streamRead = Object.create(null); streamMarks = false; streamPosting = Object.create(null);
      archiveStale = false; renderArchiveFollowup();
      delegatedOpen.clear(); delegatedDetails.clear(); delegatedClosedShown = false; delegatedRevision = null;
      renderDelegated();
      original.replaceChildren(); original.hidden = true; workActivity.replaceChildren(); resetPanels(); renderAttachments();
      clearTimeout(noticeTimer); $("woni-notice").hidden = true; $("woni-notice").textContent = "";
      streamsAt = 0; runKey = ""; resetJudgment(); renderSide(true);
    },
    toastMs,
    chatRows,
    answerLayers,
    progressEta,
  };
  renderSide();
})();
