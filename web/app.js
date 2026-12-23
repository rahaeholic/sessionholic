"use strict";

// Session content is rendered as text. Air15 dictation temporarily stores unfinished recordings in IndexedDB.
// The server names this installation in <meta name="sessionholic-instance">: titles, the
// preference prefix, the history marker and the attachment folder. A missing or broken
// value keeps the public name.
const INSTANCE = (() => {
  const names = {
    title: "세션홀릭 - 에이전트 세션 매니저",
    shortName: "세션홀릭",
    storagePrefix: "sessionholic:",
    historyKey: "sessionholic",
    cachePrefix: "sessionholic-",
    attachmentsDir: ".sessionholic-attachments",
  };
  const valid = {
    title: (value) => value.length > 0 && value.length <= 256,
    shortName: (value) => value.length > 0 && value.length <= 256,
    storagePrefix: (value) => /^[A-Za-z0-9_.:-]{1,32}$/.test(value),
    historyKey: (value) => /^[A-Za-z][A-Za-z0-9_]{0,31}$/.test(value),
    cachePrefix: (value) => /^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$/.test(value),
    attachmentsDir: (value) => /^[A-Za-z0-9._-]{1,64}$/.test(value) && value !== "." && value !== "..",
  };
  try {
    const meta = document.querySelector?.('meta[name="sessionholic-instance"]');
    const given = JSON.parse(meta?.getAttribute?.("content") || "{}");
    if (given && typeof given === "object" && !Array.isArray(given)) {
      for (const key of Object.keys(names)) {
        if (typeof given[key] === "string" && valid[key](given[key])) names[key] = given[key];
      }
    }
  } catch {
    /* a broken name list keeps the public names */
  }
  return Object.freeze(names);
})();
// The list reads top to bottom as what needs you, what is running, what just
// stopped (FINISHED_SECONDS) and everything else; each group by title (titleOrder).
const GROUPS = [
  { key: "needs_input", label: "내 입력 대기", tone: "red" },
  { key: "working", label: "작업 중", tone: "amber" },
  { key: "finished", label: "최근 응답·완료", tone: "green" },
  { key: "rest", label: "이전", tone: "gray" },
];
const FINISHED_SECONDS = 3 * 3600;
// A session put away from the list (ended from the board, or 목록에서 정리) stays away until it
// changes again; changes within this long after are the shutdown's own writes.
const TIDY_GRACE_SECONDS = 120;
function sessionTidied(s) {
  return Number.isInteger(s?.tidiedAt) && (Number(s.updatedAt) || 0) <= s.tidiedAt + TIDY_GRACE_SECONDS;
}
// 목록에서 지우기: unlike a tidy, it stays away after it changes again. This page's own choice
// ({removed, after}) counts at once, and until a snapshot newer than the one shown when the
// board took it (`after`) replaces it; one still in flight (no `after`) counts until it ends.
function sessionRemoved(s) {
  if (!s) return false;
  const local = state.removedLocal?.get(s.key);
  if (local) {
    // The board answers with its version: a snapshot from before it (a read already on its
    // way) does not undo this page's choice; one at or after it says the same or later.
    const read = local.version != null ? (Number(state.snapshot?.version) || 0) >= local.version
      : local.after && state.snapshot !== local.after;
    if (read) state.removedLocal.delete(s.key);
    else return local.removed;
  }
  return Number.isInteger(s.removedAt);
}
function sessionPinned(s) {
  const local = state.pinnedLocal?.get(s?.key);
  if (local && !(local.version != null && Number(state.snapshot?.version) >= local.version)) return local.pinned;
  if (local) state.pinnedLocal.delete(s.key);
  return Number.isInteger(s?.pinnedAt);
}
// Favorite categories: the name each pinned session is grouped under. The board keeps them for
// every device (snapshot.favoriteCategories, the app reads the same); this browser's copy is what
// the list draws at once and, on a board without the store, all there is.
const FAVORITE_UNSORTED = "미분류";
const FAVORITE_UPLOAD_RETRY_MS = 30000;
function favoriteKey(s) {
  const transcript = s.agent === "claude" ? s.sessionId || s.id : s.id;
  const home = s.agent === "claude" ? s.home || ".claude" : s.home || "";
  if (!s.host || !transcript || s.agent === "codex" && !home) return s.key;
  return [s.host, s.agent, home, transcript].join("\u0001");
}
function favoriteCategories() {
  if (!state.favoriteCategories) {
    const saved = prefs.get("favoriteCategories.v1", null);
    const rows = saved && typeof saved === "object" && !Array.isArray(saved) ? Object.entries(saved) : [];
    state.favoriteCategories = new Map(rows.filter(([, name]) => typeof name === "string" && name.trim()));
  }
  adoptFavoriteCategories();
  return state.favoriteCategories;
}
function favoriteCategoryResult(value) {
  return value?.ok === true && Number.isSafeInteger(value.revision) && !!value.categories &&
    typeof value.categories === "object" && !Array.isArray(value.categories);
}
function acceptFavoriteCategories(result) {
  state.favoriteRevision = result.revision;
  state.favoriteServer = result.categories;
  state.favoriteCategories = new Map(Object.entries(result.categories).filter(([, name]) => typeof name === "string" && name));
  prefs.set("favoriteCategories.v1", Object.fromEntries(state.favoriteCategories));
}
// Each snapshot's copy is looked at once. One no older than the last answer replaces this
// browser's names, unless a change is on its way. The names this browser kept before the board
// had the store go up once, those the board has no name for; until that is done nothing is replaced.
function adoptFavoriteCategories() {
  const shared = state.snapshot?.favoriteCategories;
  if (state.favoriteShared === shared || !favoriteCategoryResult(shared) || state.favoriteSending ||
      shared.revision < (state.favoriteRevision || 0) || Date.now() < (state.favoriteRetryAt || 0)) return;
  state.favoriteShared = shared;
  if (!prefs.get("favoriteCategoriesShared.v1", false)) {
    const own = [...state.favoriteCategories].filter(([key]) => !Object.hasOwn(shared.categories, key));
    if (own.length) { sendFavoriteCategories(own, true); return; }
    prefs.set("favoriteCategoriesShared.v1", true);
  }
  acceptFavoriteCategories(shared);
}
async function sendFavoriteCategories(changes, upload = false) {
  const epoch = state.authEpoch;
  state.favoriteSending = (state.favoriteSending || 0) + 1;
  try {
    const result = await api("/api/favorite-categories", { method: "POST", body: { changes: Object.fromEntries(changes) } });
    if (epoch !== state.authEpoch) return;
    if (!favoriteCategoryResult(result)) throw new Error("즐겨찾기 카테고리 저장 결과를 확인하지 못했습니다.");
    if (upload) prefs.set("favoriteCategoriesShared.v1", true);
    // An answer to an earlier change does not have a later one still on its way, and one that
    // came before this browser's own names went up does not have those: neither replaces them.
    if (state.favoriteSending === 1 && prefs.get("favoriteCategoriesShared.v1", false)) acceptFavoriteCategories(result);
    else state.favoriteRevision = Math.max(state.favoriteRevision || 0, result.revision);
  } catch (error) {
    if (epoch !== state.authEpoch) return;
    if (upload) { state.favoriteShared = null; state.favoriteRetryAt = Date.now() + FAVORITE_UPLOAD_RETRY_MS; return; }
    // Back to what the board last said, so the list does not show a name no other device has.
    if (state.favoriteServer) acceptFavoriteCategories({ revision: state.favoriteRevision || 0, categories: state.favoriteServer });
    if (!error.unauthorized && !error.staleAuth) toast(error.message || "즐겨찾기 카테고리를 저장하지 못했습니다.");
  } finally {
    state.favoriteSending--;
    if (epoch === state.authEpoch) render();
  }
}
function saveFavoriteCategories(changes) {
  const labels = favoriteCategories();
  for (const [key, name] of changes) {
    if (name) labels.set(key, name); else labels.delete(key);
  }
  prefs.set("favoriteCategories.v1", Object.fromEntries(labels));
  render();
  if (state.snapshot?.favoriteCategories) sendFavoriteCategories(changes);
}
// The favorites' sections: one "★ 즐겨찾기" until a shown favorite has a category, then one per
// category by name with 미분류 last.
function favoriteGroups(shown) {
  const labels = favoriteCategories(), names = new Set();
  for (const s of shown) if (sessionPinned(s)) names.add(labels.get(favoriteKey(s)) || "");
  if (![...names].some(Boolean)) return [{ key: "favorites", label: "★ 즐겨찾기", tone: "gray" }];
  return [...names].sort((a, b) => !a - !b || a.localeCompare(b, "ko"))
    .map((name) => ({ key: "favorites:" + name, label: "★ " + (name || FAVORITE_UNSORTED), tone: "gray" }));
}
let favoriteEditor = null, favoriteDialog = null;
function closeFavoriteEditor() {
  const trigger = favoriteEditor?.trigger;
  favoriteEditor = null;
  if (favoriteDialog?.open) favoriteDialog.close();
  trigger?.focus?.({ preventScroll: true });
}
function assignFavoriteCategory(name) {
  const s = favoriteEditor?.session;
  if (!s) return;
  closeFavoriteEditor();
  if (sessionPinned(s)) saveFavoriteCategories([[favoriteKey(s), name]]);
  else pinSession(s, name);
}
function submitFavoriteEditor() {
  const editor = favoriteEditor, name = $("favorite-category-input").value.trim();
  if (!editor || !name || name === FAVORITE_UNSORTED) return;
  if (!editor.rename) return assignFavoriteCategory(name);
  const labels = favoriteCategories();
  if ([...labels.values()].includes(name)) return;
  const renamed = [...labels].filter(([, value]) => value === editor.current).map(([key]) => [key, name]);
  closeFavoriteEditor();
  saveFavoriteCategories(renamed);
}
function refreshFavoriteEditor() {
  const editor = favoriteEditor;
  if (!editor) return;
  const labels = favoriteCategories(), names = [...new Set(labels.values())].sort((a, b) => a.localeCompare(b, "ko"));
  const name = $("favorite-category-input").value.trim(), valid = !!name && name !== FAVORITE_UNSORTED;
  setText($("favorite-category-heading"), editor.rename ? "카테고리 이름 변경" : "즐겨찾기 카테고리");
  setText($("favorite-category-help"), editor.rename ? "이 카테고리의 모든 작업에 적용해요."
    : "즐겨찾기를 이름별로 묶어 봅니다. 앱과 웹에서 함께 보여요.");
  const save = $("favorite-category-save");
  setText(save, editor.rename ? "변경" : "저장");
  save.disabled = !valid || editor.rename && names.includes(name);
  const list = $("favorite-category-list");
  setHidden(list, editor.rename);
  if (editor.rename || list.dataset.revision === JSON.stringify([names, editor.current, editor.pinned])) return;
  list.dataset.revision = JSON.stringify([names, editor.current, editor.pinned]);
  const rows = [];
  if (editor.current) rows.push(button(`‘${editor.current}’ 이름 변경`, "favorite-category-rename", () => {
    editor.rename = true;
    $("favorite-category-input").value = editor.current;
    refreshFavoriteEditor();
    $("favorite-category-input").focus(); $("favorite-category-input").select?.();
  }));
  for (const label of [...names, ""]) {
    const chosen = editor.pinned && label === editor.current;
    const row = button((chosen ? "✓ " : "") + (label || FAVORITE_UNSORTED), "favorite-category-option", () => assignFavoriteCategory(label));
    row.setAttribute("aria-pressed", String(chosen));
    rows.push(row);
  }
  list.replaceChildren(...rows);
}
function openFavoriteEditor(s, trigger = null) {
  if (!state.authenticated) return;
  let dialog = favoriteDialog;
  if (!dialog) {
    dialog = favoriteDialog = el("dialog", "plan-dialog favorite-category-dialog");
    dialog.id = "favorite-category-dialog";
    dialog.setAttribute("aria-labelledby", "favorite-category-heading");
    const heading = el("h2"); heading.id = "favorite-category-heading";
    const body = el("div", "dialog-body session-label-body favorite-category-body");
    const label = el("label", "", "카테고리 이름"); label.htmlFor = "favorite-category-input";
    const input = el("input"); input.id = "favorite-category-input"; input.type = "text"; input.maxLength = 24;
    input.autocomplete = "off"; input.setAttribute("aria-describedby", "favorite-category-help");
    input.addEventListener("input", refreshFavoriteEditor);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); submitFavoriteEditor(); }
    });
    const help = el("p", "muted"); help.id = "favorite-category-help";
    const list = el("div", "favorite-category-list"); list.id = "favorite-category-list";
    const actions = el("div", "dialog-actions");
    const save = button("저장", "primary", submitFavoriteEditor); save.id = "favorite-category-save";
    actions.append(button("취소", "quiet", closeFavoriteEditor), save);
    body.append(label, input, help, list);
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeFavoriteEditor(); });
    dialog.append(el("div", "dialog-top"), heading, body, actions);
    document.body.append?.(dialog);
  }
  const pinned = sessionPinned(s), current = pinned ? favoriteCategories().get(favoriteKey(s)) || "" : "";
  favoriteEditor = { session: s, trigger, rename: false, current, pinned };
  $("favorite-category-input").value = current;
  $("favorite-category-list").dataset.revision = "";
  refreshFavoriteEditor();
  sheet(dialog.id).open();
  $("favorite-category-input").focus();
}
async function pinSession(s, category = null) {
  if (!state.authenticated || state.pinnedLocal?.get(s.key)?.busy) return;
  const mark = { pinned: !sessionPinned(s), busy: true }, epoch = state.authEpoch;
  (state.pinnedLocal ||= new Map()).set(s.key, mark);
  render();
  try {
    const result = await api("/api/session/pin", { method: "POST", body: { source: seenSource(s), pinned: mark.pinned } });
    if (epoch !== state.authEpoch) return;
    mark.version = result.version; mark.busy = false;
    if (category != null || !mark.pinned && favoriteCategories().has(favoriteKey(s)))
      saveFavoriteCategories([[favoriteKey(s), category || ""]]);
    render(); poll(false);
    toast(mark.pinned ? "즐겨찾기에 고정했습니다." : "상단 고정을 해제했습니다.");
  } catch (error) {
    if (epoch !== state.authEpoch) return;
    if (state.pinnedLocal.get(s.key) === mark) state.pinnedLocal.delete(s.key);
    render();
    if (!error.unauthorized && !error.staleAuth) toast(error.message);
  }
}
const BADGES = {
  needs_input: ["답 필요", "red"],
  working: ["작업 중", "amber"],
  idle: ["열림", "gray"],
  done: ["완료", "gray"],
  closed: ["닫힘", "gray"],
  unknown: ["실행 확인 전", "gray"],
};
// The list card's badge. 열림 reads 답변 완료 once this page has read the conversation and its
// last message is the agent's answer; 완료 reads the same. The detail header keeps BADGES.
function cardBadge(s) {
  const phase = s.runtimeKnown === false ? "unknown" : s.phase;
  if (phase === "needs_input") return ["내 입력 대기", "red"];
  if (phase === "done" || phase === "idle" && cardAnswered(s)) return ["답변 완료", "green"];
  return BADGES[phase] || ["상태 확인 필요", "gray"];
}
function cardAnswered(s) {
  if (typeof s.waitingFor === "string" && s.waitingFor.trim()) return false;
  const entry = state.chats.get(chatKey(sourceOf(s))), data = entry?.data;
  if (!data || data.stale === true || data.phase !== "idle" || entry.pending ||
      chatKey(data.route || {}) !== chatKey(sourceOf(s))) return false;
  const last = (data.messages || []).findLast((message) => message?.role === "assistant" || message?.role === "user");
  const ts = Number(last?.ts);
  return last?.role === "assistant" && !!String(last.text || "").trim() && Number.isFinite(ts) && ts >= (Number(s.updatedAt) || 0);
}
const AGENTS = { claude: "Claude Code", codex: "Codex" };
const POLL_MS = 60000;
const RECENT_SECONDS = 3 * 24 * 3600;
// Every touch decision reads its thresholds here, so tuning on a real phone
// changes only this object (distances in CSS px, times in ms, speeds in px/ms).
// Conversations open with their bars folded (집중 모드); 집중 모드 해제 or a tap brings them back.
const CONVERSATION_OPENS_FOCUSED = true;
const TERMINAL_DEFAULT_FONT_SIZE = 15;
const TERMINAL_LINE_HEIGHT = 1.35;
const GESTURE = Object.freeze({
  longPressMs: 450, // a press held this long opens the menu (cards, messages)
  pressSlopPx: 10, // drift allowed before a press becomes a drag (long press, swipe, pull)
  tapSlopPx: 10, // a tap moves at most this far between finger down and up
  tapMaxMs: 300, // and lifts within this time
  scrollSettleMs: 120, // a touch this soon after the list moved only stops the scroll
  swipeRatio: 1.7, // |dx| ≥ |dy| × this (within about 30° of horizontal) swipes a card
  swipeRevealPx: 96, // width of the action a card swipe reveals
  swipeActionRatio: 0.6, // a swipe past this share of the card runs its action
  swipeFlickSpeed: 0.4, // a flick this fast opens (left) or closes (right) the swipe
  pullTriggerPx: 64, // pull to refresh fires past this (elastic) distance
  pullMaxPx: 110, // the indicator never travels further
  pullResistPx: 160, // larger: the indicator follows the finger longer
  readingHideTravelPx: 32, // scrolling this far one way hides the conversation's top and bottom bars
  readingBottomPx: 24, // mouse layouts: this close to the end shows them again
  jumpShowPx: 160, // the "맨 아래" button appears this far above the end
  largeTitleCollapsePx: 36, // the list's large title folds into the bar past this
  pinchMinFont: 10, // terminal text size range (pinch and A−/A+)
  pinchMaxFont: 24,
  momentumMinSpeed: 0.35, // a terminal flick at least this fast keeps scrolling
  momentumDecay: 0.94, // share of the speed kept per 16 ms frame
  momentumStopSpeed: 0.03, // below this the scroll stops
  momentumMaxMs: 1600, // and it never runs longer
  sheetDismissRatio: 0.25, // a sheet dragged down past this share of its height closes
  sheetDismissSpeed: 0.5, // or flicked down this fast
  sheetFarRatio: 0.5, // past this (or this fast) a large sheet closes instead of shrinking
  sheetFarSpeed: 1.4,
  sheetExpandPx: 48, // a medium sheet dragged up this far (or flicked) grows
  sheetExpandSpeed: 0.5,
  edgeBackPx: 20, // an iOS home-screen app goes back from a drag that starts this close to the left edge
  edgeForwardPx: 16, // and forward from the right edge
  edgeRatio: 1.2, // |dx| ≥ |dy| × this makes it an edge swipe; steeper drags scroll
  edgeCommitRatio: 0.5, // released past this share of the screen it navigates
  edgeFlickSpeed: 0.5, // or flicked this fast toward it (a flick back cancels)
  edgeParallax: 0.28, // the screen below moves this share of the width (as the slides do)
  edgeSettleMs: 250, // a released swipe finishes its slide in this time (style.css --dur-edge)
});
const INPUT_CLEANUP_NOTICE = "터미널은 닫혔지만 입력 기록 정리가 남았습니다. 목록을 새로고침해 다시 확인해 주세요.";
const $ = (id) => document.getElementById(id);
const prefs = {
  get(key, fallback) {
    try {
      return JSON.parse(localStorage.getItem(INSTANCE.storagePrefix + "ui:" + key)) ?? fallback;
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(INSTANCE.storagePrefix + "ui:" + key, JSON.stringify(value));
    } catch {
      /* optional preferences */
    }
  },
};
const THEMES = ["auto", "light", "dark"];
const TEXT_SIZES = ["xsmall", "small", "default", "large", "xlarge", "xxlarge", "xxxlarge"];
const state = {
  snapshot: null,
  capabilities: null,
  capabilitiesRevision: null,
  // The server process (bootId) the capabilities and their CSRF token were read from.
  capabilitiesBoot: null,
  refreshDeadline: 0,
  csrf: "",
  selected: null,
  launcherChatView: null,
  filters: { host: "", agent: "", project: "", account: "", initiator: "" },
  // The status chips above the list (a GROUPS key: "needs_input", "working",
  // "finished" or "rest"); tapping the active chip again clears it.
  phaseFilter: "",
  sessionCategory: "general",
  selectedBotRequest: null,
  botRequests: emptyBotRequests(),
  // A bot request's conversation, watch-only: one read per open, kept briefly by request.
  botConversations: new Map(),
  accountFilterRoutes: null,
  search: "",
  showOld: false,
  showRemoved: false,
  detailFor: null,
  detailUpdatedAt: null,
  detailRevision: null,
  detailRun: 0,
  detailModes: new Map(),
  route: null,
  plan: null,
  planInline: null,
  runtimeObservations: new Map(),
  runtimeExpiryTimer: null,
  runtimeClock: null,
  planRun: 0,
  launchBusy: false,
  pollTimer: null,
  pollBusy: false,
  pollRun: null, // the list read in flight (poll), shared by callers that wait for it
  manualRun: null, // the manual refresh in flight (manualRefresh), shared by a second press or pull
  seenLocal: new Map(), // session key -> update time this page marked read (markSeen)
  seenFailed: new Map(), // session key -> when its last mark failed (markSeen waits SEEN_RETRY_MS)
  removedLocal: new Map(), // session key -> {removed, after} this page chose until a newer snapshot (sessionRemoved)
  pinnedLocal: new Map(),
  openedLocal: new Map(), // session key -> when this page opened its conversation (markOpened)
  openedHeld: null, // {key, at}: the open conversation's place in 이전 while it is shown beside the list
  updateAvailable: false, // the board serves a newer screen than this page runs (checkWebVersion)
  shownAt: Date.now(), // when the page was last shown (visibilitychange)
  authenticated: false,
  authEpoch: 0,
  loginBusy: false,
  offline: false,
  boardReachable: false, // the board answered while navigator.onLine said offline (checkReachability)
  reachabilityTimer: null,
  reachabilityBusy: false,
  terminals: [],
  terminalsRefreshing: false,
  terminalsError: "",
  terminal: null,
  terminalVisible: false,
  term: null,
  fit: null,
  terminalAfter: 0,
  terminalEpoch: null,
  terminalScreenSize: null,
  terminalRun: 0,
  terminalAbort: null,
  terminalReconnectTimer: null,
  terminalReadStartedAt: 0,
  connected: false,
  terminalAlive: true,
  terminalManualReconnect: false,
  inputQueue: Promise.resolve(),
  inputEpoch: 0,
  inputFailed: false,
  inputRefused: false, // an input a restarted board refused; cleared by the next one sent
  inputRefusedAt: 0, // the refusal, or the latest key dropped after it (INPUT_REFUSED_PAUSE_MS)
  drafts: new Map(),
  composing: false,
  compositionOwner: null,
  draftRevision: 0,
  draftPaste: null,
  closingTerminal: null,
  terminalCloseBusy: false,
  resizeTimer: null,
  resizePending: null,
  lastSize: "",
  fontSize: clampFontSize(prefs.get("fontSize", TERMINAL_DEFAULT_FONT_SIZE)),
  // A wide screen shows the terminal beside the conversation ("나란히"); "크게" covers the board.
  terminalDock: prefs.get("terminalDock", true) !== false,
  inlineTerminal: null,
  launcherWorkspace: null,
  docked: false,
  dockSolo: false,
  dockWidth: 0,
  // Edge swipes (bindEdgeSwipe): on in an iOS home-screen app; this stored switch turns them
  // on anywhere for development. edge: the swipe on screen; forwardEntries: entries this page
  // left by going back (a forward swipe returns to the last); historyCursor: the current entry.
  edgeSwipe: prefs.get("edgeSwipe", false) === true,
  edge: null,
  edgeClickUntil: 0,
  forwardEntries: [],
  historyCursor: null,
  launchNavigationEntries: null,
  dockSide: "terminal",
  screenReaderMode: prefs.get("screenReaderMode", false) === true,
  directTerminalInput: prefs.get("directTerminalInput", null),
  terminalScrollLines: 0,
  terminalScrollPending: 0,
  terminalScrollTimer: null,
  terminalScrollMode: null,
  terminalScrollInFlight: false,
  terminalScrollGeneration: 0,
  terminalMods: { ctrl: false, alt: false, meta: false },
  // 음성 입력 in progress: { field, recognition, … } (startDictation), at most one.
  dictation: null,
  air15Dictation: false, voicePending: false, voiceLoading: false,
  terminalKeyHandled: false,
  terminalMomentum: null,
  toastTimer: null,
  chats: new Map(),
  // Counts conversation opens: an entry's usedAt says which ones were used last (trimChatMemory).
  chatUse: 0,
  draftSavedShapes: new Map(),
  quickRepliesShared: null,
  quickRepliesLocal: null,
  quickRepliesError: "",
  quickRepliesSaving: null,
  quickRepliesEditor: null,
  quickRepliesUnsaved: null,
  // 저장 프롬프트 as the board last answered ({ revision, prompts }); the list's poll names the
  // revision only (savedPromptsSeen), and the bodies are read when it changes.
  savedPrompts: null,
  savedPromptsSeen: null,
  savedPromptsLoading: null,
  savedPromptsError: "",
  savedPromptsSaving: null,
  savedPromptsEditor: null,
  savedPromptsUnsaved: null,
  historySearch: { mode: false, query: "", run: 0, busy: false, hits: new Map(), errors: new Map(), cursor: null, status: "", controller: null },
  // Reading state stays in this tab. Recoverable drafts are stored separately on this device.
  conversationViews: new Map(),
  nativeSessions: new Map(),
  recoveryRun: 0,
  recoveryBusy: null,
  recoveryError: "",
  // Session key -> { phase, base }: the phase an open conversation's own read
  // found, shown while the list still has the phase `base` it had then.
  livePhases: new Map(),
  chatPollTimer: null,
  chatPollRun: 0,
  chatPollCount: 0,
  // Board look (UI preference only) and phone navigation state.
  theme: normalizeTheme(prefs.get("theme", "auto")),
  // Board text size (UI preference only); the terminal has its own size.
  textSize: normalizeTextSize(prefs.get("textSize", "default")),
  detailShown: false,
  // The conversation's top and bottom bars (phones: a tap shows or hides them).
  chromeVisible: true,
  tapHintShown: false,
  tapHintTimer: null,
  terminalOpenRun: 0,
  assetVersions: null,
  // Live updates (/api/events) and the snapshot version they announce.
  events: null,
  eventsRetryAt: 0,
  reopenOnReturn: null, // a session key to open once back from an ended terminal
  // Hidden (or left for the back-forward cache) since last shown. True at first: a page
  // can load hidden (a background tab, a restored session), and nothing reads until shown.
  pageHidden: true,
  snapshotVersion: null,
  eventsSnapshotVersion: null,
  // The server process those versions count in: a restart counts from 0 again.
  serverBoot: null,
  snapshotPending: false,
  snapshotEventTimer: null,
  // The board terminal list's version: the one /api/terminals last returned, the
  // newest a live update announced, and a read asked for while one was in flight.
  terminalsVersion: null,
  eventsTerminalsVersion: null,
  terminalsPending: false,
  terminalsEventTimer: null,
  terminalsReadAt: 0,
};

// --- UI foundation: theme, haptics, screen transitions, bottom sheet -------
// Theme: "auto" follows the device; "light"/"dark" force the board. Only this
// choice is stored, as a UI preference (THEMES is declared above `state`). The
// terminal is always dark, so the browser bar turns dark while it is open.
const THEME_COLORS = { light: "#f2f2f7", dark: "#000000", terminal: "#1c1c1e" };
function normalizeTheme(value) {
  return THEMES.includes(value) ? value : "auto";
}
function applyTheme(theme = state.theme) {
  state.theme = normalizeTheme(theme);
  const root = document.documentElement;
  if (state.theme === "auto") root?.removeAttribute?.("data-theme");
  else root?.setAttribute?.("data-theme", state.theme);
  for (const value of THEMES) {
    const input = $(`theme-${value}`);
    if (input) input.checked = value === state.theme;
  }
  updateThemeColor();
}
// Inside the Ryan One app one look covers the app and this board (Ryan 2026-11-13): the app
// sets the board's theme with { fromHost: true }, and a choice made here tells the app. An
// older app has no RyanOneHost.setTheme, so the board then keeps its own choice as before.
function setTheme(theme, { fromHost = false } = {}) {
  const next = normalizeTheme(theme);
  if (next === state.theme) return;
  applyTheme(next);
  prefs.set("theme", next);
  if (fromHost) return;
  haptic("select");
  try {
    window.RyanOneHost?.setTheme?.(next);
  } catch {
    // The host only mirrors the choice; the board has already applied it.
  }
}
// Board text size: "small"/"large" scale the root font size (style.css section
// 12); "default" removes the attribute. theme-init.js applies the stored
// choice before the first paint.
function normalizeTextSize(value) {
  return TEXT_SIZES.includes(value) ? value : "default";
}
function applyTextSize(size = state.textSize) {
  state.textSize = normalizeTextSize(size);
  const root = document.documentElement;
  if (state.textSize === "default") root?.removeAttribute?.("data-text-size");
  else root?.setAttribute?.("data-text-size", state.textSize);
  for (const value of TEXT_SIZES) {
    const input = $(`text-size-${value}`);
    if (input) input.checked = value === state.textSize;
  }
}
function setTextSize(size) {
  const next = normalizeTextSize(size);
  if (next === state.textSize) return;
  applyTextSize(next);
  prefs.set("textSize", next);
  haptic("select");
  // The composer and terminal measure text; let them follow the new size.
  updateViewport();
}
// A setting changed in another document of this board applies here too: each split pane is a
// page of its own that read its settings when it opened, as is another tab. The browser tells
// every document but the one that stored the change (a `storage` event; null: all cleared).
function followStoredSettings(event) {
  const key = event?.key ?? null, prefix = INSTANCE.storagePrefix + "ui:";
  if (key === null || key === quickRepliesKey()) loadQuickReplyPreferences();
  if (key !== null && !String(key).startsWith(prefix)) return;
  const changed = (name) => key === null || key === prefix + name;
  if (changed("theme")) applyTheme(prefs.get("theme", "auto"));
  if (changed("textSize")) {
    applyTextSize(prefs.get("textSize", "default"));
    updateViewport();
  }
  if (changed("fontSize")) setTerminalFontSize(prefs.get("fontSize", TERMINAL_DEFAULT_FONT_SIZE), { persist: false });
  if (changed("screenReaderMode")) {
    state.screenReaderMode = prefs.get("screenReaderMode", false) === true;
    if ($("terminal-accessibility")) $("terminal-accessibility").checked = state.screenReaderMode;
    if (state.term) state.term.options.screenReaderMode = state.screenReaderMode;
  }
  if (changed("directTerminalInput")) {
    state.directTerminalInput = prefs.get("directTerminalInput", null);
    if ($("terminal-direct-input")) $("terminal-direct-input").checked = directTerminalInput();
    configureTerminalKeyboard();
  }
  if (changed("draftRecovery") && $("draft-recovery")) $("draft-recovery").checked = draftRecoveryEnabled();
  // The next terminal this document opens takes "크게"/"나란히" as the one where it was pressed.
  if (changed("terminalDock")) state.terminalDock = prefs.get("terminalDock", true) !== false;
  if (changed("edgeSwipe")) state.edgeSwipe = prefs.get("edgeSwipe", false) === true;
}
function updateThemeColor() {
  // Both media-specific metas take the forced color; "auto" restores them.
  const forced = boardCovered() ? THEME_COLORS.terminal
    : state.theme === "auto" ? null : THEME_COLORS[state.theme];
  for (const meta of document.querySelectorAll?.('meta[name="theme-color"]') || []) {
    if (meta.dataset && meta.dataset.original == null) meta.dataset.original = meta.getAttribute?.("content") || "";
    const value = forced || meta.dataset?.original;
    if (value && meta.getAttribute?.("content") !== value) meta.setAttribute?.("content", value);
  }
}

// Haptic ticks where the platform has them (Android); silent elsewhere.
const HAPTICS = { select: 8, success: [12, 60, 18], error: [30, 50, 30, 50, 30] };
function haptic(kind = "select") {
  const pattern = HAPTICS[kind];
  if (pattern == null) return false;
  try {
    return globalThis.navigator?.vibrate?.(pattern) === true;
  } catch {
    return false;
  }
}

function prefersReducedMotion() {
  return !!window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
}
function phoneLayout() {
  return !!window.matchMedia?.("(max-width: 700px)")?.matches;
}
function mobileStartOnList() {
  return phoneLayout() && !window.SessionholicWorkspace?.embedded;
}
// A phone held sideways: as short as the board's other short-screen rules.
function shortLayout() {
  return !!window.matchMedia?.("(max-height: 520px)")?.matches;
}
function androidDevice() {
  return /Android/i.test(globalThis.navigator?.userAgent || "");
}
// Height an on-screen keyboard takes from the page. Safari shrinks only the
// visual viewport; Chromium (interactive-widget=resizes-content) shrinks the
// window too, so both are compared with the window's height before a text
// field took the focus (a keyboard only opens for one; a window resized
// without one, as in Stage Manager, is the new full height). Pinch zoom
// (scale) is not a keyboard. A hardware keyboard's shortcut bar stays below
// KEYBOARD_MIN_PX.
const KEYBOARD_MIN_PX = 150;
// External-keyboard traces show a 68–69px accessory bar before WebKit pans.
const IPAD_ACCESSORY_ROOM = 72;
function editingText() {
  const node = document.activeElement;
  return !!node && (node.isContentEditable === true || /^(INPUT|TEXTAREA|SELECT)$/.test(node.tagName || ""));
}
function keyboardInset() {
  const width = window.innerWidth || 0;
  const layout = window.innerHeight || 0;
  const viewport = window.visualViewport;
  const visual = !nativeBoardViewport() && viewport?.height ? viewport.height * (viewport.scale || 1) : layout;
  const visible = androidDevice() && layout ? Math.min(layout, visual) : visual;
  if (state.viewportWidth !== width || !editingText()) {
    state.viewportWidth = width;
    state.viewportTall = layout;
  } else state.viewportTall = Math.max(state.viewportTall || 0, layout);
  return Math.max(0, state.viewportTall - visible);
}
function keyboardOpen() {
  return keyboardInset() > KEYBOARD_MIN_PX;
}
// Phone rules for a conversation's bars (scrolling hides them, a tap toggles
// them, typing folds them, the one-time tap hint) need a touch screen that is
// small: phone-sized, or with an on-screen keyboard that really took the
// space. A wide touch screen (a tablet, with a hardware keyboard or none)
// keeps its bars in place.
function compactChrome() {
  return touchDevice() && (phoneLayout() || shortLayout() || keyboardOpen());
}
// A tablet's screen (an iPad's), whatever the window's size: a narrow split view or Stage
// Manager window on it lays out like a phone but keeps a tablet's height.
function tabletScreen() {
  const screen = globalThis.screen;
  return touchDevice() && Math.min(screen?.width || 0, screen?.height || 0) >= 600;
}
// Typing folds the bars on a phone. A tablet folds them only while its on-screen keyboard takes
// the space, its narrow window too: with a hardware keyboard the header (‹ 세션) stays.
function typingFolds() {
  return compactChrome() && (!tabletScreen() || keyboardOpen());
}
// Runs `update` inside a view transition sliding in `direction` ("push",
// "pop", "present" or "dismiss"; style.css section 11). Without support,
// with reduced motion or in a hidden tab it runs at once. Returns the
// transition, or null when `update` already ran.
let navToken = 0;
function navTransition(direction, update) {
  const root = document.documentElement;
  // A committed edge swipe already slid the screens (bindEdgeSwipe).
  if (nativeBoardViewport() || state.edge?.phase === "commit" ||
      typeof document.startViewTransition !== "function" || prefersReducedMotion() || document.hidden || !root?.dataset) {
    update();
    return null;
  }
  const token = ++navToken;
  root.dataset.nav = direction;
  const clear = () => { if (token === navToken) delete root.dataset.nav; };
  let transition;
  try {
    transition = document.startViewTransition(update);
  } catch {
    clear();
    update();
    return null;
  }
  transition?.finished?.then?.(clear, clear);
  return transition || null;
}
// Phone screens: the list or one conversation. State changes at once (chat
// reads depend on it); only the visible switch may wait for the transition.
// A split pane of a board wider than a phone ([data-desktop-pane], theme-init.js and workspace.js)
// lays out like the board's first pane, not like a phone, whatever its own width.
function compactSessionLayout() {
  const desktopPane = !!document.documentElement?.hasAttribute?.("data-desktop-pane");
  const screen = globalThis.screen;
  const phone = Math.min(screen?.width || 0, screen?.height || 0) < 600 &&
    /Android|iPhone|iPod/i.test(globalThis.navigator?.userAgent || "");
  return !desktopPane && (phoneLayout() || phone);
}
function ryanOneCompact() { return window.RyanOneHost?.compact === true; }
function nativeBoardViewport() {
  return window.RyanOneHost?.layoutViewport === true ||
    (window.SessionholicWorkspace?.embedded && window.parent?.RyanOneHost?.layoutViewport === true);
}
function compactSessionActions() {
  const actions = [];
  if (state.terminalVisible) {
    for (const [id, label] of [["terminal-copy", "선택한 터미널 내용 복사"], ["terminal-bottom", "터미널 맨 아래"],
      ["terminal-compose", "통합 입력 사용"], ["terminal-reopen", "이 세션 다시 열기"], ["terminal-close", "터미널 닫기"]]) {
      const control = $(id);
      if (control && !control.hidden) actions.push({ label, disabled: control.disabled, run: () => control.click() });
    }
    actions.push({ label: "터미널 글자 크게", run: () => setTerminalFontSize(state.fontSize + 1) },
      { label: "터미널 글자 작게", run: () => setTerminalFontSize(state.fontSize - 1) });
    for (const [id, label] of [["terminal-direct-input", "터미널 직접 입력"], ["terminal-accessibility", "스크린리더 지원"]]) {
      const control = $(id);
      if (control) actions.push({ label: `${label} ${control.checked ? "끄기" : "켜기"}`, run: () => control.click() });
    }
  }
  actions.push({ label: "하던일 설정", run: openSettings });
  return actions;
}
function openCompactSessionMenu(trigger) {
  openActionSheet({ title: state.terminalVisible ? "터미널 메뉴" : "하던일 메뉴", preview: state.terminalVisible ? $("terminal-context").textContent : "", actions: compactSessionActions(), trigger });
}
function ryanOneRecordingButton() {
  const control = button("", "ryan-recording icon-button", () => window.RyanOneHost.openRecording());
  control.hidden = true;
  return control;
}
function syncRyanOneRecording() {
  if (!ryanOneCompact()) return;
  const status = window.ryanOneRecording;
  for (const control of document.querySelectorAll?.(".ryan-recording") || []) {
    control.hidden = !["recording", "paused"].includes(status);
    control.dataset.paused = String(status === "paused");
    control.setAttribute("aria-label", status === "paused" ? "녹음 일시정지 · 제어 열기" : "녹음 중 · 제어 열기");
    control.title = control.getAttribute("aria-label");
  }
}
function syncCompactSessionLayout() {
  const compact = compactSessionLayout();
  const host = window.RyanOneHost;
  const shown = host?.setSessionLayout ? document.body.classList.contains("show-detail") : state.detailShown;
  const focused = !!(shown || state.terminalVisible);
  document.documentElement.setAttribute?.("data-compact-mobile", String(compact));
  syncChatAttachInline($("chat-attach-inline"), $("chat-attach"), compact);
  setClass(document.body, "compact-session", compact && focused);
  if (!state.nativeDetailPending && host?.setSessionFocused &&
      (state.sessionFocusHost !== host || state.sessionFocus !== focused)) {
    state.sessionFocusHost = host;
    state.sessionFocus = focused;
    host.setSessionFocused(focused);
  }
  const draft = $("terminal-draft");
  if (draft) {
    draft.originalPlaceholder ??= draft.placeholder;
    draft.placeholder = compact ? "터미널 입력…" : draft.originalPlaceholder;
  }
  const top = document.querySelector?.(".terminal-header");
  if (ryanOneCompact() && top && !top.querySelector(".ryan-recording")) top.append(ryanOneRecordingButton());
  if (!compact) {
    placeModeTabs($("detail"), !state.chromeVisible);
    syncRyanOneRecording();
    return;
  }
  const head = $("detail")?.querySelector?.(".detail-head");
  if (head) {
    head.id ||= "detail-head";
    placeModeTabs($("detail"), true);
    let actions = head.querySelector(".detail-head-actions");
    if (!actions) {
      actions = el("div", "detail-head-actions compact-launcher-actions");
      const menu = button("⋯", "detail-session-menu icon-button", () => openCompactSessionMenu(menu));
      menu.setAttribute("aria-label", "세션 메뉴"); menu.setAttribute("aria-haspopup", "dialog");
      actions.append(menu); head.append(actions);
    }
    if (ryanOneCompact() && !actions.querySelector(".ryan-recording")) actions.prepend(ryanOneRecordingButton());
    if (!head.querySelector(".compact-connection")) {
      const dot = el("span", "compact-connection"); dot.setAttribute("role", "status");
      head.querySelector(".detail-titles")?.prepend?.(dot);
    }
  }
  if (top && !top.querySelector(".compact-terminal-menu")) {
    const menu = button("⋯", "compact-terminal-menu terminal-button", () => openCompactSessionMenu(menu));
    menu.setAttribute("aria-label", "터미널 메뉴");
    menu.setAttribute("aria-haspopup", "dialog");
    top.append(menu);
    const dot = el("span", "compact-connection"); dot.setAttribute("role", "status");
    top.querySelector(".terminal-title-group")?.prepend(dot);
  }
  syncRyanOneRecording();
  syncCompactConnection();
}
function syncCompactConnection() {
  if (!compactSessionLayout()) return;
  const connected = state.terminalVisible ? state.connected : !selectedSession()?.stale;
  const status = state.terminalVisible ? $("terminal-status")?.textContent || "연결 확인 중" : connected ? "대화 보기" : "저장된 대화 · 기기 연결 안 됨";
  for (const dot of document.querySelectorAll?.(".compact-connection") || []) {
    dot.dataset.connected = String(!!connected); dot.setAttribute("aria-label", status); dot.title = status;
  }
  setClass($("terminal-screen"), "compact-connected", !!state.connected);
}
window.addEventListener("ryanone-ready", () => {
  if (!ryanOneCompact()) return;
  if (nativeBoardViewport()) updateViewport();
  else syncCompactSessionLayout();
  setReading(true);
});
window.addEventListener("ryanone-recording", syncRyanOneRecording);

function finishNativeDetail(id) {
  const pending = state.nativeDetailPending;
  if (!pending || pending.id !== id) return;
  clearTimeout(pending.timer);
  // The app has laid out the new WebView. Commit its height and the session
  // view in the same JavaScript turn.
  updateViewport();
  state.nativeDetailPending = null;
  pending.apply();
}
window.addEventListener("ryanone-layout", (event) => finishNativeDetail(event.detail));

function setDetailShown(shown, { direction = null, focus = false } = {}) {
  if (!shown && state.inlineTerminal) leaveInlineTerminal({ loadChat: false });
  if (!shown) state.launcherWorkspace = null;
  if (!shown) rememberConversationView();
  if (!shown) closeConversationMenus();
  const host = window.RyanOneHost;
  const changed = host?.setSessionLayout
    ? document.body.classList.contains("show-detail") !== shown || !!state.nativeDetailPending
    : state.detailShown !== shown;
  const waitForNativeLayout = host?.setSessionLayout && changed && !state.terminalVisible;
  state.detailShown = shown;
  const apply = () => {
    if (shown) document.body.classList.add("show-detail");
    else document.body.classList.remove("show-detail");
    syncCompactSessionLayout();
    let preserveInput = false;
    // A phone lays the conversation out only now: a scroll set while it was
    // hidden did nothing, so a pinned one is put at its end once it has a size.
    if (shown) {
      if (waitForNativeLayout && phoneLayout()) {
        const selected = selectedSession(), input = $("chat-input");
        if (selected && input) {
          const entry = chatEntry(selected);
          preserveInput = entry.composing || dictationListening(input);
          if (!preserveInput) resizeChatInput(entry, selected);
        }
      }
      const list = $("messages");
      keepAtEnd(list);
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => keepAtEnd(list));
    }
    if (focus && !preserveInput) {
      // Entered from the keyboard (enterSession): its input, when it takes text already.
      if (shown) focusPendingInput() || focusDetailBack();
      else restoreSelectedCardFocus();
    }
  };
  let transition = null;
  if (waitForNativeLayout) {
    const id = state.nativeDetailRequest = (state.nativeDetailRequest || 0) + 1;
    clearTimeout(state.nativeDetailPending?.timer);
    state.nativeDetailPending = { id, apply, timer: setTimeout(() => finishNativeDetail(id), 750) };
    state.sessionFocusHost = host;
    state.sessionFocus = shown;
    host.setSessionLayout(shown, id);
  } else {
    if (state.nativeDetailPending) {
      clearTimeout(state.nativeDetailPending.timer);
      state.nativeDetailPending = null;
    }
    transition = direction && changed && phoneLayout() ? navTransition(direction, apply) : (apply(), null);
  }
  syncEvents();
  if (chatVisible()) tickWorking();
  else stopWorkingClock();
  return transition;
}

// Bottom sheet for phone dialogs; wider screens keep the centered dialog.
// Reuse: const sheet = BottomSheet.attach(dialog, { detents: ["medium", "large"], onDismiss });
// sheet.open({ detent: "large" }); sheet.setDetent("medium"); sheet.close().
// The <dialog> takes class "plan-dialog sheet" (a .sheet-handle is added when
// missing); its handle, .dialog-top and title are the drag zone. A drag down,
// a tap outside and the caller's own "cancel" handler should all dismiss via
// onDismiss, which may refuse (e.g. while busy): the sheet then springs back.
function sheetRelease({ offset = 0, velocity = 0, height = 0, detent = "medium", detents = ["medium", "large"] } = {}) {
  // offset: px dragged (down is positive); velocity: px/ms at release.
  const size = Math.max(1, height);
  if (offset > 0) {
    const dismiss = offset > size * GESTURE.sheetDismissRatio || velocity > GESTURE.sheetDismissSpeed;
    const far = offset > size * GESTURE.sheetFarRatio || velocity > GESTURE.sheetFarSpeed;
    if (dismiss && !far && detent === "large" && detents.includes("medium")) return "medium";
    return dismiss ? "close" : detent;
  }
  if (offset < 0 && detent !== "large" && detents.includes("large") &&
      (offset < -GESTURE.sheetExpandPx || velocity < -GESTURE.sheetExpandSpeed)) return "large";
  return detent;
}
// See BottomSheet.unseenPressTaken.
const SHEET_UNSEEN_PRESS_MS = 700;
// A click this soon after the long press's finger lifted is that finger's.
const SHEET_LIFT_CLICK_MS = 300;
class BottomSheet {
  static attach(dialog, options = {}) {
    if (!dialog) return null;
    if (!dialog.bottomSheet) dialog.bottomSheet = new BottomSheet(dialog, options);
    return dialog.bottomSheet;
  }
  constructor(dialog, { detents = ["medium", "large"], detent = detents[0], onDismiss = null } = {}) {
    this.dialog = dialog;
    this.detents = detents;
    this.initial = detent;
    this.onDismiss = onDismiss;
    this.drag = null;
    if (!dialog.querySelector?.(".sheet-handle") && typeof dialog.prepend === "function") {
      const handle = el("div", "sheet-handle");
      handle.setAttribute("aria-hidden", "true");
      dialog.prepend(handle);
    }
    dialog.classList?.add("sheet");
    this.setDetent(detent);
    dialog.addEventListener("pointerdown", (event) => this.start(event));
    dialog.addEventListener("pointermove", (event) => this.move(event));
    dialog.addEventListener("pointerup", (event) => this.end(event));
    dialog.addEventListener("pointercancel", (event) => this.end(event, true));
    // A gesture whose pointerup never arrives must not block the next drag.
    dialog.addEventListener("lostpointercapture", (event) => this.end(event, true));
    dialog.addEventListener("click", (event) => this.outsideClick(event));
    // Closed by code mid-drag: forget the gesture.
    dialog.addEventListener("close", () => {
      this.drag = null;
      dialog.classList?.remove("is-dragging");
      // A close event comes late: a sheet opened again meanwhile keeps its pane dimmed.
      setClass($("detail"), "has-pane-sheet", !!document.querySelector?.("dialog.in-pane[open]"));
    });
  }
  open({ detent = this.initial } = {}) {
    this.setDetent(detent);
    this.offset(0);
    paneSheet(this.dialog);
    // A menu opened by a long press must not close on that finger's release:
    // only a press that starts on the open sheet's backdrop dismisses it.
    this.pressedSinceOpen = false;
    this.pressTarget = null;
    this.openedAt = Date.now();
    if (!this.dialog.open) this.dialog.showModal();
  }
  // A tap whose press this sheet never saw: iPadOS keeps a pointerdown for its own text
  // selection (one it made under the finger that opened the menu, or one left on the page).
  // Taken once the finger that opened it is long gone (a click after a hold that long is
  // not that finger's: a long press makes no click).
  unseenPressTaken() {
    return !this.pressedSinceOpen && Date.now() - (this.openedAt || 0) >= SHEET_UNSEEN_PRESS_MS &&
      Date.now() - (state.pressLiftAt || 0) >= SHEET_LIFT_CLICK_MS;
  }
  close() {
    if (this.dialog.open) this.dialog.close();
  }
  dismiss() {
    if (!this.dialog.open) return;
    if (typeof this.onDismiss === "function") this.onDismiss();
    else this.close();
  }
  setDetent(detent) {
    if (!this.detents.includes(detent)) return;
    this.detent = detent;
    if (this.dialog.dataset) this.dialog.dataset.detent = detent;
  }
  offset(px) {
    this.dialog.style?.setProperty?.("--sheet-drag", `${Math.round(px)}px`);
  }
  start(event) {
    if (this.dialog.open) {
      this.pressedSinceOpen = true;
      this.pressTarget = event.target || null;
    }
    if (this.drag) this.end({ pointerId: this.drag.id }, true);
    if (!this.dialog.open || !(phoneLayout() || hasClass(this.dialog, "in-pane")) || hasClass(this.dialog, "is-popover") ||
        (event.button || 0) > 0) return;
    const zone = event.target?.closest?.(".sheet-handle, .dialog-top, h2");
    if (!zone || zone.parentElement !== this.dialog || event.target.closest("button, a, input, select, textarea")) return;
    const now = Date.now();
    const rect = this.dialog.getBoundingClientRect?.();
    this.drag = { id: event.pointerId, y: event.clientY, offset: 0, height: rect?.height || this.dialog.offsetHeight || 0,
      samples: [[now, event.clientY]] };
    this.dialog.setPointerCapture?.(event.pointerId);
    this.dialog.classList?.add("is-dragging");
  }
  move(event) {
    const drag = this.drag;
    if (!drag || event.pointerId !== drag.id) return;
    drag.offset = event.clientY - drag.y;
    drag.samples.push([Date.now(), event.clientY]);
    if (drag.samples.length > 6) drag.samples.shift();
    // Down follows the finger; up resists like a rubber band.
    this.offset(drag.offset >= 0 ? drag.offset : -Math.min(40, Math.sqrt(-drag.offset) * 4));
    if (event.cancelable) event.preventDefault();
  }
  end(event, cancelled = false) {
    const drag = this.drag;
    if (!drag || event?.pointerId !== drag.id) return;
    this.drag = null;
    this.dialog.classList?.remove("is-dragging");
    const now = Date.now();
    const recent = drag.samples.filter(([time]) => now - time < 120);
    const velocity = recent.length >= 2
      ? (recent[recent.length - 1][1] - recent[0][1]) / Math.max(1, recent[recent.length - 1][0] - recent[0][0]) : 0;
    const outcome = cancelled ? this.detent
      : sheetRelease({ offset: drag.offset, velocity, height: drag.height, detent: this.detent, detents: this.detents });
    if (outcome === "close") this.dismiss();
    else if (outcome !== this.detent) {
      this.setDetent(outcome);
      haptic("select");
    }
    // Closed: the exit transition ignores the offset. Still open: spring back.
    this.offset(0);
  }
  outsideClick(event) {
    if (event.target !== this.dialog || !this.dialog.open || !(this.pressedSinceOpen || this.unseenPressTaken())) return;
    const rect = this.dialog.getBoundingClientRect?.();
    if (!rect || (event.clientX >= rect.left && event.clientX <= rect.right &&
        event.clientY >= rect.top && event.clientY <= rect.bottom)) return;
    this.dismiss();
  }
}
const SHEETS = {
  "plan-dialog": { onDismiss: () => closePlan() },
  "close-terminal-dialog": { onDismiss: () => cancelTerminalClose() },
  "settings-dialog": { onDismiss: () => closeSettings() },
  "usage-dialog": { onDismiss: () => closeSheet("usage-dialog", "usage") },
  "hardware-dialog": { onDismiss: () => closeSheet("hardware-dialog", "hardware") },
  "filter-dialog": { onDismiss: () => closeSheet("filter-dialog", "filter-open") },
  "terminals-dialog": { onDismiss: () => closeSheet("terminals-dialog", "running-terminals") },
  "new-session-dialog": { onDismiss: () => closeNewSession() },
  "action-sheet": { detents: ["medium"], onDismiss: () => closeActionSheet() },
  "session-control-dialog": { onDismiss: () => closeSessionControl() },
  "session-label-dialog": { onDismiss: () => window.SessionholicLabels?.close?.() },
  "favorite-category-dialog": { onDismiss: () => closeFavoriteEditor() },
  "questions-dialog": { onDismiss: () => closeQuestions() },
  "shortcuts-dialog": { onDismiss: () => closeShortcuts() },
  "end-session-dialog": { onDismiss: () => closeEndSession() },
};
function sheet(id) {
  return BottomSheet.attach($(id), SHEETS[id]);
}
// A split board's other panes are documents of their own: at a pane's width (the 700px rules)
// their sheets rise from the pane's bottom edge. The first pane is part of this window, so a
// sheet opened from it does the same over it. The board's own sheets stay centered.
const WINDOW_SHEETS = new Set(["settings-dialog", "usage-dialog", "hardware-dialog", "filter-dialog",
  "terminals-dialog", "new-session-dialog", "shortcuts-dialog"]);
function paneSheet(dialog) {
  const press = state.pressOrigin;
  const origin = (dialog.id === "action-sheet" && state.actionTrigger) ||
    (press && Date.now() - press.at < 1500 ? press.target : null) || document.activeElement;
  const rect = !WINDOW_SHEETS.has(dialog.id) && !hasClass(dialog, "is-popover") ? firstPaneArea(origin) : null;
  placeInPane(dialog, rect);
  setClass($("detail"), "has-pane-sheet", !!rect || !!document.querySelector?.("dialog.in-pane[open]"));
}
// The first pane's conversation area when `origin` is in it and it is as narrow as the other
// panes that show phone-width screens (the 700px rules); otherwise null (the window's own).
function firstPaneArea(origin) {
  const rect = hasClass(document.body, "workspace-split") && $("workspace-primary")?.contains?.(origin)
    ? $("detail")?.getBoundingClientRect?.() : null;
  return rect && rect.width > 0 && rect.width <= 700 ? rect : null;
}
function placeInPane(node, rect) {
  setClass(node, "in-pane", !!rect);
  if (rect) for (const [name, value] of [["left", rect.left], ["width", rect.width], ["height", rect.height],
    ["bottom", (window.innerHeight || 0) - rect.bottom]]) node.style?.setProperty?.(`--pane-${name}`, `${Math.round(value)}px`);
}
// Closes a simple sheet and returns focus to the control that opened it.
function closeSheet(id, returnFocus = null) {
  const dialog = $(id);
  if (!dialog?.open) return;
  if (id === "hardware-dialog" && !state.hardwareEdit?.saving) state.hardwareEdit?.dismiss();
  dialog.close();
  if (returnFocus) $(returnFocus)?.focus?.({ preventScroll: true });
}
function openSettings() {
  if ($("board-status")) $("board-status").open = false;
  applyTheme();
  applyTextSize();
  if ($("draft-recovery")) $("draft-recovery").checked = draftRecoveryEnabled();
  if ($("quick-replies")) $("quick-replies").value = state.quickRepliesUnsaved?.text ?? quickReplies().join("\n");
  state.quickRepliesEditor = state.quickRepliesUnsaved ? { value: state.quickRepliesUnsaved.baseValue, revision: state.quickRepliesUnsaved.revision }
    : { value: $("quick-replies")?.value || "", revision: state.quickRepliesShared?.revision ?? null };
  renderQuickReplySettings();
  loadQuickReplyPreferences();
  if ($("saved-prompts")) $("saved-prompts").value = state.savedPromptsUnsaved?.text ?? savedPromptText();
  state.savedPromptsEditor = state.savedPromptsUnsaved
    ? { value: state.savedPromptsUnsaved.baseValue, revision: state.savedPromptsUnsaved.revision }
    : { value: $("saved-prompts")?.value || "", revision: state.savedPrompts?.revision ?? null };
  renderSavedPromptSettings();
  loadSavedPrompts();
  window.SessionholicHistory?.load?.();
  window.SessionholicPush?.render?.();
  sheet("settings-dialog").open();
  loadCliStatus();
}

let cliStatus = { data: null, busy: false, error: "", epoch: null, timer: null };
function renderCliStatus() {
  const box = $("cli-status");
  if (!box || !state.authenticated) return;
  const labels = { current: "최신 확인", updated: "갱신 완료", checking: "확인 중", failed: "갱신 실패", unknown: "미확인" };
  const nodes = [];
  if (cliStatus.error) nodes.push(el("p", "error", cliStatus.error));
  if (!cliStatus.data) nodes.push(el("p", "plan-preserve", "기기 상태를 읽고 있습니다…"));
  for (const host of cliStatus.data?.hosts || []) {
    const card = el("div", "cli-status-machine");
    const status = host.status === "offline" ? "연결 대기" : host.status === "stale" ? "이전 확인 정보" : host.status === "unconfigured" ? "자동 업데이트 미설정" : host.refreshing ? "읽는 중" : "";
    card.append(el("strong", "", `${host.label}${status ? " · " + status : ""}`));
    for (const [id, title] of [["codex", "Codex"], ["claude", "Claude Code"]]) {
      const tool = host.data?.tools?.[id];
      if (!tool) continue;
      const checked = tool.checkedAt ? new Date(tool.checkedAt * 1000).toLocaleString("ko-KR") : "확인 기록 없음";
      card.append(el("p", "plan-preserve", `${title} ${tool.version || "버전 미확인"}${tool.channel ? " · " + tool.channel : ""} · ${labels[tool.status] || "미확인"}`),
        el("p", "plan-preserve", `최근 확인: ${checked}`));
    }
    nodes.push(card);
  }
  box.replaceChildren(...nodes);
  const refresh = $("cli-status-refresh");
  if (refresh) { refresh.disabled = cliStatus.busy; refresh.onclick = () => loadCliStatus(true); }
}
async function loadCliStatus(force = false, attempt = 0) {
  if (!state.authenticated) return;
  if (cliStatus.epoch !== state.authEpoch) {
    clearTimeout(cliStatus.timer);
    cliStatus = { data: null, busy: false, error: "", epoch: state.authEpoch, timer: null };
  }
  const cache = cliStatus, authEpoch = state.authEpoch;
  if (cache.busy) return;
  clearTimeout(cache.timer); cache.busy = true; cache.error = "";
  renderCliStatus();
  try {
    const data = force ? await api("/api/cli-status/refresh", { method: "POST", body: {}, authEpoch })
      : await api("/api/cli-status", { authEpoch });
    assertAuthEpoch(authEpoch);
    if (!Array.isArray(data?.hosts)) throw new Error("기기 갱신 상태를 읽지 못했습니다.");
    cache.data = data;
    if (data.refreshing && attempt < 10 && $("settings-dialog")?.open) cache.timer = setTimeout(() => {
      if (authEpoch === state.authEpoch && $("settings-dialog")?.open && !document.hidden) loadCliStatus(false, attempt + 1);
    }, 2000);
  } catch (err) {
    if (authEpoch === state.authEpoch && !err.staleAuth && !err.unauthorized) cache.error = "기기 갱신 상태를 읽지 못했습니다. 다시 읽어 주세요.";
  } finally {
    cache.busy = false;
    if (authEpoch === state.authEpoch) renderCliStatus();
  }
}
// A notification tap opens its session: from the page address on a cold start, or
// from the service worker while the board is already open. The session may arrive
// with a later snapshot, so the request waits briefly for it.
function requestedSessionFrom(url) {
  try {
    const parsed = new URL(url, globalThis.location?.origin || "http://board.invalid");
    const key = parsed.pathname === "/" ? parsed.searchParams.get("session") : null;
    return key && key.length <= 600 ? key : null;
  } catch {
    return null;
  }
}
function requestSessionOpen(url) {
  const key = requestedSessionFrom(url);
  if (!key) return false;
  let after;
  try { after = new URL(url, globalThis.location?.origin || "http://board.invalid").searchParams.get("retainedAfter"); }
  catch { /* requestedSessionFrom already validated the session link. */ }
  state.openRequest = { key, until: Date.now() + 120000, ...(after && /^[1-9][0-9]{0,18}$/.test(after) ? { after } : {}) };
  openRequestedSession();
  return true;
}
function requestWoniOpen(url) {
  try {
    const parsed = new URL(url, globalThis.location?.origin || "http://board.invalid");
    const id = parsed.pathname === "/" ? parsed.searchParams.get("woni") : null;
    return !!id && !!window.SessionholicWoni?.openFromNotification?.(id);
  } catch { return false; }
}
function openRequestedSession() {
  const request = state.openRequest;
  if (!request) return;
  if (Date.now() > request.until) { state.openRequest = null; return; }
  if (!state.authenticated || state.launchBusy) return;
  const sessions = allSessions();
  const alias = listedAliasSession(request.key);
  const target = sessions.find((session) => session.key === request.key) ||
    (request.key.startsWith("claude-detail:") ? alias : sessionAtListedPosition(sessions, alias?.boardDuplicateOf));
  if (!target) {
    if (request.after && state.snapshot?.retainedDisplayVersion && !state.retainedLoading) {
      const after = request.after;
      delete request.after;
      loadRetainedPage(after).then(() => { if (state.openRequest === request) openRequestedSession(); });
    }
    return;
  }
  state.openRequest = null;
  // Over an open terminal too (or beside one of another session): the conversation
  // shows, and back returns to the terminal.
  if (state.terminalVisible && (boardCovered() || sessionForTerminal(state.terminal)?.key !== target.key)) {
    returnToBoard({ selectLaunchedSource: false, animate: false });
    navigateView("detail", false, { notice: target.key });
  }
  if (groupOf(target) === "needs_input" && !window.SessionholicWorkspace?.detached) answerOnOpen(target);
  select(target.key);
}
function openSessionWindow(s) {
  if (!state.authenticated || !selectableSession(s?.key)) return;
  const url = new URL("/", window.location.origin);
  url.searchParams.set("window", "1"); url.searchParams.set("session", s.key);
  const page = state.retainedPage;
  if (page && page.version === state.snapshot?.retainedDisplayVersion &&
      page.rows.some((row) => sameRecoverySource(row, s))) url.searchParams.set("retainedAfter", page.after);
  let opened;
  try {
    // Open synchronously from the click. Detach before navigating, while the
    // blank window is still ours; this also lets us detect a blocked popup.
    opened = window.open("about:blank", "_blank", "popup,width=1000,height=800");
    if (!opened) throw new Error("popup blocked");
    opened.opener = null;
    opened.location.replace(url.href);
  } catch {
    opened?.close?.();
    toast("새 창을 열지 못했습니다. 이 앱의 팝업을 허용한 뒤 다시 열어 주세요.");
  }
}
// Opened from the 답 필요 group or its notification: the question is loaded once,
// as "질문 불러오기" would, so the choices are there without another tap.
function answerOnOpen(s) {
  if (!sessionRecordOnly(s) && !state.detailModes.has(conversationIdentity(s)))
    state.detailModes.set(conversationIdentity(s), "terminal");
  state.answerOnOpen = { key: s.key, until: Date.now() + 30000 };
  if (state.selected === s.key) { renderDetailMode(); syncSessionTerminal(s); }
}
// 상단 / 설정 › 캐시 지우고 새로고침: this board's shell caches go, and a worker that receives no
// notifications is unregistered (one that does keeps its subscription and only updates).
// Other applications' caches and every stored preference stay.
async function hardReload({ discard = false, preserveDrafts = false } = {}) {
  const workspace = window.SessionholicWorkspace;
  if (workspace?.embedded) return workspace.requestBoardReload();
  if (state.hardReloadBusy) return;
  const blocked = () => {
    const pane = workspace?.reloadBlocker?.();
    if (pane) toast(`${pane}번 창에 입력 중인 내용이 있어 화면을 유지했습니다.`);
    return !!pane;
  };
  if (blocked()) return;
  if ($("board-status")) $("board-status").open = false;
  if (networkOffline()) {
    // A cleared shell could not load again until the board is reachable.
    toast("오프라인이라 캐시를 지우지 않았습니다. 연결된 뒤 다시 눌러 주세요.");
    return;
  }
  if (!discard && unsavedWork()) {
    const recoverable = persistAllDrafts();
    openActionSheet({ title: "새로고침할까요?", preview: recoverable
      ? "초안과 업로드가 끝난 첨부를 이 기기에 보관하고 최신 화면을 불러옵니다. 전송 확인 중인 메시지는 다시 보내지 않습니다."
      : "보내지 않은 초안·첨부와 아직 확인 중인 입력이 있습니다. 초안을 보관하지 못했거나 업로드가 진행 중입니다. 새로고침하면 복원하지 못한 내용은 사라집니다.",
      actions: [{ label: "돌아가기", run: () => {} }, { label: recoverable ? "초안 보관 후 새로고침" : "초안을 버리고 새로고침",
        danger: !recoverable, run: () => hardReload({ discard: true, preserveDrafts: recoverable }) }],
      trigger: document.activeElement });
    return;
  }
  state.hardReloadBusy = true;
  const buttonIds = ["hard-reload", "quick-reload", "detail-reload"];
  const buttons = buttonIds.map($).filter(Boolean);
  for (const button of buttons) button.disabled = true;
  try {
    const keys = (await globalThis.caches?.keys?.()) || [];
    await Promise.all(keys.filter((key) => typeof key === "string" && key.startsWith(INSTANCE.cachePrefix))
      .map((key) => globalThis.caches.delete(key)));
    const registrations = (await globalThis.navigator?.serviceWorker?.getRegistrations?.()) || [];
    for (const registration of registrations) {
      const subscribed = await Promise.resolve(registration.pushManager?.getSubscription?.()).catch(() => null);
      if (subscribed) await Promise.resolve(registration.update?.()).catch(() => {});
      else await Promise.resolve(registration.unregister?.()).catch(() => {});
    }
  } catch {
    // Reload anyway: the fresh page reads everything from the board again.
  }
  if (blocked() || (!discard && unsavedWork())) {
    state.hardReloadBusy = false;
    for (const button of buttons) button.disabled = false;
    return;
  }
  state.discardOnReload = discard;
  if (discard && !preserveDrafts) clearSavedDrafts();
  // Still here (a draft's leave prompt was declined): the button works again.
  setTimeout(() => {
    state.hardReloadBusy = false;
    state.discardOnReload = false;
    for (const id of buttonIds) { const button = $(id); if (button) button.disabled = false; }
  }, 3000);
  window.location.reload();
}
async function closeSettings() {
  if (!$("settings-dialog").open) return;
  // A phrase list edited without leaving the field is kept too.
  const quick = $("quick-replies"), prompts = $("saved-prompts"), kept = [];
  if (quick && quick.value !== quickReplies().join("\n") && !await saveSharedQuickReplies()) {
    rememberQuickReplyEdits();
    kept.push("문구");
  }
  if (prompts && prompts.value !== savedPromptText() && !await saveSharedPrompts()) {
    rememberSavedPromptEdits();
    kept.push("프롬프트");
  }
  if (kept.length) toast(`저장하지 못한 ${kept.join("·")} 편집을 이 화면에 보관했습니다. 설정에서 다시 저장할 수 있습니다.`);
  $("settings-dialog").close();
  $("settings")?.focus?.({ preventScroll: true });
}

applyTheme();
applyTextSize();

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}
// The app icon (an installation's brand.iconDir one when it has it), at the page's versioned URL.
function appMark() {
  const mark = el("img", "welcome-mark");
  mark.src = document.querySelector?.('link[rel="icon"]')?.getAttribute?.("href") || "/icon.svg";
  mark.alt = "";
  return mark;
}
// Adds or removes one class through className, so the change is the same for
// real elements and for the test DOM (whose classList is a stub).
function setClass(node, name, on) {
  if (!node) return;
  const names = String(node.className || "").split(/\s+/).filter(Boolean);
  if (names.includes(name) === !!on) return;
  node.className = (on ? [...names, name] : names.filter((item) => item !== name)).join(" ");
}
// Writes that leave an unchanged value alone: a write of the same value still
// makes the browser restyle, and every pane redraws on each snapshot.
function setText(node, value) {
  if (node && node.textContent !== String(value)) node.textContent = value;
}
function setAttr(node, name, value) {
  if (node && node.getAttribute?.(name) !== value) node.setAttribute?.(name, value);
}
function setHidden(node, hidden) {
  if (node && node.hidden !== !!hidden) node.hidden = !!hidden;
}
function hasClass(node, name) {
  return !!node && String(node.className || "").split(/\s+/).includes(name);
}
function button(text, className, action) {
  const node = el("button", className, text);
  node.type = "button";
  if (action) node.addEventListener("click", action);
  return node;
}
function ago(ts, now = Math.floor(Date.now() / 1000)) {
  if (!ts) return "확인 전";
  const d = Math.max(0, now - ts);
  if (d < 60) return "방금";
  if (d < 3600) return `${Math.floor(d / 60)}분 전`;
  if (d < 86400) return `${Math.floor(d / 3600)}시간 전`;
  return `${Math.floor(d / 86400)}일 전`;
}
function clock(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleString("ko-KR", {
    timeZone: "Asia/Seoul",
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
function requestId() {
  return (
    globalThis.crypto?.randomUUID?.() ||
    `${Date.now()}-${Math.random().toString(36).slice(2)}`
  );
}
function toast(text) {
  clearTimeout(state.toastTimer);
  $("toast").textContent = text;
  $("toast").hidden = false;
  state.toastTimer = setTimeout(() => {
    $("toast").hidden = true;
  }, 3500);
}
function updateInputCleanupNotice(pending) {
  if (pending) notice(INPUT_CLEANUP_NOTICE);
  else if ($("connection-notice").textContent === INPUT_CLEANUP_NOTICE) notice();
}
function notice(text = "") {
  const box = $("connection-notice");
  box.textContent = text;
  box.hidden = !text;
}

function assertAuthEpoch(epoch) {
  if (epoch === state.authEpoch) return;
  const err = new Error("이전 접속에서 시작한 요청입니다.");
  err.staleAuth = true;
  throw err;
}
function beginAuthEpoch() {
  flushChatDraft();
  state.usageSamples?.clear();
  state.authEpoch++;
  state.csrfRefresh = null;
  if ($("nano-storage")) $("nano-storage").hidden = true;
  state.air15Dictation = state.voicePending = state.voiceLoading = false;
  state.hardwareEdit?.dismiss();
  state.hardwareNotice = null;
  clearTimeout(state.runtimeExpiryTimer); state.runtimeExpiryTimer = null;
  state.runtimeObservations.clear(); state.runtimeClock = null;
  state.recoveryRun++;
  state.recoveryBusy = null;
  state.recoveryError = "";
  state.pollBusy = false;
  state.pollRun = null;
  state.manualRun = null;
  state.terminalsRefreshing = false;
  return state.authEpoch;
}
// After a server restart the CSRF token held here is stale (403 csrf_expired),
// and the server refused before doing anything. Reads, and requests it
// deduplicates by requestId, are sent once more with a fresh token. A chat send
// never is: it waits for a new press (sendChat).
const CSRF_RETRY = new Set(["/api/chat/state", "/api/chat/prompt", "/api/chat/connect", "/api/plan", "/api/launch",
  "/api/new-session", "/api/app-server", "/api/refresh", "/api/usage/refresh", "/api/hardware/refresh", "/api/cli-status/refresh",
  "/api/hardware/agent-policy",
  "/api/push/subscribe", "/api/push/unsubscribe", "/api/session/seen", "/api/session/tidy", "/api/session/remove",
  "/api/session/opened", "/api/chat/warm", "/api/diagnostics/dictation", "/api/dictation/chunk",
  "/api/favorite-categories", // 준 키만 바꾸므로 같은 요청을 다시 보내도 결과가 같다.
  // 홀릭이·뷰링이 앱 진입점: 접수·블록 조작은 request_id로, 중지·읽음은 그 자체로 멱등이다.
  "/api/holicii", "/api/holicii/stop", "/api/holicii/read", "/api/holicii/action",
  "/api/beuring", "/api/beuring/stop", "/api/beuring/read", "/api/beuring/action",
  // 원이 답의 블록 조작도 request_id로 한 번만 처리된다. 판단 교정은 requestId로, 나중에·원칙 결정은 같은 결정이면 결과가 같다.
  "/api/woni/action", "/api/woni/judgment-queue", "/api/woni/learned-memory", "/api/woni/principle-proposal"]);
// A terminal's size and scrolling; its keys never (sendInput reads the token instead).
const CSRF_RETRY_TERMINAL = /^\/api\/terminal\/[a-f0-9]{32}\/(resize|scroll|scroll-end)$/;
async function refreshCsrf(authEpoch, rejected = state.csrf) {
  assertAuthEpoch(authEpoch);
  if (state.csrf && rejected && rejected !== state.csrf) return;
  if (!state.csrfRefresh) {
    const refresh = loadCapabilities(authEpoch, { refreshView: false }).finally(() => {
      if (state.csrfRefresh === refresh) state.csrfRefresh = null;
    });
    state.csrfRefresh = refresh;
  }
  await state.csrfRefresh;
  assertAuthEpoch(authEpoch);
}
function csrfRetryable(path) {
  return CSRF_RETRY.has(path) || CSRF_RETRY_TERMINAL.test(path);
}
// The screen this page runs: its app.js ?v=, as the board served it. A tab opened
// before a deploy keeps the old screen until it reloads; the board names the one it
// serves now (capabilities.webVersion) and checkWebVersion compares the two.
const APP_VERSION = (() => {
  try { return new URL(document.currentScript?.src || "").searchParams.get("v") || ""; } catch { return ""; }
})();
// Back on the page this recently, a newer screen loads at once when nothing would be lost.
const UPDATE_RETURN_MS = 15000;
// How long a request waits for its answer. A phone back from sleep or between
// networks can hold one open forever, and a held read blocks every later one
// (poll, refresh, chat state); one that runs out fails like a lost connection.
// Paths the server answers only after remote work (a send, a launch) wait longer.
const API_TIMEOUT_MS = { GET: 30000, POST: 45000 };
// Each is longer than the server's own bound for that route.
const API_PATH_TIMEOUT_MS = {
  "/api/capabilities": 90000, "/api/read": 45000, "/api/bot-requests/conversation": 90000, "/api/chat/send": 90000, "/api/chat/prompt": 60000,
  "/api/plan": 120000, "/api/new-session": 120000, "/api/chat/profile-session": 180000, "/api/app-server": 200000, "/api/launch": 660000, "/api/chat/connect": 660000,
};
const API_TIMEOUT_MESSAGE = "응답이 늦어 기다리기를 멈췄습니다. 연결을 확인한 뒤 다시 시도해 주세요.";
// Where the server may already have acted: say so instead of inviting a blind retry.
const API_TIMEOUT_STARTED = "응답이 늦어 기다리기를 멈췄습니다. 이미 시작됐거나 전달됐을 수 있으니 목록과 터미널을 확인한 뒤 다시 시도해 주세요.";
const API_STARTED_PATHS = new Set(["/api/launch", "/api/new-session", "/api/app-server", "/api/chat/prompt", "/api/chat/profile-session", "/api/batch/start"]);
function apiPathname(path) {
  return String(path).split("?")[0];
}
function apiTimeout(path, method) {
  return API_PATH_TIMEOUT_MS[apiPathname(path)] ?? API_TIMEOUT_MS[method] ?? API_TIMEOUT_MS.POST;
}
// The caller's signal and the time limit, as one, including older WebKit.
function apiSignal(signal, timeout) {
  let timer = null, limit = null;
  if (timeout > 0) {
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") limit = AbortSignal.timeout(timeout);
    else {
      const deadline = new AbortController();
      limit = deadline.signal;
      timer = setTimeout(() => deadline.abort(), timeout);
    }
  }
  if (!limit) return { signal, limit: null, release() {} };
  if (!signal) return { signal: limit, limit, release() { clearTimeout(timer); } };
  const controller = new AbortController();
  const abort = () => controller.abort();
  for (const source of [signal, limit]) {
    if (source.aborted) abort();
    else source.addEventListener("abort", abort, { once: true });
  }
  // A caller's signal outlives many requests (a terminal reader's): each takes its listener back.
  const release = () => {
    clearTimeout(timer);
    for (const source of [signal, limit]) source.removeEventListener?.("abort", abort);
  };
  return { signal: controller.signal, limit, release };
}
function apiTimedOut(limit, path = "") {
  if (!limit?.aborted) return null;
  const err = new Error(API_STARTED_PATHS.has(apiPathname(path)) ? API_TIMEOUT_STARTED : API_TIMEOUT_MESSAGE);
  err.timeout = true;
  return err;
}
async function api(path, { method = "GET", body, signal: callerSignal, authEpoch = state.authEpoch, csrfRetry = true,
  timeout = apiTimeout(path, method) } = {}) {
  assertAuthEpoch(authEpoch);
  const shared = method === "GET" && window.SessionholicWorkspace?.sharedRead(path);
  if (shared) {
    const data = await shared;
    assertAuthEpoch(authEpoch);
    return data;
  }
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && state.csrf) headers["X-CSRF-Token"] = state.csrf;
  const { signal, limit, release } = apiSignal(callerSignal, timeout);
  let response, data;
  // The signal serves the request and its body; past them its listeners go (apiSignal).
  try {
    try {
      response = await fetch(path, {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body),
        credentials: "same-origin", cache: "no-store", signal,
      });
    } catch (err) { assertAuthEpoch(authEpoch); throw apiTimedOut(limit, path) || err; }
    assertAuthEpoch(authEpoch);
    try {
      data = await response.json();
    } catch (err) {
      assertAuthEpoch(authEpoch);
      const timedOut = apiTimedOut(limit, path);
      if (timedOut) throw timedOut;
      if (response.ok && ["/api/snapshot", "/api/session/retained", "/api/chat/state", "/api/chat/send"].includes(apiPathname(path)))
        throw new Error("서버 응답을 끝까지 받지 못했습니다.");
      data = {};
    }
    if (response.status === 401) {
      showLogin();
      const err = new Error("로그인이 필요합니다.");
      err.unauthorized = true;
      err.dispatchState = data.dispatchState;
      throw err;
    }
  } finally {
    release();
  }
  assertAuthEpoch(authEpoch);
  // A body cut off by the limit is not an empty answer.
  const late = apiTimedOut(limit, path);
  if (late) throw late;
  if (!response.ok && response.status === 403 && data.code === "csrf_expired" && csrfRetry &&
      method !== "GET" && csrfRetryable(path)) {
    let refreshed = false;
    try {
      // After a restart every request in flight is refused at once: one refresh serves them all.
      await refreshCsrf(authEpoch, headers["X-CSRF-Token"]);
      refreshed = true;
    } catch (err) {
      if (err.unauthorized || err.staleAuth) throw err;
    }
    assertAuthEpoch(authEpoch);
    if (refreshed) return api(path, { method, body, signal: callerSignal, authEpoch, csrfRetry: false, timeout });
  }
  if (!response.ok) {
    const err = new Error(
      typeof data.error === "string"
        ? data.error
        : `요청을 완료하지 못했습니다 (${response.status}).`,
    );
    err.status = response.status;
    err.code = data.code;
    err.dispatchState = data.dispatchState;
    if (data.recovery && typeof data.recovery === "object" && !Array.isArray(data.recovery)) err.recovery = data.recovery;
    throw err;
  }
  if (method !== "GET" && path !== "/api/diagnostics/dictation" && path !== "/api/dictation/chunk" && !/\/(?:input|resize|scroll|seen|opened)$/.test(path))
    window.SessionholicWorkspace?.mutated();
  return data;
}

function labeledSession(session) {
  const value = window.SessionholicLabels?.decorate?.(session, state.snapshot?.sessionLabels) || session;
  const initial = value.manualNativeTitle || value.initialTitle || value.title;
  return { ...value, originalTitle: typeof value.originalTitle === "string" ? value.originalTitle : initial,
    title: typeof value.displayTitle === "string" && value.displayTitle ? value.displayTitle : initial };
}
function normalizedRuntimeReason(value) {
  return typeof value === "string" && value.trim() ? value : null;
}
function runtimeNow() {
  if (state.runtimeClock?.snapshot !== state.snapshot) state.runtimeClock = {
    snapshot: state.snapshot, local: Date.now(),
    server: Number.isFinite(state.snapshot?.serverTime) ? state.snapshot.serverTime : Date.now() / 1000,
  };
  return state.runtimeClock.server + (Date.now() - state.runtimeClock.local) / 1000;
}
function validRuntimeObservation(value) {
  const boot = state.serverBoot || state.snapshot?.bootId;
  return !!value && value.version === 1 && typeof value.known === "boolean" &&
    typeof value.bootId === "string" && !!value.bootId && (!boot || value.bootId === boot) &&
    Number.isSafeInteger(value.requestSeq) && value.requestSeq > 0 &&
    Number.isSafeInteger(value.acceptedSeq) && value.acceptedSeq > 0 &&
    Number.isFinite(value.observedAt) && Number.isFinite(value.expiresAt) && value.observedAt <= runtimeNow() + 30 &&
    (value.known ? ["working", "needs_input", "idle", "done", "closed"].includes(value.phase) && value.expiresAt > value.observedAt : value.phase === "unknown");
}
function runtimeIdentity(s) {
  if (s.agent !== "claude") return conversationIdentity(s);
  return JSON.stringify([s.host, s.agent, s.home || ".claude", sourceOf(s).id,
    s.cwd || null, s.sessionId || null, s.kind || null]);
}
function rememberRuntimeObservation(s, data, authEpoch = state.authEpoch) {
  if (authEpoch !== state.authEpoch || data?.stale === true || !validRuntimeObservation(data?.runtimeObservation)) return false;
  const observation = data.runtimeObservation, identity = runtimeIdentity(s);
  const previous = state.runtimeObservations.get(identity);
  if (previous && (previous.observation.bootId !== observation.bootId ||
      previous.observation.acceptedSeq >= observation.acceptedSeq || previous.observation.requestSeq > observation.requestSeq)) return false;
  const lastKnown = validRuntimeObservation(data.lastKnown) && data.lastKnown.known &&
    data.lastKnown.bootId === observation.bootId && data.lastKnown.acceptedSeq <= observation.acceptedSeq ? { ...data.lastKnown } : null;
  const reason = Object.hasOwn(data, "runtimeReason") ? normalizedRuntimeReason(data.runtimeReason)
    : previous?.observation.reasonCode === observation.reasonCode ? previous.reason : null;
  const lastKnownReason = lastKnown && previous?.observation.acceptedSeq === lastKnown.acceptedSeq
    ? previous.reason : lastKnown && previous?.lastKnown?.acceptedSeq === lastKnown.acceptedSeq ? previous.lastKnownReason : null;
  state.runtimeObservations.set(identity, { observation: { ...observation }, lastKnown, reason, lastKnownReason, authEpoch });
  if (state.runtimeObservations.size > 2048) state.runtimeObservations.delete(state.runtimeObservations.keys().next().value);
  scheduleRuntimeExpiry();
  return true;
}
function scheduleRuntimeExpiry() {
  clearTimeout(state.runtimeExpiryTimer); state.runtimeExpiryTimer = null;
  if (!state.authenticated) return;
  const now = runtimeNow(), future = [...state.runtimeObservations.values()]
    .filter((value) => value.authEpoch === state.authEpoch)
    .flatMap((value) => [value.observation, value.lastKnown])
    .filter((value) => value?.known && value.expiresAt > now).map((value) => value.expiresAt);
  if (!future.length) return;
  state.runtimeExpiryTimer = setTimeout(() => {
    state.runtimeExpiryTimer = null;
    runtimeMetadataChanged({ refreshMessages: true }); scheduleRuntimeExpiry();
  }, Math.max(1, Math.min(...future) * 1000 - now * 1000 + 10));
}
function runtimeMetadataChanged({ refreshMessages = false } = {}) {
  const shown = selectedSession();
  if (shown && state.detailFor === shown.key) {
    state.detailRevision = detailRevision(shown); patchDetailMetadata(shown);
    const entry = state.chats.get(chatKey(sourceOf(shown)));
    if (refreshMessages && chatVisible() && entry?.conversation?.identity === conversationIdentity(shown) &&
        entry.conversation.authEpoch === state.authEpoch) renderMessages(shown, entry.conversation.messages);
  }
  render();
}
function observedSessionRuntime(s) {
  const hasAnnotation = Object.hasOwn(s, "runtimeObservation");
  if (hasAnnotation) rememberRuntimeObservation(s, s);
  const record = state.runtimeObservations.get(runtimeIdentity(s));
  if (!hasAnnotation && !record) return null;
  const observation = record?.authEpoch === state.authEpoch && validRuntimeObservation(record.observation) ? record.observation : null;
  const confirmed = !!observation?.known && observation.expiresAt > runtimeNow() && !s.stale;
  const lastKnown = !confirmed ? observation?.known ? observation : record?.lastKnown : null;
  const held = !confirmed && !!observation && !!lastKnown && validRuntimeObservation(lastKnown) && lastKnown.expiresAt > runtimeNow();
  const display = confirmed ? observation : held ? lastKnown : null;
  return { phase: display?.phase || "unknown", runtimeKnown: !!display,
    runtimeReason: !observation ? "실행 상태를 다시 확인해야 합니다." : confirmed ? record.reason : held ? record.lastKnownReason || "최근 확인한 실행 상태를 잠시 유지합니다."
      : observation.known ? "마지막 실행 상태의 확인 시간이 지났습니다." : record.reason,
    runtimeReadReason: held ? record.reason || "이번 조회에서는 현재 실행 상태를 확인하지 못했습니다." : null,
    runtimeObservation: observation, runtimeLastKnown: lastKnown, runtimeHeld: held, runtimeDisplayObservation: display,
    listedPhase: s.phase, listedRuntimeKnown: s.runtimeKnown, listedRuntimeReason: s.runtimeReason };
}
function sessionRuntime(s, key, fetchedAt, following) {
  const observed = observedSessionRuntime(s);
  if (observed) return observed;
  let live = state.livePhases.get(key);
  const identity = conversationIdentity(s);
  if (live && (live.base !== s.phase || live.authEpoch !== undefined && live.authEpoch !== state.authEpoch ||
      live.identity !== undefined && live.identity !== identity ||
      Object.hasOwn(live, "baseRuntimeKnown") && live.baseRuntimeKnown !== s.runtimeKnown ||
      Object.hasOwn(live, "baseRuntimeReason") && live.baseRuntimeReason !== normalizedRuntimeReason(s.runtimeReason) ||
      key !== following && (fetchedAt ?? 0) > (live.fetchedAt ?? 0))) {
    state.livePhases.delete(key);
    live = null;
  }
  // A phase remembered by an old client does not prove a saved Windows record is live.
  if (s.runtimeKnown === false && live?.runtimeKnown !== true && live?.runtimeKnown !== false) live = null;
  const runtimeKnown = live && Object.hasOwn(live, "runtimeKnown") ? live.runtimeKnown : s.runtimeKnown;
  return { phase: runtimeKnown === false ? "unknown" : live ? live.phase : s.phase,
    runtimeKnown, runtimeReason: live && Object.hasOwn(live, "runtimeReason") ? live.runtimeReason : s.runtimeReason,
    runtimeReadReason: live?.runtimeReadReason || null,
    listedPhase: s.phase, listedRuntimeKnown: s.runtimeKnown, listedRuntimeReason: s.runtimeReason };
}
function listedSessionKey(host, s) {
  // A Claude row listed without an id is told apart by its process (or folder and start).
  return [host.name, s.agent, s.home || "", s.id || (s.agent === "claude"
    ? `~${s.pid ?? ""}:${s.sessionId || ""}:${s.cwd || ""}:${s.startedAt ?? ""}` : "")].join("|");
}
function claudeDetailKey(key, row) {
  const transcript = row.sessionId || row.id;
  return "claude-detail:" + JSON.stringify([key, transcript, conversationUUID(transcript) ? null : row.cwd || null,
    ...(row.kind === "background" ? ["background"] : [])]);
}
// A host's Claude rows by (home, source id), built once per list read: every card asks
// whether another row shares its id, and a scan per card was quadratic in the list.
const claudeRowsById = new WeakMap();
function claudeRowsSharing(rows, s, identifier) {
  let index = claudeRowsById.get(rows);
  if (!index) {
    index = new Map();
    for (const other of rows) {
      const id = sourceOf(other).id;
      if (!id) continue;
      const name = JSON.stringify([other.home || ".claude", id]);
      index.set(name, [...(index.get(name) || []), other]);
    }
    claudeRowsById.set(rows, index);
  }
  return index.get(JSON.stringify([s.home || ".claude", identifier])) || [];
}
function listedSession(host, s, key, following) {
  const row = { ...s, host: host.name, stale: !host.ok };
  if (s.agent === "claude" && s.kind) {
    const identifier = sourceOf(s).id;
    if (key.startsWith("claude-detail:") || identifier && Array.isArray(host.data?.claude) &&
      claudeRowsSharing(host.data.claude, s, identifier).some((other) =>
        other.kind !== s.kind || other.cwd !== s.cwd || other.sessionId !== s.sessionId))
      row.listedKind = s.kind;
  }
  // The list's own phase stands again once it changed since the conversation was read,
  // or, for a conversation no longer open, once the host was read again after it.
  return labeledSession({ ...row, ...sessionRuntime(row, key, host.fetchedAt, following),
    account: sessionAccountLabel(row), hostLabel: host.label, fetchedAt: host.fetchedAt, key });
}
function* listedClaudeAliases() {
  for (const host of state.snapshot?.hosts || [])
    for (const row of host.data?.claude || [])
      if (row.boardDuplicateOf) yield { host, row };
}
function listedAliasSession(key) {
  if (!key) return;
  if (key.startsWith("claude-detail:")) {
    for (const host of state.snapshot?.hosts || []) {
      const row = host.data?.claude?.find((row) => (row.kind === "interactive" || row.kind === "background") &&
        claudeDetailKey(listedSessionKey(host, row), row) === key);
      if (row) return listedSession(host, row, key, chatVisible() ? state.selected : null);
    }
    return;
  }
  for (const { host, row } of listedClaudeAliases())
    if (listedSessionKey(host, row) === key)
      return listedSession(host, row, key, chatVisible() ? state.selected : null);
}
function selectableSession(key, sessions = allSessions()) {
  return sessions.find((s) => s.key === key) || listedAliasSession(key);
}
function sessionAtListedPosition(sessions, position) {
  if (!position) return;
  const [host, agent, index] = position;
  return sessions.find((s) => s.host === host && s.agent === agent && s.listedIndex === index);
}
function listedRecoveryCard(sessions, ref) {
  return sessionAtListedPosition(sessions, ref?.boardRecovery?.listedRow);
}
function allSessions() {
  const out = [];
  // The open conversation is read again every few seconds; its own read stands until then.
  const following = chatVisible() ? state.selected : null;
  for (const host of state.snapshot?.hosts || []) {
    for (const agent of ["claude", "codex"]) {
      for (const [index, s] of (host.data?.[agent] || []).entries()) {
        if (agent === "claude" && s.boardDuplicateOf) continue;
        const session = listedSession(host, s, listedSessionKey(host, s), following);
        session.listedIndex = index;
        out.push(session);
      }
    }
  }
  const listedByRecovery = new Map(), listedByPosition = new Map();
  for (const session of out) {
    listedByPosition.set(JSON.stringify([session.host, session.agent, session.listedIndex]), session);
    const identity = recoveryIdentity(session.boardSource || session);
    if (!identity) continue;
    const matches = listedByRecovery.get(identity) || [];
    matches.push(session);
    listedByRecovery.set(identity, matches);
  }
  for (const { host, row } of listedClaudeAliases()) {
    const alias = { ...row, host: host.name };
    const identity = recoveryIdentity(alias);
    if (!identity) continue;
    const matches = listedByRecovery.get(identity) || [];
    matches.push(alias);
    listedByRecovery.set(identity, matches);
  }
  const older = state.retainedPage?.version === state.snapshot?.retainedDisplayVersion ? state.retainedPage?.rows : null;
  const retained = [...(state.snapshot?.recoverySessions || []), ...(older || [])].filter((row) => row.retained === true);
  const retainedByKey = new Map();
  for (const row of retained) {
    const identity = recoveryIdentity(row);
    if (!identity) continue;
    const previous = retainedByKey.get(identity);
    if (!retainedByKey.has(identity)) retainedByKey.set(identity, row);
    else if (previous && (!sameRecoverySource(row, previous) || !sameRecoverySource(previous, row)))
      retainedByKey.set(identity, null);
  }
  for (const [identity, row] of retainedByKey) {
    if (!row) continue; // An ambiguous saved selector cannot become an actionable card.
    const decision = row.boardRecovery;
    if (decision) {
      if (decision.retainedAction === "merge") {
        const listed = listedByPosition.get(JSON.stringify(decision.listedRow));
        if (listed) {
          listed.retained = true;
          listed.closedReason = row.closedReason;
        }
      }
      if (decision.retainedAction !== "add") continue;
      // Other recovery rows may already have supplied the card, including an older page.
      if (row.kind === "interactive" && out.some((s) => s.listedIndex === undefined &&
          s.kind === "interactive" && sameClaudeConversation(row, s))) continue;
    } else {
      const listed = listedByRecovery.get(identity);
      if (listed) {
        const representatives = row.agent === "claude" ? new Set(listed.filter((s) =>
          sameRecoverySource(row, s) && (!row.cwd || row.cwd === s.cwd || sameClaudeConversation(row, s))
        ).map((s) => sessionAtListedPosition(out, s.boardDuplicateOf) ||
          out.find((representative) => sameClaudeConversation(s, representative)) || s)) : new Set(listed);
        if (representatives.size === 1) {
          const [card] = representatives;
          if ((row.sessionId || null) === (card.sessionId || null) &&
              (row.cwd === card.cwd || sameClaudeConversation(row, card))) {
            card.retained = true;
            card.closedReason = row.closedReason;
          }
        }
        continue;
      }
      if (out.some((s) => (s.boardSource || row.kind === "interactive" && s.kind === "interactive") &&
          sameClaudeConversation(row, s)))
        continue;
    }
    const host = (state.snapshot?.hosts || []).find((item) => item.name === row.host);
    if (!host) continue;
    // The default Claude account used an empty home in listed keys and draft storage.
    const session = { ...row, home: row.agent === "claude" ? undefined : row.home, recoverySource: true };
    out.push(listedSession(host, session, listedSessionKey(host, session), following));
  }
  // Cards by key and by recovery identity, kept in step with out below: an alias must share
  // the identity (sameRecoverySource), and a scan of every card per opened session was quadratic.
  const keyCount = new Map(), atIdentity = new Map();
  const track = (i, step) => {
    const s = out[i];
    keyCount.set(s.key, (keyCount.get(s.key) || 0) + step);
    const identity = recoveryIdentity(s);
    if (!identity) return;
    const at = atIdentity.get(identity) || [];
    atIdentity.set(identity, step > 0 ? [...at, i].sort((a, b) => a - b) : at.filter((n) => n !== i));
  };
  out.forEach((_, i) => track(i, 1));
  for (const session of state.nativeSessions.values()) {
    if (keyCount.get(session.key) > 0) continue;
    const identity = recoveryIdentity(session);
    const aliases = (identity ? atIdentity.get(identity) || [] : []).map((i) => ({ value: out[i], index: i })).filter(({ value }) =>
      sameRecoverySource(session, value) && sameRecoverySource(value, session) &&
      (sameClaudeConversation(session, value) || (session.cwd || null) === (value.cwd || null)) &&
      (session.agent !== "claude" || (session.sessionId || null) === (value.sessionId || null)));
    if (aliases.length === 1) {
      const { value, index } = aliases[0];
      // The same listed conversation keeps its recovery identity after navigating
      // away, so reopening it returns to the same draft and saved reading position.
      const merged = { ...session, ...value, ...sourceOf(session), home: session.home,
        key: session.key, cwd: value.cwd, sessionId: session.sessionId,
        nativeSource: session.nativeSource, recoverySource: session.recoverySource,
        phase: value.listedPhase, runtimeKnown: value.listedRuntimeKnown, runtimeReason: value.listedRuntimeReason };
      track(aliases[0].index, -1);
      out[aliases[0].index] = labeledSession({ ...merged, ...sessionRuntime(merged, session.key, value.fetchedAt, following) });
      track(aliases[0].index, 1);
      continue;
    }
    if (session.recoverySource && out.some((s) => s.boardSource && sameClaudeConversation(session, s))) continue;
    out.push(labeledSession({ ...session,
      ...sessionRuntime(session, session.key, session.fetchedAt, following), account: sessionAccountLabel(session) }));
    track(out.length - 1, 1);
  }
  return out;
}
// The open conversation's own read says what its session does now; the list
// may say so only a minute later (a host without a resident collector). Its
// card, header and counts follow the read until the list's phase changes.
function noteLivePhase(s, data, selected = null, authEpoch = state.authEpoch) {
  // The selected session's row, when the caller just found it, is this one.
  const listed = selected?.key === s?.key ? selected : selectedSession();
  if (!listed || listed.key !== s?.key || authEpoch !== state.authEpoch || state.selected !== listed.key || listed.nativeSource && !listed.recoverySource ||
      data?.stale === true || !BADGES[data?.phase] || conversationIdentity(s) !== conversationIdentity(listed) ||
      chatKey(data.route || {}) !== chatKey(sourceOf(listed))) return;
  if (listed.agent === "claude" && listed.sessionId && data.route?.sessionId && data.route.sessionId !== listed.sessionId) return;
  if (Object.hasOwn(data, "runtimeObservation")) {
    if (listed.agent === "claude" && listed.sessionId && data.route?.sessionId !== listed.sessionId) return false;
    if (!rememberRuntimeObservation(listed, data, authEpoch)) return false;
    state.livePhases.delete(listed.key); runtimeMetadataChanged({ refreshMessages: true }); return true;
  }
  if (Object.hasOwn(listed, "runtimeObservation")) return false;
  const knownPhase = (phase) => ["working", "needs_input", "idle", "done", "closed"].includes(phase);
  if (data.runtimeKnown === true && !knownPhase(data.phase)) return;
  const unverified = data.runtimeKnown === false || data.readOnly === true && data.runtimeKnown !== true;
  if (listed.runtimeKnown === false && data.runtimeKnown !== true && !unverified) return;
  let phase = data.phase, runtimeKnown = data.runtimeKnown ?? listed.runtimeKnown,
    runtimeReason = Object.hasOwn(data, "runtimeReason") || data.runtimeKnown !== undefined
      ? normalizedRuntimeReason(data.runtimeReason) : normalizedRuntimeReason(listed.runtimeReason), runtimeReadReason = null;
  if (unverified && listed.runtimeKnown !== false && knownPhase(listed.phase)) {
    phase = listed.phase; runtimeKnown = listed.runtimeKnown; runtimeReason = normalizedRuntimeReason(listed.runtimeReason);
    runtimeReadReason = normalizedRuntimeReason(data.runtimeReason) || "현재 실행 상태를 확인하지 못했습니다.";
  } else if (unverified) {
    phase = "unknown"; runtimeKnown = false;
    runtimeReason ||= normalizedRuntimeReason(listed.runtimeReason);
  }
  const base = listed.listedPhase, baseRuntimeKnown = listed.listedRuntimeKnown,
    baseRuntimeReason = normalizedRuntimeReason(listed.listedRuntimeReason);
  if (phase === base && runtimeKnown === baseRuntimeKnown && runtimeReason === baseRuntimeReason && !runtimeReadReason)
    state.livePhases.delete(listed.key);
  else state.livePhases.set(listed.key, { phase, runtimeKnown, runtimeReason, runtimeReadReason,
    base, baseRuntimeKnown, baseRuntimeReason, fetchedAt: listed.fetchedAt, identity: conversationIdentity(listed), authEpoch });
  // Redrawn only where it shows (a detail not drawn yet takes it when drawn).
  // This read is the news: the header shows it without reading the
  // conversation again, and the list follows.
  const shown = selectedSession();
  const changed = shown && detailRevision(listed) !== detailRevision(shown);
  if (changed && state.detailFor === listed.key) {
    state.detailRevision = detailRevision(shown);
    patchDetailMetadata(shown);
    render();
  }
  return !!changed;
}
function sourceOf(s) {
  const source = {
    host: s.host,
    agent: s.agent,
    id: s.id,
  };
  if (s.home) source.home = s.home;
  if (s.agent === "claude" && s.listedKind) {
    source.kind = s.listedKind;
    if (s.cwd) source.cwd = s.cwd;
  }
  if (s.agent === "claude" && s.sessionId) {
    source.sessionId = s.sessionId;
    if (!source.id && s.kind === "interactive" && /^[0-9A-Za-z-]{8,64}$/.test(s.sessionId))
      source.id = s.sessionId;
  }
  return source;
}
function accountOf(s) {
  return s.agent === "claude"
    ? "claude:default"
    : `codex:${s.home || ".codex"}`;
}
function heldSelectedSession() {
  const held = state.selectedHeld;
  if (!held || held.key !== state.selected) return;
  const host = (state.snapshot?.hosts || []).find((item) => item.name === held.host);
  if (!host) return;
  const { runtimeObservation, ...row } = held;
  return listedSession(host, { ...row, retained: true, recoverySource: true,
    phase: "unknown", runtimeKnown: false }, held.key, held.key);
}
function selectedSession() {
  const key = state.selected;
  if (!key) return;
  // A recovered session can replace its listed alias. Use the merged view in that case.
  if (!state.nativeSessions.size) for (const host of state.snapshot?.hosts || []) {
    if (!key.startsWith(host.name + "|")) continue;
    const matches = (row) => listedSessionKey(host, row) === key;
    const row = host.data?.claude?.find((row) => !row.boardDuplicateOf && matches(row)) || host.data?.codex?.find(matches);
    if (row) return listedSession(host, row, key, chatVisible() ? key : null);
  }
  return selectableSession(key) || heldSelectedSession();
}
// Recovery references are navigation hints from the server, never launch instructions.
// Claude's sole default account historically omitted home; Codex always names its account.
function recoveryIdentity(source) {
  if (!source) return null;
  const { host, agent, home, id } = sourceOf(source);
  if (!["codex", "claude"].includes(agent) || typeof host !== "string" || !host || typeof id !== "string" || !id ||
      agent === "codex" && !home || agent === "claude" && home && home !== ".claude") return null;
  return JSON.stringify([host, agent, home || ".claude", id]);
}
function sameRecoverySource(a, b) {
  const key = recoveryIdentity(a);
  return !!key && key === recoveryIdentity(b) && (a.agent !== "claude" || !a.sessionId || a.sessionId === b.sessionId);
}
function recentRecoveries(sessions = allSessions()) {
  const seen = new Set();
  return (Array.isArray(state.snapshot?.recoverySessions) ? state.snapshot.recoverySessions : []).filter((ref) => {
    const key = recoveryIdentity(ref);
    if (!key || seen.has(key) || ref.closedReason === "user" || ref.removedAt || ref.terminatedAt || ref.closedByBoard) return false;
    seen.add(key);
    const listed = listedRecoveryCard(sessions, ref) || sessions.find((s) => sameRecoverySource(ref, s));
    return !listed || !sessionRemoved(listed);
  });
}
function renderRecoveries(sessions = allSessions()) {
  const section = $("session-recoveries"), list = $("session-recovery-list");
  if (!section || !list) return;
  const sameConversation = (ref, source) => sameRecoverySource(ref, source) && (!ref.cwd || ref.cwd === source.cwd || sameClaudeConversation(ref, source));
  const refs = recentRecoveries(sessions).filter((ref) => !listedRecoveryCard(sessions, ref) &&
    !sessions.some((s) => sameConversation(ref, s)) &&
    !state.terminals.some((terminal) => {
      const native = terminal.nativeSource || terminal.metadata?.nativeSource;
      return terminal.alive && terminal.linkConfidence !== "estimated" && terminal.metadata?.linkConfidence !== "estimated" &&
        native && sameConversation(ref, native);
    }));
  section.hidden = !state.authenticated || state.sessionCategory === "bot" || !refs.length;
  $("session-recovery-count").textContent = String(refs.length);
  const status = $("session-recovery-status");
  status.textContent = state.recoveryError || (state.recoveryBusy ? "원래 대화를 확인하고 있습니다…" : "");
  status.hidden = !status.textContent;
  list.recoveryRows ||= new Map();
  const rows = refs.map((ref) => {
    const key = recoveryIdentity(ref);
    let row = list.recoveryRows.get(key);
    if (!row) {
      row = button("", "session-recovery", () => openRecovery(row.recovery));
      row.recoveryTitle = el("strong", "session-recovery-title");
      row.recoveryMeta = el("span", "session-recovery-meta");
      row.append(row.recoveryTitle, row.recoveryMeta, el("span", "session-recovery-action", "대화 열기 ›"));
      list.recoveryRows.set(key, row);
    }
    row.recovery = ref;
    const listed = sessions.find((s) => sameRecoverySource(ref, s));
    row.recoveryTitle.textContent = listed?.title || ref.title || "이전에 연결한 대화";
    row.recoveryMeta.textContent = [ref.hostLabel || ref.host, AGENTS[ref.agent],
      ref.account || (ref.agent === "codex" ? ref.home : ""), ref.lastSeenAt ? `${ago(ref.lastSeenAt)} 열었던 대화` : "이전 연결",
      ref.closedReason === "run_released" ? "보드가 오래 쉬던 세션을 정리함" :
      ref.closedReason === "released" ? "터미널 연결 정리됨" : ref.closedReason ? "터미널 연결 종료됨" : "목록에서 찾지 못한 대화"].filter(Boolean).join(" · ");
    row.disabled = !!state.recoveryBusy || state.launchBusy;
    row.setAttribute("aria-label", `${row.recoveryTitle.textContent}. ${row.recoveryMeta.textContent}. 원래 대화 열기`);
    return row;
  });
  for (const key of list.recoveryRows.keys()) if (!refs.some((ref) => recoveryIdentity(ref) === key)) list.recoveryRows.delete(key);
  placeChildren(list, rows);
}
async function openRecovery(ref) {
  if (!state.authenticated || state.launchBusy) return;
  const sessions = allSessions();
  const currentRef = () => recentRecoveries().find((row) => sameRecoverySource(ref, row));
  const saved = currentRef();
  if (!saved) return;
  const card = listedRecoveryCard(sessions, saved);
  if (card) { state.recoveryError = ""; select(card.key); return; }
  const listed = sessions.filter((s) => sameRecoverySource(ref, s));
  if (listed.length === 1) { state.recoveryError = ""; select(listed[0].key); return; }
  if (listed.length > 1) { state.recoveryError = "같은 식별자의 대화가 여러 개입니다. 목록을 새로고침한 뒤 다시 확인해 주세요."; renderRecoveries(); return; }
  if (networkOffline()) { state.recoveryError = "오프라인입니다. 연결 후 원래 대화를 다시 확인해 주세요."; renderRecoveries(); return; }
  const run = ++state.recoveryRun, authEpoch = state.authEpoch, selected = state.selected,
    selectedBot = state.selectedBotRequest, identity = conversationIdentity(selectedSession());
  const current = () => run === state.recoveryRun && authEpoch === state.authEpoch && state.authenticated &&
    state.selected === selected && state.selectedBotRequest === selectedBot && conversationIdentity(selectedSession()) === identity &&
    currentRef();
  state.recoveryBusy = recoveryIdentity(ref); state.recoveryError = ""; renderRecoveries();
  try {
    const params = new URLSearchParams({ ...sourceOf(ref), ...(ref.agent === "claude" && ref.sessionId ? { sessionId: ref.sessionId } : {}) });
    const result = await api(`/api/session/recover?${params}`, { authEpoch });
    if (!current()) return;
    const resolved = result?.session;
    if (!sameRecoverySource(ref, resolved)) throw new Error("원래 대화의 기기·계정·식별자를 확인하지 못했습니다.");
    const currentSessions = allSessions();
    const representative = listedRecoveryCard(currentSessions, currentRef()) ||
      currentSessions.find((s) => s.boardSource && sameClaudeConversation(resolved, s));
    if (representative) { select(representative.key); return; }
    const key = [resolved.host, resolved.agent, resolved.home || "", resolved.id].join("|");
    state.nativeSessions.set(key, { ...resolved, key, recoverySource: true, nativeSource: false,
      title: resolved.title || ref.title || "이전에 연결한 대화", hostLabel: resolved.hostLabel || ref.hostLabel || ref.host });
    state.recoveryBusy = null;
    select(key);
  } catch (err) {
    // The host has no such conversation any more: the server forgot it, a fresh list drops the row.
    if (current() && err.code === "recovery_session_gone") { toast(err.message); poll(); }
    else if (current() && !err.unauthorized && !err.staleAuth) state.recoveryError = err.message || "원래 대화를 확인하지 못했습니다. 잠시 뒤 다시 확인해 주세요.";
  } finally {
    if (run === state.recoveryRun && authEpoch === state.authEpoch) state.recoveryBusy = null;
    if (authEpoch === state.authEpoch) renderRecoveries();
  }
}
function groupOf(s, now = state.snapshot?.serverTime || Date.now() / 1000) {
  if (s.phase === "needs_input") return "needs_input";
  if (s.phase === "working") return "working";
  if (sessionTidied(s) || sessionRemoved(s) || s.retained && s.closedReason && s.loaded !== true) return "rest";
  if (["idle", "done", "closed"].includes(s.phase) && now - (s.updatedAt || 0) <= FINISHED_SECONDS) return "finished";
  return "rest";
}
function sessionRecentAt(s) {
  return Math.max(Number(s.updatedAt) || 0, Number(s.openedAt) || 0, state.openedLocal?.get(s.key) || 0);
}
function matches(s, now, { phase = true, category = true, initiator = true } = {}) {
  // A bot picked in 시작 주체 lists the sessions it opened (its requests' own too) in any tab.
  const bot = botFilter();
  if (!bot && botRequestForNative(sourceOf(s))) return false;
  if (category && !bot && sessionCategoryOf(s) !== state.sessionCategory) return false;
  if (phase && state.phaseFilter && groupOf(s, now) !== state.phaseFilter) return false;
  for (const key of Object.keys(state.filters)) {
    if (key === "initiator") {
      if (initiator && state.filters.initiator && (bot ? botNameOf(s) !== bot : initiatorOf(s) !== state.filters.initiator)) return false;
      continue;
    }
    if (key === "account" && state.filters.account && state.accountFilterRoutes) {
      if (!state.accountFilterRoutes.has(accountRouteKey(s))) return false;
      continue;
    }
    if (state.filters[key] && s[key] !== state.filters[key]) return false;
  }
  // An explicit removal takes precedence over status, search and the age filter.
  const removed = sessionRemoved(s);
  if (removed && !state.showRemoved) return false;
  if (s.retained && sessionTidied(s) && !state.showOld && !removed) return false;
  if (
    !state.showOld && !removed && !sessionPinned(s) &&
    groupOf(s, now) === "rest" &&
    (!s.retained && now - sessionRecentAt(s) > RECENT_SECONDS || (sessionTidied(s) && !state.search))
  )
    return false;
  if (!state.search) return true;
  const q = state.search.toLocaleLowerCase();
  if (window.SessionholicGoals?.sessionMatches?.(s, q)) return true;
  return [
    s.title,
    s.originalTitle,
    s.project,
    s.cwd,
    s.account,
    s.snippet,
    s.hostLabel,
    AGENTS[s.agent],
  ].some((v) =>
    String(v || "")
      .toLocaleLowerCase()
      .includes(q),
  );
}

let cardRelationIndex = null;
function renderRetainedPager() {
  const pager = $("retained-pager");
  if (!pager) return;
  const page = state.retainedPage;
  const next = $("retained-next"), previous = $("retained-previous");
  pager.hidden = !state.authenticated || state.sessionCategory === "bot" || !(page || state.snapshot?.retainedNextCursor);
  previous.hidden = !page;
  next.hidden = !(page ? page.next : state.snapshot?.retainedNextCursor);
  previous.disabled = next.disabled = !!state.retainedLoading;
  $("retained-status").textContent = state.retainedLoading ? "이전 작업을 불러오는 중…" : state.retainedError || "";
}
async function loadRetainedPage(after, back = []) {
  if (!state.authenticated || state.retainedLoading) return;
  const authEpoch = state.authEpoch, run = {};
  const pagerFocus = ["retained-next", "retained-previous"].includes(document.activeElement?.id);
  let changed = false;
  state.retainedLoading = run; state.retainedError = "";
  renderRetainedPager();
  try {
    const result = await api(`/api/session/retained?after=${encodeURIComponent(after)}`, { authEpoch });
    if (state.retainedLoading !== run || authEpoch !== state.authEpoch) return;
    if (result.displayVersion !== state.snapshot?.retainedDisplayVersion) {
      state.retainedError = "목록 표시 상태가 바뀌었습니다. 다시 눌러 주세요.";
      poll(false, { capabilities: false });
      return;
    }
    state.retainedPage = { after, back, rows: result.sessions || [], next: result.nextCursor, version: result.displayVersion };
    changed = true;
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth && state.retainedLoading === run)
      state.retainedError = "이전 작업을 불러오지 못했습니다. 잠시 후 다시 눌러 주세요.";
  } finally {
    if (state.retainedLoading === run) {
      state.retainedLoading = null;
      render();
      if (changed) window.SessionholicWorkspace?.dataChanged?.("snapshot");
      if (pagerFocus) ($("retained-next").hidden ? $("retained-previous") : $("retained-next")).focus?.();
    }
  }
}
function nextRetainedPage() {
  const page = state.retainedPage;
  const after = page ? page.next : state.snapshot?.retainedNextCursor;
  if (after) return loadRetainedPage(after, page ? [...page.back, page.after] : []);
}
function previousRetainedPage() {
  const page = state.retainedPage;
  if (!page || state.retainedLoading) return;
  if (page.back.length) return loadRetainedPage(page.back.at(-1), page.back.slice(0, -1));
  state.retainedPage = null;
  render();
  window.SessionholicWorkspace?.dataChanged?.("snapshot");
  $("retained-next")?.focus();
}

function renderSessionList(sessions, now) {
  cardRelationIndex = window.SessionholicRelations?.buildRelationIndex(sessions) || null;
  // 연 프로그램의 탭을 보던 중 그런 세션이 다 사라지면 탭도 사라진다: 일반 세션으로 돌아간다.
  if (state.sessionCategory === OPENER_CATEGORY && !openerLabel()) state.sessionCategory = "general";
  setClass($("task-list-pane"), "is-bot-category", state.sessionCategory === "bot");
  renderRecoveries(sessions);
  renderRetainedPager();
  if (state.sessionCategory === "bot") { renderSessionCategories(sessions, now); renderBotRequests(); return; }
  // Updating list conditions must not redraw a retained conversation or reset
  // its scroll anchor when the same source is opened again from a work card.
  const base = sessions.filter((session) => matches(session, now, { phase: false }));
  const shown = state.phaseFilter ? base.filter((session) => groupOf(session, now) === state.phaseFilter) : base;
  renderCounts(base); renderSessionCategories(sessions, now);
  renderFilters(sessions.filter((session) => sessionCategoryOf(session) === state.sessionCategory), sessions);
  renderGroups(shown, now);
  $("session-count").textContent = `${shown.length}개`;
}
function renderEmptyPane() {
  if (!state.authenticated || state.selected || state.selectedBotRequest || state.sessionCategory === "bot" ||
      state.terminalVisible || state.launcherWorkspace) return;
  const detail = $("detail");
  let empty = detail.children[0];
  if (empty?.id !== "empty-pane") {
    empty = el("section", "welcome empty-pane"); empty.id = "empty-pane";
    empty.heading = el("h2"); empty.description = el("p");
    empty.append(appMark(), empty.heading, empty.description);
    const actions = el("div", "empty-pane-actions");
    const current = () => state.authenticated && !state.selected && !state.selectedBotRequest &&
      !state.terminalVisible && !state.launcherWorkspace && detail.children[0] === empty;
    const start = button("＋ 새 세션", "primary", () => { if (current() && !start.disabled) openNewSession(); });
    start.id = "empty-pane-new"; start.setAttribute("aria-haspopup", "dialog");
    const browse = button("기존 세션 열기", "secondary", () => {
      if (!current()) return;
      if (window.SessionholicWorkspace?.browseSessions()) return;
      backToList(); $("search")?.focus?.({ preventScroll: true });
    });
    browse.id = "empty-pane-browse";
    actions.append(start, browse);
    const note = el("p", "empty-pane-note"); note.id = "empty-pane-note";
    note.setAttribute("role", "status");
    start.setAttribute("aria-describedby", note.id);
    empty.append(actions, note);
    empty.startButton = start; empty.statusNote = note;
    detail.replaceChildren(empty);
  }
  const waiting = window.SessionholicWorkspace?.awaitingSession?.();
  const heading = waiting ? "저장한 세션 확인 중" : "빈 창";
  if (empty.heading.textContent !== heading) {
    empty.heading.textContent = heading;
    empty.description.textContent = waiting ? "목록에 세션이 나타나면 이 창에 다시 표시합니다." : "새 세션을 시작하거나 기존 세션을 이 창에서 여세요.";
  }
  const ready = !networkOffline() && newSessionHosts().some((host) => host.newSession.available && host.online !== false);
  empty.startButton.disabled = !ready || !!state.newSessionBusy;
  empty.statusNote.textContent = !state.capabilities ? "기기 정보를 확인하고 있습니다…" :
    !ready ? "지금 새 세션을 열 수 있는 기기가 없습니다. 기기 연결과 실행 설정을 확인해 주세요." : "";
  empty.statusNote.hidden = !empty.statusNote.textContent;
}
function render() {
  if (!state.snapshot) return;
  if (state.inlineTerminal && !inlineTerminalCurrent(state.inlineTerminal)) leaveInlineTerminal({ loadChat: false });
  syncLauncherWorkspace();
  const now = state.snapshot.serverTime || Date.now() / 1000;
  const sessions = allSessions();
  const selected = selectableSession(state.selected, sessions) || heldSelectedSession();
  const reading = state.detailShown && selected;
  if (reading && !sharedSessionSidebar() && !botFilter() && sessionCategoryOf(reading) !== state.sessionCategory) setSessionCategory(sessionCategoryOf(reading), { renderView: false, clearSelection: false });
  const embedded = window.SessionholicWorkspace?.embedded;
  if (!embedded) { renderHosts(now); renderFreshness(now); renderAttention(sessions); }
  // The conversation on screen is read, also when it answers or finishes while shown
  // (before the list is drawn, so its card never flashes a dot).
  const shownSession = window.SessionholicWorkspace?.readingActive() !== false && chatVisible() && selected;
  if (shownSession && sessionUnread(shownSession, now)) markSeen(shownSession);
  if (!embedded) { renderSessionList(sessions, now); renderHistorySearch(); }
  if (state.sessionCategory === "bot" && !selected) { window.SessionholicGoals?.update?.(sessions); return; }
  const wasEmpty = !state.selected;
  window.SessionholicGoals?.update?.(sessions);
  // Its conversation listed now: it takes its place beside the docked terminal.
  if (!selected && state.docked && state.terminal && !state.dockBeside && dockedSessionFor(state.terminal)) {
    syncBeside();
    return;
  }
  if (selected) {
    refreshDetail(selected);
    renderSessionRelations(selected, sessions, embedded ? null : cardRelationIndex);
    const list = $("messages"), entry = state.chats.get(chatKey(sourceOf(selected)));
    if (list?.conversationSource === chatKey(sourceOf(selected))) renderWorkContext(selected, entry, (list.conversationRows || []).map((row) => row.message));
  }
  else if (state.selected) {
    // The recent-session list can omit one session even when its host is online.
    // Only choosing another session or closing the pane replaces this reference.
    const reconnecting = !!window.SessionholicWorkspace?.managed?.();
    if (!reconnecting) state.selected = null;
    state.detailFor = null;
    // Nothing follows the conversation any more (polling, its live stream).
    stopChatPolling();
    $("detail").replaceChildren(
      el(
        "div",
        "welcome",
        reconnecting ? "저장한 세션을 기다리는 중입니다. 목록에서 확인되면 이 창에 다시 표시합니다." : "이 작업을 목록에서 더 이상 찾을 수 없습니다. 새로고침 후 확인해 주세요.",
      ),
    );
    // A phone showed nothing but that conversation, and its back button went
    // with it: back to the list, saying why.
    if (!reconnecting && mobileStartOnList() && state.detailShown && !state.terminalVisible) {
      toast("열어 둔 작업을 목록에서 더 이상 찾을 수 없어 목록으로 돌아왔습니다.");
      backToList();
    } else syncEvents();
  }
  window.SessionholicWorkspace?.changed();
  if (wasEmpty && !state.selected) renderEmptyPane();
}
// A lost connection comes first: on a phone the chips scroll sideways and only the
// first fit, so a device that is down is never the one pushed out of sight. A tap
// says what each one's dot means (a touch has no hover title).
// A device that answers but warns of something to check (a PC project server that is
// off, data.warnings) is "warn". The order follows what was last known (a lost device,
// one with a warning, the rest as configured): a collection in progress only pulses the
// dot, so chips never trade places every minute.
const HOST_ORDER = { bad: 0, warn: 1, ok: 2 };
function hostNotes(host, key) {
  return (Array.isArray(host.data?.[key]) ? host.data[key] : []).filter((text) => typeof text === "string" && text);
}
function hostRank(host) {
  return !host.ok ? "bad" : hostNotes(host, "warnings").length ? "warn" : "ok";
}
function hostTone(host) {
  return host.refreshing ? "checking" : hostRank(host);
}
function renderHosts(now) {
  const box = $("hosts");
  // Rebuilt on every snapshot: a chip that had the keyboard keeps it.
  const focused = box.contains?.(document.activeElement) ? document.activeElement.dataset?.host : null;
  box.replaceChildren();
  const all = [...(state.snapshot?.hosts || [])];
  for (const host of state.hardware?.hosts || []) {
    if (!host?.name || all.some((item) => item.name === host.name)) continue;
    all.push({ name: host.name, label: host.label || host.name, monitorOnly: true,
      ok: host.status === "ready", refreshing: host.status === "pending" && !!host.refreshing,
      fetchedAt: host.fetchedAt, error: host.status === "stale" ? "이전 기기 정보 · 연결 확인 필요"
        : host.status === "pending" ? "연결 확인 전" : host.error || "연결 안 됨" });
  }
  const hosts = all.map((host, index) => ({ host, index }))
    .sort((a, b) => HOST_ORDER[hostRank(a.host)] - HOST_ORDER[hostRank(b.host)] || a.index - b.index);
  const connected = all.filter((host) => host.ok).length;
  $("board-status-summary").textContent = `기기 ${all.length}`;
  $("board-status-counts").textContent = `연결 ${connected}/${all.length}`;
  const summary = $("board-status")?.querySelector?.("summary");
  summary?.setAttribute("aria-label", `기기 ${all.length}대, 연결 ${connected}대 · 기기 연결과 사용량 보기`);
  if (summary) {
    summary.title = `기기 ${all.length}대 · 연결 ${connected}대`;
    summary.dataset.tone = !all.length ? "unknown" : connected === all.length ? "ready" : connected ? "partial" : "offline";
  }
  for (const { host } of hosts) {
    const chip = el("button", `host ${hostTone(host)}`);
    chip.type = "button";
    chip.dataset.host = host.name;
    chip.append(el("span", "dot"), el("span", "host-name", host.label),
      el("span", "host-connection", host.refreshing ? "확인 중" : host.ok ? "연결됨" : "연결 안 됨"));
    const notes = [...hostNotes(host, "warnings"), ...hostNotes(host, "errors")];
    const problems = notes.length ? ` · ${notes[0]}${notes.length > 1 ? ` 외 ${notes.length - 1}건` : ""}` : "";
    chip.title = host.refreshing
      ? `${host.label} · ${host.monitorOnly ? "기기" : "작업"} 확인 중`
      : host.ok
        ? `${host.label} · ${host.monitorOnly ? "기기 연결됨 · " : ""}${ago(host.fetchedAt, now)} 확인${problems}`
        : `${host.label} · ${host.error || "연결 확인 필요"}${host.fetchedAt ? ` · 마지막 확인 ${ago(host.fetchedAt, now)}` : ""}`;
    chip.setAttribute("aria-label", chip.title);
    chip.addEventListener("click", () => toast(chip.title));
    box.append(chip);
    if (focused && host.name === focused) chip.focus?.({ preventScroll: true });
  }
}
// While hosts are still collecting, say how old the list on screen is; the
// note disappears once the collection finishes.
function renderFreshness(now) {
  const box = $("list-freshness");
  if (!box) return;
  const times = (state.snapshot?.hosts || []).filter((host) => host.refreshing)
    .map((host) => host.fetchedAt).filter((value) => Number.isFinite(value) && value > 0);
  const oldest = times.length ? Math.min(...times) : null;
  const text = oldest && now - oldest >= 60 ? `${ago(oldest, now)} 기준 · 갱신 중` : "";
  if (box.textContent !== text) box.textContent = text;
  box.hidden = !text;
}
// Agent usage (remaining limits) when the board host provides it; a board
// without the endpoint simply never shows the strip.
function usageTone(remaining) {
  return !Number.isFinite(remaining) ? "muted" : remaining < 15 ? "red" : remaining < 40 ? "orange" : "green";
}
function kstShort(iso) {
  const time = Date.parse(iso || "");
  if (!Number.isFinite(time)) return "";
  const date = new Date(time + 9 * 3600 * 1000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${date.getUTCMonth() + 1}/${date.getUTCDate()} ${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}`;
}
// Compare fresh readings of the same Codex subscription window in this login.
function usageForecast(provider, row, window, at) {
  if (provider.id !== "codex") return "";
  const usageSamples = state.usageSamples ||= new Map();
  const key = JSON.stringify([provider.id, row.name, window.label]);
  const reset = Date.parse(window.resetsAt) / 1000;
  const left = window.remaining, now = Date.now() / 1000;
  if (provider.status !== "ready" || row.status !== "ready" || !Number.isFinite(at) ||
      !Number.isFinite(left) || left <= 0 || left > 100 || !(reset > Math.max(at, now)) || now - at > 1800) {
    usageSamples.delete(key);
    return "";
  }
  let sample = usageSamples.get(key);
  if (!sample || reset !== sample.reset || at < sample.at || left > sample.lastLeft || at - sample.at > 7200) {
    usageSamples.set(key, { at, reset, left, lastLeft: left });
    return "";
  }
  sample.lastLeft = left;
  const elapsed = at - sample.at, spent = sample.left - left;
  if (elapsed < 300 || spent <= 0) return "";
  const exhausted = at + elapsed * left / spent;
  return exhausted < reset ? `현재 속도라면 ${kstShort(new Date(exhausted * 1000).toISOString())} 소진 예상` : "";
}
// One card per account (`accounts` in /api/usage): the weekly share left, where the rest went,
// and what the other limits say. A value the board could not read says so; none is guessed.
function kstDate(ms) {
  const date = new Date(ms + 9 * 3600 * 1000);
  return { day: Math.floor((ms + 9 * 3600 * 1000) / 86400000), hour: date.getUTCHours(),
    label: `${date.getUTCMonth() + 1}/${date.getUTCDate()}`, week: "일월화수목금토"[date.getUTCDay()],
    time: `${String(date.getUTCHours()).padStart(2, "0")}:${String(date.getUTCMinutes()).padStart(2, "0")}` };
}
function kstDayName(ms, now = Date.now()) {
  const at = kstDate(ms), away = at.day - kstDate(now).day;
  return away === 0 ? "오늘" : away === 1 ? "내일" : away === -1 ? "어제" : `${at.label} ${at.week}`;
}
function usageLeftTime(ms) {
  const hours = Math.max(0, Math.floor(ms / 3600000)), days = Math.floor(hours / 24);
  return days ? `${days}일${hours % 24 ? ` ${hours % 24}시간` : ""}` : hours ? `${hours}시간` : `${Math.max(1, Math.round(ms / 60000))}분`;
}
function usageAccountState(account, now) {
  if (account.kind === "api") return ["종량제", ""];
  if (account.status === "waiting") return ["읽는 중", ""];
  if (!account.weekly) return ["못 읽음", ""];
  if (account.status === "stale") return ["이전 값", ""];
  if (account.state === "runout") {
    const away = kstDate(account.runsOutAt * 1000).day - kstDate(now).day;
    return away <= 0 ? ["오늘 소진 예상", "red"] : away === 1 ? ["내일 소진 예상", "red"] : ["아껴 쓰기", "orange"];
  }
  return { empty: ["다 썼어요", "red"], gain: ["오늘 쓰면 이득", "accent"], save: ["아껴 쓰기", "orange"], ok: ["여유", "green"] }[account.state] || ["", ""];
}
function usageAlert(alert, account, now) {
  if (!account?.weekly) return null;
  const line = el("p", null), reset = Date.parse(account.weekly.resetsAt), pace = account.pace;
  if (alert.kind === "runout") {
    const out = account.runsOutAt * 1000;
    line.append(el("strong", null, `${account.name}: 이 속도면 ${kstDayName(out, now)} ${kstDate(out).hour < 12 ? "오전" : "오후"}에 바닥나요.`),
      " ", el("span", null, `${kstDayName(pace.since * 1000, now)} ${kstDate(pace.since * 1000).time}에 ${Math.round(pace.from)}%였는데 지금 ${account.weekly.remaining}%예요. 초기화는 ${kstDayName(reset, now)} ${kstDate(reset).time}이에요.`));
  } else {
    line.append(el("strong", null, `${account.name}: ${account.weekly.remaining}% 남았고 ${kstDayName(reset, now)} ${kstDate(reset).time}에 초기화돼요.`),
      " ", el("span", null, `${pace ? `하루에 ${pace.perDay}%씩 줄고 있어요. ` : ""}오늘 쓰면 이득이에요.`));
  }
  return line;
}
function usageAccountFacts(account, now) {
  const five = account.fiveHour, fiveReset = Date.parse(five?.resetsAt || "");
  const fiveText = five ? `${five.remaining}% 남음${five.remaining < 100 && Number.isFinite(fiveReset) ? ` · ${kstDate(fiveReset).time} 초기화` : ""}` : null;
  if (account.kind === "codex") return [
    ["크레딧 잔액", account.credits ?? "못 읽음", account.credits == null && "muted"],
    ["5시간 한도", fiveText || "없는 요금제", !five ? "muted" : five.remaining < 15 && "red"]];
  const scoped = Array.isArray(account.scoped) ? account.scoped.filter((row) => Number.isFinite(row.remaining)) : [];
  const login = "못 읽음 · 로그인 필요";
  return [
    ...(scoped.length ? scoped.map((row) => [`${row.label} 몫`, `${row.remaining}% 남음`, row.remaining < 15 && "red"])
      : [["페이블 몫", account.detailed ? "따로 없음" : login, "muted"]]),
    ["5시간 한도", fiveText || (account.detailed ? "지금 없음" : "못 읽음 · 값이 안 와요"), !five ? "muted" : five.remaining < 15 && "red"],
    ["듀엣 무료 크레딧", "못 읽음 · 값이 안 와요", "muted"],
    ["추가 사용", account.extraUsage === true ? "켜짐" : account.extraUsage === false ? "꺼짐" : login, account.extraUsage !== true && "muted"]];
}
function usageAccountCard(account, now) {
  const card = el("section", "usage-account"), [chip, tone] = usageAccountState(account, now);
  const head = el("div", "usage-account-head"), name = el("div");
  name.append(el("h4", null, account.name), el("p", "usage-note", [account.plan, account.use].filter(Boolean).join(" · ")));
  head.append(name);
  if (chip) head.append(el("span", `usage-account-state ${tone}`, chip));
  card.append(head);
  if (!account.weekly) {
    card.append(el("p", account.kind === "api" ? null : "usage-note", account.note || "못 읽음"));
    return card;
  }
  const left = account.weekly.remaining, reset = Date.parse(account.weekly.resetsAt);
  const big = el("p", "usage-account-left");
  big.append(el("strong", null, `${left}%`), " 주간 남음");
  const bar = el("div", "usage-account-bar"), key = el("p", "usage-account-key");
  const part = (className, label, percent) => {
    if (percent > 0) { const fill = el("span", className); if (fill.style) fill.style.width = `${percent}%`; bar.append(fill); }
    key.append(el("span", className, `${label} ${percent}%`));
  };
  part(`left ${usageTone(left)}`, "남음", left);
  if (account.parts) {
    part("duet", "듀엣", account.parts.duet);
    part("code", "Claude Code", account.parts.code);
    part("other", "기타", account.parts.other);
  } else if (account.kind === "claude") part("code", "쓴 곳은 못 읽음", 100 - left);
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", `${account.name} 주간 ${left}% 남음`);
  card.append(big, bar);
  if (account.kind === "claude") card.append(key);
  if (reset > now) {
    const mark = el("i");
    if (mark.style) mark.style.left = `${Math.min(100, (reset - now) / 6048000)}%`;
    bar.append(mark);
    const at = kstDate(reset);
    card.append(el("p", "usage-note", `${at.label} ${at.week} ${at.time} 초기화 · ${usageLeftTime(reset - now)} 남음`));
  }
  if (account.status === "stale") card.append(el("p", "usage-note", `${kstShort(new Date(account.at * 1000).toISOString())}에 읽은 값이에요. 새로 읽지 못했어요(${account.note || "조회 실패"}).`));
  const facts = el("dl", "usage-account-facts");
  for (const [label, value, look] of usageAccountFacts(account, now)) {
    const row = el("div");
    row.append(el("dt", null, label), el("dd", look || null, value));
    facts.append(row);
  }
  card.append(facts);
  return card;
}
function usageAccounts(data) {
  const now = Date.now(), sections = [], accounts = data.accounts;
  const alerts = (data.alerts || []).map((alert) => usageAlert(alert, accounts.find((item) => item.id === alert.id), now)).filter(Boolean);
  if (alerts.length) {
    const box = el("div", "usage-alerts");
    box.append(...alerts);
    sections.push(box);
  }
  const groups = [["Claude", accounts.filter((item) => item.kind === "claude")], ["OpenAI", accounts.filter((item) => item.kind !== "claude")]];
  for (const [title, items] of groups) {
    if (!items.length) continue;
    const section = el("section", "usage-group"), grid = el("div", "usage-grid");
    section.append(el("h3", null, title));
    if (title === groups[0][0]) section.append(el("p", "usage-note", "막대의 세로선은 초기화까지 남은 시간이에요. 남은 양이 선보다 짧으면 모자랄 수 있어요."));
    grid.append(...items.map((item) => usageAccountCard(item, now)));
    section.append(grid);
    sections.push(section);
  }
  if (Array.isArray(data.routes) && data.routes.length) {
    const section = el("section", "usage-group"), list = el("ul", "usage-routes");
    section.append(el("h3", null, "배정 기록"));
    for (const route of data.routes) {
      const item = el("li"), text = el("span");
      text.append(el("strong", null, [route.target, route.model].filter(Boolean).join(" · ")), " ", el("span", null, route.reason || ""));
      item.append(el("time", "usage-note", kstShort(new Date(route.at * 1000).toISOString())), text);
      list.append(item);
    }
    section.append(list);
    sections.push(section);
  }
  return sections;
}
function renderUsage(data) {
  const box = $("usage");
  if (!box) return;
  const providers = data?.available && Array.isArray(data.providers) ? data.providers.filter((item) => item && typeof item === "object") : [];
  if (!providers.length) {
    state.usageSamples?.clear();
    box.hidden = true;
    box.dataset.revision = "";
    if ($("usage-dialog")?.open) closeSheet("usage-dialog");
    return;
  }
  box.hidden = false;
  const revision = JSON.stringify([providers, data.refreshing, data.fetchedAt, data.error, data.accounts, data.routes]);
  if (box.dataset.revision === revision) return;
  box.dataset.revision = revision;
  const summary = $("usage-summary");
  const pills = providers.map((provider) => {
    const remaining = Number.isFinite(provider.remaining) ? provider.remaining : null;
    const pill = el("span", `usage-pill ${provider.status === "ready" ? usageTone(remaining) : "muted"}`);
    pill.append(el("span", "usage-short", provider.short || provider.label || ""), el("strong", null, remaining === null ? "—" : `${remaining}%`));
    return pill;
  });
  if (data.refreshing) pills.push(el("span", "usage-state", "조회 중"));
  summary.replaceChildren(...pills);
  box.setAttribute("aria-label", `남은 사용량 ${providers.map((provider) =>
    `${provider.label || provider.short} ${Number.isFinite(provider.remaining) ? provider.remaining + "%" : "확인 불가"}`).join(", ")}. 계정별로 보기`);
  const body = $("usage-body");
  const byAccount = Array.isArray(data.accounts) && data.accounts.length > 0;
  if ($("usage-dialog")) $("usage-dialog").dataset.byAccount = String(byAccount); // its width (style.css)
  const sections = byAccount ? usageAccounts(data) : providers.map((provider) => {
    const section = el("section", "usage-provider");
    section.append(el("h3", null, provider.label || provider.short || "사용량"));
    if (provider.note) section.append(el("p", "usage-note", provider.note));
    for (const row of Array.isArray(provider.rows) ? provider.rows : []) {
      const item = el("div", "usage-row");
      const head = el("div", "usage-row-head");
      head.append(el("strong", null, row.name || ""));
      if (row.credits) head.append(el("span", "usage-credits", `크레딧 ${row.credits}`));
      item.append(head);
      if (row.note) item.append(el("p", "usage-note", row.note));
      for (const window of Array.isArray(row.windows) ? row.windows : []) {
        const remaining = Number.isFinite(window.remaining) ? Math.max(0, Math.min(100, window.remaining)) : null;
        const line = el("div", "usage-window");
        const bar = el("div", "usage-bar");
        const fill = el("span", `usage-fill ${usageTone(remaining)}`);
        if (fill.style) fill.style.width = `${remaining ?? 0}%`;
        bar.append(fill);
        const reset = kstShort(window.resetsAt);
        line.append(el("span", "usage-window-label", window.label || ""), bar,
          el("span", "usage-window-value", remaining === null ? "—" : `${remaining}%`),
          el("span", "usage-window-reset", reset ? `${reset} 초기화` : ""));
        item.append(line);
        const forecast = usageForecast(provider, row, window, data.error ? null : data.fetchedAt);
        if (forecast) item.append(el("p", "usage-note", forecast));
      }
      section.append(item);
    }
    return section;
  });
  const foot = el("div", "usage-foot");
  const fetched = Number.isFinite(data.fetchedAt) ? clock(data.fetchedAt) : "";
  foot.append(el("span", null, data.error ? data.error : fetched ? `마지막 조회 ${fetched} · 남은 비율` : "남은 비율"));
  const refresh = button(data.refreshing ? "조회 중…" : "새로고침", "usage-refresh", () => loadUsage(true));
  refresh.disabled = !!data.refreshing;
  foot.append(refresh);
  body.replaceChildren(...sections, foot);
}
function openUsage() {
  if ($("usage")?.hidden) return;
  sheet("usage-dialog").open();
  // A sheet opened long after the last read asks for fresh numbers.
  if (Date.now() - (state.usageAt || 0) > 55000) loadUsage();
}
async function loadUsage(force = false) {
  if (state.usageUnsupported || !state.authenticated || networkOffline() || document.hidden) return;
  if (state.usageBusy) return;
  state.usageBusy = true;
  state.usageAt = Date.now();
  try {
    const data = force ? await api("/api/usage/refresh", { method: "POST", body: {} }) : await api("/api/usage");
    state.usage = data;
    renderUsage(data);
    // Follow a refresh the server is running, without polling forever.
    if (data?.refreshing && (state.usageFollow = (state.usageFollow || 0) + 1) <= 15)
      setTimeout(() => loadUsage(false), 4000);
    else if (!data?.refreshing) state.usageFollow = 0;
  } catch (err) {
    if (err.status === 404) { state.usageUnsupported = true; renderUsage(null); }
  } finally {
    state.usageBusy = false;
  }
}
// The board machines' hardware (설정 `hardware`): a chip with how many answer and a sheet
// with each one's CPU, memory, disk, battery and uptime. Read every 15 seconds while the
// sheet is open, the chip's summary every 5 minutes otherwise.
const HARDWARE_OPEN_MS = 15000;
const HARDWARE_CLOSED_MS = 300000;
function hardwareTone(percent) {
  return !Number.isFinite(percent) ? "muted" : percent >= 90 ? "red" : percent >= 75 ? "orange" : "green";
}
function hardwareBytes(value) {
  if (!Number.isFinite(value)) return "—";
  const gb = value / 1024 ** 3;
  return gb >= 1000 ? `${(gb / 1024).toFixed(1)}TB` : gb >= 10 ? `${Math.round(gb)}GB` : `${gb.toFixed(1)}GB`;
}
function hardwareUptime(seconds) {
  if (!Number.isFinite(seconds)) return "";
  const days = Math.floor(seconds / 86400), hours = Math.floor((seconds % 86400) / 3600);
  return days ? `${days}일 ${hours}시간` : hours ? `${hours}시간 ${Math.floor((seconds % 3600) / 60)}분` : `${Math.floor(seconds / 60)}분`;
}
function hardwareLine(label, percent, value) {
  const line = el("div", "usage-window");
  const bar = el("div", "usage-bar");
  const fill = el("span", `usage-fill ${hardwareTone(percent)}`);
  if (fill.style) fill.style.width = `${Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) : 0}%`;
  bar.append(fill);
  line.append(el("span", "usage-window-label", label), bar, el("span", "usage-window-value", value), el("span", "usage-window-reset", ""));
  return line;
}
function hardwareObserved(field, prefix = "") {
  const value = field?.value;
  return el("span", value ? null : "usage-note", prefix + (value || field?.error || "확인 전"));
}
function openHardwareEditor(row, trigger, host, policy, agent) {
  if (state.hardwareEdit?.saving) return;
  state.hardwareEdit?.dismiss();
  const form = el("form", "hardware-agent-form");
  const selectField = (label, choices, current) => {
    const field = el("label", null, label);
    const select = el("select");
    select.required = true;
    const placeholder = el("option", null, choices.includes(current) ? "선택해 주세요" : current || "선택해 주세요");
    placeholder.value = "";
    placeholder.disabled = true;
    select.append(placeholder, ...choices.map((value) => {
      const option = el("option", null, value);
      option.value = value;
      return option;
    }));
    select.value = choices.includes(current) ? current : "";
    field.append(select);
    form.append(field);
    return select;
  };
  const model = selectField("모델", policy.choices.models, agent.model);
  const effort = selectField("추론", policy.choices.efforts, agent.effort);
  const actions = el("div", "hardware-agent-actions");
  const message = el("p", "usage-note");
  message.setAttribute("role", "status");
  const edit = { saving: false, dismiss() {
    state.hardwareEdit = null;
    row.removeChild(form);
    trigger.hidden = false;
  } };
  const cancel = button("취소", "usage-refresh", () => {
    edit.dismiss();
    trigger.focus();
    renderHardware(state.hardware);
  });
  const save = button("저장", "usage-refresh hardware-agent-save");
  save.type = "submit";
  actions.append(cancel, save);
  form.append(actions, message);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (edit.saving || !policy.choices.models.includes(model.value) || !policy.choices.efforts.includes(effort.value)) return;
    edit.saving = true;
    const controls = [model, effort, save, cancel];
    for (const control of controls) control.disabled = true;
    message.textContent = "저장 중…";
    let notice;
    try {
      const result = await api("/api/hardware/agent-policy", { method: "POST",
        body: { host, revision: policy.revision, agentId: agent.id, model: model.value, effort: effort.value } });
      if (!result.agentPolicy?.revision) throw new Error("저장 결과를 확인하지 못했어요.");
      await state.hardwareBusy;
      if (state.hardwareEdit !== edit) return;
      const data = state.hardware;
      state.hardware = { ...data, hosts: data.hosts.map((item) =>
        item.name === host ? { ...item, agentPolicy: result.agentPolicy } : item) };
      notice = "다음 대화부터 적용돼요";
    } catch (err) {
      if (state.hardwareEdit !== edit) return;
      if (err.status !== 409) {
        message.textContent = err.status === 504 ? "저장 시간이 초과됐어요. 새로고침해 주세요." : "저장하지 못했어요. 다시 시도해 주세요.";
        edit.saving = false;
        for (const control of controls) control.disabled = false;
        if ($("hardware-dialog")?.open) save.focus();
        return;
      }
      await state.hardwareBusy;
      if (state.hardwareEdit !== edit) return;
      window.SessionholicWorkspace?.mutated();
      const fresh = await loadHardware();
      if (state.hardwareEdit !== edit) return;
      notice = fresh ? "다른 곳에서 바뀌어 새로 불러왔어요" : "다른 곳에서 바뀌었어요. 새로고침해 주세요.";
    }
    edit.dismiss();
    state.hardwareNotice = { host, text: notice };
    if ($("hardware-dialog")?.open) trigger.focus();
    renderHardware(state.hardware);
  });
  state.hardwareEdit = edit;
  trigger.hidden = true;
  row.append(form);
  model.focus();
}
function hardwareAgent(agent, hostName, policy) {
  const row = el("div", "hardware-agent");
  const head = el("div", "usage-row-head hardware-agent-head");
  head.append(el("strong", null, agent.label));
  if (agent.usingFallback) head.append(el("span", "hardware-agent-status fallback", "대체 모델 사용 중"));
  else if (agent.mismatch) head.append(el("span", "hardware-agent-status mismatch", "다름"));
  row.append(head);

  const settings = el("dl", "hardware-agent-values");
  const configured = el("dd", null, agent.effort ? `${agent.model} · 추론 ${agent.effort}` : agent.model);
  const observed = el("dd");
  observed.append(hardwareObserved(agent.observed?.model));
  if (agent.observed?.effort) observed.append(" · ", hardwareObserved(agent.observed.effort, "추론 "));
  const stamp = agent.observedAt;
  const hasStamp = Number.isFinite(stamp) && stamp > 0;
  if (hasStamp) {
    const time = el("time", "usage-note hardware-agent-time", ago(stamp));
    time.dataset.observedAt = String(stamp);
    time.dateTime = new Date(stamp * 1000).toISOString();
    time.title = clock(stamp);
    observed.append(" · ", time);
  }
  const stampError = agent.observed?.at?.error;
  if (stampError || (!hasStamp && agent.observed?.model?.value))
    observed.append(" · ", el("span", "usage-note", stampError ? `시각 기록 ${stampError}` : "시각 확인 전"));
  settings.append(el("dt", "usage-note", "설정"), configured, el("dt", "usage-note", "최근 사용"), observed);
  row.append(settings);
  if (agent.surfaces?.length) row.append(el("p", "usage-note", `사용처 ${agent.surfaces.join(" · ")}`));
  if (agent.id && policy.revision && policy.choices?.models?.length && policy.choices?.efforts?.length) {
    const trigger = button("바꾸기", "usage-refresh hardware-agent-edit", () => openHardwareEditor(row, trigger, hostName, policy, agent));
    trigger.dataset.hostName = hostName;
    trigger.dataset.agentId = agent.id;
    trigger.setAttribute("aria-label", `${agent.label} 모델과 추론 바꾸기`);
    head.append(trigger);
  }
  return row;
}
function hardwareAgents(policy, hostName, open) {
  if (policy.error) return el("p", "usage-note hardware-agents hardware-agents-message", `에이전트 정책 · ${policy.error}`);
  const agents = policy.agents || [], problems = policy.problems || [];
  if (!agents.length && !problems.length)
    return el("p", "usage-note hardware-agents hardware-agents-message", "등록된 에이전트 없음");

  const details = el("details", "hardware-agents");
  details.dataset.hostName = hostName;
  details.open = open;
  const summary = el("summary", "hardware-agents-summary");
  const fallback = agents.filter((agent) => agent.usingFallback).length;
  const mismatch = agents.filter((agent) => agent.mismatch && !agent.usingFallback).length;
  summary.append(el("strong", null, `에이전트 ${agents.length}개`));
  if (mismatch) summary.append(el("span", "hardware-agent-status mismatch", `다름 ${mismatch}`));
  if (fallback) summary.append(el("span", "hardware-agent-status fallback", `대체 ${fallback}`));
  if (problems.length) summary.append(el("span", "usage-note", `정책 알림 ${problems.length}`));
  details.append(summary, ...agents.map((agent) => hardwareAgent(agent, hostName, policy)));
  if (problems.length) {
    const list = el("ul", "usage-note hardware-agent-problems");
    list.append(...problems.map((problem) => el("li", null, problem)));
    details.append(list);
  }
  return details;
}
function renderHardware(data) {
  const box = $("hardware");
  // Keep the open select and its original revision while background reads come in.
  if (!box || state.hardwareEdit) return;
  const hosts = data?.available && Array.isArray(data.hosts) ? data.hosts.filter((item) => item && typeof item === "object") : [];
  if (!hosts.length) {
    box.hidden = true;
    box.dataset.revision = "";
    if ($("hardware-dialog")?.open) closeSheet("hardware-dialog", "hardware");
    return;
  }
  box.hidden = false;
  const body = $("hardware-body");
  const revision = JSON.stringify([hosts, data.refreshing, state.hardwareNotice]);
  if (box.dataset.revision === revision) {
    for (const time of body.querySelectorAll(".hardware-agent-time"))
      setText(time, ago(Number(time.dataset.observedAt)));
    return;
  }
  const previous = [...body.querySelectorAll("details.hardware-agents")];
  const expanded = new Set(previous.filter((item) => item.open).map((item) => item.dataset.hostName));
  const active = document.activeElement;
  const focused = previous.find((item) => item.children[0] === active)?.dataset.hostName;
  let nextFocus;
  box.dataset.revision = revision;
  const answering = hosts.filter((host) => host.status === "ready" || host.status === "stale").length;
  const hot = hosts.filter((host) => [host.cpu?.percent, host.memory?.percent, host.disk?.percent]
    .some((value) => Number.isFinite(value) && value >= 90)).length;
  const pill = el("span", `usage-pill ${answering < hosts.length || hot ? "red" : "green"}`);
  pill.append(el("span", "usage-short", "기기"), el("strong", null, `${answering}/${hosts.length}`));
  $("hardware-summary").replaceChildren(pill);
  box.setAttribute("aria-label", `기기 상태: ${hosts.length}대 중 ${answering}대 응답${hot ? `, ${hot}대 사용률 높음` : ""}. 기기별로 보기`);
  const sections = hosts.map((host) => {
    const section = el("section", "usage-provider hardware-host");
    const head = el("div", "usage-row-head");
    head.append(el("strong", null, host.label || host.name));
    const status = host.status === "offline" ? "연결 안 됨" : host.status === "stale" ? "이전 값" :
      host.status === "pending" ? (host.refreshing ? "읽는 중" : "확인 전") : host.refreshing ? "갱신 중" : "";
    if (status) head.append(el("span", "usage-credits", status));
    section.append(head);
    if (host.error) section.append(el("p", "usage-note", host.error));
    const cpu = host.cpu || {};
    if (host.cpu) {
      const cores = Number.isFinite(cpu.cores) ? `${cpu.cores}코어` : "";
      const load = Array.isArray(cpu.load) ? `부하 ${cpu.load[0]}` : "";
      section.append(hardwareLine("CPU", cpu.percent, Number.isFinite(cpu.percent) ? `${cpu.percent}%` : load || "측정 중"));
      const detail = [cpu.model, cores, Number.isFinite(cpu.percent) ? load : ""].filter(Boolean).join(" · ");
      if (detail) section.append(el("p", "usage-note", detail));
    }
    if (host.memory) section.append(hardwareLine("메모리", host.memory.percent,
      `${hardwareBytes(host.memory.used)} / ${hardwareBytes(host.memory.total)}`));
    if (host.disk) section.append(hardwareLine("디스크", host.disk.percent, `여유 ${hardwareBytes(host.disk.free)}`));
    const facts = [];
    if (host.battery) facts.push(`배터리 ${host.battery.percent}%${host.battery.charging ? " · 충전 중" : host.battery.power === "ac" ? " · 전원 연결" : ""}`);
    if (Number.isFinite(host.uptimeSeconds)) facts.push(`가동 ${hardwareUptime(host.uptimeSeconds)}`);
    if (Number.isFinite(host.fetchedAt)) facts.push(`${clock(host.fetchedAt)} 확인`);
    if (facts.length) section.append(el("p", "usage-note", facts.join(" · ")));
    if (host.agentPolicy) {
      const agents = hardwareAgents(host.agentPolicy, host.name, expanded.has(host.name));
      section.append(agents);
      if (focused && agents.dataset.hostName === focused) nextFocus = agents.children[0];
      if (hasClass(active, "hardware-agent-edit") && active.dataset.hostName === host.name) {
        nextFocus = [...agents.querySelectorAll(".hardware-agent-edit")]
          .find((item) => item.dataset.agentId === active.dataset.agentId) || agents.children[0];
      }
    }
    if (state.hardwareNotice?.host === host.name) {
      const notice = el("p", "usage-note hardware-agent-notice", state.hardwareNotice.text);
      notice.setAttribute("role", "status");
      section.append(notice);
    }
    return section;
  });
  const foot = el("div", "usage-foot");
  foot.append(el("span", null, "CPU는 두 번 읽은 사이의 사용률입니다. 맥은 부하(1분 평균)도 함께 보여 줍니다."));
  const refresh = button(data.refreshing ? "읽는 중…" : "새로고침", "usage-refresh", () => loadHardware(true));
  refresh.disabled = !!data.refreshing;
  foot.append(refresh);
  body.replaceChildren(...sections, foot);
  nextFocus?.focus({ preventScroll: true });
}
function openHardware() {
  if ($("hardware")?.hidden) return;
  sheet("hardware-dialog").open();
  loadHardware();
  clearInterval(state.hardwareTimer);
  state.hardwareTimer = setInterval(() => {
    if (!$("hardware-dialog")?.open) { clearInterval(state.hardwareTimer); state.hardwareTimer = null; return; }
    loadHardware();
  }, HARDWARE_OPEN_MS);
}
async function loadHardware(force = false) {
  if (state.hardwareUnsupported || !state.authenticated || networkOffline() || document.hidden) return;
  if (state.hardwareBusy) return state.hardwareBusy;
  state.hardwareAt = Date.now();
  const read = async () => {
    try {
      const data = force ? await api("/api/hardware/refresh", { method: "POST", body: {} }) : await api("/api/hardware");
      state.hardware = data;
      renderHardware(data);
      renderHosts(state.snapshot?.serverTime || Date.now() / 1000);
      // Follow the reads the board is making, a few times.
      if (data?.refreshing && (state.hardwareFollow = (state.hardwareFollow || 0) + 1) <= 10)
        setTimeout(() => loadHardware(false), 3000);
      else if (!data?.refreshing) state.hardwareFollow = 0;
      return data;
    } catch (err) {
      if (err.status === 404) { state.hardwareUnsupported = true; renderHardware(null); }
    }
  };
  const pending = state.hardwareBusy = read();
  try {
    return await pending;
  } finally {
    if (state.hardwareBusy === pending) state.hardwareBusy = null;
  }
}
const BASE_TITLE = INSTANCE.title;
function renderAttention(sessions) {
  // The tab title and app icon say when work waits for an answer while this view is elsewhere.
  const waiting = sessions.filter((s) => !botRequestForNative(sourceOf(s)) && groupOf(s) === "needs_input").length;
  const title = waiting ? `(${waiting}) 내 입력 대기 · ${INSTANCE.shortName}` : BASE_TITLE;
  if (document.title !== title) document.title = title;
  try {
    if (waiting) navigator.setAppBadge?.(waiting)?.catch?.(() => {});
    else navigator.clearAppBadge?.()?.catch?.(() => {});
  } catch {
    /* badges are optional */
  }
}
// Status chips: one per list group ("내 입력 대기 N", "작업 중 N", "최근 응답·완료 N",
// "이전 N") filters the list to that group; tapping the active chip again
// shows everything. The buttons are kept and only relabelled, so keyboard
// focus stays on a chip while counts change.
const PHASE_EMPTY = {
  needs_input: "답이 필요한 세션이 없습니다.",
  working: "작업 중인 세션이 없습니다.",
  finished: "최근 끝난 세션이 없습니다.",
  rest: "이전 세션이 없습니다.",
};
function togglePhaseFilter(key) {
  state.phaseFilter = state.phaseFilter === key ? "" : key;
  haptic("select");
  render();
}
function renderCounts(sessions) {
  const box = $("counts");
  const counts = GROUPS.map((group) => sessions.filter((s) => groupOf(s) === group.key).length);
  const revision = `${counts.join(",")}|${state.phaseFilter}`;
  if (box.dataset.revision === revision) return;
  box.dataset.revision = revision;
  box.chips ||= new Map();
  const chips = GROUPS.map((group, index) => {
    let chip = box.chips.get(group.key);
    if (!chip) {
      chip = button("", "count", () => togglePhaseFilter(group.key));
      chip.dataset.phase = group.key;
      chip.chipLabel = el("span", "count-label");
      chip.append(el("span", "dot"), chip.chipLabel);
      box.chips.set(group.key, chip);
    }
    const n = counts[index];
    const active = state.phaseFilter === group.key;
    chip.className = `count ${group.tone}${n ? "" : " zero"}${active ? " is-active" : ""}`;
    chip.chipLabel.textContent = `${group.label} ${n}`;
    chip.setAttribute("aria-pressed", String(active));
    chip.setAttribute("aria-label", `${group.label} ${n}개${active ? ", 이것만 보는 중" : ""}`);
    return chip;
  });
  placeChildren(box, chips);
}
// The filter sheet's selects; the button that opens it shows how many apply.
const INITIATOR_LABELS = { human: "직접 시작", agent: "에이전트·프로그램 시작", unknown: "출처 미확인" };
// Codex sessions opened by hand: an interactive source (its terminal UI, an app's or IDE's
// connection) or, with none recorded, its terminal UI or a board launch as originator.
const DIRECT_ORIGINATORS = new Set(["codex-tui", "session-board"]);
const DIRECT_CODEX_SOURCES = new Set(["cli", "vscode"]);
// Folders bots work in (a Slack bot's workspace, Hermes' home): their sessions are the bot's.
const BOT_FOLDERS = [[/[\\/]workspaces[\\/]slack(?:[\\/]|$)/i, "Slack"], [/[\\/]\.hermes(?:[\\/]|$)/i, "헤르메스"]];
function botFolderOf(s) {
  const cwd = String(s?.cwd || "");
  return BOT_FOLDERS.find(([folder]) => folder.test(cwd))?.[1] || null;
}
// Who opened a session, from what the board sees of it: "bot" (a bot request's, or a bot's own),
// "agent" (a subagent, or a program's run such as codex exec), "human" (opened by hand in a
// terminal: Codex's terminal UI or a board launch, Claude's recorded cli entrypoint)
// or "unknown". 일반 세션 lists only "human"; 에이전트 세션 the agents', programs' and unknown.
function originOf(s) {
  if (!s) return "unknown";
  if (botNameOf(s)) return "bot";
  if (s.initiator === "agent" || s.parentSessionId || s.agentRole) return "agent";
  if (s.agent === "claude" && (s.entrypoint === "sdk-cli" || s.executionMode === "one-shot")) return "agent";
  if (s.initiator === "human" && s.initiatorEvidence !== "terminal-link") return "human";
  if (s.agent === "codex") {
    // How Codex recorded the run decides: its terminal UI or an app's or IDE's connection is
    // opened by hand, exec is a program's run. The originator names the client that last
    // attached (the board's own reader, say), so it decides only with no source recorded.
    if (DIRECT_CODEX_SOURCES.has(s.source)) return "human";
    if (s.source === "exec") return "agent";
    if (s.originator) return DIRECT_ORIGINATORS.has(s.originator) ? "human" : "agent";
    return "unknown";
  }
  if (s.agent === "claude" && s.entrypoint === "cli") return "human";
  return "unknown";
}
// 시작 주체's own values (a bot is picked by its name instead).
function initiatorOf(s) {
  const origin = originOf(s);
  return origin === "bot" ? "unknown" : origin;
}
function initiatorLabel(s) {
  const bot = botNameOf(s);
  if (bot) return `${bot} 시작`;
  if (s?.openedBy) return `${s.openedBy} 시작`;
  return INITIATOR_LABELS[initiatorOf(s)] + (s?.initiatorName ? ` · ${s.initiatorName}` : "");
}
// The bot that opened a session: a bot request's source by its name ("Name · Slack" is Name)
// or Codex's originator (헤르메스). 시작 주체 can pick one (value BOT_FILTER_PREFIX + name).
const BOT_FILTER_PREFIX = "bot:";
const ORIGINATOR_BOTS = { hermes: "헤르메스" };
function botNameOf(s) {
  const request = s && state.botRequests?.requests ? botRequestForNative(sourceOf(s)) : null;
  if (request) {
    const source = (state.botRequests.sources || []).find((item) => item.id === request.sourceId);
    return String(source?.label || request.botName || "").split(" · ")[0].trim() || null;
  }
  return ORIGINATOR_BOTS[s?.originator] || (s?.botOrigin === "slack" ? "Slack" : null) || botFolderOf(s) || null;
}
function botFilter() {
  const value = state.filters?.initiator || "";
  return value.startsWith(BOT_FILTER_PREFIX) ? value.slice(BOT_FILTER_PREFIX.length) : "";
}
const ONE_SHOT_NO_INPUT = "일회성 실행에는 후속 메시지를 보낼 수 없습니다. 결과는 요청한 에이전트에서 확인해 주세요.";
const ONE_SHOT_HISTORY = "대화 기록을 저장하지 않는 일회성 실행입니다. 실행 상태를 확인하고 결과는 요청한 에이전트에서 확인해 주세요.";
function sessionOneShot(s) { return s?.executionMode === "one-shot"; }
const BOT_CACHE_MS = 120000;
const BOT_STATUS = { pending: "대기", queued: "대기", waiting: "대기", running: "진행 중", working: "진행 중", completed: "완료", done: "완료", failed: "실패", cancelled: "취소", canceled: "취소", stopped: "중단", closed: "종료", active: "진행 중", needs_input: "답변 필요", error: "실패" };
function emptyBotRequests() { return { requests: [], sources: [], loaded: false, busy: false, error: "", readAt: 0, fetchedAt: null, promise: null }; }
function botTimestamp(value) { return typeof value === "number" ? value * 1000 : Date.parse(value) || 0; }
function botRequestKey(request) { return JSON.stringify([request.sourceId, request.id]); }
// One card per conversation: the requests a bot keeps under one conversation key (a direct
// message, a thread) are one card and one view; a request without a key is its own.
function botGroupKey(request) {
  return request.conversationKey ? JSON.stringify([request.sourceId, "conversation", request.conversationKey]) : botRequestKey(request);
}
function botGroups(requests) {
  const groups = new Map();
  for (const request of requests) {
    const key = botGroupKey(request);
    if (!groups.has(key)) groups.set(key, { key, requests: [] });
    groups.get(key).requests.push(request);
  }
  for (const group of groups.values()) {
    group.requests.sort((a, b) => botTimestamp(b.updatedAt) - botTimestamp(a.updatedAt));
    group.latest = group.requests[0];
  }
  return [...groups.values()].sort((a, b) => botTimestamp(b.latest.updatedAt) - botTimestamp(a.latest.updatedAt));
}
function shownBotGroups() { return botGroups(state.botRequests.requests).filter((group) => group.requests.some(botRequestMatches)); }
function botGroupFor(key) { return key ? botGroups(state.botRequests.requests).find((group) => group.key === key) || null : null; }
// A conversation that is one listed Codex session and nothing else opens as that session.
function botGroupSession(group) {
  if (group.requests.some((request) => request.conversationRef)) return null;
  const linked = group.requests.filter((request) => request.nativeRef);
  const sessions = new Set(linked.map((request) => JSON.stringify([request.host, request.nativeRef.agent, request.nativeRef.id, request.nativeRef.home])));
  return sessions.size === 1 ? sessionForBotRequest(linked[0]) : null;
}
function botLabel(value) { return typeof value === "string" && value.trim() && !["unknown", "unconfirmed"].includes(value.trim().toLowerCase()) ? value.trim() : "미확인"; }
function botRequestStale(request) { return !!(request.stale || state.botRequests.error || state.botRequests.sources.some((source) => source.id === request.sourceId && source.stale)); }
// Listed requests by the session they ran in, built once per list: a list draw looks one up for
// every card (its category, origin and filters), which a scan of every request made slow.
const botNativeIndex = { requests: null, sessions: new Map() };
function botNativeCandidates(host, agent, id) {
  const requests = state.botRequests.requests;
  if (botNativeIndex.requests !== requests) {
    botNativeIndex.requests = requests;
    botNativeIndex.sessions = new Map();
    for (const request of requests) {
      if (!request.nativeRef) continue;
      const key = JSON.stringify([request.host, request.nativeRef.agent, request.nativeRef.id]);
      if (!botNativeIndex.sessions.has(key)) botNativeIndex.sessions.set(key, []);
      botNativeIndex.sessions.get(key).push(request);
    }
  }
  return botNativeIndex.sessions.get(JSON.stringify([host, agent, id])) || [];
}
function botRequestForNative(source) {
  // The first listed one, its home compared as before (exactly).
  return botNativeCandidates(source.host, source.agent, source.id).find((request) => request.nativeRef.home === source.home);
}
function botRequestMatches(request) {
  const query = state.search.trim().toLocaleLowerCase();
  return !query || [request.title, request.botName, request.host, request.channelLabel, request.requesterLabel,
    request.authorityLabel, request.scopeLabel, BOT_STATUS[request.status]].some((value) => String(value || "").toLocaleLowerCase().includes(query));
}
function botSnapshot(data) {
  if (!data || !Array.isArray(data.requests) || !Array.isArray(data.sources) ||
      data.requests.some((request) => !request || typeof request.id !== "string" || !request.id || typeof request.sourceId !== "string" || !request.sourceId) ||
      data.sources.some((source) => !source || typeof source.id !== "string"))
    throw new Error("봇 요청 목록 형식을 확인하지 못했습니다. 잠시 후 다시 확인해 주세요.");
  const unique = new Map();
  for (const request of data.requests) unique.set(botRequestKey(request), request);
  return { requests: [...unique.values()], sources: data.sources, fetchedAt: data.fetchedAt };
}
async function loadBotRequests({ refresh = false, background = false } = {}) {
  if (!state.authenticated) return;
  const cache = state.botRequests;
  if (cache.promise) return cache.promise;
  if (!refresh && cache.loaded && Date.now() - cache.readAt < BOT_CACHE_MS) return;
  if (networkOffline()) { cache.error = "오프라인입니다. 연결 후 봇 요청을 다시 확인해 주세요."; render(); return; }
  const authEpoch = state.authEpoch;
  cache.busy = true; cache.error = "";
  cache.promise = (async () => {
    try {
      // Automatic reads share the cache and in-flight request. Only an explicit
      // refresh bypasses the source TTL; background reads never change the open view.
      const data = refresh
        ? await api("/api/bot-requests/refresh", { method: "POST", body: {}, authEpoch, csrfRetry: false })
        : await api("/api/bot-requests", { authEpoch });
      assertAuthEpoch(authEpoch);
      if (state.botRequests !== cache) return;
      Object.assign(cache, botSnapshot(data), { loaded: true, readAt: Date.now() });
      const selected = selectedSession();
      const moved = selected && botRequestForNative(sourceOf(selected));
      if (moved && !background) selectBotRequest(botGroupKey(moved));
    } catch (err) {
      if (authEpoch === state.authEpoch && state.botRequests === cache && !err.staleAuth && !err.unauthorized)
        cache.error = err.message || "봇 요청을 확인하지 못했습니다. 다시 확인해 주세요.";
    } finally {
      if (authEpoch === state.authEpoch && state.botRequests === cache) {
        cache.busy = false; cache.promise = null; render();
      }
    }
  })();
  render();
  return cache.promise;
}
// Sessions bots opened with no request of theirs listed (a Slack bot's, Hermes'): 봇 요청 lists
// them under the requests, most recent first.
function botOwnSessions(sessions, now) {
  return sessions.filter((s) => sessionCategoryOf(s) === "bot" && !botRequestForNative(sourceOf(s)) &&
    matches(s, now, { category: false, initiator: false, phase: false })).sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
}
function renderBotRequests() {
  const cache = state.botRequests, box = $("groups");
  const shown = shownBotGroups();
  const tools = el("div", "bot-list-tools");
  // One card per conversation (a DM's requests together), so both counts are said.
  const note = el("p", "muted", cache.busy ? "봇 요청을 확인하고 있습니다…" : cache.loaded
    ? `최근 요청 ${cache.requests.length}개 · 대화 ${botGroups(cache.requests).length}개 · 자동 갱신` : "봇 요청을 확인해 주세요.");
  const refresh = button(cache.busy ? "확인 중…" : "새로고침", "secondary", () => loadBotRequests({ refresh: true }));
  refresh.id = "bot-requests-refresh"; refresh.disabled = cache.busy || networkOffline();
  tools.append(note, refresh);
  const nodes = [tools];
  if (cache.error) { const error = el("p", "bot-source-notice", cache.error + (cache.loaded ? " 마지막으로 확인한 요청을 표시합니다." : "")); error.setAttribute("role", "status"); nodes.push(error); }
  for (const source of cache.sources.filter((source) => source.ok !== true)) {
    const error = typeof source.error === "string" ? source.error : source.error?.message;
    const notice = el("div", "bot-source-notice");
    notice.append(el("div", "", `${botLabel(source.label)} · ${error || "요청 목록을 확인하지 못했습니다. 연결 상태를 확인해 주세요."}`));
    if (source.stale) notice.append(el("div", "", "마지막으로 확인한 요청을 표시합니다."));
    nodes.push(notice);
  }
  if (cache.busy && !cache.loaded) nodes.push(skeletonList("봇 요청을 확인하고 있습니다…"));
  for (const group of shown) {
    const { key, latest: request } = group;
    const card = button("", "bot-request-card", () => selectBotRequest(key)); card.dataset.botRequestKey = key;
    card.setAttribute("aria-pressed", String(state.selectedBotRequest === key));
    const meta = el("span", "bot-request-top"); meta.append(el("strong", "bot-name", botLabel(request.botName)), el("span", "bot-status", BOT_STATUS[request.status] || "상태 미확인"));
    if (group.requests.length > 1) meta.append(el("span", "bot-request-count", `요청 ${group.requests.length}개`));
    if (group.requests.some(botRequestStale)) meta.append(el("span", "bot-stale-tag", "이전 정보"));
    card.append(meta, el("span", "bot-request-title", botLabel(request.title)),
      el("span", "bot-request-context", `요청자 ${botLabel(request.requesterLabel)} · 채널 ${botLabel(request.channelLabel)}`),
      el("span", "bot-request-boundary", `권한 ${botLabel(request.authorityLabel)}`),
      el("span", "bot-request-boundary", `범위 ${botLabel(request.scopeLabel)}`));
    nodes.push(card);
  }
  const now = state.snapshot?.serverTime || Date.now() / 1000;
  const own = botOwnSessions(allSessions(), now);
  if (own.length) {
    const section = el("section", "group bot-own-sessions");
    const head = el("h2", "group-head gray", "봇이 연 세션");
    const count = el("span", "group-count", String(own.length));
    head.append(count);
    const folders = cardFolderHints(own);
    const rows = own.map((session) => {
      const row = card(session);
      updateCard(row.card, session, now, folders.get(session.key));
      return row;
    });
    section.append(head, ...rows);
    nodes.push(section);
  }
  if (!shown.length && !own.length && !cache.busy) nodes.push(emptyState("none", state.search ? "검색에 맞는 봇 요청이 없습니다." : cache.error || cache.sources.some((source) => !source.ok) ? "봇 요청을 확인하지 못했습니다." : "표시할 봇 요청이 없습니다.", "봇에서 접수한 요청과 권한·사용 범위를 이곳에서 확인합니다."));
  box.replaceChildren(...nodes); box.setAttribute("aria-busy", String(cache.busy));
  $("session-count").textContent = cache.loaded ? `${shown.length + own.length}개` : own.length ? `${own.length}개` : "-";
  // A conversation open here (a request's session or a bot's own) draws itself (render).
  if (allSessions().some((session) => session.key === state.selected)) return;
  const selected = botGroupFor(state.selectedBotRequest);
  if (state.selectedBotRequest && !selected) {
    state.selectedBotRequest = null; $("detail").replaceChildren(); setDetailShown(false); navigateView("list", true);
  } else if (selected) drawBotRequest(selected);
  else if (!$("detail").children.length) $("detail").append(emptyState("none", "봇 요청을 선택하세요.", "요청자와 채널, 권한과 사용 범위를 확인할 수 있습니다."));
}
function selectBotRequest(key) {
  if (!state.authenticated || state.launchBusy) return;
  if (state.docked) undock();
  const group = botGroupFor(key); if (!group) return;
  // Its one session listed: its conversation, to follow (watch only), with the request's details.
  const native = botGroupSession(group);
  if (native) {
    select(native.key);
    return;
  }
  rememberConversationView(); stopChatPolling();
  state.selected = null; state.detailFor = null; state.detailRevision = null; state.detailRun += 1;
  state.selectedBotRequest = key;
  window.SessionholicGoals?.openTab?.("sessions");
  setSessionCategory("bot", { renderView: false, clearSelection: false });
  $("detail").replaceChildren();
  render();
  const entering = phoneLayout() && !state.detailShown;
  if (entering) navigateView("detail");
  setDetailShown(true, { direction: entering ? "push" : null, focus: phoneLayout() });
}
// Under a bot's conversation, in place of the composer: who runs it, and where to answer.
function botWatchNotice(s) {
  const request = botRequestForNative(sourceOf(s));
  const box = el("div", "bot-watch");
  box.id = "bot-watch";
  box.append(el("p", "bot-watch-title", [botNameOf(s), "봇이 진행하는 세션 · 보기 전용"].filter(Boolean).join(" · ")));
  if (request)
    box.append(el("p", "bot-watch-meta", [`요청자 ${botLabel(request.requesterLabel)}`, `채널 ${botLabel(request.channelLabel)}`,
      `권한 ${botLabel(request.authorityLabel)}`, `상태 ${BOT_STATUS[request.status] || "상태 미확인"}`].join(" · ")));
  box.append(el("p", "bot-watch-hint", "대화는 여기서 계속 새로 고쳐집니다. 입력과 실행 관리는 원래 봇에서 해 주세요."));
  return box;
}
function drawBotRequest(group) {
  const pane = $("detail"), request = group.latest;
  const stale = group.requests.some(botRequestStale);
  const revision = JSON.stringify([group.requests, stale]);
  if (pane.dataset.botRevision === revision && pane.querySelector?.(".bot-request-detail")) return;
  const oldConversation = pane.querySelector?.(".bot-conversation");
  const oldDetail = pane.querySelector?.(".bot-request-detail");
  const sameConversation = oldConversation?.dataset.conversationKey === group.key;
  const oldTop = sameConversation ? oldDetail?.scrollTop || 0 : 0;
  const wasAtEnd = sameConversation && oldDetail && oldDetail.scrollHeight - oldTop - oldDetail.clientHeight < 80;
  pane.replaceChildren(); pane.dataset.key = ""; pane.dataset.botRevision = revision;
  pane.classList.remove("is-reading", "is-typing"); state.chromeVisible = true;
  const head = el("div", "detail-head bot-detail-head");
  const back = button("←", "back", backToList); back.setAttribute("aria-label", "봇 요청 목록으로 돌아가기");
  const titles = el("div", "detail-titles"); titles.append(el("h1", "detail-title", botLabel(request.title)), el("p", "detail-project", botLabel(request.botName)));
  head.append(back, titles);
  const detail = el("section", "bot-request-detail"); detail.setAttribute("aria-label", "봇 요청 정보");
  if (stale) detail.append(el("p", "bot-source-notice", "이전 정보 · 마지막으로 확인한 요청입니다. 새로고침으로 최신 상태를 확인해 주세요."));
  detail.append(el("p", "bot-request-guidance", "이 요청은 원래 봇에서 이어가세요. 아래 권한과 사용 범위가 적용됩니다."));
  const metadata = el("dl", "bot-request-metadata");
  for (const [label, value] of [["봇", request.botName], ["요청자", request.requesterLabel], ["채널", request.channelLabel], ["권한", request.authorityLabel], ["사용 범위", request.scopeLabel], ["기기", request.host ? hostLabel(request.host) : null], ["상태", BOT_STATUS[request.status]],
    ...(group.requests.length > 1 ? [["이 대화의 요청", `${group.requests.length}개`]] : [])]) {
    const row = el("div"); row.append(el("dt", "", label), el("dd", "", botLabel(value))); metadata.append(row);
  }
  detail.append(metadata);
  if (group.requests.some((row) => row.nativeRef)) detail.append(el("p", "bot-native-note", "연결된 세션 기록이 있습니다. 입력과 실행 관리는 원래 봇에서 진행해 주세요."));
  // Its conversation below the details, watch-only (no composer, no session control).
  const readable = botConversationReadable(group);
  if (readable) {
    const conversation = el("section", "bot-conversation"); conversation.id = "bot-conversation";
    conversation.setAttribute("aria-label", "봇 대화 기록");
    conversation.dataset.conversationKey = group.key;
    if (sameConversation) {
      conversation.conversationShown = oldConversation.conversationShown;
      conversation.pendingScroll = { top: oldTop, atEnd: wasAtEnd };
    }
    detail.append(conversation);
  }
  pane.append(head, detail);
  if (readable) loadBotConversation(group);
}
// A conversation whose bot kept it (Hermes sessions, or Codex ones not listed here, one part
// per session in time order): read on opening, once a minute at most unless one of its
// requests changed or it is asked again. The server gathers the requests from the newest one.
const BOT_CONVERSATION_MS = 60000;
function botConversationReadable(group) { return group.requests.some((request) => request.conversationRef || request.nativeRef); }
async function loadBotConversation(group, { force = false } = {}) {
  if (!state.authenticated || !botConversationReadable(group)) return;
  const { key, latest: request } = group, revision = JSON.stringify(group.requests.map((row) => [row.id, row.updatedAt ?? null]));
  let entry = state.botConversations.get(key);
  if (entry?.promise) return entry.promise;
  if (entry && !force && !entry.error && entry.revision === revision && Date.now() - entry.readAt < BOT_CONVERSATION_MS) {
    renderBotConversation(group); return;
  }
  if (!entry) { entry = { data: null, error: "", readAt: 0, revision, promise: null }; state.botConversations.set(key, entry); trimBotConversations(key); }
  if (networkOffline()) { entry.error = "오프라인입니다. 연결 후 대화를 다시 불러와 주세요."; renderBotConversation(group); return; }
  const authEpoch = state.authEpoch;
  entry.error = "";
  entry.promise = (async () => {
    try {
      const params = new URLSearchParams({ source: request.sourceId, request: request.id });
      const data = await api(`/api/bot-requests/conversation?${params}`, { authEpoch });
      if (!data || !Array.isArray(data.segments) || data.segments.some((segment) => !segment || !Array.isArray(segment.messages)))
        throw new Error("봇 대화 형식을 확인하지 못했습니다. 잠시 후 다시 확인해 주세요.");
      if (state.botConversations.get(key) === entry) Object.assign(entry, { data, readAt: Date.now(), revision });
    } catch (err) {
      if (authEpoch === state.authEpoch && state.botConversations.get(key) === entry && !err.staleAuth && !err.unauthorized)
        entry.error = err.message || "봇 대화를 읽지 못했습니다. 다시 확인해 주세요.";
    } finally {
      if (state.botConversations.get(key) === entry) { entry.promise = null; renderBotConversation(group); }
    }
  })();
  renderBotConversation(group);
  return entry.promise;
}
// The bot conversations read last stay (as many as chats keep); an older one is read again
// when opened. The one opening, the one on screen and one being read always stay.
function trimBotConversations(opening) {
  const conversations = state.botConversations;
  if (conversations.size <= CHAT_MEMORY_KEEP) return;
  const shown = $("bot-conversation")?.dataset?.conversationKey;
  const idle = [...conversations].filter(([key, entry]) => key !== opening && key !== shown && !entry.promise)
    .sort((a, b) => (b[1].readAt || 0) - (a[1].readAt || 0));
  for (const [key] of idle.slice(Math.max(0, CHAT_MEMORY_KEEP - (conversations.size - idle.length)))) conversations.delete(key);
}
function renderBotConversation(group) {
  const { key, latest: request } = group, box = $("bot-conversation");
  if (!box || box.dataset.conversationKey !== key) return;
  const entry = state.botConversations.get(key);
  const pane = box.closest?.(".bot-request-detail");
  const firstRead = !!entry?.data && !box.conversationShown;
  const atEnd = box.pendingScroll?.atEnd ?? (pane && pane.scrollHeight - pane.scrollTop - pane.clientHeight < 80);
  const oldTop = box.pendingScroll?.top ?? (pane?.scrollTop || 0);
  const opened = [...box.querySelectorAll("details.delivered-prompt")]
    .filter((item) => item.open).map((item) => item.textContent);
  const segments = entry?.data?.segments || [];
  const nodes = [el("h2", "bot-conversation-title", "대화 기록")];
  if (entry?.promise && !entry.data) nodes.push(el("p", "bot-conversation-status", "대화를 불러오고 있습니다…"));
  if (entry?.error) {
    const notice = el("div", "bot-source-notice"); notice.setAttribute("role", "status");
    notice.append(el("p", "", entry.data ? `${entry.error} 마지막으로 읽은 대화를 표시합니다.` : entry.error),
      button("대화 다시 불러오기", "secondary", () => loadBotConversation(group, { force: true })));
    nodes.push(notice);
  }
  for (const segment of segments) {
    // Where one session of the conversation ends and the next begins.
    if (segments.length > 1) nodes.push(botConversationBreak(segment));
    if (segment.error) nodes.push(el("p", "bot-source-notice", segment.error));
    if (segment.more) nodes.push(el("p", "conversation-window-notice", "이 대화의 앞부분 일부는 여기에 나오지 않습니다."));
    segment.messages.forEach((message, index) => nodes.push(botMessageRow(message, request,
      { first: index === 0 && !segment.more })));
    if (!segment.error && !segment.messages.length) nodes.push(el("p", "group-empty", "저장된 대화를 찾지 못했습니다."));
  }
  if (entry?.data && !segments.length) nodes.push(el("p", "group-empty", "이 요청에서 읽을 수 있는 대화가 없습니다."));
  box.replaceChildren(...nodes);
  for (const item of box.querySelectorAll("details.delivered-prompt"))
    if (opened.includes(item.textContent)) item.open = true;
  box.setAttribute("aria-busy", String(!!entry?.promise));
  if (entry?.data) {
    box.conversationShown = true;
    box.pendingScroll = null;
    if (pane) {
      const scroll = () => {
        if (box.isConnected === false) return;
        pane.scrollTop = firstRead || atEnd ? pane.scrollHeight : oldTop;
      };
      scroll();
      if (firstRead && typeof requestAnimationFrame === "function") requestAnimationFrame(scroll);
    }
  }
}
function botConversationBreak(segment) {
  const when = botTimestamp(segment.firstAt);
  const label = [segment.kind === "codex" ? "Codex 세션" : "Hermes 세션", when ? clock(when / 1000) : "",
    segment.requests > 1 ? `요청 ${segment.requests}개` : ""].filter(Boolean).join(" · ");
  const line = el("p", "bot-conversation-break", label);
  line.setAttribute("role", "separator");
  return line;
}
// One message, in the same bubbles as a session's conversation; nothing here sends or acts.
function botMessageRow(message, request, { first = false } = {}) {
  const role = message?.role === "user" ? "user" : "assistant";
  const text = typeof message?.text === "string" ? message.text : "";
  // A bot's approval run is one line between the turns, not a person's message.
  if (role === "user" && message.event === "approval") {
    const row = el("article", "msg system bot-event");
    const when = typeof message.ts === "number" && message.ts > 0 ? `${clock(message.ts)} · ` : "";
    row.append(el("div", "bubble", when + text));
    return row;
  }
  const row = el("article", `msg ${role}`);
  const label = el("div", "msg-label");
  label.append(el("strong", null, role === "user" ? "요청자" : botLabel(request.botName)));
  if (typeof message.ts === "number" && message.ts > 0) label.append(el("span", null, clock(message.ts)));
  const bubble = el("div", "bubble");
  if (role === "assistant" && typeof MessageFormat !== "undefined")
    MessageFormat.render(bubble, text, { onCopy: (value) => copyText(value, "코드를 복사했습니다.") });
  // The board read the person's words (the bot's ledger, an envelope it knows): shown as written,
  // whatever their length. Only text it could not tell from the bot's instructions is folded.
  else if (role === "user" && message.words === true) bubble.textContent = text;
  else if (role === "user") renderDeliveredText(bubble, text, message.truncated === true, { first });
  else bubble.textContent = text;
  row.append(label, bubble);
  if (message.truncated === true) {
    const total = Number.isInteger(message.fullLength) ? ` · 전체 ${message.fullLength.toLocaleString()}자` : "";
    row.append(el("p", "msg-truncated", `긴 메시지라 앞부분만 표시합니다${total}.`));
  }
  return row;
}
const SESSION_CATEGORIES = { general: "일반 세션", agent: "에이전트 세션", bot: "봇 요청" };
// 사용자를 대신해 세션을 연 프로그램은 제 이름을 남긴다(행의 openedBy, POST /api/session-opener).
// 그런 세션은 일반 세션에서 빠져 그 이름의 탭에 따로 모인다. 그런 세션이 없으면 탭도 없다.
const OPENER_CATEGORY = "opener", OPENER_MIXED = "대신 연 세션";
const openerLabels = new WeakMap();
function openerLabel(snapshot = state.snapshot) {
  if (!snapshot || typeof snapshot !== "object") return "";
  if (!openerLabels.has(snapshot)) {
    const names = new Set();
    for (const host of snapshot.hosts || [])
      for (const agent of ["codex", "claude"])
        for (const row of host.data?.[agent] || []) if (row.openedBy && row.removedAt == null) names.add(row.openedBy);
    // 목록에서 지운 세션만 남았으면 탭도 없다.
    for (const row of snapshot.recoverySessions || []) if (row.openedBy && row.removedAt == null) names.add(row.openedBy);
    openerLabels.set(snapshot, names.size === 1 ? [...names][0] : names.size ? OPENER_MIXED : "");
  }
  return openerLabels.get(snapshot);
}
// 지금 보이는 탭을 순서대로: [분류, 이름]. 연 프로그램의 탭은 일반 세션 바로 다음이다.
function sessionCategories() {
  const list = Object.entries(SESSION_CATEGORIES), label = openerLabel();
  if (label) list.splice(1, 0, [OPENER_CATEGORY, label]);
  return list;
}
function sessionCategoryOf(session) {
  const origin = originOf(session);
  if (origin === "bot") return "bot";
  if (session?.openedBy) return OPENER_CATEGORY;
  const kept = session?.retained === true && session.retainedForUser === true &&
    Number.isInteger(session.userOpenedAt) && session.userOpenedAt > 0 && state.snapshot?.retainedUserCatalog?.ok === true;
  if (origin === "human" || (origin === "unknown" && kept)) return "general";
  return "agent";
}
// A bot request's own session, once listed: its conversation is what the request shows.
function sessionForBotRequest(request) {
  const ref = request?.nativeRef;
  return ref ? allSessions().find((s) => s.host === request.host && s.agent === ref.agent && s.id === ref.id && s.home === ref.home) || null : null;
}
// The split board's sidebar belongs to all panes. Its filter can differ
// from the conversation in the primary pane, which lives in this document.
function sharedSessionSidebar() {
  const workspace = window.SessionholicWorkspace;
  return !workspace?.embedded && !!workspace?.managed?.();
}
function setSessionCategory(category, { renderView = true, clearSelection = true } = {}) {
  if (!sessionCategories().some(([id]) => id === category) || state.launchBusy) return false;
  const changed = state.sessionCategory !== category;
  const selected = selectedSession();
  // With a bot picked, every tab but 봇 요청 lists its sessions: the open one stays open.
  const kept = botFilter() && category !== "bot";
  if (clearSelection && !sharedSessionSidebar() && ((selected && !kept && sessionCategoryOf(selected) !== category) || (state.selectedBotRequest && category !== "bot"))) {
    rememberConversationView(); stopChatPolling();
    state.selected = null; state.selectedBotRequest = null; state.detailFor = null; state.detailRevision = null; state.detailRun += 1;
    $("detail").replaceChildren(); $("detail").dataset.key = ""; setDetailShown(false); navigateView("list", true);
  }
  state.sessionCategory = category;
  if (changed && !state.selected && !state.selectedBotRequest) $("detail").replaceChildren();
  const origin = state.filters.initiator;
  if (category !== "bot" && origin && !botFilter() && (origin === "human" ? "general" : "agent") !== category) state.filters.initiator = "";
  if (renderView) { render(); if (changed) $("task-list-pane").scrollTop = 0; }
  if (category === "bot" && renderView) loadBotRequests();
  return changed;
}
// 분류 탭은 한 줄에 둔다. 넘치면 짧은 이름으로 바꾸고, 다음엔 칸 여백을 줄이고, 그래도 넘치면(큰 글자, 아주 좁은 목록)
// 긴 이름 그대로 두 줄로 쌓는다. 화면낭독 이름(aria-label)은 늘 긴 이름이다.
const SESSION_CATEGORY_SHORT = { "session-category-general": "일반", "session-category-agent": "에이전트" };
function fitSessionCategories() {
  const tabs = $("session-categories");
  if (!tabs?.clientWidth || !tabs.querySelectorAll) return;
  const labels = [...tabs.querySelectorAll('[role="tab"]')].map((tab) => [tab, tab.querySelector("span")]).filter(([, label]) => label);
  const long = () => { for (const [, label] of labels) if (label.dataset.long) { label.textContent = label.dataset.long; delete label.dataset.long; } };
  const fits = () => tabs.scrollWidth <= tabs.clientWidth + 1;
  long(); setClass(tabs, "is-stacked", false); setClass(tabs, "is-tight", false);
  if (fits()) return;
  for (const [tab, label] of labels) {
    const short = tab.dataset.short || SESSION_CATEGORY_SHORT[tab.id];
    if (short && short !== label.textContent) { label.dataset.long = label.textContent; label.textContent = short; }
  }
  if (fits()) return;
  // 탭이 다섯이면 좁은 목록에서 짧은 이름으로도 넘친다: 칸 안쪽 여백을 줄여 한 줄을 지킨다.
  setClass(tabs, "is-tight", true);
  if (fits()) return;
  setClass(tabs, "is-tight", false);
  long(); setClass(tabs, "is-stacked", true);
}
function watchSessionCategories() {
  const tabs = $("session-categories");
  if (!tabs || tabs.fitWatched || typeof ResizeObserver === "undefined") return;
  tabs.fitWatched = true;
  new ResizeObserver(() => fitSessionCategories()).observe(tabs);
}
function renderSessionCategories(sessions, now) {
  const botSessions = botOwnSessions(sessions, now).length;
  const counts = { general: 0, agent: 0,
    bot: state.botRequests.loaded ? shownBotGroups().length + botSessions : botSessions || null };
  const categories = sessionCategories(), opener = categories.find(([id]) => id === OPENER_CATEGORY);
  counts[OPENER_CATEGORY] = 0;
  for (const session of sessions) {
    const category = sessionCategoryOf(session);
    if (category !== "bot" && matches(session, now, { category: false, initiator: category === state.sessionCategory })) counts[category] += 1;
  }
  // A bot picked: its sessions are listed in either session tab whatever their own tab.
  if (botFilter()) counts.general = counts.agent = counts[OPENER_CATEGORY] = sessions.filter((session) => matches(session, now, { category: false })).length;
  const openerTab = $(`session-category-${OPENER_CATEGORY}`);
  if (openerTab) {
    openerTab.hidden = !opener;
    const name = openerTab.querySelector?.("span");
    if (name && opener && (name.dataset.long || name.textContent) !== opener[1]) { name.textContent = opener[1]; delete name.dataset.long; }
  }
  for (const [category, label] of categories) {
    const control = $(`session-category-${category}`); const selected = state.sessionCategory === category;
    control.setAttribute("aria-selected", String(selected)); control.tabIndex = selected ? 0 : -1;
    control.setAttribute("aria-label", counts[category] === null ? `${label}, 아직 확인하지 않음` : `${label} ${counts[category]}개`);
    $(`session-category-${category}-count`).textContent = counts[category] === null ? "-" : String(counts[category]);
  }
  const categoryRevision = JSON.stringify([counts, opener?.[1]]);
  if ($("session-categories").fitRevision !== categoryRevision) { $("session-categories").fitRevision = categoryRevision; watchSessionCategories(); fitSessionCategories(); }
  const groups = $("groups"), labelledBy = `session-category-${state.sessionCategory}`;
  if (groups.getAttribute?.("aria-labelledby") !== labelledBy) groups.setAttribute("aria-labelledby", labelledBy);
  $("session-category-note").hidden = state.sessionCategory !== "agent" || !!state.filters.initiator || !!botFilter();
  const others = categories.filter(([category]) => category !== state.sessionCategory && counts[category] > 0);
  const other = others[0]?.[0];
  $("session-category-search").hidden = !state.search.trim() || !other;
  $("session-category-search-action").textContent = other ? `${others[0][1]}에 검색 결과 ${counts[other]}개 · 보기` : "";
  $("session-category-search-action").dataset.category = other || "general";
}
function sessionCategoryKeydown(event) {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const categories = sessionCategories().map(([id]) => id), index = categories.indexOf(state.sessionCategory);
  const category = event.key === "Home" ? categories[0] : event.key === "End" ? categories.at(-1) : categories[(index + (event.key === "ArrowRight" ? 1 : -1) + categories.length) % categories.length];
  setSessionCategory(category); $(`session-category-${category}`).focus();
}
function prepareSessionListFor(session) {
  // A picked bot lists its sessions in any tab: opening one keeps the tab (and the bot).
  let changed = botFilter() ? false : setSessionCategory(sessionCategoryOf(session), { renderView: false, clearSelection: false });
  for (const key of Object.keys(state.filters)) {
    const value = key === "initiator" ? (botFilter() ? BOT_FILTER_PREFIX + botNameOf(session) : initiatorOf(session)) : session[key];
    const excluded = key === "account" && state.filters.account && state.accountFilterRoutes
      ? !state.accountFilterRoutes.has(accountRouteKey(session)) : state.filters[key] && state.filters[key] !== value;
    if (excluded) { state.filters[key] = ""; if (key === "account") state.accountFilterRoutes = null; changed = true; }
  }
  if (state.phaseFilter && groupOf(session) !== state.phaseFilter) { state.phaseFilter = ""; changed = true; }
  const now = state.snapshot?.serverTime || Date.now() / 1000;
  if (!sessionRemoved(session) && !state.showOld && groupOf(session) === "rest" &&
      (!session.retained && now - sessionRecentAt(session) > RECENT_SECONDS || sessionTidied(session))) {
    state.showOld = true; $("show-old").checked = true; changed = true;
  }
  if (state.search && !matches(session, now)) {
    state.search = ""; $("search").value = ""; window.SessionholicGoals?.setQuery?.(""); changed = true;
  }
  return changed;
}
const FILTER_FIELDS = ["filter-host", "filter-agent", "filter-project", "filter-account", "filter-initiator"];
function renderFilters(sessions, all = allSessions()) {
  const active = Object.values(state.filters).filter(Boolean).length + (state.showOld ? 1 : 0) + (state.showRemoved ? 1 : 0);
  $("filter-count").textContent = active ? String(active) : "";
  const open = $("filter-open");
  if (open) {
    setClass(open, "is-active", active > 0);
    open.setAttribute?.("aria-label", active ? `필터 ${active}개 적용됨` : "필터");
  }
  const box = $("filter-fields");
  // A select being used keeps its element (and the open picker).
  if (FILTER_FIELDS.includes(document.activeElement?.id)) return;
  const fields = [
    ["host", "기기", (s) => [s.host, s.hostLabel]],
    ["agent", "에이전트", (s) => [s.agent, AGENTS[s.agent]]],
    ["project", "프로젝트", (s) => [s.project, s.project]],
    ["account", "계정 설정", (s) => [s.account, s.account]],
    ["initiator", "시작 주체", (s) => [initiatorOf(s), INITIATOR_LABELS[initiatorOf(s)]]],
  ].map(([key, label, pick]) => {
    const options = new Map(sessions.map(pick).filter(([v]) => v));
    if (key === "initiator") {
      for (const [value, text] of Object.entries(INITIATOR_LABELS)) options.set(value, text);
      // Every bot that opened a listed session, from all tabs (its requests are in 봇 요청).
      for (const session of all) {
        const bot = botNameOf(session);
        if (bot) options.set(BOT_FILTER_PREFIX + bot, `봇 · ${bot}`);
      }
    }
    return { key, label, options };
  });
  const revision = JSON.stringify(fields.map(({ key, options }) => [key, state.filters[key], [...options]]));
  if (box.filterRevision === revision) return;
  box.filterRevision = revision;
  box.replaceChildren();
  for (const { key, label, options } of fields) {
    const field = el("label", null, label);
    const select = el("select");
    select.id = `filter-${key}`;
    select.append(new Option("전체", ""));
    for (const [value, text] of [...options].sort((a, b) =>
      String(a[1]).localeCompare(String(b[1]), "ko"),
    ))
      select.append(new Option(text, value));
    if (state.filters[key] && !options.has(state.filters[key])) {
      const last = state.filters[key];
      const name = key === "initiator" && last.startsWith(BOT_FILTER_PREFIX) ? `봇 · ${last.slice(BOT_FILTER_PREFIX.length)}` : last;
      select.append(new Option(`${name} · 마지막 선택`, last));
    }
    select.value = state.filters[key];
    select.addEventListener("change", () => {
      state.filters[key] = select.value;
      if (key === "account") state.accountFilterRoutes = null;
      if (key === "initiator" && select.value && !select.value.startsWith(BOT_FILTER_PREFIX))
        setSessionCategory(select.value === "human" ? "general" : "agent", { renderView: false });
      render();
    });
    field.append(select);
    box.append(field);
  }
}
function resetFilters() {
  for (const key of Object.keys(state.filters)) state.filters[key] = "";
  state.accountFilterRoutes = null;
  state.showOld = false;
  if ($("show-old")) $("show-old").checked = false;
  state.showRemoved = false;
  if ($("show-removed")) $("show-removed").checked = false;
  renderFilters(allSessions());
  render();
}
function cardLine(value) {
  return String(value || "").replace(/\s+/g, " ").trim();
}
function cardProject(s) {
  const project = cardLine(s.project);
  return project === "~" ? "홈 폴더" : project || "프로젝트 확인 필요";
}
function cardFolderParts(s) {
  const cwd = cardLine(s.cwd).replace(/\\/g, "/").replace(/\/+$/, "");
  if (!cwd) return cardLine(s.cwd).startsWith("/") ? ["최상위 폴더"] : [];
  if (cwd === "~" || cwd === "/root") return ["홈 폴더"];
  if (cwd === ".") return ["현재 폴더"];
  let parts = cwd.split("/").filter(Boolean);
  if (parts[0] === "~") parts = parts.slice(1);
  else if (["users", "home"].includes(parts[0]?.toLowerCase()) && parts.length >= 2) parts = parts.slice(2);
  else if (/^[A-Za-z]:$/.test(parts[0] || "") && parts[1]?.toLowerCase() === "users" && parts.length >= 3) parts = parts.slice(3);
  return parts.length ? parts : ["홈 폴더"];
}
function cardFolderHints(shown) {
  const hints = new Map();
  const projects = new Map();
  for (const session of shown) {
    const project = cardProject(session), cwd = cardLine(session.cwd);
    if (!projects.has(project)) projects.set(project, new Map());
    const folders = projects.get(project);
    if (!folders.has(cwd)) folders.set(cwd, { parts: cardFolderParts(session), keys: [] });
    folders.get(cwd).keys.push(session.key);
  }
  for (const [project, folders] of projects) {
    const paths = [...folders.values()].filter(({ parts }) => parts.length);
    const counts = new Map();
    if (paths.length > 1) {
      // Count each distinct folder once, even when many cards share it.
      for (const { parts } of paths) {
        let suffix = parts.at(-1);
        for (let i = parts.length - 2; i >= 0; i--) {
          suffix = parts[i] + " / " + suffix;
          counts.set(suffix, (counts.get(suffix) || 0) + 1);
        }
      }
    }
    for (const { parts, keys } of folders.values()) {
      let hint = "";
      if (parts.length && (paths.length > 1 || parts.at(-1).toLocaleLowerCase() !== project.toLocaleLowerCase())) {
        hint = parts.slice(-2).join(" / ");
        for (let i = parts.length - 3; i >= 0 && counts.get(hint) > 1; i--)
          hint = parts[i] + " / " + hint;
      }
      for (const key of keys) hints.set(key, hint);
    }
  }
  return hints;
}
// Within a group the list keeps one order, by the title it shows (가나다, numbers
// by value), so a session that updates every few seconds stays where it is.
// Renaming a session (제목 수정) is how it is moved.
const TITLE_ORDER = new Intl.Collator("ko", { numeric: true, sensitivity: "base" });
function titleOrder(a, b) {
  return TITLE_ORDER.compare(cardTitle(a), cardTitle(b)) || (String(a.key) < String(b.key) ? -1 : String(a.key) > String(b.key) ? 1 : 0);
}
// When a session's conversation was last opened on this board (any device, or this page). The
// conversation shown beside the list keeps the place it had when opened (its card does not
// jump under the keyboard or the pointer); it moves up once another is opened or the list
// alone is shown (a phone going back).
function openedAt(s) {
  if (state.openedHeld?.key === s.key && state.selected === s.key && state.detailShown && !phoneLayout()) return state.openedHeld.at;
  return Math.max(Number(s.openedAt) || 0, state.openedLocal?.get(s.key) || 0);
}
// 이전: the most recently opened first, then the most recently changed (the groups above keep
// their fixed title order).
function recentOrder(a, b) {
  return openedAt(b) - openedAt(a) || (Number(b.updatedAt) || 0) - (Number(a.updatedAt) || 0) || titleOrder(a, b);
}
function placeChildren(parent, desired) {
  if (parent.children.length === desired.length && desired.every((child, index) => parent.children[index] === child)) return;
  const retained = new Set(desired);
  for (const child of [...parent.children]) if (!retained.has(child)) parent.removeChild(child);
  for (let index = 0; index < desired.length; index++)
    if (parent.children[index] !== desired[index]) parent.insertBefore(desired[index], parent.children[index] || null);
}
function renderGroups(shown, now) {
  const box = $("groups");
  const pane = $("task-list-pane");
  const scroll = pane?.scrollTop;
  const active = document.activeElement;
  const sections = new Map();
  const cards = new Map();
  // Reuse only what is mounted now; lock clears this DOM and its references.
  for (const section of box.children) {
    if (section.dataset?.groupKey) sections.set(section.dataset.groupKey, section);
    for (const node of section.children || [])
      if (node.dataset?.sessionKey) cards.set(node.dataset.sessionKey, node);
  }
  const focused = active?.dataset?.sessionKey && cards.get(active.dataset.sessionKey)?.card === active ? active : null;
  // Scrolled down the list, the first card on screen keeps its place when cards above it move
  // (a session going to 답 필요). At the top the top stays, where such a card is seen.
  const anchor = scroll > 0 ? listAnchor(pane, cards) : null;
  const folders = cardFolderHints(shown);
  const desired = [];
  const visible = new Set();
  const favorites = favoriteGroups(shown), byCategory = favorites[0].key !== "favorites";
  const groups = [...favorites, ...GROUPS];
  const byGroup = new Map(groups.map(({ key }) => [key, []]));
  for (const session of shown) {
    const key = !sessionPinned(session) ? groupOf(session, now)
      : byCategory ? "favorites:" + (favoriteCategories().get(favoriteKey(session)) || "") : "favorites";
    byGroup.get(key).push(session);
  }
  for (const group of groups) {
    const items = byGroup.get(group.key);
    if (!items.length) continue;
    items.sort(group.key === "rest" ? recentOrder : titleOrder);
    let section = sections.get(group.key);
    if (!section) {
      section = el("section", "group");
      section.dataset.groupKey = group.key;
      const head = el("h2", `group-head ${group.tone}`, group.label);
      const count = el("span", "group-count");
      head.append(count);
      section.cardHeading = head;
      section.cardCount = count;
    }
    if (section.cardCount.textContent !== String(items.length)) section.cardCount.textContent = String(items.length);
    const children = [section.cardHeading];
    for (const session of items) {
      const source = chatKey(sourceOf(session));
      const previous = cards.get(session.key);
      const row = previous?.dataset.sourceKey === source ? previous : card(session);
      updateCard(row.card, session, now, folders.get(session.key));
      children.push(row); visible.add(row.card);
    }
    placeChildren(section, children);
    desired.push(section);
  }
  let loading = false;
  if (!shown.length) {
    const searching = !!state.search;
    const filtering = Object.values(state.filters).some(Boolean) || state.showOld || state.showRemoved;
    const unconfigured = !state.snapshot?.hosts?.length;
    const offline = state.snapshot?.hosts?.length && state.snapshot.hosts.every((host) => !host.ok && !host.refreshing);
    const clearAll = () => {
      state.search = "";
      state.phaseFilter = "";
      $("search").value = "";
      resetFilters();
    };
    let empty;
    if (state.phaseFilter && !searching && !filtering) {
      // 이전 leaves out conversations older than three days here (showOld counts as filtering).
      empty = emptyState("filter", PHASE_EMPTY[state.phaseFilter],
        state.phaseFilter === "rest" ? "3일 지난 대화는 제외되어 있습니다. 필터에서 오래된 기록을 포함할 수 있습니다." : "다른 세션은 필터를 해제하면 보입니다.",
        button("필터 해제", "secondary", () => togglePhaseFilter(state.phaseFilter)));
    } else if (searching || filtering || state.phaseFilter) {
      empty = emptyState("search", "조건에 맞는 세션이 없습니다.",
        `${searching ? `‘${state.search}’ 검색. ` : ""}${filtering ? "선택한 필터가 적용되어 있습니다. " : ""}${state.showRemoved ? "지운 세션도 포함했습니다. " : ""}${state.showOld ? "오래된 기록도 포함했습니다." : "3일 지난 대화는 제외되어 있습니다. 필터에서 오래된 기록을 포함할 수 있습니다."}`,
        button("검색·필터 초기화", "secondary", clearAll));
    } else if (unconfigured) {
      empty = emptyState("setup", "연결할 기기가 아직 설정되지 않았습니다.",
        "설치 안내에 따라 기기를 설정한 뒤 새로고침해 주세요.");
    } else if (offline) {
      empty = emptyState("offline", "기기에 연결되지 않아 세션을 확인하지 못했습니다.",
        "기기 연결과 에이전트 설치 상태를 확인한 뒤 다시 확인해 주세요.", button("다시 확인", "secondary", manualRefresh));
    } else if (state.snapshot?.hosts?.some((host) => host.refreshing)) {
      loading = true;
      empty = skeletonList("기기에서 세션을 확인하고 있습니다…");
    } else {
      empty = emptyState("none", "표시할 최근 세션이 없습니다.",
        "설정한 기기에서 Claude Code나 Codex로 대화를 시작한 뒤 새로고침해 주세요. 지난 대화나 지운 세션은 필터에서 볼 수 있습니다.");
    }
    desired.push(empty);
  }
  if (box.getAttribute?.("aria-busy") !== String(loading)) box.setAttribute?.("aria-busy", String(loading));
  placeChildren(box, desired);
  if (focused && visible.has(focused) && document.activeElement !== focused) focused.focus({ preventScroll: true });
  if (typeof scroll === "number") pane.scrollTop = scroll;
  if (anchor?.node.isConnected) {
    const moved = anchor.node.getBoundingClientRect().top - pane.getBoundingClientRect().top - anchor.offset;
    if (moved) pane.scrollTop += moved;
  }
}
// The first card on screen in the list and its distance from the list's top (layout only).
function listAnchor(pane, cards) {
  const top = pane?.getBoundingClientRect?.().top;
  if (!Number.isFinite(top)) return null;
  for (const node of cards.values()) {
    const box = node.getBoundingClientRect?.();
    if (box && Number.isFinite(box.bottom) && box.bottom > top) return { node, offset: box.top - top };
  }
  return null;
}
// Empty and loading states of the list: an icon, a short title, what to do,
// and at most one action.
function emptyState(kind, title, body = "", action = null) {
  const box = el("div", `empty-list empty-${kind}`);
  const icon = el("span", "empty-icon");
  icon.setAttribute("aria-hidden", "true");
  box.append(icon, el("p", "empty-title", title));
  if (body) box.append(el("p", "empty-body", body));
  if (action) box.append(action);
  return box;
}
function skeletonList(label = "작업을 확인하고 있습니다…") {
  const wrap = el("div", "skeleton-wrap");
  const list = el("div", "skeleton-list");
  list.setAttribute("aria-hidden", "true");
  for (let index = 0; index < 4; index++) {
    const item = el("div", "skeleton-card");
    item.append(el("span"), el("span"), el("span"));
    list.append(item);
  }
  const note = el("p", "sr-only", label);
  note.setAttribute("role", "status");
  wrap.append(list, note);
  return wrap;
}
function cardTitle(s) {
  const rawTitle = cardLine(s.title);
  return !rawTitle || ["(제목 없음)", "(이름 없음)"].includes(rawTitle) ? "제목 없는 작업" : rawTitle;
}
// A card is three short lines (title, a one-line preview, status · agent ·
// project · time) with a disclosure chevron and an explicit device badge.
// Account details stay in its accessible name and conversation header. The row holds the card and
// the action a left swipe reveals.
function card(s) {
  const row = el("div", "card-row");
  row.dataset.sessionKey = s.key;
  row.dataset.sourceKey = chatKey(sourceOf(s));
  // Touch shortcut only; the same actions open from a long press, a right
  // click or the conversation itself, so it stays out of the focus order.
  const action = button("", "card-swipe-action", () => runSwipeAction(row));
  action.tabIndex = -1;
  action.setAttribute("aria-hidden", "true");
  const node = button("", "card", (event) => {
    if (state.swipeOpen === row) { closeSwipe(row); return; }
    const mounted = [...$("groups").children].some((section) => [...(section.children || [])].includes(row));
    const current = allSessions().find((session) => session.key === row.dataset.sessionKey);
    if (state.authenticated && mounted && current && chatKey(sourceOf(current)) === row.dataset.sourceKey) {
      if (event?.shiftKey) {
        event.preventDefault(); event.stopPropagation();
        openSessionWindow(current);
        return;
      }
      if (groupOf(current) === "needs_input") answerOnOpen(current);
      select(current.key);
    }
  });
  node.dataset.sessionKey = s.key;
  node.dataset.sourceKey = row.dataset.sourceKey;
  const title = el("span", "card-title");
  const snippet = el("span", "card-snippet");
  const meta = el("span", "card-meta");
  const badge = el("span", "badge");
  const agent = el("span", "card-agent");
  const project = el("span", "card-project");
  const stale = el("span", "stale-tag", "이전 정보");
  const removed = el("span", "removed-tag", "지움");
  removed.title = "목록에서 지운 세션입니다. 필터의 '지운 세션 포함'을 켜면 보입니다.";
  const execution = el("span", "card-execution", "일회성 실행");
  const time = el("span", "card-time");
  const device = el("span", "card-device");
  const deviceIcon = el("span", "card-device-icon");
  deviceIcon.setAttribute("aria-hidden", "true");
  deviceIcon.innerHTML = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="3" width="15" height="10.5" rx="1.5"/><path d="M10 13.5V17M6.5 17h7"/></svg>';
  const host = el("span", "card-device-label");
  device.append(deviceIcon, host);
  const initiator = el("span", "card-initiator");
  const goals = el("span", "card-goals");
  // A live board terminal of this session (renderTerminalMarks keeps it current).
  const terminal = terminalMark("card-terminal");
  // Not looked at since it answered or finished (sessionUnread).
  const unread = el("span", "card-unread");
  unread.setAttribute("aria-hidden", "true");
  unread.hidden = true;
  const attention = el("span", "card-attention"); attention.hidden = true;
  // 상태 묶음과 자리 묶음: 확인할 일이 있는 카드만 자리 묶음이 다음 줄로 내려간다(style.css has-attention).
  const status = el("span", "card-status");
  const where = el("span", "card-where");
  status.append(unread, badge, attention, terminal);
  where.append(device, agent, execution, project, initiator, stale, removed);
  meta.append(status, where);
  node.append(title, time, snippet, goals, meta);
  node.cardParts = { title, snippet, badge, attention, terminal, agent, execution, project, stale, removed, time, initiator, host, goals, unread };
  node.cardRow = row;
  row.append(action, node);
  row.card = node;
  row.swipeAction = action;
  return row;
}
function updateCard(node, s, now, folderHint = "") {
  const p = node.cardParts;
  const write = (target, value) => { if (target.textContent !== value) target.textContent = value; };
  const project = cardProject(s);
  const rawTitle = cardLine(s.title);
  const title = cardTitle(s);
  const snippet = cardLine(s.snippet);
  const waiting = s.phase === "needs_input" && !s.stale && s.runtimeKnown !== false;
  const question = waiting && typeof s.waitingFor === "string" ? cardLine(s.waitingFor) : "";
  const preview = question || (snippet && snippet !== rawTitle && snippet !== title ? snippet : "");
  const agent = (AGENTS[s.agent] || s.agent || "에이전트") + (s.acp ? " · ACP 채팅" : "");
  const host = s.hostLabel || s.host || "기기 확인 필요";
  const account = cardLine(s.account);
  const [label, tone] = cardBadge(s);
  const time = ago(s.updatedAt, now);
  const unread = sessionUnread(s, now);
  const attention = cardAttention(s);
  const selectedKey = window.SessionholicWorkspace?.managed() ? window.SessionholicWorkspace.activeSessionKey() : state.selected;
  const pinned = sessionPinned(s), removed = sessionRemoved(s), oneShot = sessionOneShot(s);
  const initiator = initiatorLabel(s), linkedGoals = window.SessionholicGoals?.linkedTitles?.(s) || "";
  const revision = JSON.stringify([project, title, preview, s.agent, agent, host, account, label, tone, time, unread,
    attention, selectedKey === s.key, pinned, removed, oneShot, initiator, linkedGoals, s.stale, folderHint]);
  if (node.cardRevision === revision) { markCardTerminal(node, s); return; }
  node.cardRevision = revision;
  node.draggable = true;
  node.className = `card${selectedKey === s.key ? " selected" : ""}${attention ? " has-attention" : ""}`;
  node.setAttribute("aria-pressed", String(selectedKey === s.key));
  node.cardLabel = [unread ? "읽지 않음" : "", "프로젝트: " + project, "작업: " + title,
    preview ? (question ? "답변 대기: " : "대화 미리보기: ") + preview : "", folderHint ? "작업 폴더: " + folderHint : "",
    label, attention, agent, "기기: " + host, account ? "계정 설정: " + account : "", time,
    s.stale ? "마지막 확인 기준" : "", removed ? "목록에서 지움" : ""].filter(Boolean).join(". ");
  markCardTerminal(node, s);
  node.title = `${project}\n${title}\nShift+클릭: 새 창에서 보기`;
  const place = folderHint ? `${project} · ${folderHint}` : project;
  write(p.title, (pinned ? "★ " : "") + title); p.title.title = title;
  write(p.snippet, preview); p.snippet.hidden = !preview; p.snippet.title = preview;
  write(p.badge, label); p.badge.className = `badge ${tone}`;
  if (p.attention) { write(p.attention, attention); p.attention.hidden = !attention; }
  write(p.agent, agent); p.agent.className = `card-agent ${s.agent}`;
  write(p.project, place); p.project.title = place;
  write(p.time, time);
  write(p.host, host); p.host.title = `기기: ${host}`;
  // 직접 시작은 기본이라 적지 않는다: 다른 주체가 시작했거나 시작한 사람 이름이 있을 때만 보인다.
  // 연 프로그램의 이름은 그 탭이 이미 말한다: 카드에서는 되풀이하지 않는다.
  const shownInitiator = initiator === INITIATOR_LABELS.human || s.openedBy ? "" : initiator;
  write(p.initiator, shownInitiator); p.initiator.hidden = !shownInitiator;
  p.execution.hidden = !oneShot;
  write(p.goals, linkedGoals);
  p.goals.hidden = !linkedGoals;
  p.stale.hidden = !s.stale;
  p.stale.title = s.stale ? "기기에 연결되지 않아 마지막으로 확인한 정보입니다." : "";
  if (p.removed) p.removed.hidden = !removed;
  if (p.unread) { p.unread.hidden = !unread; p.unread.title = unread ? "아직 열어 보지 않은 결과" : ""; }
}
function cardAttention(s, relationIndex = cardRelationIndex) {
  const entry = state.chats.get(chatKey(sourceOf(s)));
  if (entry?.data?.prompt && entry?.promptRequest && ["unknown", "unconfirmed", "not_found"].includes(entry.promptRequest.status)) return "선택 전달 확인";
  if (entry?.pending && !entry.sending) return "전송 확인";
  if (s.stale || s.runtimeKnown === false) return "연결·상태 확인";
  const data = entry?.data && chatKey(entry.data.route || {}) === chatKey(sourceOf(s)) ? entry.data : null;
  if (data?.stale) return "최신 상태 확인";
  if (s.phase === "needs_input" || data?.phase === "needs_input")
    return data?.prompt ? "질문·승인 확인" : "원본에서 답변 확인";
  if (data?.recovery?.action === "refresh_host") return "연결 확인";
  const relations = relationIndex && window.SessionholicRelations?.relationsFor(relationIndex, s);
  if (!relations?.ambiguous && relations?.session && relations.children.some(({ status, session }) =>
    status === "linked" && !session.stale && session.runtimeKnown !== false && session.phase === "needs_input")) return "하위 작업 답변 필요";
  return "";
}
// ---------- 읽음 표시 ----------
// A session that answered (답 필요) or just stopped (최근 끝남) after it was last opened on
// this board is shown unread on every device: the board keeps when each was looked at
// (snapshot sessionSeen.since and each row's seenAt). Before the board kept any, nothing
// is unread; a mark from this page counts at once (state.seenLocal) until it is read back.
function sessionUnread(s, now = state.snapshot?.serverTime || Date.now() / 1000) {
  const since = state.snapshot?.sessionSeen?.since;
  if (typeof since !== "number") return false;
  const group = groupOf(s, now);
  if (group !== "needs_input" && group !== "finished") return false;
  const seen = Math.max(Number(s.seenAt) || 0, state.seenLocal.get(s.key) || 0, since);
  return (Number(s.updatedAt) || 0) > seen;
}
// A refused or failed mark brings the dot back and is not tried again for this long.
const SEEN_RETRY_MS = 60000;
// Board labels and read marks use Claude's default account name.
function seenSource(s) {
  const source = sourceOf(s);
  if (s.agent === "claude") source.home ||= ".claude";
  return source;
}
// Opening a conversation is kept by the board (the list orders 이전 by it); once a minute at most.
const OPENED_SPACING_SECONDS = 60;
function markOpened(s) {
  const now = Math.floor(Date.now() / 1000);
  const before = Math.max(Number(s.openedAt) || 0, state.openedLocal?.get(s.key) || 0);
  // Opened again after going back (or from another): its place is taken afresh.
  if (state.openedHeld?.key !== s.key || !state.detailShown) state.openedHeld = { key: s.key, at: before };
  if (now - before < OPENED_SPACING_SECONDS) return;
  (state.openedLocal ||= new Map()).set(s.key, now);
  api("/api/session/opened", { method: "POST", body: { source: seenSource(s) } }).catch(() => {
    // Not kept: this page still orders by it; another device will not.
  });
}
function markSeen(s) {
  const at = Number(s?.updatedAt) || 0;
  if (!at || (state.seenLocal.get(s.key) || 0) >= at || (Number(s.seenAt) || 0) >= at) return;
  if (Date.now() - (state.seenFailed.get(s.key) || 0) < SEEN_RETRY_MS) return;
  state.seenLocal.set(s.key, at);
  api("/api/session/seen", { method: "POST", body: { source: seenSource(s), updatedAt: at } }).catch(() => {
    // Not kept by the board: the dot comes back, and this page waits a minute to try again.
    if (state.seenLocal.get(s.key) === at) state.seenLocal.delete(s.key);
    state.seenFailed.set(s.key, Date.now());
    render();
  });
}

// --- Gestures: long press menus and card swipes --------------------------------
// A long press (or a right click) opens the same action sheet as the visible
// controls; a left swipe on a card reveals its terminal action. The decisions
// are pure functions so their timing and angles are testable (thresholds: GESTURE).
// What a drag is once it passes the slop: "swipe" (sideways: leftward, or
// either way on an open row), "scroll" (anything steeper, or rightward on a
// closed row), or null while still undecided.
function swipeIntent(dx, dy, open = false) {
  const ax = Math.abs(dx);
  const ay = Math.abs(dy);
  if (Math.max(ax, ay) < GESTURE.pressSlopPx) return null;
  if (ax < ay * GESTURE.swipeRatio) return "scroll";
  return dx < 0 || open ? "swipe" : "scroll";
}
// Where a released swipe settles. offset: px from rest (left is negative);
// velocity: px/ms (left is negative). "action" runs it (a pull past 60% of
// the card), "open" keeps the button revealed, "close" springs back.
function swipeRelease({ offset = 0, velocity = 0, width = 0, reveal = GESTURE.swipeRevealPx } = {}) {
  const size = Math.max(1, width);
  if (offset <= -size * GESTURE.swipeActionRatio) return "action";
  if (velocity > GESTURE.swipeFlickSpeed) return "close";
  if (offset <= -reveal * 0.5 || (velocity < -GESTURE.swipeFlickSpeed && offset < -GESTURE.pressSlopPx)) return "open";
  return "close";
}
// One press at a time: fires onPress after GESTURE.longPressMs unless the
// pointer moved past GESTURE.pressSlopPx, lifted or was cancelled (scrolling)
// first. Mouse buttons use the context menu instead.
function createLongPress(onPress) {
  let press = null;
  const tracker = {
    start(event, target) {
      tracker.cancel();
      if (!target || event?.pointerType === "mouse" || event?.isPrimary === false) return;
      press = { id: event.pointerId, x: event.clientX, y: event.clientY, target, fired: false };
      const current = press;
      press.timer = setTimeout(() => {
        if (press !== current || current.fired) return;
        current.fired = true;
        onPress(current.target, current);
      }, GESTURE.longPressMs);
    },
    move(event) {
      if (!press || press.fired || event?.pointerId !== press.id) return;
      if (Math.hypot((event.clientX || 0) - press.x, (event.clientY || 0) - press.y) > GESTURE.pressSlopPx) tracker.cancel();
    },
    // True when this press already opened its menu: its click is ignored.
    end(event) {
      if (!press || (event && event.pointerId !== press.id)) return false;
      const fired = press.fired;
      clearTimeout(press.timer);
      press = null;
      return fired;
    },
    // Android sends contextmenu for a long press; it opens the menu at once.
    fire() {
      if (!press || press.fired) return false;
      clearTimeout(press.timer);
      press.fired = true;
      onPress(press.target, press);
      return true;
    },
    cancel() {
      if (press) clearTimeout(press.timer);
      press = null;
    },
    get active() {
      return press;
    },
  };
  return tracker;
}
const PRESS_MENU_SKIP = "button:not(.card):not(.tool-group-toggle):not(.tool-item), input, textarea, select, summary";
// Long press, right click and the context-menu key open `open(row, point)`;
// the click a long press leaves behind is swallowed.
function bindPressMenu(root, rowOf, open, { onDown = null, onMove = null, onUp = null } = {}) {
  const press = createLongPress((row) => {
    root.pressedAt = Date.now();
    haptic("select");
    open(row, null);
  });
  root.addEventListener("pointerdown", (event) => {
    onDown?.(event);
    // Cards and tool records are buttons that also take a long press (their menu).
    if (event.target?.closest?.(PRESS_MENU_SKIP)) return;
    press.start(event, rowOf(event.target));
  });
  root.addEventListener("pointermove", (event) => {
    press.move(event);
    if (onMove?.(event)) press.cancel();
  });
  root.addEventListener("pointerup", (event) => {
    // `fired`: this press already opened its menu, so it was not a tap.
    const fired = press.end(event);
    if (fired) root.pressedAt = state.pressLiftAt = Date.now();
    onUp?.(event, false, fired);
  });
  root.addEventListener("pointercancel", (event) => {
    press.cancel();
    onUp?.(event, true);
  });
  root.addEventListener("contextmenu", (event) => {
    const row = rowOf(event.target);
    if (!row) return;
    if (press.active) {
      event.preventDefault();
      if (press.fire()) root.pressedAt = Date.now();
      return;
    }
    if (Date.now() - (root.pressedAt || 0) < 1000) {
      event.preventDefault();
      return;
    }
    // A text selection keeps the browser's own menu (its copy works on it).
    const selection = window.getSelection?.();
    if (selection && !selection.isCollapsed && row.contains?.(selection.anchorNode)) return;
    event.preventDefault();
    open(row, { x: event.clientX, y: event.clientY });
  });
  root.addEventListener("click", (event) => {
    // The button a swipe just revealed takes its first tap.
    if (event.target?.closest?.(".card-swipe-action")) return;
    if (Date.now() - (root.pressedAt || 0) > 700) return;
    root.pressedAt = 0;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  return press;
}

// Cards: swipe left for the terminal action, long press for all actions.
function sessionForRow(row) {
  return row ? allSessions().find((session) => session.key === row.dataset?.sessionKey) || null : null;
}
// The alive board terminal that belongs to a session: its attached runtime
// (nativeSource) first, then the session it was launched from (sourceKey).
// The board server's "터미널 열림" decision for a listed card (boardTerminalMark), used
// only while every live terminal carries one for the snapshot shown; otherwise undefined.
function decidedTerminalForSession(s, alive) {
  const snapshot = state.snapshot;
  if (!Number.isInteger(s.listedIndex) || s.recoverySource || s.nativeSource || !snapshot) return undefined;
  if (!snapshot.bootId || !alive.every((terminal) => {
    const mark = terminal.boardTerminalMark;
    return !!mark && mark.bootId === snapshot.bootId && mark.snapshotVersion === snapshot.version && Array.isArray(mark.listedRows);
  }))
    return undefined;
  const row = snapshot.hosts?.find((host) => host.name === s.host)?.data?.[s.agent]?.[s.listedIndex];
  // A card merged with an opened session may carry another selector than its listed row.
  if (!row || row.id !== s.id || (row.home || "") !== (s.home || "") || (row.sessionId || null) !== (s.sessionId || null) ||
      (row.cwd || null) !== (s.cwd || null)) return undefined;
  let best = null, bestRank = Infinity;
  for (const terminal of alive)
    for (const [host, agent, index, rank] of terminal.boardTerminalMark.listedRows)
      if (host === s.host && agent === s.agent && index === s.listedIndex && rank < bestRank) { best = terminal; bestRank = rank; }
  return best;
}
function terminalForSession(s) {
  if (!s) return null;
  const decided = decidedTerminalForSession(s, state.terminals.filter((terminal) =>
    terminal && terminal.alive !== false && !terminal.closed));
  if (decided !== undefined) return decided;
  return legacyTerminalForSession(s);
}
function legacyTerminalForSession(s) {
  const key = chatKey(sourceOf(s));
  const alive = state.terminals.filter((terminal) => terminal && terminal.alive !== false && !terminal.closed);
  const launchedFrom = (info) => {
    try {
      const source = JSON.parse(info.sourceKey || "null");
      return source && typeof source === "object" ? chatKey(source) : "";
    } catch {
      return "";
    }
  };
  // One launched from it that runs another session (a handoff, a transfer) is that session's.
  const linked = alive.filter((terminal) => {
    const native = terminalInfo(terminal).nativeSource;
    return native?.host && (chatKey(native) === key ||
      (native.kind === "interactive" && terminalMatchesDetail(terminal, s)));
  });
  // A formerly guessed launcher can remain alive beside a later exact attach.
  // Prefer the proven native identity, including cwd, regardless of list order.
  return linked.find((terminal) => terminalMatchesDetail(terminal, s)) || linked[0] || alive.find((terminal) => {
    const info = terminalInfo(terminal);
    return launchedFrom(info) === key && !info.nativeSource?.host;
  }) || null;
}
// "터미널 열림": the list chip's terminal glyph with a green dot. Hidden until the
// session has a live board terminal (terminalForSession).
function terminalMark(className) {
  const mark = el("span", `terminal-mark ${className}`);
  const icon = el("span", "terminal-mark-icon", "›_");
  icon.setAttribute("aria-hidden", "true");
  mark.append(icon, el("span", "terminal-mark-label", "터미널 열림"));
  mark.hidden = true;
  return mark;
}
function markCardTerminal(node, s) {
  const mark = node?.cardParts?.terminal;
  if (!mark) return;
  const terminal = terminalForSession(s);
  const open = !!terminal;
  const label = terminalEstimated(terminal) ? "터미널 연결 추정" : "터미널 열림";
  const ariaLabel = typeof node.cardLabel === "string" && (open ? `${node.cardLabel}. ${label}` : node.cardLabel);
  if (mark.cardTerminalLabel === label && node.cardTerminalLabel === ariaLabel && mark.hidden === !open) return;
  mark.cardTerminalLabel = label; node.cardTerminalLabel = ariaLabel;
  const text = mark.querySelector?.(".terminal-mark-label");
  if (text) text.textContent = label;
  if (mark.hidden !== !open) mark.hidden = !open;
  if (ariaLabel !== false) node.setAttribute("aria-label", ariaLabel);
}
function terminalEstimated(terminal) {
  if (!terminal) return false;
  const info = terminalInfo(terminal);
  return info.linkConfidence === "estimated" || (info.mode === "new-session" && info.nativeSource && info.linkConfidence !== "exact");
}
// The terminal list changed (a read, an open or a close here, or a live update):
// mounted cards and the open conversation's header follow without a full render.
function renderTerminalMarks() {
  const sessions = new Map(allSessions().map((s) => [s.key, s]));
  for (const section of $("groups")?.children || [])
    for (const row of section.children || [])
      if (row.card?.cardParts) markCardTerminal(row.card, sessions.get(row.dataset?.sessionKey));
  const selected = sessions.get(state.selected) || listedAliasSession(state.selected);
  if (selected) renderDetailTerminal(selected);
  if (selected && state.detailFor === selected.key && !state.terminalVisible) syncSessionTerminal(selected);
}
function renderDetailTerminal(s) {
  if (!s || $("detail").dataset?.key !== s.key) return;
  const box = $("detail-terminal");
  if (!box) return;
  const terminal = terminalForOpenDetail(s);
  setHidden(box, !terminal);
  setText(box.querySelector?.(".terminal-mark-label"), terminalEstimated(terminal) ? "터미널 연결 추정" : "터미널 열림");
  const title = terminalEstimated(terminal) ? "시작 시각으로 추정한 연결입니다. 터미널의 대화가 맞는지 확인해 주세요." : "";
  if (box.title !== title) box.title = title;
  setAttr($("detail-terminal-open"), "aria-label",
    terminal ? `열린 터미널로 가기: ${terminalTitle(terminal, s.title || "열어 둔 터미널")}` : "열린 터미널로 가기");
}
// "터미널로" in the conversation header: the terminal is looked up again on the
// tap, so one closed meanwhile is never opened (the header just hides it).
function goToSessionTerminal(key) {
  const s = selectedSession();
  if (!s || s.key !== key || state.launchBusy || !state.authenticated) return;
  const terminal = terminalForOpenDetail(s);
  if (!terminal) {
    renderDetailTerminal(s);
    return;
  }
  if (terminalMatchesOpenDetail(terminal, s)) openTerminal(terminal, { inline: inlineTerminalRef(s) });
  else openChatTerminal(s);
}
function openSessionTerminal(s) {
  if (window.SessionholicWorkspace?.routeSessionTerminal(s)) return;
  if (!s || state.launchBusy || !state.authenticated) return;
  if (sessionOneShot(s)) { select(s.key); toast(ONE_SHOT_NO_INPUT); return; }
  const terminal = terminalForOpenDetail(s);
  if (terminal && terminalMatchesOpenDetail(terminal, s)) {
    if (state.selected !== s.key) select(s.key);
    openTerminal(terminal, { inline: inlineTerminalRef(s) });
    return;
  }
  // Opening a new terminal is reviewed from the conversation (plan sheet).
  if (state.selected !== s.key) select(s.key);
  const current = selectedSession();
  if (current?.key === s.key) openChatTerminal(current);
}
function swipeActionFor(s) {
  if (sessionOneShot(s)) return { kind: "manage", label: "세션 관리", s };
  const terminal = terminalForSession(s);
  if (!terminal) return { kind: "open", label: "터미널 열기", s };
  const copy = terminalCloseCopy(terminal);
  return { kind: "close", label: copy.action, danger: copy.danger, terminal, s };
}
function setSwipeOffset(row, px) {
  row?.style?.setProperty?.("--swipe-x", `${Math.round(px)}px`);
  if (row) row.swipeOffset = px;
}
function prepareSwipe(row) {
  const action = swipeActionFor(sessionForRow(row));
  row.pendingSwipe = action;
  row.swipeAction.textContent = action.label;
  row.swipeAction.className = `card-swipe-action ${action.kind === "close" ? `is-close${action.danger ? " is-danger" : ""}` : "is-open"}`;
  setClass(row, "is-swiping", true);
}
function closeSwipe(row = state.swipeOpen) {
  if (!row) return;
  setSwipeOffset(row, 0);
  setClass(row, "is-swiping", false);
  setClass(row, "is-open", false);
  if (state.swipeOpen === row) state.swipeOpen = null;
}
function settleSwipe(row, outcome) {
  setClass(row, "is-swiping", false);
  if (outcome === "open") {
    if (state.swipeOpen && state.swipeOpen !== row) closeSwipe();
    setSwipeOffset(row, -GESTURE.swipeRevealPx);
    setClass(row, "is-open", true);
    state.swipeOpen = row;
    haptic("select");
    return;
  }
  closeSwipe(row);
  if (outcome === "action") runSwipeAction(row);
}
function runSwipeAction(row) {
  const action = row.pendingSwipe || swipeActionFor(sessionForRow(row));
  row.pendingSwipe = null;
  closeSwipe(row);
  if (!action?.s || !state.authenticated) return;
  haptic("select");
  if (action.kind === "close") closeTerminal(action.terminal.id);
  else if (action.kind === "manage") manageSession(action.s);
  else openSessionTerminal(action.s);
}
function resumeDetails(s) {
  return [s.hostLabel || s.host, s.account, s.cwd,
    s.sessionCommit ? `세션 기록 커밋 ${s.sessionCommit}` : ""].filter(Boolean).join("\n");
}
function cardActions(s) {
  const terminal = terminalForSession(s);
  const actions = [
    { label: "대화 열기", run: () => select(s.key) },
    { label: "새 창에서 보기", run: () => openSessionWindow(s) },
    { label: "같은 일에 묶기", run: () => openWorkGroup(s) },
    { label: sessionPinned(s) ? "★ 상단 고정 해제" : "☆ 상단 고정 (즐겨찾기)", run: () => pinSession(s) },
    { label: "즐겨찾기 카테고리", run: () => openFavoriteEditor(s, document.activeElement) },
    { label: "세션 관리", run: () => manageSession(s) },
  ];
  if (s.cwd) actions.push({ label: "재개 정보 복사", run: () => copyText(resumeDetails(s), "재개 정보를 복사했습니다.") });
  if (state.selected === s.key && $("messages")?.conversationSource === chatKey(sourceOf(s)))
    actions.splice(1, 0, { label: "결과물·검증 보기", run: () => openResults(s, chatEntry(s)) });
  if (window.SessionholicWorkspace)
    actions.splice(2, 0, { label: "분할창에서 보기", run: () => window.SessionholicWorkspace.add({ key: s.key, mode: "chat" }) });
  if (window.SessionholicLabels?.eligible?.(s)) actions.push({ label: "제목 수정", run: () => window.SessionholicLabels.open(s, document.activeElement) });
  if (!sessionOneShot(s)) actions.push({ label: terminal ? "터미널로 돌아가기" : "터미널 열기", run: () => openSessionTerminal(s), disabled: state.launchBusy });
  if (terminal) {
    const copy = terminalCloseCopy(terminal);
    actions.push({ label: copy.action, danger: copy.danger, run: () => closeTerminal(terminal.id) });
  }
  // Native termination and its terminal/list cleanup use one checked server operation.
  const removed = sessionRemoved(s);
  if (!removed) actions.push({ label: "실행 종료하고 정리", danger: true, run: () => confirmEndSession(s) });
  if (!removed) actions.push({ label: "목록에서 지우기", run: () => removeSession(s, true) });
  if (removed || sessionTidied(s)) actions.push({ label: "목록에 다시 표시", run: () => showSessionAgain(s) });
  return actions;
}
const REMOVED_NOTE = "목록에서 지웠습니다. 필터의 '지운 세션 포함'에서 다시 표시할 수 있습니다.";
// 목록에서 지우기 / 다시 표시: the board's own record (session-removed); the run is untouched.
async function removeSession(s, removed, { quiet = false } = {}) {
  const key = s.key;
  const mark = { removed };
  (state.removedLocal ||= new Map()).set(key, mark);
  render();
  try {
    const result = await api("/api/session/remove", { method: "POST", body: { source: seenSource(s), removed } });
    if (Number.isInteger(result?.version)) mark.version = result.version;
    mark.after = state.snapshot;
    if (!removed && state.removedLocal.get(key) === mark) { keepRestoredSession(s); render(); }
    if (!quiet) toast(removed ? REMOVED_NOTE : "목록에 다시 표시합니다.");
    poll(false);
    return true;
  } catch (err) {
    // A later choice for the same session keeps its own mark.
    if (state.removedLocal.get(key) === mark) state.removedLocal.delete(key);
    render();
    if (!err.staleAuth && !err.unauthorized) toast(err.message || "목록을 바꾸지 못했습니다.");
    return false;
  }
}
// Both records that keep a session off the list are cleared (a tidy from an end on the board).
async function showSessionAgain(s) {
  if (sessionTidied(s)) {
    try {
      await api("/api/session/tidy", { method: "POST", body: { source: seenSource(s), tidied: false } });
    } catch (err) {
      if (!err.staleAuth && !err.unauthorized) toast(err.message || "목록을 바꾸지 못했습니다.");
      return;
    }
  }
  if (sessionRemoved(s)) await removeSession(s, false);
  else { keepRestoredSession(s); render(); toast("목록에 다시 표시합니다."); poll(false); }
}
function keepRestoredSession(s) {
  const now = state.snapshot?.serverTime || Date.now() / 1000;
  if (sessionTidied(s) || now - sessionRecentAt(s) > RECENT_SECONDS) {
    state.showOld = true;
    $("show-old").checked = true;
  }
}
function openCardMenu(row, at = null) {
  openSessionMenu(sessionForRow(row), { at, trigger: row?.card });
}
function openSessionMenu(s, { at = null, trigger = null } = {}) {
  if (!s || !state.authenticated) return;
  closeSwipe();
  const actions = cardActions(s);
  if (compactSessionLayout()) {
    if (state.selected === s.key && chatSupported(chatEntry(s), s)) actions.push(
      { label: "모델 선택", run: () => openChatSettings(chatEntry(s), "model") },
      { label: "에포트 선택", run: () => openChatSettings(chatEntry(s), "effort") });
    actions.push(...compactSessionActions());
  }
  openActionSheet({ eyebrow: cardProject(s), title: cardTitle(s), preview: compactSessionLayout() ? [s.hostLabel || s.host, s.cwd, $("chat-model-summary")?.textContent].filter(Boolean).join(" · ") : "", actions, at, trigger });
}
function bindCardGestures(root) {
  let drag = null;
  // The card a finger holds still lifts toward its menu, as iOS context menus do
  // (style.css .card-row.is-pressing waits past a tap); any move or lift drops it.
  let pressed = null;
  const lift = (row, event = null) => {
    if (pressed) setClass(pressed.row, "is-pressing", false);
    pressed = row ? { row, id: event.pointerId, x: event.clientX, y: event.clientY } : null;
    if (pressed) setClass(row, "is-pressing", true);
  };
  const rowOf = (target) => {
    const row = target?.closest?.(".card-row");
    return row?.card ? row : null;
  };
  bindPressMenu(root, rowOf, openCardMenu, {
    onDown(event) {
      const row = rowOf(event.target);
      if (state.swipeOpen && state.swipeOpen !== row) closeSwipe();
      drag = null;
      lift(null);
      if (!row || event.pointerType === "mouse" || event.target?.closest?.(".card-swipe-action")) return;
      drag = { row, id: event.pointerId, x: event.clientX, y: event.clientY, intent: null, offset: 0,
        base: state.swipeOpen === row ? -GESTURE.swipeRevealPx : 0, samples: [[Date.now(), event.clientX]] };
      if (event.isPrimary !== false && state.swipeOpen !== row) lift(row, event);
    },
    // Returns true once the drag is a swipe, which ends the long press.
    onMove(event) {
      if (pressed && event.pointerId === pressed.id &&
          Math.hypot((event.clientX || 0) - pressed.x, (event.clientY || 0) - pressed.y) > GESTURE.pressSlopPx) lift(null);
      if (!drag || event.pointerId !== drag.id) return false;
      const dx = event.clientX - drag.x;
      const dy = event.clientY - drag.y;
      if (!drag.intent) {
        drag.intent = swipeIntent(dx, dy, drag.base !== 0);
        if (drag.intent === "scroll") {
          drag = null;
          return false;
        }
        if (drag.intent !== "swipe") return false;
        prepareSwipe(drag.row);
        root.swiping = true;
      }
      // Never right of rest; past the card's width the pull resists.
      const raw = Math.min(0, drag.base + dx);
      const width = drag.row.offsetWidth || 360;
      drag.offset = raw < -width * 0.75 ? -width * 0.75 - Math.sqrt(-raw - width * 0.75) * 4 : raw;
      drag.samples.push([Date.now(), event.clientX]);
      if (drag.samples.length > 6) drag.samples.shift();
      setSwipeOffset(drag.row, drag.offset);
      if (event.cancelable) event.preventDefault();
      return true;
    },
    onUp(event, cancelled) {
      if (pressed && event.pointerId === pressed.id) lift(null);
      const current = drag;
      if (!current || event.pointerId !== current.id) return;
      drag = null;
      root.swiping = false;
      if (current.intent !== "swipe") return;
      root.pressedAt = Date.now(); // the click after a swipe never opens the card
      root.swiping = false;
      const now = Date.now();
      const recent = current.samples.filter(([time]) => now - time < 120);
      const velocity = recent.length >= 2
        ? (recent[recent.length - 1][1] - recent[0][1]) / Math.max(1, recent[recent.length - 1][0] - recent[0][0]) : 0;
      settleSwipe(current.row, cancelled ? "close"
        : swipeRelease({ offset: current.offset, velocity, width: current.row.offsetWidth || 360 }));
    },
  });
  // Once a drag is a swipe, the list does not also scroll under the finger.
  root.addEventListener("touchmove", (event) => {
    if (root.swiping && event.cancelable) event.preventDefault();
  }, { passive: false });
}

// --- Action sheet (menus) -------------------------------------------------------
// One sheet serves every menu: a bottom sheet on phones, a small popover at
// the pointer for a right click on wider screens.
function openActionSheet({ eyebrow = "", title = "", preview = "", actions = [], at = null, trigger = null } = {}) {
  const dialog = $("action-sheet");
  if (!dialog || !actions.length) return;
  if (dialog.open) dialog.close();
  $("action-eyebrow").textContent = eyebrow;
  $("action-title").textContent = title;
  const previewNode = $("action-preview");
  previewNode.textContent = preview;
  previewNode.hidden = !preview;
  const items = actions.map((action) => {
    const item = button(action.detail ? null : action.label,
      `action-item${action.danger ? " danger" : ""}${action.detail ? " has-detail" : ""}`, (event) => {
        if (item.disabled || !menuItemPressed(dialog, item, event)) return;
        closeActionSheet({ restoreFocus: false });
        action.run();
      });
    // A second, quieter line under the label (one line each, cut with an ellipsis).
    if (action.detail) item.append(el("span", "action-label", action.label), el("span", "action-detail", action.detail));
    item.disabled = !!action.disabled;
    return item;
  });
  $("action-list").replaceChildren(...items);
  state.actionTrigger = trigger;
  // A selection left on the page (or one iPadOS starts under the finger) keeps taps for itself.
  try {
    window.getSelection?.()?.removeAllRanges?.();
  } catch {
    /* nothing selected */
  }
  // A split pane is phone-wide on a desktop: a right click's menu still opens at the pointer.
  const popover = !!at && (!phoneLayout() || !!document.documentElement?.hasAttribute?.("data-desktop-pane"));
  setClass(dialog, "is-popover", popover);
  if (dialog.style) {
    const width = window.innerWidth || 0;
    const height = window.innerHeight || 0;
    dialog.style.left = popover ? `${Math.round(Math.max(8, Math.min(at.x, width - 268)))}px` : "";
    dialog.style.top = popover ? `${Math.round(Math.max(8, Math.min(at.y, height - 96 - 46 * items.length)))}px` : "";
  }
  sheet("action-sheet").open();
}
// A pointer click runs a menu item only when its press started on that item
// after the menu opened. The finger that opened the menu by a long press
// lifts over it (a centered menu on wide screens sits right under it) and
// must run nothing. A keyboard's click (Enter, Space) has no pointer: detail 0.
function menuItemPressed(dialog, item, event) {
  if (!event?.detail) return true;
  if (dialog?.bottomSheet?.unseenPressTaken()) return true;
  const target = dialog?.bottomSheet?.pressedSinceOpen ? dialog.bottomSheet.pressTarget : null;
  return !!target && (target === item || !!item.contains?.(target));
}
function closeActionSheet({ restoreFocus = true } = {}) {
  const dialog = $("action-sheet");
  if (dialog?.open) dialog.close();
  const trigger = state.actionTrigger;
  state.actionTrigger = null;
  if (restoreFocus && trigger && trigger.isConnected !== false) trigger.focus?.({ preventScroll: true });
}
// Back to the list (a phone's Back): a conversation's own menus (빠른 답장, its ⋯) go with it.
// A list card's menu stays.
function closeConversationMenus() {
  closeQuickReplies();
  if ($("action-sheet")?.open && state.actionTrigger?.closest?.("#detail")) closeActionSheet({ restoreFocus: false });
}

// Original execution controls are separate from closing the board's attached terminal.
function terminationRecord(s, value) {
  const source = sourceOf(s);
  const key = (typeof INSTANCE === "undefined" ? "sessionholic:" : INSTANCE.storagePrefix) + "termination:" +
    JSON.stringify([source.host, source.agent, source.home || (source.agent === "claude" ? ".claude" : ""),
      source.id || s.sessionId, source.sessionId || null, s.cwd || null]);
  const records = state.terminationRequests ||= new Map();
  if (value !== undefined) {
    if (value === null) records.delete(key); else records.set(key, value);
    try {
      if (value === null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, JSON.stringify(value));
    } catch { /* the in-memory request still prevents duplicate native dispatch */ }
    return value;
  }
  if (records.has(key)) return records.get(key);
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || "null");
    if (saved && /^[A-Za-z0-9_-]{8,100}$/.test(saved.requestId) && saved.source?.host === source.host &&
        saved.source?.agent === source.agent && saved.source?.id === (source.id || s.sessionId)) {
      records.set(key, saved); return saved;
    }
  } catch { /* no saved request */ }
  return null;
}
function terminationCopy(result) {
  if (result.historical && result.cleanup?.complete) return "이전 종료 요청은 정리까지 완료됐습니다. 이후 다시 시작한 실행에는 영향을 주지 않았습니다.";
  if (result.job?.state === "superseded" || result.reconcileCode === "superseded" || result.cleanup?.superseded)
    return "새 실행 또는 더 새로운 요청이 확인됐습니다. 이전 요청으로 터미널이나 목록을 정리하지 않았습니다.";
  if (result.cleanupEligible === false) return result.reason || "원본 종료는 기록돼 있지만 현재 실행을 다시 확인 중입니다.";
  if (result.confirmed !== true) return result.reason || "실행 종료 결과를 확인하지 못했습니다. 기존 결과 확인만 다시 시도할 수 있습니다.";
  const cleanup = result.cleanup;
  if (cleanup?.complete && cleanup.unverified?.length)
    return `실행을 종료하고 목록에서 정리했습니다. 연결을 확인하지 못한 터미널 ${cleanup.unverified.length}개는 열어 두었습니다. 열린 터미널 목록에서 확인할 수 있습니다.`;
  if (cleanup?.complete) return (result.alreadyEnded ? "끝난 세션의 터미널과 목록을 정리했습니다. 대화 기록은 남아 있습니다." : "실행을 끝내고 터미널과 목록을 정리했습니다. 대화 기록은 남아 있습니다.") +
    (result.descendantsConfirmed === false ? " 하위 에이전트의 종료는 별도로 확인되지 않았습니다." : "");
  if (cleanup?.unverified?.length) return "실행 종료는 확인했습니다. 연결을 확인하지 못한 터미널은 열어 두었습니다. 터미널 또는 목록 정리가 남아 있습니다.";
  if (cleanup?.remotePending?.length) return "실행 종료는 확인했습니다. 실행 기기의 터미널 정리가 남았습니다. 연결을 확인한 뒤 다시 시도해 주세요.";
  return "실행 종료는 확인했습니다. 터미널 또는 목록 정리가 남아 있습니다. 남은 정리만 다시 시도할 수 있습니다.";
}
// A refusal before the end was sent: the board's own reason, so a repeat that fails the same
// way says why.
function notStartedCopy(err) {
  const reason = String(err?.message || "").trim();
  return `종료 요청이 전달되지 않았습니다.${reason ? ` ${reason}` : ""} 상태를 갱신했습니다. 다시 종료할 수 있습니다.`;
}
async function terminateAndCleanup(context) {
  const pending = terminationRecord(context.s);
  const source = { ...context.source, ...(context.s.cwd ? { cwd: context.s.cwd } : {}) };
  const record = pending || { requestId: requestId(), source };
  if (!pending) terminationRecord(context.s, record);
  let result;
  try {
    result = await api("/api/session/action", { method: "POST", body: { source: record.source, action: "terminate",
      requestId: record.requestId, ...(pending ? { cleanupOnly: true } : { targetProof: context.preview.targetProof }) },
      authEpoch: context.authEpoch, csrfRetry: false });
  } catch (err) {
    err.terminationPending = !!pending;
    if (err.dispatchState === "not_started" && !pending) {
      terminationRecord(context.s, null);
      context.used = false; context.preview = null;
      if (!err.unauthorized && !err.staleAuth) await refreshTerminationPreview(context, err.code === "csrf_expired");
    } else if (pending && err.code === "csrf_expired" && terminationContextCurrent(context)) {
      try { await loadCapabilities(context.authEpoch, { refreshView: false }); } catch { /* Keep the original request. */ }
    }
    throw err;
  }
  if (result.cleanup?.complete || result.applied === false || result.job?.state === "superseded") {
    terminationRecord(context.s, null);
    if (!result.cleanup?.complete) { context.used = false; await refreshTerminationPreview(context); }
  } else {
    terminationRecord(context.s, { requestId: result.requestId || record.requestId, source: record.source });
  }
  if (result.confirmed === true) {
    for (const id of result.cleanup?.closed || []) {
      clearTerminalAttachmentDraft(id);
      const terminal = state.terminals?.find((row) => row.id === id);
      if (terminal) { terminal.alive = false; terminal.closed = true; terminal.closedReason = "user"; }
    }
    if (result.cleanup?.complete && !result.historical) {
      (state.removedLocal ||= new Map()).set(context.s.key, { removed: true, after: state.snapshot,
        version: result.cleanup.version });
    }
  }
  return result;
}
function terminationContextCurrent(context) {
  return context.authEpoch === state.authEpoch && (sessionControl === context ||
    typeof endSession !== "undefined" && endSession === context);
}
async function refreshTerminationPreview(context, refreshAuth = false) {
  if (!terminationContextCurrent(context)) return;
  try {
    if (refreshAuth) await loadCapabilities(context.authEpoch, { refreshView: false });
    const preview = await api("/api/session/preview", { method: "POST", body: { source: context.source }, authEpoch: context.authEpoch });
    if (!terminationContextCurrent(context)) return;
    context.preview = preview;
    if (preview.termination) adoptTermination(context, preview.termination);
  } catch { /* A fresh sheet can retry this read; never reuse the old proof. */ }
}
function adoptTermination(context, result) {
  terminationRecord(context.s, { requestId: result.requestId, source: { ...context.source, ...(context.s.cwd ? { cwd: context.s.cwd } : {}) } });
  context.pendingCleanup = true;
  scheduleTerminationRead(context);
}
function scheduleTerminationRead(context) {
  clearTimeout(context.terminationTimer);
  if (!terminationRecord(context.s) || !terminationContextCurrent(context)) return;
  context.terminationTimer = setTimeout(() => {
    if (!terminationContextCurrent(context) || context.busy || !terminationRecord(context.s)) return;
    if (sessionControl === context) executeSessionAction(context, "terminate");
    else endSessionRun(context);
  }, 5000);
}
let sessionControl = null;
function closeSessionControl(force = false) {
  if (!force && sessionControl?.busy) return;
  const previous = sessionControl;
  clearTimeout(previous?.terminationTimer);
  sessionControl = null;
  const dialog = $("session-control-dialog");
  if (dialog?.open) dialog.close();
  const handle = dialog?.querySelector?.(".sheet-handle");
  dialog?.replaceChildren(...(handle ? [handle] : []));
  if (!force) previous?.trigger?.focus?.({ preventScroll: true });
}
async function manageSession(s, trigger = null) {
  if (!s || !state.authenticated || sessionControl?.busy) return;
  const bot = botRequestForNative(sourceOf(s));
  if (bot) { selectBotRequest(botGroupKey(bot)); return; }
  closeSessionControl(true);
  let dialog = $("session-control-dialog");
  if (!dialog) {
    dialog = el("dialog", "plan-dialog session-control-dialog"); dialog.id = "session-control-dialog";
    dialog.setAttribute("aria-labelledby", "session-control-title");
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeSessionControl(); });
    document.body.append(dialog);
  }
  const source = sourceOf(s);
  const context = { source, s, trigger, authEpoch: state.authEpoch, busy: false, preview: null, used: false };
  sessionControl = context;
  const top = el("div", "dialog-top");
  const title = el("h2", "", "세션 관리"); title.id = "session-control-title";
  const close = button("닫기", "secondary", () => closeSessionControl()); close.id = "session-control-close";
  top.append(title, close);
  const body = el("div", "dialog-body session-control-body");
  const name = el("h3", "", cardTitle(s));
  body.append(name, el("p", "muted", `${s.hostLabel || s.host} · ${s.agent === "claude" ? "Claude" : "Codex"}`));
  const status = el("p", "session-control-status", "현재 실행 상태를 확인하고 있습니다…");
  status.id = "session-control-status"; status.setAttribute("role", "status");
  body.append(status);
  const actions = el("div", "session-control-actions");
  for (const [action, label, explanation] of [
    ["interrupt", "응답 중단", "현재 생성 중인 응답을 멈춥니다. 대화 기록은 유지됩니다."],
    ["terminate", "실행 종료하고 정리", "원본 실행 종료를 확인한 뒤 연결된 터미널과 목록을 정리합니다. 대화 기록은 남습니다."],
  ]) {
    const row = el("div", "session-control-row");
    const actionButton = button(label, action === "terminate" ? "secondary danger" : "secondary", () => confirmSessionAction(context, action));
    actionButton.id = `session-control-${action}`; actionButton.disabled = true;
    const reason = el("p", "muted", explanation); reason.id = `session-control-${action}-reason`;
    row.append(actionButton, reason); actions.append(row);
  }
  const archive = button("작업 보관", "secondary", () => archiveSessionWork(context, true));
  archive.id = "session-control-archive";
  actions.append(archive, el("p", "muted", "이 세션의 작업 카드를 보관합니다. 실행은 계속됩니다."));
  const away = sessionRemoved(s) || sessionTidied(s);
  const tidy = button(away ? "목록에 다시 표시" : "목록에서 지우기", "secondary", () => tidySession(context, !away));
  tidy.id = "session-control-tidy";
  actions.append(tidy, el("p", "muted", "실행과 대화 기록은 그대로 두고 목록에서 지웁니다. 답이 필요하거나 작업하는 동안에만 다시 보이고, 검색이나 '오래된 기록 포함'으로 볼 수 있습니다."));
  body.append(actions);
  const confirmation = el("div", "session-control-confirmation"); confirmation.id = "session-control-confirmation"; confirmation.hidden = true;
  body.append(confirmation); dialog.append(top, body);
  sheet(dialog.id).open();
  if (terminationRecord(s)) {
    context.pendingCleanup = true;
    status.textContent = "이전 종료 요청이 있습니다. 기존 결과를 확인하고 남은 정리만 다시 시도합니다.";
    const retry = $("session-control-terminate"); retry.disabled = false; retry.textContent = "종료 결과 확인 · 남은 정리";
    scheduleTerminationRead(context);
    return;
  }
  try {
    const result = await api("/api/session/preview", { method: "POST", body: { source: context.source }, authEpoch: context.authEpoch });
    if (sessionControl !== context) return;
    context.preview = result;
    if (result.termination) {
      adoptTermination(context, result.termination);
      status.textContent = terminationCopy(result.termination);
      const retry = $("session-control-terminate"); retry.disabled = false; retry.textContent = "종료 결과 확인 · 남은 정리";
      return;
    }
    status.textContent = "이 세션에서 사용할 동작을 선택하세요.";
    for (const action of ["interrupt", "terminate"]) {
      const capability = result.capabilities?.[action];
      $(`session-control-${action}`).disabled = !capability?.supported;
      if (!capability?.supported) $(`session-control-${action}-reason`).textContent = capability?.reason || "현재 실행에서 지원하지 않습니다.";
      else if (capability.effect) $(`session-control-${action}-reason`).textContent = capability.effect;
    }
  } catch (err) {
    if (sessionControl === context && !err.staleAuth && !err.unauthorized) status.textContent = err.message || "실행 상태를 확인하지 못했습니다.";
  }
}
function confirmSessionAction(context, action) {
  if (sessionControl !== context || context.busy || (context.used && !terminationRecord(context.s)) ||
      (!context.preview?.capabilities?.[action]?.supported && !(action === "terminate" && context.pendingCleanup))) return;
  const confirmation = $("session-control-confirmation"); confirmation.hidden = false;
  const label = action === "terminate" ? "실행 종료" : "응답 중단";
  const confirm = button(label, "primary", () => executeSessionAction(context, action));
  confirm.id = "session-control-confirm";
  const effect = context.preview?.capabilities?.[action]?.effect || (action === "terminate" ? "원본 실행 종료를 확인하고 연결된 터미널과 목록을 정리합니다. 대화 기록은 남습니다." : "현재 생성 중인 응답을 멈춥니다. 대화 기록은 유지됩니다.");
  confirmation.replaceChildren(el("p", "", `${cardTitle(context.s)} · ${context.s.hostLabel || context.s.host}: ${effect}`),
    confirm, button("취소", "secondary", () => { confirmation.hidden = true; }));
  confirm.focus();
}
function sessionControlBusy(context, busy) {
  context.busy = busy;
  for (const item of $("session-control-dialog").querySelectorAll("button")) item.disabled = busy;
  if (!busy) for (const action of ["interrupt", "terminate"])
    $(`session-control-${action}`).disabled = action === "terminate" && terminationRecord(context.s) ? false
      : context.used || !context.preview?.capabilities?.[action]?.supported;
}
async function executeSessionAction(context, action) {
  if (sessionControl !== context || context.busy || (context.used && !(action === "terminate" && terminationRecord(context.s)))) return;
  context.used = true;
  sessionControlBusy(context, true);
  $("session-control-status").textContent = "요청 결과를 확인하고 있습니다…";
  try {
    const result = action === "terminate" ? await terminateAndCleanup(context) : await api("/api/session/action", {
      method: "POST", body: { source: context.source, action, targetProof: context.preview.targetProof, requestId: requestId() },
      authEpoch: context.authEpoch, csrfRetry: false });
    if (sessionControl !== context) return;
    $("session-control-status").textContent = action === "terminate" ? terminationCopy(result) : result.confirmed === true
      ? "현재 응답이 중단된 것을 확인했습니다."
      : result.reason || "처리 결과를 확인하지 못했습니다. 실행 상태를 다시 확인해 주세요. 자동으로 재요청하지 않습니다.";
    if (result.confirmed === true) {
      await window.SessionholicGoals?.refresh?.();
      poll(false);
    }
  } catch (err) {
    if (sessionControl === context && !err.staleAuth && !err.unauthorized)
      $("session-control-status").textContent = err.dispatchState === "not_started" && !err.terminationPending
        ? notStartedCopy(err)
        : "처리 결과를 확인하지 못했습니다. 실행 상태를 다시 확인해 주세요. 요청을 자동으로 다시 보내지 않습니다.";
  } finally {
    if (sessionControl === context) {
      $("session-control-confirmation").hidden = true;
      context.pendingCleanup = !!terminationRecord(context.s);
      if (context.pendingCleanup) $("session-control-terminate").textContent = "종료 결과 확인 · 남은 정리";
      sessionControlBusy(context, false);
      if (action === "terminate") scheduleTerminationRead(context);
    }
  }
}
async function archiveSessionWork(context, archived) {
  if (sessionControl !== context || context.busy) return;
  sessionControlBusy(context, true);
  try {
    await api("/api/session/archive", { method: "POST", body: { source: context.source, archived }, authEpoch: context.authEpoch });
    if (sessionControl !== context) return;
    $("session-control-status").textContent = archived ? "작업을 보관했습니다. 세션 실행은 계속됩니다." : "작업을 복원했습니다.";
    const archive = $("session-control-archive");
    const replacement = button(archived ? "보관 되돌리기" : "작업 보관", "secondary", () => archiveSessionWork(context, !archived));
    replacement.id = archive.id; archive.replaceWith(replacement);
    await window.SessionholicGoals?.refresh?.();
  } catch (err) {
    if (sessionControl === context && !err.staleAuth && !err.unauthorized) $("session-control-status").textContent = err.message;
  } finally { if (sessionControl === context) sessionControlBusy(context, false); }
}

// 목록에서 지우기 / 목록에 다시 표시 (session-removed; showing again clears a tidy from an end
// on the board too); the run is untouched.
async function tidySession(context, away) {
  if (sessionControl !== context || context.busy) return;
  sessionControlBusy(context, true);
  try {
    // Showing again clears both records whatever this sheet saw when it opened (each clear
    // is a no-op when there is nothing to clear).
    const source = seenSource(context.s);
    if (!away)
      await api("/api/session/tidy", { method: "POST", body: { source, tidied: false }, authEpoch: context.authEpoch });
    const result = await api("/api/session/remove", { method: "POST", body: { source, removed: away }, authEpoch: context.authEpoch });
    (state.removedLocal ||= new Map()).set(context.s.key, { removed: away, after: state.snapshot,
      version: Number.isInteger(result?.version) ? result.version : null });
    if (sessionControl !== context) return;
    if (!away) keepRestoredSession(context.s);
    $("session-control-status").textContent = away ? REMOVED_NOTE : "목록에 다시 표시합니다.";
    const tidy = $("session-control-tidy");
    const replacement = button(away ? "목록에 다시 표시" : "목록에서 지우기", "secondary", () => tidySession(context, !away));
    replacement.id = tidy.id; tidy.replaceWith(replacement);
    render();
    poll(false);
  } catch (err) {
    if (sessionControl === context && !err.staleAuth && !err.unauthorized) $("session-control-status").textContent = err.message;
  } finally { if (sessionControl === context) sessionControlBusy(context, false); }
}

function focusDetailBack() {
  $("detail").querySelector(".back")?.focus({ preventScroll: true });
}
function restoreSelectedCardFocus() {
  const card = state.selectedBotRequest
    ? [...$("groups").querySelectorAll(".bot-request-card")].find((node) => node.dataset.botRequestKey === state.selectedBotRequest)
    : [...$("groups").querySelectorAll(".card")].find((node) => node.dataset.sessionKey === state.selected);
  (card || $("home")).focus({ preventScroll: true });
}
function rememberConversationView() {
  flushChatDraft();
  const session = selectedSession();
  const list = $("messages");
  if (!session || !list || !list.conversationSource || !list.clientHeight || list.pendingView) return;
  const pinned = pinnedToEnd(list);
  let anchor = null;
  let occurrence = 0;
  let offset = 0;
  for (const item of list.conversationRows || []) {
    const box = rowBox(list, item.row);
    if (box && box.top + box.height > list.scrollTop) {
      anchor = item.key;
      const rows = list.conversationRows || [];
      occurrence = rows.slice(rows.indexOf(item) + 1).filter((row) => row.key === item.key).length;
      offset = box.top - list.scrollTop;
      break;
    }
  }
  state.conversationViews.set(conversationIdentity(session), {
    chromeVisible: state.chromeVisible, pinned, top: list.scrollTop, anchor, occurrence, offset,
  });
}
function restoreConversationView(list) {
  const view = list.pendingView;
  if (!view || !list.conversationRows?.length || !list.clientHeight) return;
  list.pendingView = null;
  list.pinned = view.pinned;
  if (view.pinned) {
    stickMessagesToEnd(list);
    return;
  }
  const matches = list.conversationRows.filter((item) => item.key === view.anchor);
  const item = matches[Math.max(0, matches.length - 1 - (view.occurrence || 0))];
  const box = item && rowBox(list, item.row);
  setMessagesScroll(list, box ? box.top - view.offset : view.top);
}
function select(key) {
  flushChatDraft();
  const previous = selectedSession(), entry = previous && state.chats.get(chatKey(sourceOf(previous)));
  const pending = state.selectionPending = { key };
  if (previous?.key !== key && entry?.composing) {
    const epoch = state.authEpoch, identity = conversationIdentity(previous);
    return commitChatComposition(entry).then((committed) => {
      if (state.selectionPending !== pending || epoch !== state.authEpoch ||
          conversationIdentity(selectedSession()) !== identity) return;
      state.selectionPending = null;
      if (!committed) { toast("입력 확정을 기다리고 있습니다. 입력창을 확인한 뒤 다시 이동해 주세요."); return; }
      if (selectableSession(key)) return select(key);
    });
  }
  state.selectionPending = null;
  // A keyboard entry (enterSession) still asks its pane for the input on a phone or an iPad.
  if (window.SessionholicWorkspace?.routeSession(key, { answer: state.answerOnOpen?.key === key, keyboard: state.inputFocusFor === key })) {
    // The visible conversation may live in a child document. Its parent's
    // Android Back still needs a list entry beneath it.
    if (mobileStartOnList() && !state.detailShown) { navigateView("detail"); setDetailShown(true); }
    return;
  }
  if (state.launchBusy) return;
  if (state.inlineTerminal && (state.inlineTerminal.key !== key || !inlineTerminalCurrent(state.inlineTerminal))) leaveInlineTerminal({ loadChat: false });
  state.launcherWorkspace = null;
  state.recoveryRun++;
  state.recoveryBusy = null;
  // Another session (a click, a notification) drops a keyboard entry's pending input focus.
  if (state.inputFocusFor !== key) state.inputFocusFor = null;
  // A docked terminal stays beside its own conversation; another one shows without it.
  if (state.docked && key !== state.dockBeside) undock();
  if (state.selected !== key) rememberConversationView();
  if (state.selected !== key) closeQuickReplies();
  const target = selectableSession(key) ||
    (state.selected === key ? heldSelectedSession() : null);
  // The window can advance while this conversation is open. Keep its exact
  // selector for the active pane without adding another row to the list.
  state.selectedHeld = target && recoveryIdentity(target) && (target.retained || conversationUUID(target.id) || target.sessionId)
    ? target : null;
  const bot = target && botRequestForNative(sourceOf(target));
  if (target && window.SessionholicWorkspace?.readingActive() !== false && sessionUnread(target)) markSeen(target);
  if (target) markOpened(target);
  state.selectedBotRequest = bot ? botGroupKey(bot) : null;
  const listChanged = target && prepareSessionListFor(target);
  if (listChanged && state.selected === key) renderSessionList(allSessions(), state.snapshot?.serverTime || Date.now() / 1000);
  const mobile = mobileStartOnList();
  const entering = mobile && !state.detailShown;
  if (entering) navigateView("detail");
  if (state.selected === key) {
    // Reopened after going back to the list (which stopped its polling): read it again.
    const reopening = !state.detailShown;
    // Moving this retained DOM through a hidden goal/session pane can reset its
    // scrollTop. Reapply the saved view only when reopening, not on a live click.
    if (!state.detailShown) {
      const list = $("messages");
      const session = selectedSession();
      const savedView = session && state.conversationViews.get(conversationIdentity(session));
      if (list && savedView) {
        list.pendingView = savedView;
        list.pinned = savedView.pinned;
        setChromeVisible(savedView.chromeVisible);
      }
    }
    setDetailShown(true, { direction: entering ? "push" : null, focus: mobile });
    const session = reopening && selectedSession();
    if (session && chatVisible()) loadChatState(session, true);
    if (session) syncSessionTerminal(session);
    return;
  }
  haptic("select");
  state.selected = key;
  stopChatPolling();
  state.detailFor = null;
  // The conversation read that render() starts checks this, so it is set
  // first; setDetailShown then switches the screen (and syncs live updates).
  const wasShown = state.detailShown;
  state.detailShown = true;
  render();
  state.detailShown = wasShown;
  setDetailShown(true, { direction: entering ? "push" : null, focus: mobile });
}
// What redraws an open conversation's header and reads it again. The device's list time counts
// only while the header says how old a stale list is: every listing of the device changed it.
function detailReadRevision(s) {
  return JSON.stringify([s.stale, s.phase, s.title, s.project, s.account, s.hostLabel, s.stale ? s.fetchedAt : null,
    s.cwd || null, s.sessionId || null, s.runtimeKnown, s.readOnly, s.initiator, s.initiatorName, s.initiatorEvidence,
    s.executionMode, s.transcriptAvailability, s.historyNotice, s.listedKind]);
}
function detailRevision(s) {
  return JSON.stringify([detailReadRevision(s), normalizedRuntimeReason(s.runtimeReason), normalizedRuntimeReason(s.runtimeReadReason),
    s.runtimeObservation || null, s.runtimeLastKnown || null, !!s.runtimeHeld]);
}
function refreshDetail(s) {
  // ACP 채팅이 쓰는 세션은 web/acp-chat.js가 이 자리를 그린다.
  if (window.SessionholicAcpChat?.detail?.(s)) { state.detailFor = null; return; }
  const revision = detailRevision(s);
  if (
    state.detailFor === s.key &&
    state.detailUpdatedAt === s.updatedAt &&
    state.detailRevision === revision
  )
    return;
  const fresh = state.detailFor !== s.key;
  let previousReadRevision;
  try { previousReadRevision = JSON.parse(state.detailRevision)?.[0]; } catch { /* first draw */ }
  const metadataOnly = !fresh && state.detailUpdatedAt === s.updatedAt && previousReadRevision === detailReadRevision(s);
  state.detailFor = s.key;
  state.detailUpdatedAt = s.updatedAt;
  state.detailRevision = revision;
  if (fresh) drawDetail(s);
  else patchDetailMetadata(s);
  if (metadataOnly) return;
  // A conversation opened: the ones not used for a while give back what was read for them.
  if (fresh) trimChatMemory(chatEntry(s));
  const reading = loadDetail(s, fresh);
  if (!fresh) return;
  // Its questions are read once as it opens (the sheet and a send read them again), after
  // the conversation itself: the host is not asked for both at once.
  const identity = conversationIdentity(s);
  const questions = () => {
    const shown = selectedSession();
    if (shown && conversationIdentity(shown) === identity && state.detailFor === shown.key) loadQuestions(shown);
  };
  reading.then(questions, questions);
}
function detailMetaChildren(s) {
  const [label, tone] = BADGES[s.runtimeKnown === false ? "unknown" : s.phase] || ["상태 확인 필요", "gray"];
  return [el("span", `badge ${tone}`, label),
    el("span", null, [AGENTS[s.agent], s.account, s.hostLabel].filter(Boolean).join(" · ")),
    el("span", null, initiatorLabel(s)), ...(sessionOneShot(s) ? [el("span", "detail-execution", "일회성 실행")] : []), el("span", null, clock(s.updatedAt)),
    // Why a PC record's state is what it is (its project server off, a codex exec running).
    ...(typeof s.runtimeReason === "string" && s.runtimeReason ? [el("span", "detail-runtime", s.runtimeReason)] : []),
    ...(s.runtimeReadReason ? [el("span", "detail-runtime", `이번 조회: ${s.runtimeReadReason}`)] : []),
    ...runtimeEvidenceChildren(s)];
}
function runtimeEvidenceChildren(s) {
  const labels = { project_app_server: "프로젝트 서버", claude_registry_process: "Claude 프로세스", exec_writer_lock: "실행 기록 잠금",
    external_cli_open: "외부 CLI", saved_record: "저장 기록", unsupported: "실행 확인 불가" };
  const observed = s.runtimeDisplayObservation || s.runtimeLastKnown || s.runtimeObservation;
  if (!observed) return [];
  const age = Math.max(0, Math.floor(runtimeNow() - observed.observedAt));
  const when = age < 60 ? `${age}초 전` : `${Math.floor(age / 60)}분 전`;
  const previous = !s.runtimeDisplayObservation || s.runtimeHeld;
  const phase = observed.known ? BADGES[observed.phase]?.[0] : null;
  return [el("span", "detail-runtime-evidence", `${previous ? "이전 확인" : "확인"}: ${when} · ${labels[observed.evidence] || "실행 확인 불가"}${previous && phase ? ` · ${phase}` : ""}`)];
}
function patchDetailMetadata(s) {
  const pane = $("detail");
  if (pane.dataset.key !== s.key) return;
  keepReadingPlace(() => patchDetailHead(pane, s));
}
function patchDetailHead(pane, s) {
  const title = pane.querySelector(".detail-title");
  const eyebrow = pane.querySelector(".detail-project");
  if (title) title.textContent = s.title || "제목 없는 작업";
  const pin = $("detail-pin");
  if (pin) { pin.textContent = sessionPinned(s) ? "★ 고정 해제" : "☆ 상단 고정"; pin.setAttribute("aria-pressed", String(sessionPinned(s))); }
  if (eyebrow) eyebrow.textContent = s.project || "";
  pane.querySelector(".detail-meta")?.replaceChildren(...detailMetaChildren(s));
  let note = pane.querySelector(".stale-notice");
  if (s.stale) {
    if (!note) {
      note = el("div", "stale-notice");
      pane.querySelector(".detail-head")?.after(note);
    }
    note.textContent = `${s.hostLabel}에 연결되지 않았습니다. ${s.fetchedAt ? `${ago(s.fetchedAt)} 확인한` : "저장된"} 정보입니다.`;
  } else note?.remove();
  const route = pane.querySelector(".chat-route");
  if (route) route.textContent = `${s.hostLabel || s.host} · ${AGENTS[s.agent] || s.agent} · ${sessionAccountLabel(s)}`;
  renderDetailTerminal(s);
}
async function loadDetail(s, fresh = false) {
  const run = ++state.detailRun;
  const authEpoch = state.authEpoch;
  const identity = conversationIdentity(s);
  const entry = chatEntry(s);
  const stateEpoch = entry.stateEpoch;
  const viewCurrent = () => run === state.detailRun && authEpoch === state.authEpoch &&
    state.authenticated && state.selected === s.key && conversationIdentity(selectedSession()) === identity &&
    stateEpoch === entry.stateEpoch;
  if (claudeWithoutId(s) && !s.sessionId) {
    // Nothing to read yet: one notice, no request that can only fail.
    renderMessages(s, [], "", fresh);
    conversationSyncNotice(s, "");
    updateChatComposer(entry);
    return;
  }
  const cached = entry.conversation;
  const usableCache = cached && cached.authEpoch === authEpoch && cached.identity === identity;
  if (usableCache) {
    renderMessages(s, cached.messages, "", fresh);
    // Said when it opens. A read again behind an open conversation (its device listed anew,
    // the session updated) keeps the line it has: a line shown and gone moved the reader's text.
    if (fresh) conversationSyncNotice(s, "checking");
  }
  if (networkOffline() || !chatVisible()) {
    conversationSyncNotice(s, "stale");
    if (!usableCache && networkOffline()) renderMessages(s, null, "오프라인입니다. 연결 후 대화를 다시 확인해 주세요.");
    return;
  }
  const live = await loadChatState(s, true, { join: true });
  if (!viewCurrent()) return;
  if (live?.status === "success" && chatReadSupported(entry, live.data)) {
    conversationSyncNotice(s, live.data.stale ? "stale" : "");
    return;
  }
  const params = new URLSearchParams({
    ...sourceOf(s),
    id: s.agent === "claude" ? s.sessionId || s.id : s.id,
  });
  const fallbackSnapshot = entry.conversation;
  try {
    const data = await api(`/api/read?${params}`, { authEpoch });
    if (!viewCurrent()) return;
    if (entry.conversation !== fallbackSnapshot && chatReadSupported(entry)) return;
    const messages = data.messages || [];
    rememberConversation(s, messages, data);
    if (!data.error && data.executionMode === "one-shot" && entry.error !== entry.inputError) entry.error = "";
    // The host said its daemon is off even if the list read just before did not.
    const shown = data.code === "app_server_off" ? { ...s, appServer: "off" } : s;
    renderMessages(shown, messages, data.error || "", fresh && !usableCache);
    updateReadNotice(data);
    conversationSyncNotice(s, data.error ? "failed" : data.stale ? "stale" : "");
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth && viewCurrent()) {
      if (entry.conversation !== fallbackSnapshot && chatReadSupported(entry)) return;
      renderMessages(s, null, err.message);
      conversationSyncNotice(s, "failed");
    }
  }
}

function drawDetail(s) {
  if (state.inlineTerminal) leaveInlineTerminal({ loadChat: false });
  if ($("board-status")) $("board-status").open = false;
  // The questions sheet belongs to the conversation drawn before.
  if ($("questions-dialog")?.open) closeSheet("questions-dialog");
  const pane = $("detail");
  pane.replaceChildren();
  pane.dataset.key = s.key;
  const head = el("div", "detail-head");
  head.id = "detail-head";
  const back = button("←", "back", backToList);
  back.setAttribute("aria-label", "대화에서 돌아가기");
  head.append(back);
  const titles = el("div", "detail-titles");
  titles.append(
    el("h1", "detail-title", s.title || "제목 없는 작업"),
    el("span", "detail-device", s.hostLabel || s.host || "기기 미확인"),
    el("span", "detail-project", s.project || ""),
  );
  const modelSummary = el("span", "chat-model-summary", "모델·에포트 확인 중…");
  modelSummary.id = "chat-model-summary";
  titles.append(modelSummary);
  const settings = el("div", "chat-model-controls");
  for (const kind of ["model", "effort"]) {
    const control = button("확인 중…", "chat-model-control", () => openChatSettings(chatEntry(s), kind));
    control.id = `chat-${kind}-control`;
    control.setAttribute("aria-label", `${kind === "model" ? "모델" : "에포트"} 확인 중`);
    control.setAttribute("aria-expanded", "false");
    for (const type of ["pointerdown", "mousedown"]) control.addEventListener(type, (event) => {
      if (touchDevice() && editingText()) event.preventDefault();
    });
    settings.append(control);
  }
  const selectionNote = el("span", "chat-model-selection-note");
  selectionNote.id = "chat-model-selection-note";
  selectionNote.setAttribute("role", "status");
  selectionNote.hidden = true;
  settings.append(selectionNote);
  const meta = el("div", "detail-meta");
  meta.append(...detailMetaChildren(s));
  // Shown while this session has a live board terminal (renderDetailTerminal);
  // without one, the composer's own "터미널 열기" stays the way to open it.
  const terminal = el("div", "detail-terminal");
  terminal.id = "detail-terminal";
  terminal.hidden = true;
  const goTerminal = button("터미널로", "detail-terminal-open", () => goToSessionTerminal(s.key));
  goTerminal.id = "detail-terminal-open";
  const mark = terminalMark("detail-terminal-mark");
  mark.hidden = false;
  terminal.append(mark, goTerminal);
  titles.append(meta, terminal);
  head.append(titles);
  head.append(settings);
  const headActions = el("div", "detail-head-actions");
  const reload = button("↻", "detail-reload icon-button", hardReload);
  reload.id = "detail-reload";
  reload.title = "캐시 지우고 앱 새로고침";
  reload.setAttribute("aria-label", "캐시 지우고 앱 새로고침");
  reload.disabled = !!state.hardReloadBusy;
  for (const type of ["pointerdown", "mousedown"]) reload.addEventListener(type, (event) => {
    if (touchDevice() && editingText()) event.preventDefault();
  });
  headActions.append(reload);
  const focusToggle = button("집중", "focus-toggle quiet", toggleChrome);
  focusToggle.id = "focus-toggle";
  // Keep the keyboard and compact header still until the click lands.
  focusToggle.addEventListener("pointerdown", (event) => event.preventDefault());
  focusToggle.setAttribute("aria-pressed", "false");
  headActions.append(focusToggle);
  const sessionMenu = button("⋯", "detail-session-menu icon-button", () => {
    const current = selectedSession();
    if (!current || current.key !== s.key || conversationIdentity(current) !== conversationIdentity(s)) return;
    const rect = sessionMenu.getBoundingClientRect?.();
    openSessionMenu(current, { trigger: sessionMenu, at: rect ? { x: rect.right - 260, y: rect.bottom + 6 } : null });
  });
  sessionMenu.id = "detail-session-menu";
  sessionMenu.title = "세션 메뉴";
  sessionMenu.setAttribute("aria-label", "세션 메뉴");
  sessionMenu.setAttribute("aria-haspopup", "dialog");
  for (const type of ["pointerdown", "mousedown"]) sessionMenu.addEventListener(type, (event) => event.preventDefault());
  headActions.append(sessionMenu);
  head.append(headActions);
  window.SessionholicGoals?.attachSessionDetail?.(s, head);
  pane.append(head, buildDetailModeTabs(s));
  const terminalHost = el("div", "detail-terminal-host"); terminalHost.id = "detail-terminal-host";
  terminalHost.setAttribute("role", "tabpanel"); terminalHost.setAttribute("aria-labelledby", "detail-mode-terminal");
  terminalHost.hidden = true; pane.append(terminalHost);
  const connection = el("div", "session-terminal-empty"); connection.id = "session-terminal-empty";
  const connectionText = el("p"); connectionText.id = "session-terminal-empty-text";
  const connect = button("터미널 열기", "primary", () => {
    const selected = selectedSession();
    if (selected?.key === s.key && conversationIdentity(selected) === conversationIdentity(s)) openChatTerminal(selected);
  });
  connect.id = "session-terminal-connect";
  connection.append(connectionText, connect); terminalHost.append(connection);
  const relations = el("details", "session-relations"); relations.id = "session-relations"; relations.hidden = true;
  pane.append(relations);
  renderDetailTerminal(s);
  if (s.stale)
    pane.append(
      el(
        "div",
        "stale-notice",
        `${s.hostLabel}에 연결되지 않았습니다. ${s.fetchedAt ? `${ago(s.fetchedAt)} 확인한` : "저장된"} 정보입니다.`,
      ),
    );
  const bar = el("div", "conversation-bar");
  const conversationActions = el("div", "conversation-actions");
  const manage = button("세션 관리", "", (event) => {
    if (state.authenticated && state.selected === s.key) manageSession(s, event.currentTarget);
  });
  manage.id = "detail-manage-session";
  const pin = button(sessionPinned(s) ? "★ 고정 해제" : "☆ 상단 고정", "", () => pinSession(selectedSession() || s));
  pin.id = "detail-pin"; pin.setAttribute("aria-pressed", String(sessionPinned(s)));
  conversationActions.append(pin);
  if (window.SessionholicLabels?.eligible?.(s)) {
    const editTitle = button("제목 수정", "", (event) => {
      if (state.selected === s.key) window.SessionholicLabels.open(selectedSession() || s, event.currentTarget);
    });
    editTitle.id = "detail-edit-title";
    conversationActions.append(editTitle);
  }
  conversationActions.append(manage, button("맨 아래 ↓", "", () => scrollMessagesToEnd()));
  bar.append(el("strong", null, "최근 대화"), conversationActions);
  const list = el("div", "messages");
  list.id = "messages";
  // Focusable by script only: a keyboard entering a session without an input lands here.
  list.tabIndex = -1;
  const savedView = state.conversationViews.get(conversationIdentity(s));
  list.pendingView = savedView || null;
  list.pinned = savedView ? savedView.pinned : true;
  list.lastScrollTop = 0;
  observeMessages(list);
  list.setAttribute("aria-label", "최근 대화 읽기");
  list.setAttribute("role", "tabpanel"); list.setAttribute("aria-labelledby", "detail-mode-chat");
  const loading = progress("대화를 불러오고 있습니다…");
  loading.classList?.add?.("conversation-loading");
  loading.setAttribute?.("role", "status");
  list.append(loading);
  const sync = el("p", "conversation-sync-notice");
  sync.id = "conversation-sync-notice";
  sync.hidden = true;
  sync.setAttribute("role", "status");
  const jump = button("↓", "jump-bottom", () => {
    const question = offscreenPrompt(list);
    if (!question) return scrollMessagesToEnd();
    setMessagesScroll(list, question.top - 8);
    list.pinned = messagesAtEnd(list);
    list.promptCard.focus({ preventScroll: true });
    rememberConversationView();
    renderJump();
  });
  jump.id = "jump-bottom";
  jump.hidden = true;
  jump.setAttribute("aria-label", "대화 맨 아래로");
  list.addEventListener("scroll", () => readingScroll(list), { passive: true });
  bindMessageGestures(list);
  // A conversation opens in focus mode; the same tab reopening it keeps how it was left.
  state.chromeVisible = savedView ? savedView.chromeVisible : !CONVERSATION_OPENS_FOCUSED;
  pane.classList?.remove("is-reading");
  pane.classList?.remove("is-typing");
  // Shown once on a touch screen, the first time the bars are folded away.
  const hint = el("p", "tap-hint", "화면을 탭하면 메뉴가 나타나요");
  hint.id = "tap-hint";
  hint.hidden = true;
  hint.setAttribute("role", "status");
  const prompt = el("section", "chat-prompt");
  prompt.id = "chat-prompt";
  prompt.tabIndex = -1;
  prompt.hidden = true;
  prompt.setAttribute("aria-live", "polite");
  list.promptCard = prompt;
  list.append(prompt);
  // 내 질문: between the sync line and the conversation, also in 집중 모드 (not for a bot's chat).
  const bot = sessionCategoryOf(s) === "bot";
  const context = el("details", "work-context"); context.id = "work-context"; context.hidden = true;
  pane.append(bar, ...(bot ? [] : [context]), sync, ...(bot ? [] : [buildQuestionPin()]), list, jump, hint,
    ...(bot ? [botWatchNotice(s)] : [buildChatComposer(s)]));
  setChromeVisible(state.chromeVisible);
  renderSessionRelations(s);
  renderDetailMode();
  syncCompactSessionLayout();
  // Reuse an already running, proven connection only. Selecting or reading a
  // conversation must never create/resume a native CLI as a side effect.
  queueMicrotask(() => syncSessionTerminal(s));
  if (!state.chromeVisible && touchDevice()) showTapHint();
}
function renderSessionRelations(s, sessions = allSessions(), relationIndex = null) {
  const api = window.SessionholicRelations, host = $("session-relations");
  if (!api || !host || $("detail").dataset.key !== s.key) return;
  const index = relationIndex || api.buildRelationIndex(sessions);
  const revision = api.relationRevision(index, s);
  if (host.relationRevision === revision) return;
  host.relationRevision = revision;
  const relations = api.relationsFor(index, s);
  const parent = relations.parent, children = relations.children, ownerIdentity = conversationIdentity(s), authEpoch = state.authEpoch;
  if (host.childOwner !== ownerIdentity || host.childEpoch !== authEpoch) {
    host.childPanels = new Map(); host.childOwner = ownerIdentity; host.childEpoch = authEpoch;
  }
  host.hidden = parent.status === "none" && !children.length && !relations.ambiguous;
  if (host.hidden) return;
  const summary = el("summary", null, `관련 작업${children.length ? ` · 하위 ${children.length}개` : ""}`);
  const body = el("div", "session-relations-body");
  const openRelated = (target) => {
    if (!state.authenticated || authEpoch !== state.authEpoch || state.selected !== s.key || conversationIdentity(selectedSession()) !== ownerIdentity) return;
    const identity = api.sessionIdentity(target), matches = allSessions().filter((row) => api.sessionIdentity(row) === identity);
    if (matches.length !== 1 || conversationIdentity(matches[0]) !== conversationIdentity(target)) {
      toast("작업의 연결 정보가 바뀌었습니다. 관련 작업을 다시 확인해 주세요."); return;
    }
    select(matches[0].key);
  };
  const row = (label, relation) => {
    const target = relation.session, line = el("div", "session-relation");
    line.append(el("span", "session-relation-label", label));
    if (relation.status === "linked" && target) {
      const go = button(target.title || "제목 없는 작업", "session-relation-link", () => openRelated(target));
      go.setAttribute("aria-label", `${label}: ${target.title || "제목 없는 작업"} 열기`);
      line.append(go, el("span", "session-relation-phase", BADGES[target.runtimeKnown === false ? "unknown" : target.phase]?.[0] || "상태 확인 필요"));
      if (label === "하위 작업") {
        const key = conversationIdentity(target);
        if (!host.childPanels.has(key)) host.childPanels.set(key, childResultPanel(s, target, openRelated));
        line.append(host.childPanels.get(key));
      }
    } else {
      const copy = { missing: "현재 목록 밖에 있어 확인할 수 없습니다.", ambiguous: "같은 식별자가 여럿이라 확인할 수 없습니다.",
        unresolved: "원본 관계를 확인하지 못했습니다.", self_reference: "자기 자신을 가리켜 이동할 수 없습니다.", cycle: "순환 관계라 이동할 수 없습니다." };
      line.append(el("span", "session-relation-unresolved", copy[relation.status] || "관계를 확인하지 못했습니다."));
    }
    return line;
  };
  if (relations.ambiguous) body.append(el("p", null, "같은 식별자가 여럿이라 작업 관계를 확인할 수 없습니다."));
  if (parent.status !== "none") body.append(row("상위 작업", parent));
  for (const child of children) body.append(row("하위 작업", child));
  const retained = new Set(children.map((r) => conversationIdentity(r.session)));
  for (const key of host.childPanels.keys()) if (!retained.has(key)) host.childPanels.delete(key);
  keepReadingPlace(() => host.replaceChildren(summary, body));
}
let childResultReads = 0;
function childResultPanel(parent, child, openRelated) {
  const panel = el("details", "session-child-result"), body = el("div", "session-child-result-body");
  const summary = el("summary", null, "결과 보기");
  const identity = conversationIdentity(parent), childIdentity = conversationIdentity(child), epoch = state.authEpoch;
  const valid = () => state.authenticated && epoch === state.authEpoch && state.selected === parent.key &&
    conversationIdentity(selectedSession()) === identity &&
    allSessions().filter((r) => conversationIdentity(r) === childIdentity).length === 1 &&
    window.SessionholicRelations.relationsFor(window.SessionholicRelations.buildRelationIndex(allSessions()), parent)
      .children.some((r) => r.status === "linked" && conversationIdentity(r.session) === childIdentity);
  let busy = false;
  const read = async () => {
    if (busy || !valid()) return;
    if (childResultReads >= 2) { body.textContent = "다른 결과를 읽는 중입니다. 잠시 후 다시 펼쳐 주세요."; return; }
    busy = true; childResultReads++; body.textContent = "결과를 읽는 중…";
    try {
      const result = await api("/api/chat/state", { method: "POST", body: { source: sourceOf(child) }, authEpoch: epoch });
      if (!valid() || !panel.open) return;
      const projection = window.SessionholicContext?.project(result.messages, { stale: result.stale, fetchedAt: Date.now() / 1000 });
      if (!projection) return;
      const output = el("div"), answer = projection.lastResult;
      output.append(el("p", "session-child-status", `조회 상태 · ${BADGES[result.runtimeKnown === false ? "unknown" : result.phase]?.[0] || "확인 필요"}`));
      output.append(el("p", null, answer?.text || "최근 요청 뒤 저장된 답변이 아직 없습니다."));
      const evidence = window.SessionholicContext?.collectEvidence(result.messages) || [];
      for (const item of evidence.slice(0, 5)) {
        for (const artifact of item.artifacts) output.append(el("p", "session-child-status", `답변에 명시된 ${artifact.type === "link" ? "링크" : "파일"} · ${artifact.target}`));
        if (item.verification) output.append(el("p", "session-child-status", `답변의 검증 기록 · ${item.verification}`));
      }
      if (answer?.ts) output.append(el("small", null, `답변 기록 시각 · ${new Date(answer.ts * 1000).toLocaleString("ko-KR")}`));
      output.append(el("small", null, `불러온 대화에서 발췌 · 작업 완료 여부는 원문에서 확인하세요.${projection.scope.stale ? " 최신 내용 미확인." : ""}`));
      output.append(button("원문 대화 열기", "work-context-origin", () => { if (valid()) openRelated(child); }));
      output.append(button("다시 확인", "work-context-origin", read));
      keepReadingPlace(() => body.replaceChildren(output));
      panel.loaded = true;
    } catch {
      if (valid()) body.replaceChildren(el("p", null, "결과를 읽지 못했습니다."), button("다시 확인", "work-context-origin", read));
    } finally { busy = false; childResultReads--; }
  };
  panel.addEventListener("toggle", () => panel.open && !panel.loaded ? read() : null);
  panel.append(summary, body);
  return panel;
}
function renderWorkContext(s, entry, messages) {
  const api = window.SessionholicContext, host = $("work-context");
  if (!api || !host || !entry || !currentChat(entry) || $("detail").dataset.key !== s.key || sessionCategoryOf(s) === "bot") return;
  const cached = entry.conversation, identity = conversationIdentity(s), authEpoch = state.authEpoch;
  const meta = cached?.identity === identity && cached.authEpoch === authEpoch ? cached : {};
  const projection = api.project(messages, { ...meta, stale: !!s.stale || !!meta.stale, offline: networkOffline() });
  const revision = JSON.stringify([identity, projection]);
  if (host.contextRevision === revision) return;
  host.contextRevision = revision; host.hidden = !messages?.length;
  if (host.hidden) return;
  const body = el("div", "work-context-body"), scope = projection.scope;
  const limitations = [scope.olderOmitted ? "이전 대화 일부 제외" : null, scope.truncated ? "긴 메시지 일부 생략" : null,
    scope.offline ? "오프라인 저장 내용" : scope.stale ? "최신 내용 미확인" : null].filter(Boolean);
  body.append(el("p", "work-context-scope", `불러온 대화 ${scope.messageCount}개에서 발췌${limitations.length ? ` · ${limitations.join(" · ")}` : ""}. 완료 여부는 원문에서 확인하세요.`));
  for (const [key, label, limit, empty] of [["lastRequest", "최근 요청", 180, "불러온 범위에 요청이 없습니다."],
    ["lastResult", "저장된 답변", 260, "최근 요청 뒤 저장된 답변이 아직 없습니다."],
    ["next", "명시한 다음 행동", 180, "대화에 명시된 다음 행동이 없습니다."]]) {
    const excerpt = projection[key], section = el("div", "work-context-item"); section.append(el("strong", null, label));
    if (!excerpt) section.append(el("p", "work-context-empty", empty));
    else {
      const clipped = Array.from(excerpt.text).slice(0, limit).join("");
      section.append(el("p", null, clipped + (clipped.length < excerpt.text.length || excerpt.truncated ? "…" : "")));
      const message = messages[excerpt.index];
      section.append(button("원문 위치", "work-context-origin", () => {
        if (!state.authenticated || authEpoch !== state.authEpoch || !currentChat(entry) || conversationIdentity(selectedSession()) !== identity) return;
        openContextExcerpt(s, entry, excerpt, message);
      }));
    }
    body.append(section);
  }
  const evidence = projection.evidence;
  if (evidence?.artifacts.length || evidence?.verification) {
    const section = el("div", "work-context-item work-context-evidence");
    section.append(el("strong", null, "답변에 명시된 결과 근거"));
    section.append(el("p", "work-context-scope", "답변에서 발췌한 자료입니다. 파일 존재·테스트 통과 여부는 별도 확인이 필요합니다."));
    for (const artifact of evidence.artifacts) {
      if (artifact.type === "link") {
        const link = el("a", "work-context-origin", artifact.label); link.href = artifact.target;
        link.target = "_blank"; link.rel = "noopener noreferrer"; section.append(link);
      } else section.append(button(`${artifact.label} · 원문`, "work-context-origin", () => {
        if (state.authenticated && authEpoch === state.authEpoch && currentChat(entry) && conversationIdentity(selectedSession()) === identity)
          openContextExcerpt(s, entry, projection.lastResult, messages[projection.lastResult.index]);
      }));
    }
    if (evidence.verification) section.append(el("p", "work-context-verification", `답변의 검증 기록\n${evidence.verification}`));
    body.append(section);
  }
  keepReadingPlace(() => host.replaceChildren(el("summary", null, "작업 맥락"), body));
}
function openContextExcerpt(s, entry, excerpt, message) {
  const list = $("messages"), anchor = excerpt.anchor;
  const rows = list.conversationSource === chatKey(entry.source) ? list.conversationRows || [] : [];
  const exact = rows.filter((item) => item.message === message || anchor && item.message.bodyHash === anchor.bodyHash &&
    item.message.recordOffset === anchor.recordOffset || !anchor && item.message.role === message?.role &&
    item.message.text === message?.text && item.message.ts === message?.ts);
  if (exact.length === 1) {
    const row = exact[0].row, box = rowBox(list, row);
    list.pendingView = null; list.pinned = false;
    setMessagesScroll(list, Math.max(0, (box?.top || 0) - 8)); row.tabIndex = -1; row.focus?.({ preventScroll: true });
    rememberConversationView(); renderJump(); return;
  }
  if (!anchor) { toast("이 발췌의 원문 위치를 현재 대화에서 확인하지 못했습니다. 대화를 다시 확인해 주세요."); return; }
  entry.historyPreview = { source: questionSource(s), ...anchor, snippet: message?.text || excerpt.text,
    fullLength: message?.fullLength, ts: excerpt.ts, label: "작업 맥락 · 저장 기록", item: null };
  historyPreviewRow(s, entry); refreshConversationView(entry); showHistoryPreview(entry);
  return loadLongMessage(s, entry.historyPreview.item);
}
// Questions and approvals drawn by the CLI in the board's terminal, answered
// here with the same keys a person would press. Nothing is sent until the
// second, explicit tap, and the server rechecks the exact menu first.
const AGENT_NAMES = { claude: "Claude", codex: "Codex" };
const PROMPT_INLINE_OPTIONS = 4;
const PROMPT_TEXT_LIMIT = 256;
const PROMPT_REFUSED = new Set(["prompt_changed", "terminal_unavailable", "terminal_required", "claude_pane_unavailable", "busy"]);
function promptRequestCopy(request) {
  if (request?.status === "answered") return "선택 전달을 확인했습니다.";
  if (request?.status === "not_found") return "저장된 전달 결과를 찾지 못했습니다. 자동으로 다시 보내지 않습니다. 터미널에서 확인해 주세요.";
  return "선택 전달 결과를 확인하지 못했습니다. 같은 선택을 다시 보내지 않고 상태를 확인합니다.";
}
function renderPrompt(s, data, selected = selectedSession() || null) {
  const card = $("chat-prompt");
  if (!card || !currentChat(chatEntry(s), selected)) return;
  if (sessionRecordOnly(s)) {
    card.hidden = true; card.chooseNumber = null;
    renderJump();
    return;
  }
  const entry = chatEntry(s);
  const prompt = data?.prompt && Array.isArray(data.prompt.options) &&
    (data.prompt.options.length || Number.isInteger(data.prompt.textNumber)) ? data.prompt : null;
  const receipt = entry.promptRequest;
  const sameRequest = !!prompt && receipt?.fingerprint === prompt.fingerprint;
  // A receipt guards that exact choice against resending; it is not evidence
  // that the CLI is still waiting. Show it only with the matching live question.
  const unresolved = sameRequest && receipt.status !== "answered";
  const openable = !prompt && data?.promptOpenable === true && data?.phase === "needs_input";
  const asked = state.answerOnOpen;
  if (asked?.key === s.key && (prompt || Date.now() > asked.until)) state.answerOnOpen = null;
  else if (asked?.key === s.key && openable && !unresolved && !entry.promptBusy && !entry.promptNote && !networkOffline()) {
    state.answerOnOpen = null;
    Promise.resolve().then(() => promptAction(s, { action: "open" }));
  }
  if (!prompt && !openable) {
    card.hidden = true;
    card.chooseNumber = null;
    card.dataset.fingerprint = "";
    card.dataset.question = "";
    entry.promptChoice = null;
    // A note belongs to the question it was written for.
    entry.promptNote = "";
    renderJump();
    return;
  }
  const question = prompt ? prompt.fingerprint : "open";
  if (card.dataset.question && card.dataset.question !== question) entry.promptNote = "";
  const blocks = typeof AgentBlocks !== "undefined";
  // A choice block keeps what is picked inside it: a cursor moved in the terminal does not redraw it.
  const revision = JSON.stringify([question, blocks ? promptChoicesAnswerable(prompt) : prompt?.current, prompt?.textNumber,
    prompt?.draft, entry.promptChoice?.number, !!entry.promptBusy,
    entry.promptNote, receipt?.requestId, receipt?.status, openable, blocks ? promptAsk(prompt, data?.messages) : null]);
  const active = document.activeElement;
  const focusedText = hasClass(active, "chat-prompt-text-input") && card.dataset.question === question;
  if (focusedText && active.promptComposing) return;
  const appeared = card.hidden || card.dataset.question !== question;
  const list = $("messages");
  // Check before revealing the card, while the end still means the end of the transcript.
  const follow = appeared && pinnedToEnd(list);
  card.hidden = false;
  card.dataset.question = question;
  if (appeared) revealChrome();
  if (card.dataset.fingerprint === revision) return;
  card.dataset.fingerprint = revision;
  if (entry.promptChoice && entry.promptChoice.fingerprint !== prompt?.fingerprint) entry.promptChoice = null;
  // The choice that had the keyboard focus keeps it across this redraw (or the one an arrow moved to).
  const focusedNumber = Number(document.activeElement?.dataset?.promptNumber) || null;
  const focusNumber = entry.promptFocus ?? focusedNumber;
  entry.promptFocus = null;
  const head = el("div", "chat-prompt-head");
  head.append(el("strong", null, prompt ? `${AGENT_NAMES[prompt.agent] || "에이전트"}가 답을 기다려요` : "답이 필요한 상태입니다"));
  const terminal = button("터미널", "chat-prompt-terminal", () => openChatTerminal(s));
  head.append(terminal);
  const nodes = [head];
  const replace = () => {
    const start = focusedText ? active.selectionStart : null, end = focusedText ? active.selectionEnd : null;
    card.replaceChildren(...nodes);
    if (focusedText) {
      const next = card.querySelector?.(".chat-prompt-text-input");
      next?.focus?.({ preventScroll: true });
      if (start != null) next?.setSelectionRange?.(start, end);
      keepPromptTextVisible();
    }
    if (follow) keepAtEnd(list);
    renderJump();
  };
  if (unresolved) nodes.push(el("p", "chat-prompt-note", promptRequestCopy(receipt)));
  if (!prompt) {
    card.chooseNumber = null;
    if (openable) {
      nodes.push(el("p", "chat-prompt-note", "질문 화면을 불러오면 여기서 바로 고를 수 있습니다."));
      const open = button(entry.promptBusy ? "불러오는 중…" : "질문 불러오기", "primary", () => promptAction(s, { action: "open" }));
      open.disabled = !!entry.promptBusy || networkOffline(); nodes.push(open);
    }
    // Why the last "질문 불러오기" did not work.
    if (entry.promptNote) nodes.push(el("p", "chat-prompt-note", entry.promptNote));
    replace();
    return;
  }
  if (blocks) {
    nodes.push(...promptBlockNodes(s, entry, card, prompt, receipt, sameRequest, data?.messages));
    nodes.push(...promptExtraNodes(s, entry, prompt, sameRequest));
    replace();
    return;
  }
  if (prompt.question) {
    const question = el("pre", "chat-prompt-question", prompt.question);
    nodes.push(question);
  }
  const selectable = !prompt.multi && promptChoicesAnswerable(prompt);
  const choices = prompt.options.filter((option) => !option.extra);
  // A hardware keyboard's 1–9 (promptKeydown): the same choice as a tap,
  // among every option (the sheet's too); false when there is no such one.
  card.chooseNumber = selectable && !sameRequest ? (number) => {
    const option = choices.find((item) => item.number === number);
    if (!option || entry.promptBusy || !currentChat(entry) || card.dataset.question !== prompt.fingerprint) return false;
    if (entry.promptChoice?.number !== option.number) {
      entry.promptChoice = { fingerprint: prompt.fingerprint, number: option.number };
      haptic("select");
      renderPrompt(s, entry.data);
    }
    return true;
  } : null;
  const options = el("div", "chat-prompt-options");
  options.setAttribute("role", "radiogroup");
  // A long menu keeps the card short: the first few choices (and the chosen
  // one) inline, every choice in a sheet.
  const many = selectable && choices.length > PROMPT_INLINE_OPTIONS + 1;
  const inline = many ? choices.filter((option, index) => index < PROMPT_INLINE_OPTIONS ||
    option.number === entry.promptChoice?.number) : choices;
  const items = new Map();
  for (const [index, option] of inline.entries()) {
    const chosen = entry.promptChoice?.number === option.number;
    const item = button("", `chat-prompt-option${chosen ? " is-chosen" : ""}${option.number === prompt.current ? " is-current" : ""}`, () => {
      if (!selectable || entry.promptBusy || sameRequest) return;
      entry.promptChoice = { fingerprint: prompt.fingerprint, number: option.number };
      haptic("select");
      renderPrompt(s, entry.data);
    });
    item.setAttribute("role", "radio");
    item.setAttribute("aria-checked", String(chosen));
    item.disabled = !selectable || !!entry.promptBusy || sameRequest;
    // One stop in the tab order; arrows move the choice, as in any radio group.
    item.dataset.promptNumber = String(option.number);
    item.tabIndex = (entry.promptChoice ? chosen : index === 0) ? 0 : -1;
    item.addEventListener?.("keydown", (event) => {
      const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[event.key];
      if (!step || !selectable || entry.promptBusy || sameRequest) return;
      event.preventDefault?.();
      const next = inline[(index + step + inline.length) % inline.length];
      entry.promptChoice = { fingerprint: prompt.fingerprint, number: next.number };
      entry.promptFocus = next.number;
      haptic("select");
      renderPrompt(s, entry.data);
    });
    items.set(option.number, item);
    item.append(el("span", "chat-prompt-number", String(option.number)), el("span", "chat-prompt-label", option.label));
    if (option.detail) item.append(el("span", "chat-prompt-detail", option.detail));
    options.append(item);
  }
  if (choices.length) nodes.push(options);
  if (many) {
    const all = button(`선택지 ${choices.length}개 모두 보기`, "chat-prompt-more", () => {
      if (entry.promptBusy) return;
      openActionSheet({ eyebrow: "선택지", title: prompt.question ? prompt.question.split("\n")[0] : "선택지를 고르세요",
        trigger: all, actions: choices.map((option) => ({
          label: `${option.number}. ${option.label}${entry.promptChoice?.number === option.number ? " · 선택됨" : ""}`,
          run: () => {
            entry.promptChoice = { fingerprint: prompt.fingerprint, number: option.number };
            haptic("select");
            renderPrompt(s, entry.data);
          },
        })) });
    });
    all.setAttribute("aria-haspopup", "dialog");
    all.disabled = !!entry.promptBusy || sameRequest;
    nodes.push(all);
  }
  if (!selectable && !(prompt.layout === "codexQuestion" && Number.isInteger(prompt.textNumber))) {
    nodes.push(el("p", "chat-prompt-note", prompt.multi ? "여러 개를 고르는 메뉴는 터미널에서 선택해 주세요."
      : "현재 선택 위치를 확인하지 못했습니다. 터미널에서 선택해 주세요."));
  }
  if (selectable || sameRequest) {
    const choice = choices.find((option) => option.number === entry.promptChoice?.number);
    const send = button(entry.promptBusy ? "확인 중…" : sameRequest ? receipt.status === "answered" ? "선택 전달됨" : "전달 상태 확인"
      : choice ? `${choice.number}번 보내기` : "선택지를 고르세요", "primary", () => {
      if (sameRequest) return promptAction(s, { action: "status" });
      if (!choice) return;
      promptAction(s, { action: "answer", fingerprint: prompt.fingerprint, number: choice.number });
    });
    send.disabled = (sameRequest ? receipt.status === "answered" : !choice) || !!entry.promptBusy || networkOffline();
    nodes.push(send);
  }
  nodes.push(...promptExtraNodes(s, entry, prompt, sameRequest));
  if (entry.promptNote) nodes.push(el("p", "chat-prompt-note", entry.promptNote));
  replace();
  if (!focusedText && focusNumber != null) items.get(focusNumber)?.focus?.({ preventScroll: true });
}
// The terminal's menu as the common choice block (agent-blocks.js), sent with the same keys and
// receipt as before. An AskUserQuestion menu takes its header, labels and descriptions from the
// transcript's question record when the screen shows that very question (a narrow screen wraps
// long labels); extra rows are handled by the question card.
function promptAsk(prompt, messages) {
  if (prompt?.layout !== "ask" || !Array.isArray(messages)) return null;
  const record = [...messages].reverse().find((message) => message?.ask)?.ask;
  if (record?.status !== "open" || !Array.isArray(record.questions)) return null;
  const squash = (text) => String(text || "").replace(/\s+/g, "");
  const shown = prompt.options.filter((option) => !option.extra);
  const screen = squash(prompt.question);
  const index = record.questions.findIndex((question) => screen.endsWith(squash(question.question))
    && question.options.length === shown.length && !!question.multiSelect === !!prompt.multi
    && shown.every((option, at) => squash(question.options[at].label).startsWith(squash(option.label))));
  if (index < 0) return null;
  const question = record.questions[index];
  return { index, total: record.questions.length, header: question.header || "", question: question.question,
    options: shown.map((option, at) => ({ number: option.number, label: question.options[at].label,
      detail: question.options[at].description || "" })) };
}
// Whether the server can drive this menu from its cursor: one option of a single choice, or for a
// multiSelect question a marked option or its Submit row (chat._answer_refusal).
function promptChoicesAnswerable(prompt) {
  if (!prompt) return false;
  if (prompt.layout === "codexQuestion" && prompt.draft) return false;
  if (prompt.multi !== true) return Number.isInteger(prompt.current);
  return prompt.layout === "ask" && prompt.submit === true && (prompt.onSubmit === true ||
    prompt.options.some((option) => option.number === prompt.current && typeof option.checked === "boolean"));
}
function promptAnswerable(prompt) {
  return promptChoicesAnswerable(prompt) ||
    (prompt?.agent === "codex" && prompt.layout === "codexQuestion" &&
      !prompt.draft && Number.isInteger(prompt.textNumber));
}
function promptExtraNodes(s, entry, prompt, sameRequest) {
  const claudeAsk = prompt.agent === "claude" && prompt.layout === "ask";
  const codexQuestion = prompt.agent === "codex" && prompt.layout === "codexQuestion";
  const typed = claudeAsk ? prompt.options.find((option) => option.extra && /^Type something\.?$/.test(option.label)) : null;
  const chat = claudeAsk ? prompt.options.find((option) => option.extra && option.label === "Chat about this") : null;
  const textNumber = codexQuestion ? prompt.textNumber : typed?.number;
  const locked = !!entry.promptBusy || sameRequest || networkOffline();
  const nodes = [];
  const fingerprint = prompt.fingerprint;
  if (Number.isInteger(textNumber) && (codexQuestion || !prompt.multi && Number.isInteger(prompt.current))) {
    const saved = entry.promptTextDrafts?.get(fingerprint) || "";
    if (prompt.draft)
      nodes.push(el("p", "chat-prompt-note", "터미널에 작성 중인 답변이 있습니다. 터미널에서 확인해 주세요."));
    if (!prompt.draft || saved) {
      const noteOption = codexQuestion && prompt.options.find((option) => option.number === textNumber && !option.extra);
      if (noteOption) nodes.push(el("p", "chat-prompt-note", `직접 입력은 ‘${noteOption.label}’ 선택지에 메모로 전달됩니다.`));
      const row = el("div", "chat-prompt-text");
      const field = el("textarea", "chat-prompt-text-input");
      field.rows = 1;
      field.placeholder = "직접 입력";
      field.setAttribute("aria-label", "직접 입력");
      field.setAttribute("enterkeyhint", "send");
      field.value = saved;
      field.readOnly = locked || !!prompt.draft;
      const submit = () => {
        if (field.readOnly || send.disabled || field.promptComposing ||
            Date.now() - (field.promptCompositionEnded || 0) < 80) return;
        return promptAction(s, { action: "answer", fingerprint, number: textNumber, text: field.value });
      };
      const send = button(entry.promptBusy ? "보내는 중…" : "직접 입력 보내기", "primary", submit);
      // Keep the typing layout in place until a tap on Send becomes a click.
      send.addEventListener("pointerdown", (event) => {
        if (event.button === 0 && document.activeElement === field) event.preventDefault();
      });
      const hint = el("p", "chat-prompt-note");
      hint.setAttribute("aria-live", "polite");
      const validate = () => {
        const text = field.value;
        const invalid = !!text && (text !== text.trim() || [...text].length > PROMPT_TEXT_LIMIT ||
          /[\p{Cc}\p{Cs}\p{Zl}\p{Zp}]/u.test(text));
        send.disabled = field.readOnly || !text || invalid;
        hint.hidden = !invalid;
        hint.textContent = invalid ? "앞뒤 공백 없이 한 줄로 256자까지 보낼 수 있습니다." : "";
      };
      field.addEventListener("input", () => {
        (entry.promptTextDrafts ??= new Map()).set(fingerprint, field.value);
        validate();
      });
      field.addEventListener("compositionstart", () => { field.promptComposing = true; });
      field.addEventListener("compositionend", () => {
        field.promptComposing = false;
        field.promptCompositionEnded = Date.now();
      });
      field.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" || event.repeat || event.isComposing || event.keyCode === 229 || field.promptComposing) return;
        event.preventDefault();
        submit();
      });
      field.addEventListener("focus", () => {
        syncChromeMode();
        keepPromptTextVisible();
      });
      field.addEventListener("blur", syncChromeMode);
      validate();
      row.append(field, send);
      nodes.push(row, hint);
    }
  } else if (typed && prompt.multi) {
    nodes.push(el("p", "chat-prompt-note", "직접 입력해 답하려면 터미널을 여세요."));
  }
  if (chat) {
    const talk = button("질문 닫고 대화로 답하기", "chat-prompt-more",
      () => promptAction(s, { action: "answer", fingerprint, number: chat.number }));
    talk.disabled = locked || !(Number.isInteger(prompt.current) || prompt.multi && prompt.onSubmit);
    nodes.push(talk);
  }
  return nodes;
}
function keepPromptTextVisible(list = $("messages")) {
  const field = document.activeElement;
  if (!hasClass(field, "chat-prompt-text-input")) return;
  if (!list?.clientHeight || !list.promptCard || list.promptCard.hidden) return;
  const top = list.getBoundingClientRect().top + (list.clientTop || 0);
  const bounds = field.getBoundingClientRect();
  const clippedBelow = bounds.bottom - (top + list.clientHeight);
  if (bounds.top < top) setMessagesScroll(list, Math.floor(list.scrollTop + bounds.top - top));
  else if (clippedBelow > 0) setMessagesScroll(list, Math.ceil(list.scrollTop + clippedBelow));
}
const choiceMask = (numbers) => numbers.reduce((mask, number) => mask + 2 ** (number - 1), 0);
function promptBlockNodes(s, entry, card, prompt, receipt, sameRequest, messages) {
  const ask = promptAsk(prompt, messages);
  const multi = prompt.multi === true;
  const answerable = promptChoicesAnswerable(prompt);
  const options = ask ? ask.options : prompt.options.filter((option) => !option.extra)
    .map((option) => ({ number: option.number, label: option.label, detail: option.detail || "" }));
  const nodes = [];
  if (!ask && prompt.question) nodes.push(el("pre", "chat-prompt-question", prompt.question));
  const title = ask ? [ask.total > 1 ? `질문 ${ask.index + 1}/${ask.total}` : "", ask.header].filter(Boolean).join(" · ") : "";
  const firstLine = String(prompt.question || "").split("\n").filter((line) => line.trim()).at(-1) || "선택지";
  const block = { v: 1, type: "choice", id: `prompt-${prompt.fingerprint.slice(0, 16)}`, status: "open",
    title: title || "질문", question: ask ? ask.question : firstLine.trim(), fallback: ask ? ask.question : firstLine.trim(),
    options: options.map((option) => ({ id: String(option.number), label: option.label,
      ...(option.detail ? { effect: option.detail } : {}) })),
    selected: multi ? prompt.options.filter((option) => option.checked === true && !option.extra).map((option) => String(option.number)) : [],
    ...(multi ? { multiple: true, min: 1 } : {}), submit_label: multi ? "고른 항목 보내기" : "보내기",
    ...(ask ? {} : { x_plain: true }) };
  const disabled = !answerable || !!entry.promptBusy || sameRequest || networkOffline();
  const box = AgentBlocks.render([block], { disabled, onAction: ({ values }) => {
    const numbers = (values?.selected || []).map(Number).filter((number) => options.some((option) => option.number === number));
    if (!numbers.length || entry.promptBusy || card.dataset.question !== prompt.fingerprint) return;
    haptic("select");
    promptAction(s, multi ? { action: "answer", fingerprint: prompt.fingerprint, number: choiceMask(numbers), numbers }
      : { action: "answer", fingerprint: prompt.fingerprint, number: numbers[0] });
  } });
  box.className += " chat-prompt-block";
  if (options.length) nodes.push(box);
  // A hardware keyboard's 1–9 (promptKeydown) picks the option as a tap would; sending stays a second step.
  card.chooseNumber = answerable && !sameRequest ? (number) => {
    const at = options.findIndex((option) => option.number === number);
    const node = at < 0 || entry.promptBusy ? null : box.querySelectorAll?.(".ab-option")?.[at];
    if (!node || node.disabled) return false;
    node.click();
    return true;
  } : null;
  if (!promptAnswerable(prompt) && !(prompt.layout === "codexQuestion" && prompt.draft))
    nodes.push(el("p", "chat-prompt-note", "현재 선택 위치를 확인하지 못했습니다. 터미널에서 선택해 주세요."));
  if (entry.promptBusy) nodes.push(el("p", "chat-prompt-note", "보내는 중…"));
  if (sameRequest) {
    const status = button(receipt.status === "answered" ? "선택 전달됨" : "전달 상태 확인", "primary",
      () => promptAction(s, { action: "status" }));
    status.disabled = receipt.status === "answered" || !!entry.promptBusy || networkOffline();
    nodes.push(status);
  }
  if (entry.promptNote) nodes.push(el("p", "chat-prompt-note", entry.promptNote));
  return nodes;
}
async function promptAction(s, body) {
  const entry = chatEntry(s);
  if (entry.promptBusy || !currentChat(entry) || networkOffline()) return;
  const authEpoch = state.authEpoch, identity = entry.draftIdentity;
  const belongs = () => authEpoch === state.authEpoch && state.authenticated &&
    state.chats.get(chatKey(entry.source)) === entry && entry.draftIdentity === identity;
  let action = body.action;
  if (action === "answer" && entry.promptRequest?.fingerprint === body.fingerprint) action = "status";
  if (action === "status" && !entry.promptRequest) return;
  if (action === "answer") {
    if (!/^[a-f0-9]{64}$/.test(body.fingerprint || "") || !Number.isInteger(body.number)) return;
    entry.promptRequest = { requestId: requestId(), fingerprint: body.fingerprint, number: body.number, status: "unconfirmed",
      ...(Array.isArray(body.numbers) ? { numbers: body.numbers } : {}) };
    // Keep only the selector and receipt ID, never the question or terminal text.
    persistChatDraft(entry);
  }
  const descriptor = entry.promptRequest;
  const payload = action === "open" ? { action, requestId: requestId() }
    : { action, requestId: descriptor.requestId, fingerprint: descriptor.fingerprint, number: descriptor.number,
      ...(action === "answer" && typeof body.text === "string" ? { text: body.text } : {}),
      ...(descriptor.numbers ? { numbers: descriptor.numbers } : {}) };
  entry.promptBusy = true;
  entry.promptNote = "";
  // A state read begun before the answer still shows the question: it is not
  // drawn again (the read that follows the answer is).
  if (action !== "status") entry.stateEpoch++;
  renderPrompt(s, entry.data);
  try {
    const result = await api("/api/chat/prompt", { method: "POST", body: {
      source: entry.source, ...payload }, authEpoch });
    if (!belongs()) return;
    if (action !== "open") {
      if (result.requestId && result.requestId !== descriptor.requestId ||
          result.number != null && result.number !== descriptor.number) throw new Error("선택 전달 확인 번호가 일치하지 않습니다.");
      descriptor.status = ["answered", "unconfirmed", "not_found"].includes(result.status) ? result.status : "unconfirmed";
      if (descriptor.status === "answered") entry.promptTextDrafts?.delete(descriptor.fingerprint);
      persistChatDraft(entry);
    }
    entry.promptChoice = null;
    if (action === "answer" && result.status === "answered" && currentChat(entry)) { toast("선택을 보냈습니다."); haptic("success"); }
    if (action !== "status" && (Object.hasOwn(result, "prompt") || result.status === "answered"))
      entry.data = { ...entry.data, prompt: result.prompt || null, promptOpenable: false };
    // "질문 불러오기" may have attached a board terminal: its marks show it now.
    if (action === "open" && currentChat(entry)) refreshTerminals();
  } catch (err) {
    if (belongs() && !err.unauthorized && !err.staleAuth) {
      if (action === "open") entry.promptNote = err.message;
      if (Object.hasOwn(payload, "text") && (PROMPT_REFUSED.has(err.code) || err.status === 400)) {
        entry.promptRequest = null;
        entry.promptNote = err.message;
        persistChatDraft(entry);
      }
      if (currentChat(entry)) haptic("error");
    }
  } finally {
    entry.promptBusy = false;
    if (action !== "status") entry.stateEpoch++;
    if (belongs() && currentChat(entry)) {
      renderPrompt(s, entry.data);
      state.chatPollCount = 0;
      if (action !== "status") loadChatState(s, true);
    }
  }
}
// --- Conversation bars (header and composer tools, "chrome") ------------------
// Reading and typing are different intents, so they are separate states:
// state.chromeVisible is the reader's choice, "is-typing" the input's own
// folded layout. Phones (coarse pointer): scrolling either way hides the bars,
// reaching the end does not bring them back, and a tap on the conversation
// shows or hides them; a new question, a send result or a connection problem
// toggles them on touch devices. Mouse users restore with the focus button.
const CHROME_TAP_IGNORE = "a, button, input, textarea, select, label, summary, [role=button], " +
  "pre, code, .tool-group, .msg-more, .message-block-copy, .message-code-toggle, .chat-prompt, .msg-attachment, .chat-attachment, img, video";
const TAP_HINT_MS = 2500;
function chatTyping() {
  return document.activeElement?.id === "chat-input";
}
function messagesAtEnd(list, slack = 50) {
  return !!list && list.scrollHeight - list.scrollTop - list.clientHeight < slack;
}
// Whether the conversation stays at its newest message. A newly opened one does
// (drawDetail), "맨 아래" sets it again, and only the reader's own scroll away
// from the end clears it — not a hidden list (a phone's detail before it shows),
// a question card, the keyboard or a growing composer, which change the list's
// size but not the reader's place. A scroll the board has not seen yet (no
// scroll event since its own) decides afresh by the distance.
function pinnedToEnd(list) {
  if (!list) return false;
  if (list.scrollTop !== list.lastScrollTop) list.pinned = messagesAtEnd(list);
  return list.pinned === true;
}
// The list's own size changed (shown, a card, the keyboard, the bars): a pinned
// conversation is put back at its newest message.
function keepAtEnd(list) {
  if (list?.pendingView) { restoreConversationView(list); return; }
  if (!list || list.isConnected === false || !list.clientHeight) return;
  if (!pinnedToEnd(list)) {
    renderJump();
    return;
  }
  stickMessagesToEnd(list);
  list.unread = 0;
  renderJump();
}
function observeMessages(list) {
  if (typeof ResizeObserver === "undefined") return;
  state.messagesObserver ||= new ResizeObserver((entries) => {
    for (const entry of entries) keepAtEnd(entry.target);
  });
  state.messagesObserver.disconnect();
  state.messagesObserver.observe(list);
}
// The explicit choice survives keyboard, network, receipt and viewport changes.
function setChromeVisible(visible, { stickBottom = false } = {}) {
  if (compactSessionLayout()) visible = false;
  state.chromeVisible = !!visible;
  setReading(!visible, { stickBottom });
  const toggle = $("focus-toggle");
  if (toggle) {
    toggle.textContent = visible ? "집중" : "전체 보기";
    toggle.title = visible ? "대화 집중 모드" : "집중 모드 해제";
    toggle.setAttribute("aria-pressed", String(!visible));
    toggle.setAttribute("aria-label", visible ? "대화 집중 모드" : "집중 모드 해제");
  }
  rememberConversationView();
}
function toggleChrome() {
  if (compactSessionLayout()) return;
  const hint = $("tap-hint");
  if (hint && !hint.hidden) hint.hidden = true;
  setChromeVisible(!state.chromeVisible, { stickBottom: messagesAtEnd($("messages")) });
}
// Attention stays beside the input. It never overrides the reader's choice.
function revealChrome() {
  $("chat-status")?.setAttribute?.("data-attention", "true");
}
// Whether a finger's down → up toggles the bars: short and still, not on a
// control (which keeps its own tap), no text selected, no long-press menu.
function isChromeTap(down, up, { now = Date.now(), fired = false } = {}) {
  if (!down || !up || fired || up.pointerId !== down.id) return false;
  const dx = (Number.isFinite(up.clientX) ? up.clientX : down.x) - down.x;
  const dy = (Number.isFinite(up.clientY) ? up.clientY : down.y) - down.y;
  if (Math.hypot(dx, dy) > GESTURE.tapSlopPx || now - down.at > GESTURE.tapMaxMs) return false;
  if (down.target?.closest?.(CHROME_TAP_IGNORE)) return false;
  const selection = window.getSelection?.();
  return !(selection && selection.isCollapsed === false);
}
function showTapHint() {
  if (state.tapHintShown || prefs.get("tapHint", false) === true) return;
  state.tapHintShown = true;
  prefs.set("tapHint", true);
  const hint = $("tap-hint");
  if (!hint) return;
  // Below the header once the conversation is laid out (a phone still shows the list when a
  // conversation is drawn); until then the stylesheet's place.
  const place = () => {
    const list = $("messages");
    if (hint.style && list && list.offsetParent !== null && Number.isFinite(list.offsetTop) && list.offsetTop > 0)
      hint.style.top = `${list.offsetTop + 12}px`;
  };
  place();
  globalThis.requestAnimationFrame?.(place);
  hint.hidden = false;
  clearTimeout(state.tapHintTimer);
  state.tapHintTimer = setTimeout(() => { hint.hidden = true; }, TAP_HINT_MS);
}
// The board's own scroll of the conversation (new messages, layout changes):
// the next scroll event sees no travel, so it never hides the bars.
function setMessagesScroll(list, top) {
  list.scrollTop = top;
  list.lastScrollTop = list.scrollTop;
}
function stickMessagesToEnd(list) {
  setMessagesScroll(list, list.scrollHeight);
  // A short keyboard viewport can clip the focused field when it follows the card's end.
  keepPromptTextVisible(list);
}
// Something above the conversation changed height (a notice, the header's text): a reader
// scrolled back keeps the line being read where it was, as setReading does for the folding
// header. A pinned list is put back at its end by keepAtEnd.
function keepReadingPlace(change) {
  const list = $("messages");
  const before = list?.clientHeight ? list.getBoundingClientRect?.().top : undefined;
  change();
  if (!list || typeof before !== "number" || pinnedToEnd(list)) return;
  const shift = list.getBoundingClientRect().top - before;
  if (shift) setMessagesScroll(list, list.scrollTop + shift);
}
// The class mirror of state.chromeVisible (and of the input's focus):
// "is-reading" folds the header and the composer tools.
// 집중 모드 adds 빠른 답장 to the input's row: a short hint keeps it on one line on a phone.
function chatPlaceholder(oneShot) {
  if (oneShot) return "후속 메시지 없음";
  return $("detail")?.classList?.contains?.("is-reading") ? "메시지…" : "이 세션에 보낼 메시지…";
}
function setReading(reading, { stickBottom = false } = {}) {
  if (compactSessionLayout()) reading = true;
  const pane = $("detail");
  if (!pane?.classList || pane.classList.contains?.("is-reading") === reading) return;
  const list = $("messages");
  const before = list?.getBoundingClientRect?.().top;
  pane.classList.toggle?.("is-reading", reading);
  placeModeTabs(pane, reading);
  const chatInput = $("chat-input");
  if (chatInput && chatInput.placeholder !== "후속 메시지 없음") chatInput.placeholder = chatPlaceholder(false);
  if (list && typeof before === "number") {
    if (stickBottom) stickMessagesToEnd(list);
    else {
      // The header folding moves the list; shift its scroll by the same amount
      // so the line being read stays exactly where it was.
      const shift = list.getBoundingClientRect().top - before;
      if (shift) list.scrollTop += shift;
    }
    list.lastScrollTop = list.scrollTop;
  }
  renderJump();
}
// 집중 모드: the 터미널/채팅 tabs join the folded header's line (style.css places them),
// and shown bars give them back their own row under the header. A tab keeps its focus.
function placeModeTabs(pane, reading) {
  if (compactSessionLayout()) reading = true;
  const head = $("detail-head"), tabs = $("detail-mode-tabs");
  if (!head || !tabs || head.parentElement !== pane) return;
  const inHead = tabs.parentElement === head;
  if (inHead === reading) return;
  const focused = tabs.contains?.(document.activeElement) ? document.activeElement : null;
  if (reading) {
    const actions = head.querySelector?.(".detail-head-actions");
    if (actions) actions.before(tabs); else head.append(tabs);
  } else head.after(tabs);
  focused?.focus?.({ preventScroll: true });
}
// Typing on a phone folds the same chrome as reading mode (header to one
// line, conversation bar, continue row and tool row), so the keyboard leaves
// the transcript most of the screen. Leaving the input restores it.
function setTyping(typing) {
  const pane = $("detail");
  if (!pane?.classList || !!pane.classList.contains?.("is-typing") === typing) return;
  const list = $("messages");
  const atBottom = messagesAtEnd(list);
  const before = list?.getBoundingClientRect?.().top;
  const restore = !typing && list && list.typingFrom && list.scrollTop === list.typingFrom.set ? list.typingFrom.top : null;
  const from = list?.scrollTop;
  if (typing) pane.classList.add("is-typing");
  else pane.classList.remove("is-typing");
  if (list && atBottom) stickMessagesToEnd(list);
  // Back from typing with no scroll since: exactly the place it had (the shift into the
  // typing layout may have been cut short at the top).
  else if (list && restore !== null) setMessagesScroll(list, restore);
  else if (list && typeof before === "number") setMessagesScroll(list, list.scrollTop + list.getBoundingClientRect().top - before);
  if (list) list.typingFrom = typing && !atBottom ? { top: from, set: list.scrollTop } : null;
  renderJump();
}
// The viewport changed (an on-screen keyboard opened or closed, a rotation, a
// split view): only the temporary typing layout follows the available space.
// The reader's focus choice is independent of the keyboard and viewport.
function syncChromeMode() {
  // Read first, typing or not: reading it keeps the keyboard's baseline height current (keyboardInset).
  const folds = typingFolds();
  setTyping((chatTyping() || hasClass(document.activeElement, "chat-prompt-text-input")) && folds);
  const hint = $("tap-hint");
  if (!touchDevice() && hint && !hint.hidden) hint.hidden = true;
}
function readingScroll(list) {
  const top = list.scrollTop;
  const previous = list.lastScrollTop ?? top;
  list.lastScrollTop = top;
  // Pinned to the end unless the reader moved away: a resize or the board's
  // smooth "맨 아래" also scrolls, without unpinning.
  const height = list.clientHeight;
  const resized = Number.isFinite(list.pinHeight) && list.pinHeight !== height;
  list.pinHeight = height;
  if (messagesAtEnd(list)) list.pinned = true;
  else if (top !== previous && !resized && Date.now() >= (list.autoScrollUntil || 0)) list.pinned = false;
  const typing = chatTyping();
  phoneReadingScroll(list, top - previous, typing || resized);
  rememberConversationView();
  renderJump();
}
// Phones: a deliberate scroll either way hides the bars; only a tap (or
// the explicit restore button) shows them again, even at the end. `keep`
// (typing or a resize) records the scroll without hiding.
function phoneReadingScroll(list, delta, keep) {
  if (messagesAtEnd(list, GESTURE.readingBottomPx)) list.unread = 0;
  const height = list.clientHeight;
  const resized = Number.isFinite(list.lastClientHeight) && list.lastClientHeight !== height;
  list.lastClientHeight = height;
  if (!delta) return;
  list.lastScrollAt = Date.now();
  // A keyboard, the bars themselves, a growing composer or the board's smooth
  // "맨 아래" also move the list: that is not reading.
  if (keep || resized || Date.now() < (list.autoScrollUntil || 0)) {
    list.travel = 0;
    return;
  }
  const direction = Math.sign(delta);
  list.travel = direction === list.travelDirection ? (list.travel || 0) + Math.abs(delta) : Math.abs(delta);
  list.travelDirection = direction;
  if (list.travel <= GESTURE.readingHideTravelPx || !state.chromeVisible) return;
  list.travel = 0;
  setChromeVisible(false);
  if (touchDevice()) showTapHint();
}
function scrollMessagesToEnd() {
  const list = $("messages");
  if (!list) return;
  list.unread = 0;
  list.pinned = true;
  if (typeof list.scrollTo === "function") {
    // The smooth scroll's own events do not hide the bars; a touch ends this.
    list.autoScrollUntil = Date.now() + 1000;
    list.scrollTo({ top: list.scrollHeight, behavior: prefersReducedMotion() ? "auto" : "smooth" });
  } else setMessagesScroll(list, list.scrollHeight);
  renderJump();
}
function offscreenPrompt(list) {
  const card = list.promptCard;
  if (!card || card.hidden || !list.clientHeight) return null;
  const box = rowBox(list, card);
  if (!box?.height) return null;
  return box.top >= list.scrollTop + list.clientHeight || box.top + box.height <= list.scrollTop ? box : null;
}
function renderJump() {
  const list = $("messages");
  const jump = $("jump-bottom");
  if (!list || !jump) return;
  const far = list.scrollHeight - list.scrollTop - list.clientHeight > GESTURE.jumpShowPx;
  const unread = list.unread || 0;
  const question = offscreenPrompt(list);
  jump.hidden = !question && !far && !unread;
  const label = question ? "질문에 답하기 ↓" : unread ? `↓ 새 메시지 ${unread}` : "↓";
  if (jump.textContent !== label) jump.textContent = label;
  jump.classList?.toggle?.("has-unread", !!question || unread > 0);
  jump.setAttribute("aria-label", question ? "질문에 답하기" : unread ? `새 메시지 ${unread}개, 맨 아래로` : "대화 맨 아래로");
  // Float just above the conversation's bottom edge, whatever the composer height.
  const pane = $("detail");
  if (jump.style && pane?.clientHeight && Number.isFinite(list.offsetTop)) {
    const bottom = pane.clientHeight - list.offsetTop - list.clientHeight + 12;
    if (bottom > 0) jump.style.bottom = `${bottom}px`;
  }
}

// Drafts and attachment handles stay in memory and are keyed by the actual
// runtime identity, independently of the continuation/transfer route selectors.
function chatKey(source) {
  return JSON.stringify([source.host, source.agent, source.home || "", source.id,
    ...(source.agent === "claude" && source.sessionId && source.sessionId !== source.id ? [source.sessionId] : [])]);
}
function conversationIdentity(s) {
  if (!s) return null;
  const transcript = s.agent === "claude" ? s.sessionId || s.id : s.id;
  const folder = s.agent === "claude" && conversationUUID(transcript) ? null : s.cwd || null;
  return JSON.stringify([chatKey(sourceOf(s)), folder, transcript, ...(s.listedKind ? [s.listedKind, s.cwd || null] : [])]);
}
function conversationUUID(value) {
  return typeof value === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
}
function sameClaudeConversation(a, b) {
  const transcript = a?.sessionId || a?.id;
  return a?.agent === "claude" && b?.agent === "claude" && !!a.host && a.host === b.host &&
    (a.home || ".claude") === (b.home || ".claude") && conversationUUID(transcript) && transcript === (b.sessionId || b.id);
}
function chatReadSupported(entry, data = entry.data) {
  return !!data && !data.error && chatKey(data.route || {}) === chatKey(entry.source) && Array.isArray(data.messages);
}
function rememberConversation(s, messages, data = {}) {
  if (!Array.isArray(messages) || data.error) return;
  chatEntry(s).conversation = { identity: conversationIdentity(s), authEpoch: state.authEpoch,
    messages, olderOmitted: data.olderOmitted === true,
    historyNotice: data.historyNotice || null, executionMode: data.executionMode,
    transcriptAvailability: data.transcriptAvailability, fetchedAt: data.fetchedAt || Date.now() / 1000, stale: !!data.stale };
}
function conversationSyncNotice(s, status) {
  if (state.selected !== s.key || $("detail").dataset.key !== s.key) return;
  const cached = chatEntry(s).conversation;
  const sameCache = cached && cached.authEpoch === state.authEpoch && cached.identity === conversationIdentity(s);
  const text = status === "checking" ? "저장된 대화 · 최신 내용 확인 중…"
    : status === "failed" && sameCache ? "저장된 대화 · 최신 내용을 확인하지 못했습니다."
    : status === "stale" && sameCache ? "저장된 대화 · 연결 후 최신 내용을 확인해 주세요." : "";
  const notice = $("conversation-sync-notice");
  if (notice.textContent === text && notice.hidden === !text) return;
  // The line sits right above the conversation: shown or gone, the text being read stays put.
  keepReadingPlace(() => {
    notice.textContent = text;
    notice.hidden = !text;
  });
}
function attachmentMetadata(files) {
  if (!Array.isArray(files)) return [];
  return files.filter((file) => file && typeof file === "object").map((file) => {
    const type = typeof file.type === "string" ? file.type : "";
    const kind = file.kind === "image" || file.kind !== "file" && type.startsWith("image/") ? "image" : "file";
    return { id: typeof file.id === "string" ? file.id : null,
      name: typeof file.name === "string" && file.name ? file.name : kind === "image" ? "이미지 첨부" : "첨부파일",
      type, size: Number.isInteger(file.size) && file.size >= 0 ? file.size : null, kind,
      source: file.source === "native" ? "native" : "sessionholic" };
  });
}
// Names a transcript gives files it cannot name; such a chip shows its kind once.
const GENERIC_ATTACHMENT_NAMES = new Set(["이미지 첨부", "이미지", "사진", "첨부파일", "파일", "image", "file", "attachment"]);
function attachmentGroup(files, caption = `첨부 ${files.length}개`, { showCaption = true } = {}) {
  const group = el("div", "msg-attachments");
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", caption);
  if (showCaption) group.append(el("span", "attachment-caption", caption));
  const chips = el("div", "attachment-chips");
  chips.setAttribute("role", "list");
  for (const file of files) {
    const image = file.kind === "image";
    const kind = image ? "이미지" : "파일";
    const generic = GENERIC_ATTACHMENT_NAMES.has(String(file.name || "").trim().toLowerCase());
    const name = generic ? kind : file.name;
    const size = file.size == null ? "" : formatBytes(file.size);
    const chip = el("span", `msg-attachment ${image ? "is-image" : "is-file"}`);
    chip.setAttribute("role", "listitem");
    chip.setAttribute("aria-label", `${kind}${generic ? "" : `: ${file.name}`}${size ? `, ${size}` : ""}`);
    chip.title = generic ? kind : file.name;
    const icon = el("span", "attachment-icon");
    icon.setAttribute("aria-hidden", "true");
    chip.append(icon, el("span", "attachment-name", name));
    if (size) chip.append(el("span", "attachment-size", size));
    chips.append(chip);
  }
  group.append(chips);
  return group;
}
function updateChatDeliveryEvidence(entry) {
  const box = $("chat-delivery-evidence");
  const receipt = entry.receipt;
  const pending = entry.pending;
  const matchingReceipt = !pending || receipt?.requestId === pending.requestId;
  const files = attachmentMetadata(matchingReceipt && Array.isArray(receipt?.attachments)
    ? receipt.attachments : pending?.attachmentDetails);
  // Once the message is in the conversation, its own chips show the files.
  const retained = pending || !receiptSettled(entry) &&
    (["accepted", "queued", "completed", "interrupted", "unknown"].includes(receipt?.status) ||
    receipt?.status === "failed" && receipt.confirmed === true);
  const visible = retained && files.length > 0;
  box.hidden = !visible;
  if (!visible) {
    if (box.deliveryRevision) box.replaceChildren();
    box.deliveryRevision = null;
    return false;
  }
  const labels = { accepted: "전송 접수", queued: "전송 접수", completed: "응답 종료",
    interrupted: "접수 후 중단", unknown: "전송 결과 미확인", failed: "접수 후 오류" };
  const queued = matchingReceipt && receipt?.status === "queued" && receipt.responseObserved === false;
  const label = queued ? "입력 대기열 확인" : pending ? entry.sending ? "전송 중" : "전송 결과 미확인" : labels[receipt?.status];
  const record = receipt?.readbackConfirmed === true && !pending ? " · 세션 기록 확인" : "";
  const caption = `${label}${record} · 전송에 포함한 첨부 ${files.length}개`;
  const revision = JSON.stringify([pending?.requestId || receipt?.requestId, caption, files]);
  if (box.deliveryRevision === revision) return true;
  box.deliveryRevision = revision;
  box.replaceChildren(attachmentGroup(files, caption));
  return true;
}
function submissionRequestIds(entry, lastRequestId) {
  return [...new Set([lastRequestId, ...unconfirmedChatRequests(entry).map((item) => item.requestId)])]
    .filter((id) => typeof id === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}$/.test(id)).slice(0, 20);
}
// A delayed receipt belongs to its immutable message, not to the next draft.
function unconfirmedChatRequests(entry) {
  return [...(entry.outbox || []).map((item) => item.pending).filter(Boolean), ...(entry.pending ? [entry.pending] : [])];
}
function chatPendingBlocks(entry, text = entry.text, attachments = entry.attachments) {
  const requests = unconfirmedChatRequests(entry);
  return requests.length >= 20 || requests.some((pending) => !Array.isArray(pending.attachments) || typeof pending.text !== "string" || outboxText(pending.text) === outboxText(text) &&
    pending.attachments.length === attachments.length && pending.attachments.every((id, index) => id === attachments[index]?.id));
}
function chatEntry(s) {
  const source = sourceOf(s);
  const key = chatKey(source);
  // The transcript already has its own slot in the existing draft format. Adding it to a
  // recovered transport selector must not give the same conversation a different draft.
  const draftSource = { ...source }; delete draftSource.sessionId;
  delete draftSource.kind; // Both listed execution kinds share the transcript's draft.
  delete draftSource.cwd;
  const draftIdentity = JSON.stringify([draftSource, s.agent === "claude" ? s.sessionId || s.id : s.id]);
  const legacyKey = chatKey(draftSource);
  const previous = state.chats.get(key) || (source.sessionId ? state.chats.get(legacyKey) : null);
  if (previous && previous.draftIdentity !== draftIdentity) {
    if (s.agent === "claude" && s.sessionId && !previous.draftTranscript) {
      // A first transcript UUID enriches the same worker, including its in-flight sends.
      const oldKey = draftStorageKey("chat", previous.draftIdentity), oldShape = state.draftSavedShapes.get(oldKey);
      const oldRow = readSavedDraft(oldKey);
      previous.draftIdentity = draftIdentity; previous.draftTranscript = s.sessionId;
      if (key !== legacyKey) {
        state.chats.delete(legacyKey);
        state.chats.set(key, previous);
      }
      if (persistChatDraft(previous) && oldRow && oldShape === savedDraftShape(oldRow)) {
        try { localStorage.removeItem(oldKey); } catch { /* keep the older recovery record */ }
      }
      state.draftSavedShapes.delete(oldKey);
    } else {
      persistChatDraft(previous);
      state.chats.delete(key);
    }
  }
  if (!state.chats.has(key)) {
    const entry = {
    source: Object.freeze({ ...source }), text: "", attachments: [], data: null, conversation: null,
    fullMessages: new Map(), historyPreview: null,
    pending: null, receipt: null, promptRequest: null, sending: false, uploads: 0, outbox: [], outboxClaims: [], uploadQueue: [], thumbs: new Map(),
    composing: false, editorEpoch: 0, stateEpoch: 0, recheckQueued: false, expanded: false, inputCollapsed: false, checking: false, error: "", notice: "", revision: 0,
      draftIdentity, draftAuthEpoch: state.authEpoch, draftTranscript: s.agent === "claude" ? s.sessionId || null : null,
    };
    state.chats.set(key, entry);
    restoreChatDraft(entry);
  }
  const entry = state.chats.get(key);
  const routeChanged = source.kind !== entry.source.kind || source.cwd !== entry.source.cwd;
  if (routeChanged) {
    entry.data = null;
    entry.stateEpoch++;
  }
  if (routeChanged || source.sessionId && entry.source.sessionId !== source.sessionId)
    entry.source = Object.freeze({ ...source });
  return entry;
}
// `selected` lets a caller that already found the selected session pass it down:
// allSessions() rebuilds every row, so one composer update finds it once.
function currentChat(entry, selected = selectedSession() || null) {
  return !!selected && chatEntry(selected) === entry && state.authenticated;
}
// Every conversation opened since the board was unlocked keeps an entry (its draft and send
// state). What was read for it (state, transcript, full messages) stays for the ones used
// last; an older one reads it again when opened. An entry in use keeps everything and takes
// its place among them first: a draft or files, a send, an upload, a word being composed or
// heard, a read or command in flight, or the conversation on screen.
const CHAT_MEMORY_KEEP = 12;
function chatMemoryHeld(entry) {
  return !!(entry.data || entry.conversation || entry.fullMessages?.size || entry.historyPreview || entry.questions);
}
function chatEntryInUse(entry, shown) {
  return !!(entry.text || entry.attachments?.length || entry.pending || entry.sending || entry.uploads ||
    entry.uploadQueue?.length || entry.outbox?.length || entry.composing || entry.checking || entry.commandBusy ||
    entry.recovering || entry.promptBusy) || shown.has(chatKey(entry.source));
}
function trimChatMemory(opened = null) {
  if (opened) opened.usedAt = ++state.chatUse;
  // The one opening counts already: its read is on the way.
  const held = [...state.chats.values()].filter((entry) => entry === opened || chatMemoryHeld(entry));
  if (held.length <= CHAT_MEMORY_KEEP) return;
  // On screen: the composer and the conversation (a listening mic is in that composer).
  const shown = new Set([$("chat-composer")?.dataset?.source, $("messages")?.conversationSource].filter(Boolean));
  if (opened) shown.add(chatKey(opened.source));
  const idle = held.filter((entry) => !chatEntryInUse(entry, shown)).sort((a, b) => (b.usedAt || 0) - (a.usedAt || 0));
  for (const entry of idle.slice(Math.max(0, CHAT_MEMORY_KEEP - (held.length - idle.length)))) {
    entry.data = null;
    entry.conversation = null;
    entry.fullMessages = new Map();
    entry.historyPreview = null;
    entry.questions = null;
  }
}
// An Android WebView inside an app can keep navigator.onLine false long after the phone is
// back online (Ryan One 2026-11-12: 하던일 탭이 '오프라인'에 멈춘 동안에도 같은 웹뷰의 요청은
// 보드에 닿고 있었다). The browser's word alone no longer keeps the board from asking: while
// it says offline and the page is shown, a small read asks the board itself, and an answer
// of any status means the board is reachable (checkReachability).
const REACHABILITY_FIRST_MS = 1500;
const REACHABILITY_RETRY_MS = 15000;
const REACHABILITY_TIMEOUT_MS = 8000;
const REACHABILITY_PATH = "/api/usage";
function networkOffline() {
  if (state.offline) return true;
  return globalThis.navigator?.onLine === false && !state.boardReachable;
}
function scheduleReachabilityCheck(delay = REACHABILITY_RETRY_MS) {
  clearTimeout(state.reachabilityTimer);
  state.reachabilityTimer = setTimeout(checkReachability, delay);
}
async function checkReachability() {
  state.reachabilityTimer = null;
  if (!networkOffline() || document.hidden || state.reachabilityBusy) return false;
  state.reachabilityBusy = true;
  let reachable = false;
  const { signal, release } = apiSignal(undefined, REACHABILITY_TIMEOUT_MS);
  try {
    // Not a cached shell file (the worker answers those offline): an /api read the worker passes on.
    const response = await fetch(REACHABILITY_PATH, { credentials: "same-origin", cache: "no-store", signal });
    reachable = Number(response?.status) > 0;
  } catch {
    reachable = false;
  } finally {
    release();
    state.reachabilityBusy = false;
  }
  // The browser's own online event may have come first.
  if (!networkOffline()) return true;
  if (reachable) {
    state.boardReachable = true;
    recoverConnection();
    return true;
  }
  if (!document.hidden) scheduleReachabilityCheck();
  return false;
}
const DRAFT_PREFIX = INSTANCE.storagePrefix + "draft:v1:";
const BATCH_PREFIX = INSTANCE.storagePrefix + "batch:v1:";
const MAX_ATTACHMENTS = 32;
const terminalAttachmentDrafts = new Map();
const DRAFT_TTL = 7 * 24 * 60 * 60 * 1000;
function draftRecoveryEnabled() { return prefs.get("draftRecovery", true) === true; }
function savedDraftKeys() {
  try {
    return Array.from({ length: Math.min(localStorage.length || 0, 10000) }, (_, index) => localStorage.key(index))
      .filter((key) => typeof key === "string" && key.startsWith(DRAFT_PREFIX));
  } catch { return []; }
}
function draftStorageKey(kind, identity) { return DRAFT_PREFIX + encodeURIComponent(JSON.stringify([kind, identity])); }
function clearSavedDrafts() {
  state.draftSavedShapes.clear();
  for (const key of savedDraftKeys()) { try { localStorage.removeItem(key); } catch { /* unavailable storage */ } }
  try {
    const keys = Array.from({ length: Math.min(localStorage.length || 0, 10000) }, (_, index) => localStorage.key(index));
    for (const key of keys) if (typeof key === "string" && key.startsWith(BATCH_PREFIX)) localStorage.removeItem(key);
  } catch { /* unavailable storage */ }
}
function draftStorageNotice(text) {
  if ($("draft-recovery-status")) $("draft-recovery-status").textContent = text;
}
function validSavedPending(pending) {
  return pending && typeof pending.requestId === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}$/.test(pending.requestId) &&
    (pending.preserveDraft === undefined || typeof pending.preserveDraft === "boolean") &&
    Number.isInteger(pending.revision) && pending.revision >= 0 && typeof pending.text === "string" &&
    new TextEncoder().encode(pending.text).length <= 32768 && Array.isArray(pending.attachments) &&
    pending.attachments.length <= MAX_ATTACHMENTS && pending.attachments.every((id) => typeof id === "string" && id.length <= 128);
}
function readSavedDraft(key) {
  if (!state.authenticated || !draftRecoveryEnabled()) return null;
  try {
    const raw = localStorage.getItem(key);
    if (!raw || raw.length > 1024 * 1024) return null;
    const row = JSON.parse(raw);
    if (row?.version !== 1 || typeof row.text !== "string" || new TextEncoder().encode(row.text).length > 32768 ||
        !Number.isFinite(row.at) || row.at > Date.now() + 60000 || Date.now() - row.at > DRAFT_TTL ||
        !Array.isArray(row.attachments) || row.attachments.length > MAX_ATTACHMENTS ||
        row.attachments.some((item) => !item || typeof item.id !== "string" || item.id.length > 128) ||
        row.pending && !validSavedPending(row.pending) ||
        row.unconfirmed !== undefined && (!Array.isArray(row.unconfirmed) || row.unconfirmed.length > 19 ||
          row.unconfirmed.some((pending) => !validSavedPending(pending))) ||
        row.commandRequest && (typeof row.commandRequest.requestId !== "string" || row.commandRequest.requestId.length > 128 ||
          !['model', 'effort', 'compact', 'fork'].includes(row.commandRequest.command) ||
          !['pending', 'unknown', 'applied'].includes(row.commandRequest.status) ||
          row.commandRequest.value !== null && (typeof row.commandRequest.value !== "string" || row.commandRequest.value.length > 128)) ||
        row.promptRequest && (typeof row.promptRequest.requestId !== "string" || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}$/.test(row.promptRequest.requestId) ||
          !/^[a-f0-9]{64}$/.test(row.promptRequest.fingerprint || "") || !Number.isInteger(row.promptRequest.number) ||
          !["answered", "unconfirmed", "not_found"].includes(row.promptRequest.status))) return null;
    return row;
  } catch { return null; }
}
function savedDraftShape(row) {
  return JSON.stringify({ text: row.text, attachments: row.attachments, pending: row.pending ?? null,
    unconfirmed: row.unconfirmed?.length ? row.unconfirmed : null,
    revision: row.revision || 0, commandRequest: row.commandRequest ?? null, promptRequest: row.promptRequest ?? null });
}
function writeSavedDraft(key, row) {
  if (!state.authenticated || !draftRecoveryEnabled() || state.discardOnReload) return false;
  try {
    if (typeof localStorage.setItem !== "function" || typeof localStorage.removeItem !== "function") return false;
    const shape = savedDraftShape(row), previousShape = state.draftSavedShapes.get(key);
    // Status polling in an idle tab must never overwrite another tab's newer edits.
    if (previousShape === shape && localStorage.getItem(key) !== null) return true;
    if (!row.text && !row.attachments.length && !row.pending && !row.unconfirmed?.length && !row.promptRequest &&
        !(row.commandRequest?.command === 'fork' && row.commandRequest.status !== 'applied')) {
      const prior = readSavedDraft(key);
      if (!prior || previousShape === savedDraftShape(prior)) localStorage.removeItem(key);
      state.draftSavedShapes.set(key, shape); return true;
    }
    if (new TextEncoder().encode(row.text).length > 32768) throw new Error("draft size");
    const raw = JSON.stringify({ ...row, version: 1, at: Date.now() });
    if (raw.length > 1024 * 1024) throw new Error("draft size");
    const prior = readSavedDraft(key);
    if (prior && JSON.stringify({ ...prior, at: null }) === JSON.stringify({ ...row, version: 1, at: null })) return true;
    const newKey = localStorage.getItem(key) === null;
    localStorage.setItem(key, raw);
    state.draftSavedShapes.set(key, shape);
    if (newKey || !state.draftPrunedAt || Date.now() - state.draftPrunedAt > 30000) {
      const keys = savedDraftKeys().map((name) => ({ name, at: readSavedDraft(name)?.at || 0 })).sort((a, b) => b.at - a.at);
      for (const item of keys.slice(50)) localStorage.removeItem(item.name);
      state.draftPrunedAt = Date.now();
    }
    draftStorageNotice("이 기기에 초안을 보관합니다. 잠그거나 로그인이 만료되면 삭제합니다.");
    return true;
  } catch {
    // A draft saved before this send must not come back as a new, sendable request.
    state.draftSavedShapes.delete(key);
    if (row.pending) { try { localStorage.removeItem(key); } catch { /* unavailable storage */ } }
    draftStorageNotice("초안을 이 기기에 보관하지 못했습니다. 새로고침 전 작성 내용을 복사해 주세요.");
    return false;
  }
}
// Bound the unsaved interval even under continuous typing.
let pendingChatDraft = null;
function flushChatDraft() {
  if (pendingChatDraft) persistChatDraft(pendingChatDraft);
}
function queueChatDraft(entry) {
  if (pendingChatDraft === entry) return;
  flushChatDraft();
  pendingChatDraft = entry;
  entry.saveTimer = setTimeout(flushChatDraft, 80);
}
function persistChatDraft(entry) {
  if (entry && pendingChatDraft === entry) {
    clearTimeout(entry.saveTimer);
    pendingChatDraft = null;
  }
  if (!entry?.draftIdentity || entry.draftAuthEpoch !== state.authEpoch) return false;
  return writeSavedDraft(draftStorageKey("chat", entry.draftIdentity), chatDraftPayload(entry));
}
function chatDraftPayload(entry) {
  const pending = entry.pending ? { requestId: entry.pending.requestId, revision: entry.pending.revision,
    ...(entry.pending.preserveDraft ? { preserveDraft: true } : {}),
    text: entry.pending.text, attachments: entry.pending.attachments,
    attachmentDetails: attachmentMetadata(entry.pending.attachmentDetails) } : null;
  return { text: entry.text || "", attachments: attachmentMetadata(entry.attachments), pending, revision: entry.revision || 0,
    unconfirmed: (entry.outbox || []).filter((item) => item.pending).map((item) => ({
      requestId: item.pending.requestId, revision: item.pending.revision, preserveDraft: true,
      text: item.pending.text, attachments: item.pending.attachments,
      attachmentDetails: attachmentMetadata(item.pending.attachmentDetails) })),
    promptRequest: entry.promptRequest ? { requestId: entry.promptRequest.requestId, fingerprint: entry.promptRequest.fingerprint,
      number: entry.promptRequest.number, status: entry.promptRequest.status } : null,
    commandRequest: entry.commandRequest ? { requestId: entry.commandRequest.requestId, command: entry.commandRequest.command,
      value: entry.commandRequest.value ?? null, status: entry.commandRequest.status } : null };
}
function restoreChatDraft(entry) {
  const key = draftStorageKey("chat", entry.draftIdentity), row = readSavedDraft(key);
  if (!row) { state.draftSavedShapes.set(key, savedDraftShape(chatDraftPayload(entry))); return; }
  entry.text = row.text; entry.attachments = attachmentMetadata(row.attachments);
  entry.revision = Number.isInteger(row.revision) && row.revision >= 0 ? row.revision : 0;
  if (row.promptRequest) {
    entry.promptRequest = { ...row.promptRequest };
  }
  if (row.commandRequest) {
    const command = row.commandRequest;
    const canonical = `/${command.command}${command.value === null ? "" : " " + command.value}`;
    if (command.status === "applied") {
      if (entry.text.trim().replace(/\s+/g, " ") === canonical) { entry.text = ""; entry.revision++; }
    } else {
      entry.commandRequest = { ...command, status: "unknown" };
      entry.notice = "확인 중이던 명령을 복원했습니다. 같은 명령을 다시 확인할 때 기존 요청 번호를 사용합니다.";
    }
  }
  if (row.pending) {
    entry.pending = { ...row.pending, source: entry.source, attachmentDetails: attachmentMetadata(row.pending.attachmentDetails) };
    entry.receipt = { requestId: row.pending.requestId, status: "unknown" };
    entry.outbox = [{ requestId: row.pending.requestId, text: row.pending.text,
      attachments: entry.pending.attachmentDetails, attachmentObjects: entry.attachments,
      state: "uncertain", status: "unknown", reason: "", at: row.at }];
    entry.notice = "";
  } else if (!entry.notice && (entry.text || entry.attachments.length)) entry.notice = "이 기기에 보관한 초안을 복원했습니다.";
  for (const pending of row.unconfirmed || []) {
    if (pending.requestId === entry.pending?.requestId) continue;
    entry.outbox.unshift({ requestId: pending.requestId, text: pending.text,
      attachments: attachmentMetadata(pending.attachmentDetails), attachmentObjects: attachmentMetadata(pending.attachmentDetails),
      state: "uncertain", status: "unknown", at: row.at,
      pending: { ...pending, source: entry.source, preserveDraft: true } });
  }
  state.draftSavedShapes.set(key, savedDraftShape(chatDraftPayload(entry)));
}
function terminalDraftIdentity(terminal) { return JSON.stringify([terminal?.id, draftKey(terminal)]); }
function persistTerminalDraft(terminal) {
  if (!terminal?.id) return false;
  // Terminal inputs have a separate idempotent queue; retain a locked marker while it drains.
  const key = draftStorageKey("terminal", terminalDraftIdentity(terminal));
  const text = state.drafts.get(draftKey(terminal)) || "";
  const files = terminalAttachmentDrafts.get(terminal.id)?.attachments || [];
  const prior = readSavedDraft(key);
  const uncertain = state.draftPaste?.id === terminal.id && state.draftPaste.dispatched || prior?.pending && prior.text === text;
  const pending = uncertain ? { requestId: "terminal-input-pending", revision: 0,
    text: state.drafts.get(draftKey(terminal)) || "", attachments: files.map((file) => file.id) } : null;
  return writeSavedDraft(key, {
    text: state.drafts.get(draftKey(terminal)) || "", attachments: files, pending, revision: 0 });
}
function restoreTerminalDraft(terminal) {
  if (state.drafts.has(draftKey(terminal))) return;
  const row = readSavedDraft(draftStorageKey("terminal", terminalDraftIdentity(terminal)));
  if (row && !row.pending) {
    state.drafts.set(draftKey(terminal), row.text);
    const entry = terminalAttachmentEntry(terminal);
    if (entry?.source && !entry.attachments.length) {
      const key = chatKey(entry.source);
      const legacy = chatKey({ ...entry.source, sessionId: undefined });
      entry.attachments = row.attachments.filter((file) => validTerminalAttachment(file) &&
        [key, legacy].includes(file.terminalSourceKey)).map((file) => ({ ...file, terminalSourceKey: key }));
    }
  }
  else if (row?.pending) draftStorageNotice("전송 중이던 터미널 입력은 자동 복원하지 않습니다. 터미널에서 반영 여부를 확인해 주세요.");
}
function persistAllDrafts() {
  if (!state.authenticated || !draftRecoveryEnabled()) return false;
  if (state.terminal) saveDraft();
  let saved = true;
  for (const entry of state.chats.values()) saved = persistChatDraft(entry) && saved;
  for (const terminal of state.terminals) if (state.drafts.has(draftKey(terminal))) saved = persistTerminalDraft(terminal) && saved;
  return saved && ![...state.chats.values(), ...terminalAttachmentDrafts.values()].some((entry) => entry.uploads || entry.uploadQueue?.length);
}
function chatVisible() {
  return window.SessionholicWorkspace?.visible() !== false && !document.hidden && !boardCovered() &&
    (!state.inlineTerminal || !!state.inlineTerminal.key && state.inlineTerminal.key === state.selected) && (!mobileStartOnList() || state.detailShown);
}
function chatHostOffline(entry, session = selectedSession() || null) {
  return state.snapshot?.hosts?.find((host) => host.name === entry.source.host)?.ok === false ||
    capsHost(entry.source.host)?.online === false ||
    (session && chatKey(sourceOf(session)) === chatKey(entry.source) && session.online === false);
}
// Asked only about the conversation on screen (every caller checks currentChat first):
// its own row says so, found by its chatKey, not by a scan of every session.
function chatOneShot(entry, session = selectedSession() || null) {
  if (chatKey(entry.data?.route || {}) === chatKey(entry.source) && sessionOneShot(entry.data)) return true;
  return !!session && chatKey(sourceOf(session)) === chatKey(entry.source) &&
    (sessionOneShot(session) || entry.conversation?.identity === conversationIdentity(session) && sessionOneShot(entry.conversation));
}
function conversationHistoryNotice(s, entry) {
  const data = entry?.data && chatKey(entry.data.route || {}) === chatKey(sourceOf(s)) ? entry.data : null;
  const cached = entry?.conversation?.identity === conversationIdentity(s) ? entry.conversation : null;
  // The newest successful read owns this notice, including its absence. A
  // persisted transcript can predate a run that has persistence disabled.
  const notice = cached ? cached.historyNotice : data ? data.historyNotice : s.historyNotice;
  if (notice?.code === "not_persisted") return typeof notice.message === "string" && notice.message.trim() ? notice.message : ONE_SHOT_HISTORY;
  return "";
}
function chatReadUnavailable(entry) {
  const data = entry.data, code = data?.runtimeReasonCode || data?.runtimeObservation?.reasonCode;
  return data?.stateReadSuperseded === true || data?.runtimeKnown === false && (data.stale === true ||
    ["server_status_unavailable", "read_unavailable"].includes(code));
}
function chatRecovery(entry, selected = selectedSession() || null) {
  if (botRequestForNative(entry.source)) return null;
  if (chatHostOffline(entry, selected)) return { supported: true, action: "refresh_host",
    reason: chatOneShot(entry, selected) ? "기기에 연결되지 않았습니다. 연결을 확인한 뒤 실행 상태를 확인해 주세요." : "기기에 연결되지 않았습니다. 연결을 확인한 뒤 같은 세션을 이어갈 수 있습니다." };
  if (chatOneShot(entry, selected)) return null;
  if (chatKey(entry.data?.route || {}) !== chatKey(entry.source)) return null;
  if (chatReadUnavailable(entry)) return { supported: true, action: "refresh_host",
    reason: "최신 상태를 확인하고 있습니다. 메시지 작성과 음성 입력은 계속할 수 있습니다." };
  const recovery = entry.data?.recovery;
  if (recovery?.supported !== true || recovery.closedByBoard === true) return null;
  return ["resume_session", "refresh_host"].includes(recovery.action) ? recovery : null;
}
const CONNECTION_NOTICE_DELAY_MS = 15000;
function clearConnectionNotice(entry) {
  clearTimeout(entry.connectionNotice?.timer);
  entry.connectionNotice = null;
}
function chatRecoveryVisible(entry, recovery) {
  if (recovery?.action !== "refresh_host") {
    clearConnectionNotice(entry);
    return !!recovery;
  }
  const source = chatKey(entry.source), authEpoch = state.authEpoch;
  let notice = entry.connectionNotice;
  if (!notice || notice.source !== source || notice.authEpoch !== authEpoch) {
    clearConnectionNotice(entry);
    notice = entry.connectionNotice = { source, authEpoch, since: Date.now(), timer: null };
  }
  const remaining = CONNECTION_NOTICE_DELAY_MS - Math.max(0, Date.now() - notice.since);
  if (remaining <= 0) return true;
  if (notice.timer === null) notice.timer = setTimeout(() => {
    notice.timer = null;
    if (entry.connectionNotice !== notice || !state.authenticated || authEpoch !== state.authEpoch ||
        !currentChat(entry) || !chatVisible()) return;
    updateChatComposer(entry);
  }, remaining);
  return false;
}
function chatSupported(entry, selected = selectedSession() || null) {
  return !botRequestForNative(entry.source) && !chatOneShot(entry, selected) && !chatHostOffline(entry, selected) && entry.data?.capability?.supported === true &&
    chatKey(entry.data.route || {}) === chatKey(entry.source);
}
function chatCanConnect(entry, selected = selectedSession() || null) {
  return !botRequestForNative(entry.source) && !chatOneShot(entry, selected) && !chatHostOffline(entry, selected) &&
    !chatReadUnavailable(entry) && (terminalRequired(entry, selected) || chatRecovery(entry, selected)?.action === "resume_session");
}
function chatCanSend(entry, selected = selectedSession() || null) {
  return chatSupported(entry, selected) || chatCanConnect(entry, selected);
}
// The server's capability says sending needs this conversation's board terminal.
function terminalRequired(entry, selected = selectedSession() || null) {
  return !chatOneShot(entry, selected) && entry.data?.capability?.action === "open_terminal" && chatKey(entry.data.route || {}) === chatKey(entry.source);
}
function chatAttachmentsSupported(entry, selected = selectedSession() || null) {
  return !botRequestForNative(entry.source) && !chatOneShot(entry, selected) && !!entry.data && chatKey(entry.data.route || {}) === chatKey(entry.source) &&
    entry.data.phase !== "unavailable" && entry.data.capability?.attachments !== false;
}
// ---------- 음성 입력 ----------
// Only an explicit top-level preferences flag selects Nano. Otherwise keep the browser
// recognizer. Both insert at the cursor and require a separate send gesture.
// Changing the text another way, a send, or the field leaving the screen (another session,
// the list, a hidden page) ends the listening. A recognition that never starts, falls silent
// or ends at once (as on some home-screen web apps) is stopped and said so.
const DICTATION_LANG = "ko-KR";
const DICTATION_PREPARING = "마이크 준비 중…";
const DICTATION_LISTENING = "듣는 중 · 끝내려면 마이크를 다시 누르세요";
const DICTATION_ENDING = "받아쓴 글을 마무리하고 있습니다…";
// iPad traces: a recognition whose audio starts within this long of being asked to heard
// nothing at all (every such start; working starts took about 200 ms): the platform hands it
// a capture that gives no sound, and says nothing about it. Such a start ends the listening
// at once instead of after the silence. Neither waiting (12 s) nor a fresh recognition, even
// in a new document, got past it; reloading the page or about 40 s did.
const DICTATION_STALE_START_MS = 100;
const DICTATION_STUCK = "iPad 음성 인식이 소리를 받지 못하는 상태입니다. 잠시 뒤 다시 누르거나 보드를 새로고침해 주세요.";
// It comes right after a listening ended (the second use in a row). So on a WebKit touch
// device ending a listening (the mic pressed again, a send, a command, switching fields) only
// parks it: the engine keeps running, with the platform's microphone indicator on, and
// nothing it hears is written until the mic is pressed again (it goes on at once, in any
// field) or this long passes. The mic pressed again first lets the last words land.
const DICTATION_PARK_MS = 60000;
const DICTATION_PARK_SETTLE_MS = 800;
const DICTATION_PARKED = "마이크 대기 중 · 1분 안에 다시 누르면 바로 이어서 받아씁니다";
function webkitTouchDictation() {
  const agent = String(globalThis.navigator?.userAgent || "");
  return (touchDevice() || (globalThis.navigator?.maxTouchPoints || 0) > 0)
    && /AppleWebKit/.test(agent) && /Macintosh|iPad|iPhone|iPod/.test(agent) && !/Android/i.test(agent);
}
// The status words that last only while a listening runs (the field's own note clears them).
function dictationTransient(text) {
  return [DICTATION_PREPARING, DICTATION_LISTENING, DICTATION_ENDING, DICTATION_PARKED].includes(text);
}
const DICTATION_STALLED = "음성 인식이 응답하지 않아 멈췄습니다. 들은 글은 남겨 두었습니다. 다시 누르거나 키보드의 받아쓰기를 써 주세요.";
const DICTATION_NOT_STARTED = "음성 인식이 시작되지 않아 멈췄습니다. 권한 창이 떴다면 허용한 뒤 마이크를 다시 누르거나, 키보드의 받아쓰기를 써 주세요.";
const DICTATION_SILENCE_END = "말이 없어 듣기를 끝냈습니다. 이어서 말하려면 마이크를 다시 누르세요.";
const DICTATION_ENDED_AT_ONCE = "음성 인식이 바로 끝났습니다. 이 화면(홈 화면 앱 등)에서 막혀 있을 수 있습니다. 브라우저에서 열거나 키보드의 받아쓰기를 써 주세요.";
const DICTATION_INTERRUPTED = "음성 인식이 중간에 끝났습니다. 들은 글은 남겨 두었습니다. 다시 눌러 이어서 말해 주세요.";
const DICTATION_CHANGED = "입력창의 글이 바뀌어 음성 입력을 멈췄습니다. 다시 누르면 이어서 받아씁니다.";
const DICTATION_STOP_WAIT_MS = 8000;
// Checked once a second: no start within this many seconds (a permission prompt included),
// or nothing heard for this many after it, ends the listening.
const DICTATION_START_TICKS = 15;
const DICTATION_SILENCE_TICKS = 10;
// Android's recognizer service may end a session after an utterance though Chrome asked it for
// continuous dictation; the board starts it again (this many times in a row with nothing heard
// between) unless the user ended it, it left the screen, it was refused, or nothing was said
// for the silence above.
const DICTATION_RESTARTS = 30;
const DICTATION_HARD_ERRORS = new Set(["not-allowed", "service-not-allowed", "audio-capture", "network", "language-not-supported"]);
const DICTATION_ERRORS = {
  "not-allowed": "마이크 사용이 허용되지 않았습니다. 브라우저의 사이트 권한이나 기기 설정(마이크·음성 인식)에서 허용해 주세요.",
  "service-not-allowed": "이 화면에서는 음성 인식을 쓸 수 없습니다. 브라우저에서 열거나 키보드의 받아쓰기를 쓰고, 기기 설정에서 받아쓰기가 켜져 있는지 확인해 주세요.",
  "audio-capture": "마이크를 찾지 못했습니다. 다른 앱이 마이크를 쓰고 있는지 확인해 주세요.",
  network: "음성 인식 서비스에 연결하지 못했습니다. 인터넷 연결과, 이 브라우저가 음성 인식을 지원하는지 확인해 주세요.",
  "no-speech": "말소리를 듣지 못했습니다. 마이크를 다시 눌러 말해 주세요.",
  "language-not-supported": "이 기기에서는 한국어 음성 인식을 쓸 수 없습니다.",
};
const MIC_ICON = '<svg aria-hidden="true" viewBox="0 0 20 20" width="20" height="20" fill="none" stroke="currentColor" ' +
  'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="7" y="2.5" width="6" height="10" rx="3"/>' +
  '<path d="M4.5 9.5a5.5 5.5 0 0 0 11 0M10 15v2.5"/></svg>';
// 빠른 답장: a speech bubble with a quick line.
const QUICK_ICON = '<svg aria-hidden="true" viewBox="0 0 20 20" width="20" height="20" fill="none" stroke="currentColor" ' +
  'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4.5h12a1.5 1.5 0 0 1 1.5 1.5v6.5a1.5 1.5 0 0 1-1.5 1.5H9l-3.5 2.5V14H4a1.5 1.5 0 0 1-1.5-1.5V6A1.5 1.5 0 0 1 4 4.5Z"/>' +
  '<path d="M6.5 8.25h7M6.5 10.75h4"/></svg>';
// WebKit refuses at one of three checks, told apart only by its message (matched on the device,
// never sent): the device's microphone, its speech recognition, or this site's permission. A
// site refusal it remembers comes at once with no prompt, so it says where to allow it again.
const DICTATION_REFUSALS = {
  "User permission check has failed": "이 사이트의 마이크 사용이 거부로 기억되어 있습니다. 앱을 완전히 닫았다 다시 열고, 그래도 같으면 Safari 설정의 웹 사이트 설정 > 마이크를 '묻기'나 '허용'으로 바꿔 주세요.",
  "Microphone permission check has failed": "기기에서 이 앱의 마이크 접근이 꺼져 있습니다. 기기 설정의 개인정보 보호 및 보안 > 마이크에서 켜 주세요.",
  "Speech recognition service permission check has failed": "기기에서 이 앱의 음성 인식 권한이 꺼져 있습니다. 기기 설정의 개인정보 보호 및 보안 > 음성 인식에서 켜 주세요.",
};
function speechRecognitionClass() {
  return globalThis.SpeechRecognition || globalThis.webkitSpeechRecognition || null;
}
// The error code is kept in the message: it is what tells one platform's refusal from another's.
function dictationErrorText(code, message = "") {
  if (ryanOneCompact() && ["not-allowed", "service-not-allowed"].includes(code))
    return `마이크 사용이 허용되지 않았습니다. 휴대폰 설정 > 앱 > Ryan One > 권한에서 마이크를 허용해 주세요. 음성 인식 서비스의 마이크 권한도 확인해 주세요. (${code})`;
  const words = (Object.hasOwn(DICTATION_REFUSALS, message) && DICTATION_REFUSALS[message]) || DICTATION_ERRORS[code];
  return `${words || "음성 입력을 마치지 못했습니다. 다시 눌러 주세요."} (${code})`;
}
// Some recognizers append cumulative hypotheses as finals, even when correcting an earlier
// word. Keep the last segment separately: one correction must not make every later report
// compare against an already duplicated whole and append the same utterance again.
function dictationText(results, { cumulative = dictationCumulative() } = {}) {
  let text = "", tail = "";
  for (const result of Array.from(results || [])) {
    const part = String(result?.[0]?.transcript || "").replace(/\s+/g, " ").trim();
    if (!part) continue;
    if (dictationRevision(text, part, cumulative)) text = part;
    else if (tail !== text && dictationRevision(tail, part, cumulative)) text = text.slice(0, -tail.length) + part;
    else text = text ? `${text} ${part}` : part;
    tail = part;
  }
  return text;
}
// Android also reports short cumulative prefixes. Elsewhere require a long shared opening
// so ordinary short repetitions ("네", "네 알겠습니다") remain separate. For a correction,
// compare the shared opening and ending; Korean endings need not stop at a word boundary.
// These are hypotheses, not semantic deduplication: unrelated segments always stay.
function dictationRevision(text, part, cumulative = dictationCumulative()) {
  if (!text || !part) return false;
  if (cumulative && dictationRepeats(text, part)) return true;
  const clean = value => value.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  const a = clean(text), b = clean(part), size = Math.min(a.length, b.length);
  let head = 0, tail = 0;
  while (head < size && a[head] === b[head]) head++;
  if (head < (cumulative ? 4 : 8) || (!cumulative && size < 12)) return false;
  while (tail < size - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
  return head >= size * 0.8 || head + tail >= size * 0.9;
}
function dictationRepeats(text, part) {
  const word = (c) => /[\p{L}\p{N}]/u.test(c);
  const chars = [...part];
  let i = 0;
  for (const c of text) {
    if (!word(c)) continue;
    while (i < chars.length && !word(chars[i])) i++;
    if (i >= chars.length || chars[i].toLowerCase() !== c.toLowerCase()) return false;
    i++;
  }
  return i >= chars.length || !word(chars[i]);
}
function dictationCumulative() {
  return androidDevice();
}
function dictationListening(field) {
  return !!state.dictation && (!field || state.dictation.field === field);
}
// A pending restart is distinct from listening; another press cancels it.
// Keep the incomplete tail separate until sealed. Only sealed chunks get sent.
// Integrate samples across callback boundaries, including at 44.1 kHz.
function nanoRecorder(rate, save, meter) {
  const bytes = new DataView(new ArrayBuffer(12 * 16000 * 2));
  let length = 0, quiet = 0, phase = 0, sum = 0, count = 0, energy = 0, peak = 0;
  let activeFrames = 0, nextPreview = 8000;
  function snapshot(final) {
    if (!length) return;
    const preview = !final && length >= nextPreview && peak >= 8 && quiet < 4800;
    if (preview) nextPreview = length + (length < 24000 ? 16000 : 32000);
    save(new Blob([bytes.buffer.slice(0, length * 2)]), final, preview, activeFrames >= 5, activeFrames > 0 || energy > 0);
    if (final) {
      length = quiet = energy = peak = 0;
      activeFrames = 0;
      nextPreview = 8000;
    }
  }
  return {
    write(samples) {
      for (const sample of samples) {
        sum += sample;
        count++;
        phase += 16000;
        if (phase < rate) continue;
        phase -= rate;
        const value = sum / count;
        sum = count = 0;
        bytes.setInt16(length++ * 2, Math.max(-32768, Math.min(32767, Math.round(value * 32768))), true);
        energy += value * value;
        if (length % 320) continue;
        const rms = Math.sqrt(energy / 320) * 32768;
        if (length % 1280 === 320) meter?.(Math.min(1, Math.sqrt(rms / 2200)));
        if (rms >= 8) activeFrames++;
        peak = Math.max(rms, peak * 0.995);
        quiet = rms < Math.min(350, Math.max(10, peak * 0.08)) ? quiet + 320 : 0;
        energy = 0;
        if (length >= 192000 || (length >= 48000 && quiet >= (length >= 96000 ? 3840 : 4800))) snapshot(true);
        else if (!(length % 8000)) snapshot(false);
      }
    },
    flush() { snapshot(true); },
  };
}
async function nanoBody(chunk) {
  const bytes = new Uint8Array(await chunk.audio.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return { id: chunk.id, pcm: btoa(binary) };
}
function nanoDatabase() {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open(INSTANCE.storagePrefix + "dictation", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("recordings");
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      // Sweep expired retries even when a different microphone is opened after suspension.
      const tx = db.transaction("recordings", "readwrite");
      const scan = tx.objectStore("recordings").openCursor();
      scan.onsuccess = () => {
        const cursor = scan.result;
        if (!cursor) return;
        if (cursor.value.expiresAt <= Date.now()) cursor.delete();
        cursor.continue();
      };
      tx.oncomplete = () => resolve(db);
      tx.onabort = () => { db.close(); reject(tx.error); };
    };
  });
}
function nanoTransaction(db, operation) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction("recordings", "readwrite");
    const request = operation(tx.objectStore("recordings"));
    tx.oncomplete = () => resolve(request.result);
    tx.onabort = () => reject(tx.error);
  });
}
async function deleteNanoRecordings() {
  if (!state.air15Dictation || !window.confirm("이 기기에 보관한 모든 미완료 녹음과 복구 초안을 삭제할까요?")) return;
  try {
    await navigator.locks.request(INSTANCE.storagePrefix + "dictation", { ifAvailable: true }, async lock => {
      if (!lock) return toast("녹음을 마친 뒤 삭제해 주세요.");
      const db = await nanoDatabase();
      try { await nanoTransaction(db, store => store.clear()); }
      finally { db.close(); }
      toast("보관한 녹음을 삭제했습니다.");
    });
  } catch { toast("녹음을 삭제하지 못했습니다. 기기 저장소를 확인해 주세요."); }
}
function nanoRetryable(error) {
  return error.timeout || error instanceof TypeError || [408, 429, 502, 503, 504].includes(error.status);
}
function nanoValue(record) {
  if (!record.text) return record.original;
  const { prefix, suffix, text } = record;
  return prefix + (prefix && !/\s$/.test(prefix) ? " " : "") + text + (suffix && !/^\s/.test(suffix) ? " " : "") + suffix;
}

// A Web Lock covers recovery, capture and the final database commit across tabs.
// The record contains only unacknowledged audio and the cumulative draft.
class NanoDictation {
  constructor(field, { report, active, target, context, releaseKeyboard }) {
    const { value, start, end } = dictationPress(field, releaseKeyboard);
    this.nano = true;
    this.field = field;
    this.report = report;
    this.active = active;
    this.context = context;
    this.key = JSON.stringify([field.id, target]);
    this.authEpoch = state.authEpoch;
    this.written = value;
    this.base = start;
    this.suffix = value.slice(end);
    this.record = { original: value, prefix: value.slice(0, start), suffix: this.suffix,
      context: context(), text: "", chunks: [], tail: null };
  }
  current() {
    return state.dictation === this && this.authEpoch === state.authEpoch && this.active() &&
      this.field.value === this.written && this.context() === this.record.context;
  }
  async open() {
    try {
      await navigator.locks.request(INSTANCE.storagePrefix + "dictation", { ifAvailable: true }, async lock => {
        if (!lock) throw new Error();
        this.db = await nanoDatabase();
        try {
          const saved = await nanoTransaction(this.db, store => store.get(this.key));
          if (state.dictation !== this) return;
          const done = new Promise(resolve => { this.release = resolve; });
          if (saved) {
            this.record = saved;
            if (saved.tail) {
              saved.chunks.push({ id: crypto.randomUUID(), audio: saved.tail, signal: saved.tailSignal });
              saved.tail = null;
            }
            this.base = saved.prefix.length;
            this.suffix = saved.suffix;
            this.stopping = true;
            if (saved.expiresAt) this.waitForRetry();
            else this.pause("이 기기에 남은 녹음이 있습니다.");
          } else {
            this.capture();
          }
          await done;
        } finally { this.db.close(); }
      });
    } catch {
      if (state.dictation === this) this.close("기기 저장소 또는 다른 탭의 녹음 상태를 확인해 주세요.");
    }
  }
  async capture() {
    try {
      const audio = this.audio = new AudioContext();
      await audio.resume();
      if (this.stopping || state.dictation !== this) return;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 } });
      if (this.stopping || state.dictation !== this) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      this.stream = stream;
      const mic = $("dictation-overlay")?.querySelector?.(".dictation-mic");
      this.recorder = nanoRecorder(audio.sampleRate, (blob, final, previewDue, signal, audible) => {
        this.record.tailSignal = signal;
        this.record.tail = final ? null : blob;
        if (final) {
          this.pendingPreview = null;
          this.previewController?.abort();
          if (audible) this.record.chunks.push({ id: crypto.randomUUID(), audio: blob, signal });
        } else if (previewDue) this.showPreview(blob);
        this.persist();
      }, level => {
        if (mic) mic.style.scale = String(1 + level * 0.18);
      });
      const node = this.node = audio.createScriptProcessor(4096, 1, 1);
      node.onaudioprocess = event => this.recorder.write(event.inputBuffer.getChannelData(0));
      audio.createMediaStreamSource(stream).connect(node);
      node.connect(audio.destination);
      stream.getAudioTracks()[0].onended = () => {
        if (state.dictation === this) this.stop(true);
      };
      this.started = true;
      this.report(DICTATION_LISTENING);
      renderDictation();
    } catch {
      if (state.dictation === this) {
        this.stopAudio();
        this.close("마이크 권한과 오디오 지원을 확인해 주세요.");
      }
    }
  }
  async showPreview(audio) {
    if (this.stopping || this.problem || !this.current()) return;
    if (this.previewController || this.record.chunks.length) {
      if (audio !== this.previewAudio) this.pendingPreview = audio;
      return;
    }
    this.previewAudio = audio;
    const controller = this.previewController = new AbortController();
    try {
      const body = await nanoBody({ id: crypto.randomUUID(), audio });
      if (controller.signal.aborted || !this.current()) return;
      const result = await api("/api/dictation/chunk", { method: "POST", body, timeout: 2000,
        authEpoch: this.authEpoch, signal: controller.signal });
      if (controller.signal.aborted || !this.current() || result?.id !== body.id || typeof result.text !== "string") return;
      if (result.text.trim()) {
        this.preview = result.text.trim();
        renderDictationOverlay();
      }
    } catch { /* A preview never blocks capture or the durable queue. */ }
    finally {
      this.previewController = this.previewAudio = null;
      this.resumePreview();
    }
  }
  resumePreview() {
    if (!this.pendingPreview || this.record.chunks.length || this.previewController) return;
    const audio = this.pendingPreview;
    this.pendingPreview = null;
    this.showPreview(audio);
  }
  stopAudio() {
    this.stopping = true;
    this.pendingPreview = null;
    this.previewController?.abort();
    const mic = $("dictation-overlay")?.querySelector?.(".dictation-mic");
    if (mic) mic.style.scale = "";
    if (this.node) { this.node.onaudioprocess = null; this.node.disconnect(); }
    this.stream?.getTracks().forEach(track => { track.onended = null; track.stop(); });
    this.audio?.close().catch(() => {});
    this.recorder?.flush();
    this.recorder = this.node = this.audio = this.stream = null;
  }
  persist() {
    // IndexedDB snapshots the record synchronously and commits writes in order.
    const write = this.write = nanoTransaction(this.db, store => store.put(this.record, this.key));
    write.then(() => {
      if (this.write !== write || state.dictation !== this) return;
      this.write = null;
      this.pump();
    }, () => {
      if (this.write !== write || state.dictation !== this) return;
      this.write = null;
      this.pause("저장 공간이 부족할 수 있습니다. 닫기 전에 재시도하세요.");
      this.stopAudio();
      renderDictation();
    });
  }
  pause(reason) {
    clearTimeout(this.timer);
    this.timer = null;
    this.sendWhenDone = null;
    this.problem = reason;
    renderDictationOverlay();
  }
  async pump() {
    if (state.dictation !== this || this.finishing || this.problem || this.busy || this.timer || this.write) return;
    if (!this.current()) return this.stop(true);
    const chunk = this.record.chunks[0];
    if (!chunk) {
      if (this.stopping) this.finish();
      else this.resumePreview();
      return;
    }
    this.busy = true;
    renderDictationOverlay();
    try {
      const body = await nanoBody(chunk);
      if (state.dictation !== this) return;
      this.controller = new AbortController();
      const result = await api("/api/dictation/chunk", { method: "POST", body, timeout: 30000,
        authEpoch: this.authEpoch, signal: this.controller.signal });
      if (state.dictation !== this) return;
      if (result?.id !== chunk.id || typeof result.text !== "string") throw new Error();
      this.failures = 0;
      this.preview = "";
      // An engine "no speech" (noise, a pause) is not a failed recognition: skip it, keep going.
      if (!result.text.trim() && chunk.signal && result.speech !== false) {
        this.record.expiresAt = Date.now() + 300000;
        this.stopAudio();
        this.waitForRetry();
        this.persist();
        return;
      }
      this.record.chunks.shift();
      this.record.text = [this.record.text, result.text.trim()].filter(Boolean).join(" ");
      this.persist();
      if (!this.current()) return this.stop(true);
      if (result.text.trim()) this.apply();
    } catch (error) {
      if (state.dictation !== this) return;
      this.failures = (this.failures || 0) + 1;
      if (nanoRetryable(error) && this.failures <= 6) {
        this.timer = setTimeout(() => { this.timer = null; this.pump(); }, 1000 * 2 ** (this.failures - 1));
        renderDictationOverlay();
      } else this.pause("인식을 완료하지 못했습니다. 연결과 권한을 확인해 주세요.");
    } finally { this.busy = false; }
  }
  apply() {
    this.prefix = this.record.prefix;
    applyDictation(this, this.record.text);
  }
  waitForRetry() {
    this.pause("소리가 있었지만 글을 얻지 못했습니다. 녹음은 최대 5분간 이 기기에 보관됩니다. 재시도하거나 삭제하세요.");
    this.expiryTimer = setTimeout(() => this.finish(true), Math.max(0, this.record.expiresAt - Date.now()));
  }
  retry() {
    if (!this.problem || !this.active() || this.finishing) return;
    if (this.context() !== this.record.context) {
      this.pause("원래 답글 대상과 첨부를 복원한 뒤 재시도하세요.");
      return;
    }
    if (this.field.value && this.field.value !== this.record.original && this.field.value !== nanoValue(this.record) &&
        !window.confirm("현재 초안을 저장된 녹음 초안으로 바꿀까요?")) return;
    if (this.record.expiresAt) {
      if (this.record.expiresAt <= Date.now()) return this.finish(true);
      clearTimeout(this.expiryTimer);
      delete this.record.expiresAt;
      this.record.chunks[0].id = crypto.randomUUID();
    }
    this.problem = "";
    this.written = this.field.value;
    this.failures = 0;
    if (this.record.text) this.apply();
    else if (this.field.value !== this.record.original) {
      this.field.value = this.written = this.record.original;
      this.field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    this.persist();
    renderDictationOverlay();
  }
  stop(abort) {
    if (abort) this.sendWhenDone = null;
    if (this.finishing) return;
    this.stopAudio();
    if (abort || (!this.started && !this.problem)) {
      this.close(this.started ? "녹음을 보관했습니다. 같은 마이크에서 복구하세요." : "");
      return;
    }
    renderDictation();
    this.pump();
  }
  async finish(discard = false) {
    if (this.finishing) return;
    this.finishing = true;
    this.controller?.abort();
    this.stopAudio();
    try {
      await nanoTransaction(this.db, store => store.delete(this.key));
    } catch {
      this.finishing = false;
      this.pause("기기 저장소를 확인한 뒤 다시 시도하세요.");
      return;
    }
    const send = !discard && this.record.text && this.current() && this.sendWhenDone;
    this.close("");
    if (send && this.authEpoch === state.authEpoch && send === dictationSendButton(this.field) && !send.disabled && this.active() &&
        this.field.value === this.written && this.context() === this.record.context) send.click();
  }
  close(message) {
    if (!this.finishing && this.record.expiresAt)
      setTimeout(() => nanoDatabase().then(db => db.close()).catch(() => {}), Math.max(0, this.record.expiresAt - Date.now()));
    clearTimeout(this.expiryTimer);
    clearTimeout(this.timer);
    this.controller?.abort();
    state.dictation = null;
    this.release?.();
    renderDictation();
    this.report(message);
  }
}

function voiceSupported() {
  return !state.voicePending && (state.air15Dictation || !!speechRecognitionClass());
}
function renderDictation() {
  const supported = voiceSupported();
  for (const [id, fieldId] of [["chat-mic", "chat-input"], ["draft-mic", "terminal-draft"], ["woni-mic", "woni-input"]]) {
    const node = $(id);
    if (!node) continue;
    const listening = !!state.dictation && state.dictation.field === $(fieldId);
    const label = listening ? state.dictation.stopping ? "음성 입력 마무리 · 눌러 즉시 중지" : "음성 입력 중지"
      : state.dictationParked ? "음성 입력 (마이크 대기 중 · 바로 이어서 받아씀)" : "음성 입력";
    node.hidden = !supported;
    node.setAttribute("aria-pressed", String(listening));
    node.setAttribute("aria-label", label);
    node.title = label;
    setClass(node, "is-listening", listening);
  }
  renderDictationOverlay();
}
// The mic's own screen while it listens, over everything but toasts: that it listens, and
// the words it heard in this listening, large enough to read at a glance on the move (the
// end of what the field held before stays small in front). Its 끝내기 does what the mic does.
const DICTATION_OVERLAY_BEFORE = 120;
function renderDictationOverlay() {
  const overlay = $("dictation-overlay");
  if (!overlay) return;
  const session = state.dictation;
  overlay.hidden = !session;
  if (!session) return;
  // In a split board the first pane's mic screen covers that pane, as the other panes' do.
  const parent = session.field === $("woni-input") ? $("woni-dialog") : $("app");
  if (parent && overlay.parentElement !== parent) parent.append(overlay);
  placeInPane(overlay, firstPaneArea(session.field));
  const stop = $("dictation-overlay-stop");
  if (stop && !stop.dataset.bound) {
    // 보내지 않고 끝내기: as the mic pressed again (the last words land, then it parks or ends).
    stop.dataset.bound = "1";
    stop.addEventListener("click", () => {
      if (!state.dictation) return;
      // Also after 보내기 while its last words land: nothing is sent.
      state.dictation.sendWhenDone = null;
      stopDictation({ field: state.dictation.field });
    });
  }
  const send = $("dictation-overlay-send");
  if (send && !send.dataset.bound) {
    // 보내기: the same end, then the field's own send once the listening is done.
    send.dataset.bound = "1";
    send.addEventListener("click", () => {
      const listening = state.dictation;
      if (!listening) return;
      if (listening.nano && send.disabled) return;
      listening.sendWhenDone = dictationSendButton(listening.field);
      stopDictation({ field: listening.field });
    });
  }
  setClass(overlay, "is-listening", !!session.started && !session.stopping);
  const status = $("dictation-overlay-status");
  const retry = $("dictation-retry"), discard = $("dictation-delete");
  if (retry && discard) {
    retry.hidden = discard.hidden = !session.nano || !session.problem;
    retry.onclick = () => state.dictation?.retry?.();
    discard.onclick = () => {
      if (window.confirm("이 녹음과 보관한 복구 내용을 삭제할까요? 입력창의 글은 유지됩니다.")) state.dictation?.finish?.(true);
    };
  }
  if (send) send.hidden = !!session.problem || !!(session.nano && !session.started && session.stopping);
  if (send) send.disabled = !!session.nano && (!session.started || !!session.problem || !!session.sendWhenDone || !!session.finishing);
  if (stop) stop.textContent = session.problem && session.stopping ? "보관하고 닫기" : "보내지 않고 끝내기";
  const said = session.problem ? session.problem + (session.stopping ? "" : " · 녹음 중")
    : session.nano && session.timer ? (session.stopping ? "인식 재시도 중…" : "녹음 중 · 인식 재시도 중…")
    : session.stopping ? DICTATION_ENDING : !session.started ? DICTATION_PREPARING : "듣는 중";
  if (status.textContent !== said) status.textContent = said;
  const value = String(session.field?.value || "");
  const base = Math.max(0, Math.min(Number.isInteger(session.base) ? session.base : value.length, value.length));
  const end = Math.max(base, value.length - String(session.suffix || "").length);
  const heard = value.slice(base, end).trim();
  const before = value.slice(Math.max(0, base - DICTATION_OVERLAY_BEFORE), base).trimStart();
  const parts = [];
  if (before.trim()) parts.push(el("span", "dictation-before", (base > DICTATION_OVERLAY_BEFORE ? "…" : "") + before));
  if (heard) parts.push(el("strong", "dictation-heard", heard));
  if (session.preview) parts.push(el("span", "dictation-placeholder", (heard ? " " : "") + session.preview));
  else if (!heard) parts.push(el("span", "dictation-placeholder", session.started && !session.stopping ? "말씀하세요…" : ""));
  const text = $("dictation-overlay-text");
  text.replaceChildren(...parts);
  text.scrollTop = text.scrollHeight;
}
// The mic's trace: what the device's recognition did and what the board made of it, sent to
// the board a moment after each listening (event names, timings, counts, lengths and codes;
// never what was said). It tells a platform that hears nothing from words the board set aside.
const DICTATION_TRACE_EVENTS = 300;
const DICTATION_TRACE_DELAY_MS = 2500;
function dictationTrace(session, e, fields = {}) {
  const trace = session?.trace;
  if (!trace || trace.events.length >= DICTATION_TRACE_EVENTS) return;
  trace.events.push({ t: Date.now() - trace.t0, e, ...fields });
}
// The status line's words as a code: which of them the user saw.
function dictationReportCode(text) {
  if (!text) return "";
  const known = [[DICTATION_PREPARING, "preparing"], [DICTATION_LISTENING, "listening"], [DICTATION_ENDING, "ending"],
    [DICTATION_STALLED, "stalled"], [DICTATION_NOT_STARTED, "not-started"], [DICTATION_SILENCE_END, "silence"],
    [DICTATION_CHANGED, "changed"], [DICTATION_STUCK, "stuck"], [DICTATION_PARKED, "parked"]];
  for (const [message, code] of known) if (text === message) return code;
  const detail = /\(([a-z-]+)\)$/.exec(text)?.[1] || "";
  if (text.startsWith(DICTATION_ENDED_AT_ONCE)) return `ended-at-once:${detail}`;
  if (text.startsWith(DICTATION_INTERRUPTED)) return `interrupted:${detail}`;
  return detail ? `error:${detail}` : "other";
}
// A platform's error message as a code; its words never leave the device. WebKit reports
// most failures as "aborted" and puts the actual reason only in this message.
function dictationMessageCode(message) {
  const text = String(message || "");
  if (!text) return "";
  let hash = 0x811c9dc5;
  for (const char of text) hash = Math.imul(hash ^ char.codePointAt(0), 0x01000193) >>> 0;
  const kind = [[/audio|session|capture|microphone/i, "audio"], [/permission|denied|not allowed|authori/i, "perm"],
    [/network|connect|server/i, "net"], [/cancel|abort|interrupt/i, "cancel"], [/busy|in use|already/i, "busy"],
    [/speech|recogni/i, "speech"]].find(([pattern]) => pattern.test(text))?.[1] || "msg";
  return `${kind}:${hash.toString(16).padStart(8, "0")}.${Math.min(text.length, 9999)}`;
}
// Where the focus was when the mic was pressed (an element's kind and id, never its text).
function dictationFocusCode() {
  const node = document.activeElement;
  if (!node || node === document.body) return "body";
  return `${String(node.tagName || "").toLowerCase()}:${String(node.id || "")}`.replace(/[^A-Za-z0-9_.:+-]/g, "").slice(0, 40);
}
function sendDictationTrace(session, outcome) {
  const trace = session.trace;
  if (!trace || trace.sent) return;
  trace.sent = true;
  // A recognition that still starts or answers after the end belongs to it too.
  setTimeout(() => {
    api("/api/diagnostics/dictation", { method: "POST",
      body: { env: trace.env, outcome: dictationReportCode(outcome), events: trace.events } }).catch(() => {});
  }, DICTATION_TRACE_DELAY_MS);
}
function dictationInputState(field) {
  const selected = selectedSession();
  const composing = field === $("terminal-draft") ? state.composing
    : selected && field === $("chat-input") ? chatEntry(selected).composing : false;
  return { disabled: !!field?.disabled, readOnly: !!field?.readOnly, composing: !!composing };
}
// The field at a press: its keyboard let go of (see startDictation) and where the words go.
function dictationPress(field, releaseKeyboard) {
  const focused = document.activeElement === field;
  // Touch keyboards get in the listening's way: Android's (Samsung's among them) rewrite or
  // commit again a focused field's text they did not type, which reads as the user's own
  // typing, and iPadOS gives the recognition no sound while its on-screen keyboard is up (it
  // starts, and hears nothing). So the chat input's keyboard lets go while it listens. The
  // terminal's input line does too on WebKit, even if a keyboard animation lost its height
  // baseline; elsewhere it only lets go of an on-screen keyboard. Focusless hardware keys
  // never go to the CLI while that line listens. Let go before reading the field: a keyboard
  // may write the words it held once more.
  const letGo = focused && (webkitTouchDictation() || (touchDevice() && (releaseKeyboard || keyboardOpen())));
  const press = { focused, letGo, pressValue: String(field.value || "").length, act: dictationFocusCode(), kb: keyboardOpen() };
  if (letGo) field.blur?.();
  const value = String(field.value || "");
  const start = Number.isInteger(field.selectionStart) ? Math.min(field.selectionStart, value.length) : value.length;
  const end = Number.isInteger(field.selectionEnd) ? Math.min(Math.max(start, field.selectionEnd), value.length) : start;
  return { ...press, value, start, end };
}
// One listening's trace: what the device's recognition did, from the press (see dictationTrace).
function dictationTraceFor(field, press, extra = {}) {
  return { t0: Date.now(), sent: false, events: [], env: {
    api: globalThis.SpeechRecognition ? "standard" : "webkit", field: String(field.id || ""),
    standalone: !!window.matchMedia?.("(display-mode: standalone)")?.matches, touch: touchDevice(),
    cumulative: dictationCumulative(), visibility: String(document.visibilityState || ""),
    focused: press.focused, letGo: press.letGo, pressValue: press.pressValue, value: press.value.length,
    start: press.start, end: press.end,
    // The keyboard and focus at the press, how long ago (and how) the last listening ended,
    // and how many recognitions this page made before it.
    kb: press.kb, act: press.act,
    sinceEnd: state.dictationEndedAt ? Math.min(Date.now() - state.dictationEndedAt, 1e9) : null,
    lastEnd: state.dictationEndHow || "", made: state.dictationMade || 0,
    ...extra, ...dictationInputState(field) } };
}
// The first way a recognition ended is kept (an abort's late end does not overwrite it).
function noteDictationEnd(session, how) {
  if (!session.invoked || session.endNoted) return;
  session.endNoted = true;
  state.dictationEndedAt = Date.now();
  state.dictationEndHow = String(how || "").replace(/[^A-Za-z0-9_.:+-]/g, "").slice(0, 40);
}
// Checked once a second while it listens: still on screen, an error, or nothing for too long.
function dictationTimer(session) {
  return setInterval(() => {
    if (state.dictation !== session) return;
    if (!session.active()) {
      stopDictation({ abort: true });
      return;
    }
    // An error the engine reported without ending (seen in WebKit) is said, with its code.
    // On Android "no speech" is followed by its end, which listens on (dictationResumable).
    if (session.error && !(dictationCumulative() && session.error === "no-speech" && dictationResumable(session))) {
      stopDictation({ abort: true, message: dictationOutcome(session) });
      return;
    }
    session.ticks++;
    session.idle++;
    if (!session.started && session.ticks >= DICTATION_START_TICKS) stopDictation({ abort: true, message: DICTATION_NOT_STARTED });
    else if (session.started && !session.stopping && session.idle >= DICTATION_SILENCE_TICKS) {
      session.silent = true;
      stopDictation();
    }
  }, 1000);
}
// Whether ending this listening only parks it (DICTATION_PARK_MS): a WebKit touch device,
// a recognition that started and has not failed.
function dictationParkable(session) {
  return webkitTouchDictation() && session.started && session.invoked && !session.error && !!session.recognition;
}
// settle: the last words still land for a moment (the mic pressed again); otherwise at once
// (a send: what was sent is what was heard).
function parkDictation(session, settle) {
  if (settle && !session.stopping) {
    session.stopping = true;
    session.report(DICTATION_ENDING);
    renderDictation();
    clearTimeout(session.stopTimer);
    session.stopTimer = setTimeout(() => {
      if (state.dictation === session) parkDictation(session, false);
    }, DICTATION_PARK_SETTLE_MS);
    return;
  }
  state.dictation = null;
  state.dictationParked = session;
  clearInterval(session.timer);
  clearTimeout(session.stopTimer);
  session.stopping = false;
  session.parkedAt = Date.now();
  session.skip = session.seen;
  session.skipped = dictationSkipped(session.lastResults, session.skip);
  dictationTrace(session, "park");
  session.report(DICTATION_PARKED);
  renderDictation();
  dictationSendIfAsked(session);
  sendDictationTrace(session, DICTATION_PARKED);
  clearTimeout(session.parkTimer);
  session.parkTimer = setTimeout(() => {
    if (state.dictationParked === session) dropParkedDictation("expired");
  }, DICTATION_PARK_MS);
}
// The words of the results a park sets aside: a list that no longer begins with them started
// over (WebKit after a pause), even as long as the old one.
function dictationSkipped(results, count) {
  return Array.from(results || []).slice(0, count).map((result) => String(result?.[0]?.transcript || ""));
}
// The send button of the field a listening writes into (the chat's 보내기, the terminal
// line's 보내기): pressed as the user would, so every rule of that send (nothing to send, a
// send under way, a locked field, a word still composing committed first) still holds.
function dictationSendButton(field) {
  return field === $("chat-input") ? $("chat-send") : field === $("terminal-draft") ? $("draft-paste") : field === $("woni-input") ? $("woni-send") : null;
}
// A listening that failed, left the screen or lost its words to other text sends nothing (an
// end with nothing heard still sends what the field holds). Our stop answered with "aborted"
// is a plain end (dictationOutcome).
function dictationFailed(session, message = "") {
  return !session.active() || message === DICTATION_CHANGED
    || (!!session.error && !(session.error === "aborted" && session.stopping));
}
// The mic screen's 보내기 was pressed: now that the listening is done (parked or ended, its
// last words in the field), its field's send runs once, unless it failed (dictationFailed).
function dictationSendIfAsked(session, failed = false) {
  const send = session.sendWhenDone;
  if (!send) return;
  session.sendWhenDone = null;
  if (failed) {
    dictationTrace(session, "send-dropped");
    return;
  }
  dictationTrace(session, "send");
  setTimeout(() => send.click?.(), 0);
}
// The parked engine ends (its time is up, the page is hidden, another kind of start).
function dropParkedDictation(reason) {
  const session = state.dictationParked;
  if (!session) return;
  state.dictationParked = null;
  clearTimeout(session.parkTimer);
  noteDictationEnd(session, "parked:" + reason);
  try {
    session.recognition?.abort();
  } catch {
    // Already ended.
  }
  session.report("");
  renderDictation();
}
// The mic pressed while an engine is parked: it listens on at once, into this field at its caret.
function resumeDictation(session, field, { report, active, releaseKeyboard }) {
  state.dictationParked = null;
  clearTimeout(session.parkTimer);
  const press = dictationPress(field, releaseKeyboard);
  const parkedMs = Math.min(Date.now() - (session.parkedAt || Date.now()), 1e9);
  Object.assign(session, { field, reportTo: report, active, prefix: press.value.slice(0, press.start), suffix: press.value.slice(press.end),
    written: press.value, wrote: false, results: [], finals: [], finalText: "", restarts: 0, heard: false, started: true,
    silent: false, error: "", errorMessage: "", applying: false, stopping: false, ticks: 0, idle: 0, base: press.start,
    trace: dictationTraceFor(field, press, { resumed: true, parkedMs }) });
  state.dictation = session;
  session.timer = dictationTimer(session);
  dictationTrace(session, "press");
  dictationTrace(session, "resume", { skip: session.skip });
  session.report(DICTATION_LISTENING);
  renderDictation();
  return true;
}
// report(text): the field's own status line ("" clears what this said); active(): whether
// the field is still the one on screen.
function startDictation(field, { report, active, releaseKeyboard = false, target, context = () => "" }) {
  if (state.voicePending || state.dictation?.nano) return false;
  if (window.SessionholicWorkspace?.claimDictation?.() === false) return false;
  if (state.air15Dictation) {
    if (!field || field.disabled || field.readOnly) return false;
    const session = new NanoDictation(field, { report, active, releaseKeyboard, target, context });
    state.dictation = session;
    renderDictation();
    session.open();
    return true;
  }
  const Recognition = speechRecognitionClass();
  if (!Recognition || !field || field.disabled || field.readOnly) return false;
  // One listening at a time: another field's is parked (or aborted), then this one goes on.
  stopDictation({ abort: true, park: true });
  if (state.dictationParked?.parkError) dropParkedDictation("error");
  if (state.dictationParked) return resumeDictation(state.dictationParked, field, { report, active, releaseKeyboard });
  const press = dictationPress(field, releaseKeyboard);
  const trace = dictationTraceFor(field, press);
  const make = (Kind = Recognition) => {
    const made = new Kind();
    state.dictationMade = (state.dictationMade || 0) + 1;
    made.lang = DICTATION_LANG;
    made.interimResults = true;
    made.continuous = true;
    made.maxAlternatives = 1;
    if ("phrases" in made && globalThis.SpeechRecognitionPhrase) {
      try {
        made.phrases = ["하던일", "원이", "기디언", "코덱스", "클로드", "맥미니", "ChatGPT", "GitHub", "터미널"]
          .map(word => new globalThis.SpeechRecognitionPhrase(word, 3));
      } catch { /* Optional on browsers that expose only part of the API. */ }
    }
    return made;
  };
  let recognition;
  try {
    recognition = make();
  } catch {
    report("이 브라우저에서 음성 입력을 시작하지 못했습니다. 키보드의 받아쓰기를 써 주세요.");
    return false;
  }
  const session = { field, recognition, reportTo: report, active, prefix: press.value.slice(0, press.start), suffix: press.value.slice(press.end),
    written: press.value, wrote: false, results: [], finals: [], finalText: "", restarts: 0, heard: false, started: false, silent: false, error: "", errorMessage: "", applying: false, stopping: false,
    ticks: 0, idle: 0, timer: null, stopTimer: null, parkTimer: null, beganAt: 0, endNoted: false, seen: 0, skip: 0, trace,
    base: press.start };
  session.report = (text) => {
    session.reportTo(text);
    dictationTrace(session, "say", { why: dictationReportCode(text), ...dictationInputState(session.field) });
    if (state.dictation === session) renderDictationOverlay();
  };
  // A recognition replaced by another is over: what it still reports is traced, never applied.
  const replaced = (rec, name) => {
    if (session.recognition === rec) return false;
    dictationTrace(session, "old:" + name);
    return true;
  };
  // A recognition whose listening already ended (aborted before the platform started it) does
  // not keep the microphone: its first sign of life stops it. A parked one is still wanted.
  const orphaned = (rec) => {
    if (state.dictation === session || state.dictationParked === session) return false;
    dictationTrace(session, "orphan");
    try {
      rec.abort();
    } catch {
      // Already ended.
    }
    return true;
  };
  const listening = (rec) => {
    if (orphaned(rec) || session.started) return;
    session.started = true;
    session.idle = 0;
    session.report(DICTATION_LISTENING);
  };
  // WebKit on a touch device: an audio start this soon after the start was asked for is a
  // capture that gives no sound (DICTATION_STALE_START_MS). It ends the listening at once.
  const staleStart = (lag) => {
    if (!webkitTouchDictation() || state.dictation !== session || session.stopping || session.heard
        || lag > DICTATION_STALE_START_MS) return false;
    dictationTrace(session, "stale", { lag });
    stopDictation({ abort: true, message: DICTATION_STUCK });
    return true;
  };
  for (const name of ["start", "audiostart"]) {
    recognition["on" + name] = () => {
      if (replaced(recognition, name)) return;
      const lag = Date.now() - session.beganAt;
      dictationTrace(session, name, { cur: state.dictation === session, lag });
      if (name === "audiostart" && staleStart(lag)) return;
      listening(recognition);
    };
  }
  for (const name of ["soundstart", "speechstart", "speechend", "soundend", "audioend", "nomatch"])
    recognition["on" + name] = () => {
      if (replaced(recognition, name)) return;
      if (name === "speechstart" && state.dictation === session) session.idle = 0;
      dictationTrace(session, name, { cur: state.dictation === session });
    };
  recognition.onresult = (event) => {
    if (replaced(recognition, "result")) return;
    const all = Array.from(event?.results || []);
    // Some engines clear the result list before ending. Keep the last words and parked offset.
    if (!all.some(result => String(result?.[0]?.transcript || "").trim())) {
      orphaned(recognition);
      return;
    }
    // A list shorter than what was set aside, or not beginning with its words, started over
    // (WebKit after a pause): all of it is new.
    const restarted = all.length < session.skip || (session.skipped || [])
      .some((text, index) => index < session.skip && text !== String(all[index]?.[0]?.transcript || ""));
    if (restarted) Object.assign(session, { skip: 0, skipped: null });
    session.seen = all.length;
    session.lastResults = all;
    if (state.dictationParked === session) {
      // Parked: what it hears is not written; a resume starts after it.
      session.skip = all.length;
      session.skipped = dictationSkipped(all, all.length);
      return;
    }
    const list = all.slice(session.skip);
    const words = dictationText(list);
    dictationTrace(session, "result", { cur: state.dictation === session, n: list.length, idx: event?.resultIndex ?? null,
      fin: list.filter((result) => result?.isFinal).length, last: !!list.at(-1)?.isFinal, len: words.length });
    if (orphaned(recognition)) return;
    const field = session.field;
    // Off screen, or the text changed by other means (a paste, a restored message): those win.
    if (!session.active()) {
      dictationTrace(session, "inactive", { chat: chatVisible(), hidden: !!document.hidden });
      stopDictation({ abort: true });
      return;
    }
    if (field.value !== session.written && !rebaseDictation(session)) {
      dictationTrace(session, "changed", { value: String(field.value || "").length, written: session.written.length });
      stopDictation({ abort: true, message: DICTATION_CHANGED });
      return;
    }
    if (!words) return;
    listening(recognition);
    session.idle = 0;
    session.restarts = 0;  // Heard: a long dictation restarts once per phrase without limit.
    // Final results never change and keep their places while the list grows (results still
    // changing may merge or drop). A list whose earlier finals are gone or say something
    // else started over (WebKit after a pause): the words those finals wrote stay, and the
    // new list follows them, unless it repeats or revises the same utterance.
    const finals = [];
    for (const result of list) {
      if (!result?.isFinal) break;
      finals.push(String(result?.[0]?.transcript || ""));
    }
    const same = (a, b) => dictationRepeats(a, b) && dictationRepeats(b, a);
    const kept = session.finals.every((text, i) => i < finals.length && same(text, finals[i]));
    const repeats = dictationRevision(session.finalText, words);
    if (!kept && session.finalText && !repeats) {
      session.prefix += (session.prefix && !/\s$/.test(session.prefix) ? " " : "") + session.finalText;
    }
    session.finals = finals;
    session.finalText = dictationText(list.slice(0, finals.length));
    session.results = list;
    session.heard = true;
    applyDictation(session, words);
  };
  recognition.onerror = (event) => {
    if (replaced(recognition, "error")) return;
    dictationTrace(session, "error", { code: String(event?.error || "unknown").slice(0, 40), cur: state.dictation === session,
      ...(event?.message ? { msg: dictationMessageCode(event.message) } : {}) });
    if (state.dictation === session) {
      // A browser may expose phrases even when the selected recognition service rejects them.
      if (event?.error === "phrases-not-supported" && !session.retriedPlain && !session.heard && !session.stopping) {
        try {
          recognition.phrases = [];
          session.retryPlain = true;
          return;
        } catch { /* Report the original error below. */ }
      }
      session.error = String(event?.error || "unknown");
      session.errorMessage = String(event?.message || "").trim();
    } else if (state.dictationParked === session) {
      // A parked engine that failed (WebKit may not end it) is not resumed: the next press starts anew.
      session.parkError = String(event?.error || "unknown");
    }
  };
  recognition.onend = () => {
    if (replaced(recognition, "end")) return;
    if (state.dictationParked === session) {
      // The parked engine ended by itself: the next press starts a new one.
      dictationTrace(session, "end", { parked: true });
      state.dictationParked = null;
      clearTimeout(session.parkTimer);
      noteDictationEnd(session, "parked:ended");
      session.report("");
      renderDictation();
      return;
    }
    if (session.retryPlain && state.dictation === session && session.active() && !session.stopping && !session.error && !session.heard) {
      session.retryPlain = false;
      session.retriedPlain = true;
      session.beganAt = Date.now();
      try { recognition.start(); return; } catch { session.error = "start"; }
    }
    noteDictationEnd(session, session.stopping ? "stop" : session.error ? "error:" + session.error : "end");
    dictationTrace(session, "end", { cur: state.dictation === session, heard: session.heard, idle: session.idle });
    if (state.dictation === session && dictationResumable(session)) {
      // What it wrote stays; the next round's words follow it.
      const text = dictationText(session.results);
      if (text) session.prefix += (session.prefix && !/\s$/.test(session.prefix) ? " " : "") + text;
      Object.assign(session, { results: [], finals: [], finalText: "", error: "", errorMessage: "", restarts: session.restarts + 1, skip: 0 });
      try {
        recognition.start();
        dictationTrace(session, "restart", { ok: true, round: session.restarts });
        return;
      } catch {
        // Not startable again: it ends as before.
        dictationTrace(session, "restart", { ok: false, round: session.restarts });
      }
    }
    finishDictation(session);
  };
  state.dictation = session;
  session.timer = dictationTimer(session);
  dictationTrace(session, "press");
  session.report(DICTATION_PREPARING);
  renderDictation();
  dictationTrace(session, "begin", { focused: document.activeElement === field, ...dictationInputState(field) });
  try {
    session.invoked = true;
    session.beganAt = Date.now();
    recognition.start();
    return true;
  } catch {
    session.invoked = false;
    dictationTrace(session, "error", { code: "start-threw" });
    session.error = "start";
    finishDictation(session);
    return false;
  }
}
function applyDictation(session, text) {
  const { field } = session;
  const lead = text && session.prefix && !/\s$/.test(session.prefix) ? " " : "";
  const trail = text && session.suffix && !/^\s/.test(session.suffix) ? " " : "";
  const before = session.prefix + lead + text;
  field.value = before + trail + session.suffix;
  session.written = field.value;
  if (text) session.wrote = true;
  dictationTrace(session, "apply", { len: text.length, value: field.value.length, focused: document.activeElement === field });
  if (document.activeElement === field) field.setSelectionRange?.(before.length, before.length);
  // The field's own input handling (draft saving, sizing) runs as for typing.
  session.applying = true;
  try {
    field.dispatchEvent(new Event("input", { bubbles: true }));
  } finally {
    session.applying = false;
  }
  if (state.dictation === session) renderDictationOverlay();
}
// What the field's status line says when a listening ends ("" for a plain end after words).
// Our own aborts never reach the end handler, so an "aborted" there is the platform's (or its
// answer to our stop, which is a plain end).
function dictationOutcome(session) {
  if (!session.active()) return ""; // a field that left the screen is not told later, out of context
  const platformAbort = session.error === "aborted" && !session.stopping;
  const error = session.error === "aborted" ? "" : session.error;
  if (platformAbort) return session.heard ? `${DICTATION_INTERRUPTED} (aborted)` : `${DICTATION_ENDED_AT_ONCE} (aborted)`;
  if (error) return dictationErrorText(error, session.errorMessage);
  if (!session.stopping && !session.heard && session.ticks === 0) return `${DICTATION_ENDED_AT_ONCE} (end)`;
  if (!session.heard) return DICTATION_ERRORS["no-speech"];
  return session.silent ? DICTATION_SILENCE_END : "";
}
// An end the user did not ask for, on Android, while it is on screen and was heard or only
// paused: listen on (see DICTATION_RESTARTS).
function dictationResumable(session) {
  return dictationCumulative() && !session.stopping && session.started && session.active()
    && session.restarts < DICTATION_RESTARTS && session.idle < DICTATION_SILENCE_TICKS
    && !DICTATION_HARD_ERRORS.has(session.error) && session.error !== "aborted";
}
function finishDictation(session) {
  if (state.dictation !== session) return;
  state.dictation = null;
  clearInterval(session.timer);
  clearTimeout(session.stopTimer);
  const outcome = dictationOutcome(session);
  session.report(outcome);
  renderDictation();
  dictationSendIfAsked(session, dictationFailed(session));
  sendDictationTrace(session, outcome);
}
// stop: the last words still arrive (onend finishes); pressed again while it ends, or not
// ended in time (the recognition stopped answering), it is aborted. abort: nothing more lands.
// Where the engine can be parked (dictationParkable) a stop parks it once its last words
// landed, and an abort asked to park (a send, a command, another field) parks it at once.
function stopDictation({ abort = false, field = null, message = "", park = false } = {}) {
  const session = state.dictation;
  if (!session || (field && session.field !== field)) return;
  if (session.nano) {
    session.stop(abort || (session.stopping && !!session.problem));
    return;
  }
  if (!message && (park || !abort) && dictationParkable(session)) {
    const settle = !park && !session.stopping;
    dictationTrace(session, "stop", { park: true, settle });
    parkDictation(session, settle);
    return;
  }
  if (session.stopping) abort = true;
  dictationTrace(session, "stop", { abort, why: dictationReportCode(message) });
  if (!abort && !session.stopping) {
    session.stopping = true;
    // Its last words may still come; a second press aborts without waiting for the engine.
    session.report(DICTATION_ENDING);
    session.stopTimer = setTimeout(() => {
      if (state.dictation === session) stopDictation({ abort: true, message: !session.active() ? ""
        : session.error ? dictationOutcome(session) : session.heard ? DICTATION_STALLED
        : session.started ? DICTATION_ERRORS["no-speech"] : DICTATION_NOT_STARTED });
    }, DICTATION_STOP_WAIT_MS);
    try {
      session.recognition.stop();
    } catch {
      stopDictation({ abort: true });
    }
    return;
  }
  state.dictation = null;
  clearInterval(session.timer);
  clearTimeout(session.stopTimer);
  // Some engines never send end after abort: the end is noted here too.
  noteDictationEnd(session, "abort");
  try {
    session.recognition?.abort();
  } catch {
    // Already ended.
  }
  session.report(message);
  renderDictation();
  dictationSendIfAsked(session, dictationFailed(session, message));
  sendDictationTrace(session, message);
}
// The text changed by the user (typed, or an input method's word): their words win. An
// input method only re-marking the words that landed changes nothing and stops nothing.
function dictationTyped(field, event = null) {
  const session = state.dictation;
  if (session?.field !== field || session.applying) return;
  dictationTrace(session, "input", { type: String(event?.inputType || "").slice(0, 40), comp: !!event?.isComposing,
    value: String(field.value || "").length, written: session.written.length, focused: document.activeElement === field,
    wrote: session.wrote });
  if (field.value === session.written) return;
  if (session.nano) return session.stop(true);
  if (rebaseDictation(session)) dictationTrace(session, "rebase");
  else stopDictation({ abort: true });
}
// The field's own focus and input-method events while it listens, for the trace.
function dictationFieldEvent(field, e) {
  if (state.dictation?.field === field) dictationTrace(state.dictation, e, { value: String(field.value || "").length });
}
// Before any words landed, a change while the field has no focus is the keyboard letting go
// (committing or writing again the words it held, a moment later on Android): the field's
// text stays and the words will go where its caret is. Returns whether it took the change.
function rebaseDictation(session) {
  const { field } = session;
  if (session.wrote || document.activeElement === field) return false;
  const value = String(field.value || "");
  const start = Number.isInteger(field.selectionStart) ? Math.min(field.selectionStart, value.length) : value.length;
  const end = Number.isInteger(field.selectionEnd) ? Math.min(Math.max(start, field.selectionEnd), value.length) : start;
  Object.assign(session, { prefix: value.slice(0, start), suffix: value.slice(end), written: value, base: start });
  return true;
}
function draftDictationNote(text) {
  const note = $("draft-note");
  if (text || dictationTransient(note.textContent)) note.textContent = text;
}
function toggleDraftDictation() {
  const field = $("terminal-draft");
  if (dictationListening(field)) {
    stopDictation({ field });
    return;
  }
  if (!state.terminal) return;
  if (state.composing) {
    draftDictationNote("한글 조합을 마친 뒤 마이크를 눌러 주세요.");
    return;
  }
  if (state.draftPaste) {
    draftDictationNote("붙여넣는 중에는 음성 입력을 시작하지 않습니다.");
    return;
  }
  const terminalId = state.terminal.id;
  startDictation(field, {
    report: draftDictationNote, target: terminalId,
    context: () => JSON.stringify(terminalAttachmentDrafts.get(terminalId)?.attachments.map(file => file.id) || []),
    active: () => state.terminalVisible && !document.hidden && state.terminal?.id === terminalId && !state.draftPaste
      && $("terminal-draft") === field,
  });
}
const CHAT_COMMANDS = [
  { name: "model", label: "모델 선택" }, { name: "effort", label: "에포트 레벨 선택" },
  { name: "compact", label: "현재 대화 요약" }, { name: "clear", label: "새 대화 시작 · 기존 기록 보존" },
];
function updateSlashMenu(entry, box = $("chat-composer"), input = $("chat-input")) {
  const prefix = /^\/([a-z]*)$/.exec(entry.text.trim());
  const choices = prefix && !entry.composing && entry.slashDismissedText !== entry.text
    ? CHAT_COMMANDS.filter((item) => item.name.startsWith(prefix[1])) : [];
  const previous = $("chat-slash-options");
  entry.slashChoices = choices;
  if (!choices.length && !previous && input?.getAttribute?.("aria-expanded") === "false") return;
  previous?.remove?.();
  input?.removeAttribute?.("aria-activedescendant");
  input?.setAttribute("aria-expanded", String(!!choices.length));
  if (!choices.length || !box || !input || !currentChat(entry)) return;
  entry.slashIndex = Math.min(entry.slashIndex || 0, choices.length - 1);
  const menu = el("div", "chat-slash-options");
  menu.id = "chat-slash-options"; menu.setAttribute("role", "listbox"); menu.setAttribute("aria-label", "슬래시 명령");
  choices.forEach((item, index) => {
    const option = button(`/${item.name} · ${item.label}`, "chat-slash-option", () => chooseSlash(entry, index, input));
    option.id = `chat-slash-option-${index}`; option.setAttribute("role", "option");
    option.setAttribute("aria-selected", String(index === entry.slashIndex));
    option.addEventListener("pointerdown", (event) => event.preventDefault());
    menu.append(option);
  });
  input.setAttribute("aria-controls", menu.id); input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-activedescendant", `chat-slash-option-${entry.slashIndex}`);
  box.append(menu);
}
function chooseSlash(entry, index, input) {
  const item = entry.slashChoices?.[index];
  if (!item || !currentChat(entry)) return;
  entry.text = `/${item.name} `; entry.revision++; input.value = entry.text;
  entry.slashDismissedText = entry.text;
  updateSlashMenu(entry); updateChatComposer(entry);
  input.focus({ preventScroll: true });
}
function slashKeydown(entry, event, input) {
  if (event.isComposing || event.keyCode === 229 || entry.composing || !entry.slashChoices?.length) return false;
  if (!["ArrowDown", "ArrowUp", "Enter", "Tab", "Escape"].includes(event.key) || event.ctrlKey || event.metaKey || event.shiftKey) return false;
  event.preventDefault();
  if (event.key === "Escape") { entry.slashDismissedText = entry.text; updateSlashMenu(entry); }
  else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    entry.slashIndex = ((entry.slashIndex || 0) + (event.key === "ArrowDown" ? 1 : -1) + entry.slashChoices.length) % entry.slashChoices.length;
    updateSlashMenu(entry);
  } else chooseSlash(entry, entry.slashIndex || 0, input);
  return true;
}
function updateModelControls(entry, session = selectedSession() || null) {
  if (!currentChat(entry, session)) return;
  const supported = chatSupported(entry, session);
  const settings = entry.data?.modelSettings || {};
  const next = entry.source.agent === "codex" ? settings.next || {} : {};
  const selected = { model: next.model || settings.model, effort: next.effort || settings.effort };
  const changed = ["model", "effort"].some((kind) => next[kind] && next[kind] !== settings[kind]);
  const observedLabel = settings.observed === "last_response" ? "마지막 응답" : "세션에서 확인";
  const observedValues = [settings.model || "모델 미확인", settings.effort || "에포트 미확인"];
  // A Claude conversation's model and effort come from its newest response (last_response),
  // or from its terminal's status line (runtime).
  const observed = `${settings.observed === "last_response" ? "마지막 응답에서 확인" : "세션에서 확인"}: ${observedValues.join(" · ")}`;
  const note = $("chat-model-selection-note");
  const noteText = changed ? `다음 메시지에 사용 · ${observed}` : "";
  const summary = $("chat-model-summary");
  // Before the session's state is read, it is not "미확인" yet: the drawn "확인 중…" stays.
  const reading = !entry.data;
  const values = [selected.model || "모델 미확인", selected.effort || "에포트 미확인"].join(" · ");
  const summaryText = reading ? "모델·에포트 확인 중…" : (changed ? "선택 " : "") + values;
  const controlText = (kind) => reading ? "확인 중…" : selected[kind] || "미확인";
  const apply = () => {
    if (note) {
      if (note.textContent !== noteText) note.textContent = noteText;
      note.hidden = !changed;
    }
    if (summary) {
      if (summary.textContent !== summaryText) summary.textContent = summaryText;
      summary.title = changed ? `다음 메시지 설정: ${values} · ${observed}` : observed;
    }
    for (const kind of ["model", "effort"]) {
      const control = $(`chat-${kind}-control`);
      if (!control) continue;
      const actual = settings[kind], pending = next[kind] && next[kind] !== actual ? next[kind] : null;
      if (control.textContent !== controlText(kind)) control.textContent = controlText(kind);
      const label = kind === "model" ? "모델" : "에포트";
      const explanation = pending ? `다음 메시지에 사용 · ${observedLabel}: ${actual || "미확인"}` : settings.observed === "last_response" ? `마지막 응답에서 확인한 ${label}` : `${label} 선택`;
      control.title = `${label}: ${control.textContent} · ${explanation}`;
      control.setAttribute("aria-label", `${label}: ${control.textContent} · 선택하기`);
      control.disabled = !supported || entry.sending || !!entry.pending || !!entry.commandBusy || networkOffline();
    }
  };
  // Another model name can wrap the header's text: only then is the reader's place kept.
  const headChanges = (note && (note.textContent !== noteText || note.hidden !== !changed)) ||
    (summary && summary.textContent !== summaryText) ||
    ["model", "effort"].some((kind) => $(`chat-${kind}-control`) && $(`chat-${kind}-control`).textContent !== controlText(kind));
  if (headChanges) keepReadingPlace(apply);
  else apply();
}
function closeChatSettings() {
  $("chat-settings-panel")?.remove?.();
  for (const kind of ["model", "effort"]) $(`chat-${kind}-control`)?.setAttribute("aria-expanded", "false");
}
async function openChatSettings(entry, kind) {
  if (!currentChat(entry) || entry.commandBusy || entry.sending || entry.pending) return;
  const control = $(`chat-${kind}-control`);
  const parent = $("detail-head") || control?.parentElement;
  if (!control || !parent) return;
  closeQuickReplies();
  closeChatSettings();
  // Slash commands must open a visible panel even when focus/typing folds the controls.
  const panel = el("div", "chat-settings-panel"); panel.id = "chat-settings-panel";
  panel.setAttribute("role", "group"); panel.setAttribute("aria-label", kind === "model" ? "모델 선택" : "에포트 레벨 선택");
  panel.append(el("p", "muted", "선택지를 확인하고 있습니다…"));
  parent.append(panel);
  control.setAttribute("aria-expanded", "true");
  const close = () => { if ($("chat-settings-panel") === panel) closeChatSettings(); };
  const epoch = state.authEpoch;
  const draftRevision = entry.revision;
  try {
    const data = await api("/api/chat/command", { method: "POST", body: { source: entry.source, command: "models" } });
    if (epoch !== state.authEpoch || !currentChat(entry) || $("chat-settings-panel") !== panel) return;
    const current = data.next?.model ? data.next : data.current || {};
    const model = (data.models || []).find((row) => row.model === current.model || current.model?.toLowerCase().includes(row.model.toLowerCase()));
    const values = kind === "model" ? (data.models || []).map((row) => ({ value: row.model, label: row.label || row.model }))
      : (model?.efforts || []).map((value) => ({ value, label: value }));
    const label = el("label", "", kind === "model" ? "모델" : "에포트 레벨"); label.htmlFor = "chat-setting-choice";
    const select = el("select"); select.id = "chat-setting-choice";
    for (const item of values) { const option = el("option", "", item.label); option.value = item.value; select.append(option); }
    if (values.some((item) => item.value === current[kind])) select.value = current[kind];
    // A full model id ("claude-opus-5-5") picks its family ("opus").
    else if (kind === "model" && model) select.value = model.model;
    else if (values.length) select.value = values[0].value;
    const apply = button("적용", "primary", async () => {
      if (!select.value || !currentChat(entry) || entry.commandBusy) return;
      const ok = await executeChatCommand(entry, kind, select.value);
      if (ok) {
        close();
        if (currentChat(entry) && entry.revision === draftRevision && entry.text.trim() === `/${kind}`) {
          entry.text = ""; entry.revision++; $("chat-input").value = ""; updateSlashMenu(entry); updateChatComposer(entry);
        }
      }
    });
    apply.disabled = !values.length;
    panel.replaceChildren(label, select, el("p", "muted", entry.source.agent === "codex" ? "다음 웹 입력부터 적용됩니다. 진행 중인 작업은 현재 설정을 유지합니다." : "Claude의 명령 결과에서 적용 여부를 확인합니다."),
      ...(!values.length ? [el("p", "", "현재 모델의 선택지를 확인하지 못했습니다. 모델을 먼저 선택해 주세요.")] : []), apply, button("닫기", "quiet", close));
  } catch (error) {
    if (epoch === state.authEpoch && currentChat(entry) && $("chat-settings-panel") === panel)
      panel.replaceChildren(el("p", "", error.message), button("닫기", "quiet", close));
  }
}
async function executeChatCommand(entry, command, value = null, { returnResult = false } = {}) {
  const canForkClaude = command === "fork" && entry.source.agent === "claude" && chatReadSupported(entry) && !chatHostOffline(entry, selectedSession());
  if (!currentChat(entry) || !(chatSupported(entry) || canForkClaude) || entry.commandBusy || entry.sending || entry.pending || entry.uploads || entry.composing) return false;
  if (entry.commandRequest?.command === 'fork' && entry.commandRequest.status !== 'applied' &&
      (command !== 'fork' || entry.commandRequest.value !== value)) {
    entry.error = entry.inputError = '확인 중인 대화 분기 결과를 먼저 확인해 주세요.'; updateChatComposer(entry); return false;
  }
  stopDictation({ abort: true, park: true, field: $("chat-input") });
  closeQuickReplies();
  entry.stateEpoch++;
  if (!entry.commandRequest || entry.commandRequest.command !== command || entry.commandRequest.value !== value || entry.commandRequest.status === "applied")
    entry.commandRequest = { requestId: requestId(), command, value, status: "pending" };
  const commandRequest = entry.commandRequest;
  entry.commandBusy = true; entry.error = entry.inputError = ""; entry.notice = "명령을 적용하고 있습니다…";
  const epoch = state.authEpoch;
  updateChatComposer(entry); updateModelControls(entry);
  try {
    const result = await api("/api/chat/command", { method: "POST", body: { source: entry.source, command, value, requestId: commandRequest.requestId } });
    if (epoch !== state.authEpoch) return false;
    entry.stateEpoch++;
    entry.notice = result.reason || "명령을 전달했습니다.";
    if (entry.data && (result.current || result.next)) entry.data.modelSettings = { ...(entry.data.modelSettings || {}), ...(result.current || {}), ...(result.next ? { next: result.next } : {}) };
    if (result.terminalId) refreshTerminals();
    if (result.status === "unknown" || result.status === "rejected") {
      if (result.status === "rejected") entry.commandRequest = null; else commandRequest.status = "unknown";
      entry.error = entry.inputError = entry.notice; entry.notice = ""; return false;
    }
    commandRequest.status = "applied";
    if (currentChat(entry)) loadChatState(selectedSession(), true);
    return returnResult ? result : true;
  } catch (error) {
    if (error.dispatchState === "not_started") entry.commandRequest = null; else commandRequest.status = "unknown";
    if (epoch === state.authEpoch && !error.unauthorized && !error.staleAuth) { entry.error = entry.inputError = error.message; entry.notice = ""; }
    return false;
  } finally {
    if (epoch === state.authEpoch) { entry.commandBusy = false; updateChatComposer(entry); updateModelControls(entry); }
  }
}
async function runSlashCommand(entry, text, attachments) {
  if (entry.commandBusy || entry.sending || entry.pending || entry.uploads || entry.uploadQueue?.length || entry.composing) return;
  const match = /^\/(model|effort|compact|clear)(?:\s+(\S+))?$/.exec(text);
  if (!match || attachments.length || ["compact", "clear"].includes(match?.[1]) && match?.[2]) {
    entry.error = entry.inputError = "지원하는 명령을 첨부 없이 입력해 주세요: /model, /effort, /compact, /clear"; updateChatComposer(entry); return;
  }
  const [, command, value] = match;
  if (["model", "effort"].includes(command) && !value) { openChatSettings(entry, command); return; }
  const revision = entry.revision;
  let ok;
  if (command === "clear") { openNewSession(); ok = true; }
  else ok = await executeChatCommand(entry, command, value || null);
  if (ok && currentChat(entry) && entry.revision === revision && entry.text.trim() === text) {
    entry.text = ""; entry.revision++; $("chat-input").value = "";
    updateSlashMenu(entry); updateChatComposer(entry);
  }
}
function buildChatComposer(s) {
  const entry = chatEntry(s);
  // Detached editors can still emit Android IME events after a session switch.
  // Their final input belongs to that editor, never to a newly mounted draft.
  entry.composing = false;
  const editorEpoch = ++entry.editorEpoch;
  const editorCurrent = (selected) => entry.editorEpoch === editorEpoch && currentChat(entry, selected);
  const box = el("section", `chat-composer${entry.expanded ? "" : " is-compact"}`);
  box.id = "chat-composer";
  box.setAttribute("aria-label", "실제 세션에 메시지 보내기");
  box.dataset.source = chatKey(entry.source);
  const heading = el("div", "chat-heading");
  heading.hidden = !entry.expanded;
  heading.append(el("strong", null, "이 작업에 메시지 보내기"), el("span", "chat-route", `${s.hostLabel || s.host} · ${AGENTS[s.agent] || s.agent} · ${sessionAccountLabel(s)}`));
  const status = el("div", "chat-status");
  status.id = "chat-status";
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  // A Claude background session takes input only through a board terminal; the
  // board never opens one by itself, so the user opens it here (the same plan
  // flow as "터미널·승인") and sends after coming back.
  const gate = el("div", "chat-terminal-gate");
  gate.id = "chat-terminal-gate";
  gate.hidden = true;
  const gateText = el("span", "chat-terminal-gate-text");
  gateText.id = "chat-terminal-gate-text";
  const openTerminal = button("터미널 열기", "primary", () => { if (editorCurrent()) openChatTerminal(s); });
  openTerminal.id = "chat-open-terminal";
  gate.append(gateText, openTerminal);
  const recovery = el("div", "chat-recovery");
  recovery.id = "chat-recovery"; recovery.hidden = true;
  const recoveryText = el("span", "chat-terminal-gate-text"); recoveryText.id = "chat-recovery-text";
  const recover = button("세션 다시 열기", "primary", () => { if (editorCurrent()) return recoverChatSession(s); });
  recover.id = "chat-recover";
  recovery.append(recoveryText, recover);
  const evidence = el("div", "chat-delivery-evidence");
  evidence.id = "chat-delivery-evidence";
  evidence.hidden = true;
  const attachmentsLabel = el("p", "chat-attachments-label");
  attachmentsLabel.id = "chat-attachments-label";
  attachmentsLabel.hidden = true;
  const attachments = el("div", "chat-attachments");
  attachments.id = "chat-attachments";
  const input = el("textarea", "chat-input");
  input.id = "chat-input";
  input.rows = entry.expanded ? 3 : 1;
  input.placeholder = chatPlaceholder(false);
  input.setAttribute("aria-label", "메시지");
  input.setAttribute("enterkeyhint", "enter");
  for (const [name, value] of [["spellcheck", "false"], ["autocorrect", "off"], ["autocomplete", "off"], ["autocapitalize", "off"]]) input.setAttribute(name, value);
  input.value = entry.text;
  const beginNextDraft = () => {
    if (entry.composing || !draftIsPending(entry) || !editorCurrent()) return;
    entry.pending.preserveDraft = true;
    entry.text = "";
    if (input.value) input.value = "";
    entry.attachments = [];
    entry.revision++;
    updateChatComposer(entry);
  };
  input.addEventListener("beforeinput", beginNextDraft);
  // A send waiting for the input method to commit the word it still composes (see send).
  let sendCommit = null;
  const settleSendCommit = () => {
    const pending = sendCommit;
    if (!pending || pending.frameQueued) return;
    pending.frameQueued = true;
    // compositionend follows the field's update; the frame also takes late input notices.
    requestAnimationFrame(() => {
      if (sendCommit !== pending) return;
      sendCommit = null;
      clearTimeout(pending.timer);
      pending.resolve(!entry.composing);
    });
  };
  input.addEventListener("input", (event) => {
    const dictating = !!state.dictation || !!state.dictationParked;
    dictationTyped(input, event);
    const selected = selectedSession() || null;
    if (!editorCurrent(selected)) return;
    const hadText = !!entry.text.trim(), wasComposing = entry.composing, wasCollapsed = entry.inputCollapsed;
    const wasPending = draftIsPending(entry), wasBlocked = chatPendingBlocks(entry);
    const hadNotice = !!(entry.notice || entry.dictationNotice || entry.inputError);
    if (input.value) warmChat(entry);
    // In an ongoing draft, ordinary letters cannot change the send controls or
    // attachment list. Keep those nodes mounted while the keyboard is composing.
    const draftOnly = androidDevice() && !dictating && !entry.inputCollapsed &&
      !entry.notice && !entry.dictationNotice && !entry.inputError &&
      !entry.pending && !entry.outbox?.some((item) => item.pending) &&
      !(entry.composing && event?.isComposing === false) &&
      !!entry.text.trim() && !!input.value.trim();
    entry.inputCollapsed = false;
    entry.text = input.value;
    // A final input outside a composition commits it: Android may send one and no compositionend
    // (after a blur, the send's or the keyboard's own).
    if (entry.composing && event?.isComposing === false) entry.composing = false;
    // Words landing from the mic keep its "듣는 중" line; typing clears both.
    if (!state.dictation?.applying) entry.notice = entry.dictationNotice = "";
    // Editing the draft answers an input error about it.
    if (entry.inputError && entry.error === entry.inputError) entry.error = "";
    entry.inputError = "";
    entry.revision++;
    entry.slashDismissedText = null;
    if (!draftOnly || entry.slashChoices?.length || entry.text.trimStart().startsWith("/"))
      updateSlashMenu(entry, box, input);
    if (dictating || wasCollapsed || hadText !== !!entry.text.trim() || wasComposing !== entry.composing ||
        wasPending !== draftIsPending(entry) || wasBlocked !== chatPendingBlocks(entry) || hadNotice) {
      updateChatComposer(entry, selected, { deferResize: true });
    } else {
      if (event?.inputType === "insertFromPaste") persistChatDraft(entry);
      else queueChatDraft(entry);
      if (!entry.composing) queueChatInputResize(entry, input);
    }
    if (sendCommit && !entry.composing) settleSendCommit();
  });
  // Phones fold the bars for typing and return to the reader's choice on blur
  // (hidden stays hidden); mouse layouts show them for the input, as before.
  // A tablet folds them only once its on-screen keyboard takes the space
  // (syncChromeMode on the viewport's resize); a hardware keyboard never does.
  input.addEventListener("focus", () => {
    // The sent bubble owns these words. Start the next draft with a genuinely
    // empty editor instead of leaving invisible text under the mobile keyboard.
    beginNextDraft();
    dictationFieldEvent(input, "focus");
    setTyping(typingFolds());
  });
  input.addEventListener("blur", () => {
    dictationFieldEvent(input, "blur");
    flushChatDraft();
    setTyping(false);
    if (!state.chromeVisible) setReading(true, { stickBottom: messagesAtEnd($("messages")) });
  });
  input.addEventListener("compositionstart", () => {
    dictationFieldEvent(input, "compstart");
    if (!editorCurrent()) return;
    beginNextDraft();
    entry.composing = true;
    updateSlashMenu(entry, box, input);
    updateChatComposer(entry);
  });
  input.addEventListener("compositionend", () => {
    dictationFieldEvent(input, "compend");
    if (!editorCurrent()) return;
    entry.composing = false;
    entry.compositionEndedAt = Date.now();
    entry.inputCollapsed = false;
    entry.text = input.value;
    entry.revision++;
    updateSlashMenu(entry, box, input);
    updateChatComposer(entry, undefined, { deferResize: true });
    settleSendCommit();
  });
  input.addEventListener("keydown", (event) => {
    if (!editorCurrent()) return;
    if (mobileComposerEnter(event)) return;
    if (slashKeydown(entry, event, input)) return;
    // Esc leaves the input (a hardware keyboard's way out); an open tools menu
    // closes first (closeChatToolsEscape), and an IME keeps its own Esc.
    if (event.key === "Escape") {
      if (event.isComposing || event.keyCode === 229 || entry.composing || tools.open || state.quickRepliesOpen || $("chat-settings-panel")?.isConnected) return;
      event.preventDefault();
      input.blur();
      return;
    }
    if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) return;
    event.preventDefault();
    if (event.isComposing || event.keyCode === 229 || entry.composing || Date.now() - (entry.compositionEndedAt || 0) < 80) return;
    sendChat(entry);
  });
  input.addEventListener("paste", (event) => {
    if (editorCurrent()) { beginNextDraft(); pasteChat(entry, event, input); }
  });
  const files = el("input");
  files.id = "chat-files";
  files.type = "file";
  files.multiple = true;
  files.hidden = true;
  files.addEventListener("change", () => {
    if (!editorCurrent()) return;
    uploadChatFiles(entry, [...(files.files || [])]);
    files.value = "";
  });
  const actions = el("div", "chat-toolbar");
  const tools = el("details", "chat-tools");
  tools.id = "chat-tools";
  const attach = button("첨부", "secondary", () => { if (editorCurrent()) { beginNextDraft(); files.click(); } });
  attach.id = "chat-attach";
  attach.setAttribute("aria-label", "사진 또는 파일 첨부");
  const clipboard = button("클립보드 붙여넣기", "secondary", () => {
    if (!editorCurrent()) return;
    beginNextDraft();
    tools.open = false;
    readChatClipboard(entry, input, files, editorEpoch);
  });
  clipboard.id = "chat-clipboard";
  const check = button("상태 다시 확인", "secondary", () => {
    if (!editorCurrent()) return;
    tools.open = false;
    state.chatPollCount = 0;
    loadChatState(s, true);
  });
  check.id = "chat-check";
  const terminal = button("터미널·승인", "secondary", () => { if (editorCurrent()) openChatTerminal(s); });
  terminal.id = "chat-terminal";
  const native = button("이전한 작업 열기", "secondary", () => {
    if (!editorCurrent()) return;
    tools.open = false;
    openNativeChat(state.terminal);
  });
  native.id = "chat-native-open";
  native.hidden = true;
  // The same "연결 닫기" a card offers on a swipe or long press.
  const closeTerm = button("연결 닫기", "secondary", () => {
    if (!editorCurrent()) return;
    tools.open = false;
    const terminal = terminalForSession(s);
    if (terminal) closeTerminal(terminal.id);
  });
  closeTerm.id = "chat-terminal-close";
  closeTerm.hidden = true;
  // Samsung's keyboard holds the last word composing until a space, so the send key stays
  // pressable then: like the terminal's paste, a blur asks the input method to commit the word
  // first, and what the field holds after it is sent. A word never committed is not sent.
  const send = button("보내기", "primary", async () => {
    if (!editorCurrent() || sendCommit) return;
    // A field without the focus composes nothing: a mark left from an input method that never
    // said it ended is cleared (a blur would bring no word to wait for).
    if (entry.composing && document.activeElement !== input) {
      entry.composing = false;
      updateChatComposer(entry);
    }
    if (entry.composing) {
      const committed = new Promise((resolve) => { sendCommit = { resolve, frameQueued: false, timer: 0 }; });
      const pending = sendCommit;
      pending.timer = setTimeout(() => {
        if (sendCommit !== pending) return;
        sendCommit = null;
        pending.resolve(false);
      }, 1500);
      input.blur();
      const ok = await committed;
      if (!editorCurrent()) return;
      if (!ok) {
        toast("한글 입력을 확정하지 못해 보내지 않았습니다. 입력을 마친 뒤 다시 눌러 주세요.");
        return;
      }
    }
    entry.text = input.value;
    sendChat(entry);
  });
  send.id = "chat-send";
  send.setAttribute("aria-keyshortcuts", "Meta+Enter Control+Enter");
  const reportDictation = (text) => {
    entry.dictationNotice = text;
    if (editorCurrent()) updateChatComposer(entry);
  };
  const mic = button("", "chat-mic", () => {
    if (!editorCurrent()) return;
    if (dictationListening(input)) {
      stopDictation({ field: input });
      return;
    }
    if (entry.inputError && entry.error === entry.inputError) entry.error = "";
    entry.inputError = "";
    beginNextDraft();
    warmChat(entry);
    startDictation(input, { report: reportDictation, releaseKeyboard: true, target: entry.draftIdentity,
      context: () => JSON.stringify([entry.draftIdentity, entry.source, entry.attachments.map(file => file.id)]),
      active: () => editorCurrent() && chatVisible() });
  });
  mic.id = "chat-mic";
  mic.innerHTML = MIC_ICON;
  mic.hidden = !voiceSupported();
  mic.setAttribute("aria-label", "음성 입력");
  mic.setAttribute("aria-pressed", "false");
  mic.title = "음성 입력 (브라우저 음성 인식)";
  // Like the send key: a focused field keeps its keyboard and layout (a touch's compatibility
  // mousedown would move the focus too).
  for (const type of ["pointerdown", "mousedown"])
    mic.addEventListener(type, (event) => {
      if (document.activeElement === input) event.preventDefault();
    });
  // Sending keeps the keyboard and the folded typing layout; a blur first
  // would move the button away under the finger before the click lands.
  send.addEventListener("pointerdown", (event) => {
    if (document.activeElement === input) event.preventDefault();
  });
  const hint = el("p", "chat-hint", "Ctrl/⌘ + Enter로 전송 · 초안과 첨부 선택은 이 탭에서만 보관됩니다.");
  hint.id = "chat-hint";
  hint.hidden = !entry.expanded;
  // The folded composer's reminder of the send key, once a keyboard is known
  // to be there (keyboardPresent); the expanded one says it in its hint.
  const keyHint = el("span", "chat-key-hint", `${sendShortcutLabel()} 보내기`);
  keyHint.id = "chat-key-hint";
  keyHint.hidden = true;
  keyHint.setAttribute("aria-hidden", "true");
  const expand = button(entry.expanded ? "접기" : "펼치기", "chat-toggle", () => {
    if (!editorCurrent()) return;
    const collapse = entry.expanded || input.dataset.grown === "true";
    entry.expanded = !collapse;
    entry.inputCollapsed = collapse;
    box.classList.toggle?.("is-compact", !entry.expanded);
    input.rows = entry.expanded ? 3 : 1;
    heading.hidden = hint.hidden = !entry.expanded;
    expand.textContent = entry.expanded ? "접기" : "펼치기";
    expand.setAttribute("aria-expanded", String(entry.expanded));
    updateChatComposer(entry);
  });
  expand.id = "chat-expand";
  expand.setAttribute("aria-expanded", String(!!entry.expanded));
  expand.setAttribute("aria-controls", "chat-input");
  // Keep the focused textarea and its in-progress IME composition intact.
  expand.addEventListener("pointerdown", (event) => event.preventDefault());
  tools.append(el("summary", null, "도구"));
  const toolsActions = el("div", "chat-tools-actions");
  const manage = button("세션 관리", "secondary", (event) => { if (editorCurrent()) { tools.open = false; manageSession(s, event.currentTarget); } });
  manage.id = "chat-manage";
  const quick = button("빠른 답장", "secondary", (event) => {
    if (!editorCurrent()) return;
    tools.open = false;
    openQuickReplies(entry, input, event.currentTarget);
  });
  quick.id = "chat-quick";
  const delegate = button("작업 맡기기", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openDelegation(s, entry); }
  });
  delegate.id = "chat-delegate";
  const reference = button("대화 참조", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openReferencePicker(s, entry, input); }
  });
  reference.id = "chat-reference";
  const results = button("결과물·검증", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openResults(s, entry); }
  });
  results.id = "chat-results";
  results.textContent = "결과물";
  const capabilities = button("이 대화에서 가능한 기능", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openChatCapabilities(s, entry); }
  });
  const taskPlan = button("목표를 작업으로 나누기", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openTaskPlan(s, entry, input); }
  });
  const fork = button("대화 분기", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openConversationFork(s, entry); }
  });
  fork.id = "chat-fork"; fork.hidden = !["codex", "claude"].includes(s.agent);
  const profile = button("모델·작업 프로필", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openConversationProfiles(s, entry); }
  });
  profile.id = "chat-profiles";
  const batch = button("여러 대화에 작업 보내기", "secondary", () => {
    if (editorCurrent()) { tools.open = false; openBatchWork(s, entry); }
  });
  batch.id = "chat-batch";
  const more = el("details", "chat-more-actions");
  more.id = "chat-more";
  more.append(el("summary", null, "더 많은 기능"), taskPlan, batch, fork, profile, delegate, clipboard, check, native, closeTerm, manage, capabilities);
  toolsActions.append(reference, quick, more);
  for (const action of [quick, clipboard, check, native, closeTerm])
    action.addEventListener("pointerdown", (event) => event.preventDefault());
  tools.append(toolsActions);
  actions.append(attach, expand, terminal, results, keyHint, tools);
  // Primary actions stay below the full-width editor, including in focus mode.
  // The keyboard stays on the input: the press never takes focus.
  const quickInline = button("", "chat-quick-inline", (event) => {
    if (!editorCurrent() || input.disabled || input.readOnly || entry.composing) return;
    openQuickReplies(entry, input, event.currentTarget);
  });
  quickInline.id = "chat-quick-inline";
  quickInline.innerHTML = QUICK_ICON;
  quickInline.setAttribute("aria-label", "빠른 답장");
  quickInline.setAttribute("aria-haspopup", "dialog");
  quickInline.title = "빠른 답장";
  quickInline.addEventListener("pointerdown", (event) => event.preventDefault());
  const main = el("div", "chat-main");
  const attachInline = button("＋", "chat-attach-inline", () => {
    if (!editorCurrent()) return;
    if (compactSessionLayout()) {
      const choices = [attach, reference, results, expand, clipboard, check, native, closeTerm, manage, capabilities, taskPlan, batch, fork, profile, delegate];
      openActionSheet({ title: "입력 도구", trigger: attachInline, actions: choices.filter(control => !control.hidden).map(control => ({
        label: control.textContent, disabled: control.disabled, run: () => control.click(),
      })) });
    } else if (!attach.disabled) { beginNextDraft(); files.click(); }
  });
  attachInline.id = "chat-attach-inline";
  syncChatAttachInline(attachInline, attach);
  attachInline.addEventListener("pointerdown", (event) => event.preventDefault());
  const referenceInline = button("@", "chat-reference-inline", () => {
    if (editorCurrent()) openReferencePicker(s, entry, input);
  });
  referenceInline.id = "chat-reference-inline";
  referenceInline.setAttribute("aria-label", "다른 대화 참조");
  referenceInline.setAttribute("aria-haspopup", "dialog");
  referenceInline.title = "다른 대화 참조";
  referenceInline.addEventListener("pointerdown", (event) => event.preventDefault());
  main.append(input, attachInline, mic, quickInline, referenceInline, send);
  const suggestions = el("div", "chat-suggestions");
  suggestions.id = "chat-suggestions"; suggestions.hidden = true;
  suggestions.setAttribute("role", "group"); suggestions.setAttribute("aria-label", "추천 답변 · 누르면 바로 전송");
  box.append(heading, status, recovery, gate, evidence, attachmentsLabel, attachments, suggestions, main, files, actions, hint);
  queueMicrotask(() => {
    if (!editorCurrent()) return;
    updateChatComposer(entry);
  });
  return box;
}
const CHAT_INPUT_MEASURE_STYLES = ["fontFamily", "fontSize", "fontWeight", "fontStyle", "lineHeight", "letterSpacing",
  "whiteSpace", "overflowWrap", "wordBreak", "paddingTop", "paddingBottom", "direction", "tabSize"];
function inputContentHeight(input, style, fallback) {
  if (!style || !input.clientWidth) return fallback();
  // A detached node has no layout. This inert measurement field sits outside
  // the pane flow and never receives focus, a selection, or keyboard events.
  let measure = state.chatInputMeasure;
  if (!measure) {
    measure = document.createElement("textarea");
    measure.tabIndex = -1;
    measure.inert = true;
    measure.setAttribute("aria-hidden", "true");
    measure.style.cssText = "position:fixed;top:0;left:0;visibility:hidden;pointer-events:none;height:0;min-height:0;max-height:none;overflow:hidden;box-sizing:content-box;border:0;margin:0;";
    document.body.append(measure);
    state.chatInputMeasure = measure;
  }
  for (const key of CHAT_INPUT_MEASURE_STYLES)
    measure.style[key] = style[key];
  measure.style.width = `${Math.max(1,input.clientWidth - parseFloat(style.paddingLeft || 0) - parseFloat(style.paddingRight || 0))}px`;
  measure.style.paddingLeft = measure.style.paddingRight = "0px";
  measure.wrap = input.wrap;
  measure.value = input.value;
  const height = measure.scrollHeight;
  measure.value = "";
  return height;
}
function queueChatInputResize(entry, input) {
  if (typeof requestAnimationFrame !== "function") { resizeChatInput(entry); return; }
  if (input.resizeQueued) return;
  input.resizeQueued = true;
  requestAnimationFrame(() => {
    input.resizeQueued = false;
    if ($("chat-input") === input) resizeChatInput(entry);
  });
}
function resizeChatInput(entry, selected = selectedSession() || null) {
  if (!currentChat(entry, selected) || $("chat-composer")?.dataset.source !== chatKey(entry.source)) return;
  // The native resize can arrive while the phone's detail pane still has no layout box.
  if (state.nativeDetailPending && phoneLayout() && !document.body.classList.contains("show-detail")) return;
  const input = $("chat-input");
  // Do not collapse a live IME candidate region to zero height during a poll or input event.
  if (entry.composing) return;
  const style = window.getComputedStyle?.(input);
  const line = parseFloat(style?.lineHeight) || 22;
  const padding = (parseFloat(style?.paddingTop) || 10) + (parseFloat(style?.paddingBottom) || 10);
  const border = (parseFloat(style?.borderTopWidth) || 1) + (parseFloat(style?.borderBottomWidth) || 1);
  const base = Math.max(44, line + padding + border);
  const viewport = viewportHeight();
  const compact = compactSessionLayout(), hidden = sentDraftHidden(entry), split = !!ipadWorkspace();
  const cap = entry.inputCollapsed || hidden ? base : Math.max(base,
    Math.min(line * (entry.expanded ? 11 : compact ? 3 : 6) + padding + border, viewport * 0.34, viewport - 200));
  const minimum = Math.min(cap, entry.expanded && !compact ? 3 * line + padding + border : base);
  const measureKey = JSON.stringify([input.clientWidth, input.value, input.wrap, hidden, split, entry.expanded, minimum, cap,
    style?.paddingLeft, style?.paddingRight, style?.borderTopWidth, style?.borderBottomWidth,
    ...CHAT_INPUT_MEASURE_STYLES.map((key) => style?.[key])]);
  if (input.chatMeasureKey === measureKey && input.style.height === input.chatMeasuredHeight) return;
  const list = $("messages");
  const listHeight = list?.clientHeight;
  const atBottom = list && list.scrollHeight - list.scrollTop - listHeight < 50;
  const inputScroll = input.scrollTop || 0;
  // Followed to its end only when it was there (typing at the end): a status read resizes it
  // too, and must not pull a draft scrolled back for reading down to its last line.
  // (Within a line: a new last line may be in before the browser follows the caret to it.)
  const wasAtEnd = inputScroll + (input.clientHeight || 0) >= (input.scrollHeight || 0) - line - 2;
  input.style.minHeight = `${minimum}px`;
  input.style.maxHeight = `${cap}px`;
  const content = input.value ? inputContentHeight(input, style, () => {
    input.style.height = "0px";
    return input.scrollHeight;
  }) + border || minimum : minimum;
  const height = Math.max(minimum, Math.min(cap, content));
  input.style.height = `${Math.ceil(height)}px`;
  // A sent draft is kept but drawn empty (.is-sent-draft): its lines past the one-line cap
  // give no scrollbar to an editor that shows nothing.
  input.style.overflowY = content > cap && !hidden ? "auto" : "hidden";
  input.chatMeasureKey = measureKey;
  input.chatMeasuredHeight = input.style.height;
  const scroll = input.value && !hidden ? inputScroll : 0;
  if (input.scrollTop !== scroll) input.scrollTop = scroll;
  if (document.activeElement === input && input.selectionEnd === input.value.length && content > cap && wasAtEnd && !hidden)
    input.scrollTop = input.scrollHeight;
  input.dataset.grown = String(height > base + 1);
  const toggle = $("chat-expand");
  toggle.textContent = height > base + 1 || entry.expanded ? "접기" : "펼치기";
  toggle.setAttribute("aria-expanded", String(height > base + 1 || entry.expanded));
  if (atBottom && list.clientHeight !== listHeight) stickMessagesToEnd(list);
  // A taller composer moves the bottom of the list: the 맨 아래 button sits above it again.
  renderJump();
}
// While a send is in flight or unconfirmed, its text already shows as the
// bubble; the editor keeps it (a rejected send leaves it there) but hides it.
function sentDraftHidden(entry) {
  return !entry.composing && draftIsPending(entry);
}
function closeChatToolsOutside(event) {
  const settings = $("chat-settings-panel");
  if (settings?.isConnected && !settings.contains?.(event.target) && !event.target?.closest?.(".chat-model-controls")) closeChatSettings();
  const quick = state.quickRepliesOpen;
  if (quick && !quick.panel.contains?.(event.target) && event.target !== quick.trigger && !quick.trigger?.contains?.(event.target)) closeQuickReplies();
  for (const id of ["chat-tools", "terminal-settings", "board-status"]) {
    const tools = $(id);
    if (tools?.open && !tools.contains?.(event.target)) tools.open = false;
  }
  // An open card swipe closes on any touch outside its row.
  const open = state.swipeOpen;
  if (open && !open.contains?.(event.target)) closeSwipe(open);
}
function closeChatToolsEscape(event) {
  if (event.key !== "Escape" || event.isComposing || event.keyCode === 229) return;
  if ($("chat-settings-panel")?.isConnected) { closeChatSettings(); event.preventDefault(); }
  if (state.quickRepliesOpen) {
    const input = state.quickRepliesOpen.input;
    closeQuickReplies();
    if (document.activeElement !== input) input.focus?.({ preventScroll: true });
    event.preventDefault();
  }
  for (const id of ["chat-tools", "terminal-settings", "board-status"]) {
    const tools = $(id);
    if (!tools?.open) continue;
    const restoreSummaryFocus = tools.contains?.(document.activeElement);
    tools.open = false;
    if (restoreSummaryFocus) tools.querySelector("summary")?.focus();
    event.preventDefault();
  }
}
// --- Hardware keyboard ----------------------------------------------------------
// A keyboard is assumed with a mouse or trackpad as the main pointer. On a
// touch screen it is known from a key an on-screen keyboard does not send
// (a modifier, Esc, arrows) or from typing into the composer while no
// on-screen keyboard takes the screen (an iPad's Magic Keyboard). Memory only.
const HARDWARE_KEYS = new Set(["Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
  "Home", "End", "PageUp", "PageDown", "Meta", "Control", "Alt"]);
function keyboardPresent() {
  return !touchDevice() || state.hardwareKeyboard === true;
}
function sendShortcutLabel() {
  const nav = globalThis.navigator;
  const platform = nav?.userAgentData?.platform || nav?.platform || "";
  return /Mac|iPhone|iPad|iPod/i.test(platform) ? "⌘↩" : "Ctrl+Enter";
}
function noteHardwareKey(event) {
  if (state.hardwareKeyboard || !event || event.isComposing || event.keyCode === 229) return;
  const key = String(event.key || "");
  // Letters typed with no on-screen keyboard up: a tablet's narrow window counts, a phone does not.
  const physical = event.metaKey || event.ctrlKey || event.altKey || HARDWARE_KEYS.has(key) ||
    (key.length === 1 && (chatTyping() || document.activeElement?.id === "terminal-draft") && (tabletScreen() || (!phoneLayout() && !shortLayout())) && !keyboardOpen());
  if (!physical) return;
  state.hardwareKeyboard = true;
  renderKeyboardHint();
  const s = selectedSession();
  if (s) updateChatComposer(chatEntry(s));
}
// 1–9 on a question card choose that option (only choose: sending stays the
// card's second, explicit step). Typing in a field, a modifier, an IME, an
// open sheet or the terminal leave the key alone.
function promptKeydown(event) {
  const key = String(event?.key || "");
  if (!/^[1-9]$/.test(key) || event.metaKey || event.ctrlKey || event.altKey || event.isComposing ||
      event.keyCode === 229 || event.defaultPrevented) return false;
  const target = event.target;
  if (target?.isContentEditable || target?.closest?.("input, textarea, select, [contenteditable]")) return false;
  if (boardKeysBlocked() || !chatVisible() || Object.keys(SHEETS).some((id) => $(id)?.open)) return false;
  const card = $("chat-prompt");
  if (!card || card.hidden || typeof card.chooseNumber !== "function" || !card.chooseNumber(Number(key))) return false;
  event.preventDefault();
  return true;
}
function documentKeydown(event) {
  if (event.defaultPrevented) {
    noteHardwareKey(event);
    return;
  }
  closeChatToolsEscape(event);
  if (event.defaultPrevented) return;
  // Native details keeps Enter/Space/Tab; a device overview never routes keys to an
  // underlying conversation's approval choices or the terminal beside it.
  if ($("board-status")?.open) { noteHardwareKey(event); return; }
  if (terminalDocumentKey(event)) {
    noteHardwareKey(event);
    return;
  }
  if (!boardKeysBlocked() && (event.metaKey || event.ctrlKey) && String(event.key).toLowerCase() === "k" && !event.isComposing) {
    event.preventDefault();
    // Search is in the list, which a docked terminal may have moved aside.
    if (state.dockSolo) undock();
    const search = window.SessionholicGoals?.searchElement?.() || $("search");
    search?.focus();
    search?.select?.();
    return;
  }
  noteHardwareKey(event);
  if (listNavigationKeydown(event)) return;
  promptKeydown(event);
}
// A hardware keyboard (an iPad's, a Mac's or a PC's) works the board like Claude Code's agent
// view. In the list ↑↓ (Home/End, PgUp/PgDn) move between cards, → or Enter enters a session
// with its input focused, and Space (a card's own click) shows it beside the list. ↓ (or Enter)
// from the search field goes to (or opens) the first card. In a conversation ← in an empty
// input, or outside a field ←, Esc or ⌘[, goes back: to the list on a phone layout, to its card
// beside the conversation; outside a field ↑↓, PgUp/PgDn and Home/End scroll it and Enter (or i)
// goes to the input. Ctrl+C, Ctrl+X, Delete or Backspace (⌘⌫) on a session asks to end it.
// Typing, an input method's composition, a terminal, an open sheet and a text selection (for
// Ctrl+C's copy) keep their keys.
function listNavigationKeydown(event) {
  // A key something else already took (closing the tools menu with Esc) is not taken again.
  if (event.defaultPrevented || boardKeysBlocked() || event.isComposing || event.keyCode === 229) return false;
  const target = event.target;
  if (target?.id === "search" && state.historySearch.mode) return false;
  if (target?.closest?.("dialog")) return false;
  const key = TERMINAL_KEY_ALIASES[event.key] || event.key;
  const code = String(event.code || "");
  const editing = !!target?.closest?.("input, textarea, select, [contenteditable='true']");
  const modified = event.metaKey || event.ctrlKey || event.altKey;
  // Typed with Shift, so before the Shift rule below. A Korean layout gives the same "?".
  if (!editing && !modified && (key === "?" || (event.shiftKey && code === "Slash"))) {
    event.preventDefault();
    openShortcuts(target);
    return true;
  }
  if (event.altKey || event.shiftKey) return false;
  const cards = () => [...($("groups")?.querySelectorAll?.(".card") || [])];
  const plain = !event.metaKey && !event.ctrlKey;
  // A letter by its key, so a Korean input source (ㅔ for p) gives the same shortcut.
  const letter = (name) => plain && (code === "Key" + name.toUpperCase() || String(key).toLowerCase() === name);
  // A touch screen's own keyboard has a Return (search) key that only closes it: Enter
  // opens the first session only from a hardware keyboard.
  const enter = key === "Enter" && keyboardPresent();
  if (target?.id === "search" && plain && (key === "ArrowDown" || enter)) {
    const first = cards()[0];
    if (!first) return false;
    event.preventDefault();
    if (enter) first.click();
    else first.focus();
    return true;
  }
  const take = (run) => { event.preventDefault(); run(); return true; };
  if (target?.classList?.contains?.("card")) {
    const all = cards(), index = all.indexOf(target);
    const s = target.dataset?.sessionKey ? allSessions().find((session) => session.key === target.dataset.sessionKey) : null;
    if (plain && (key === "ArrowDown" || key === "ArrowUp")) {
      const next = all[index + (key === "ArrowDown" ? 1 : -1)];
      return take(() => { if (next) next.focus(); else if (key === "ArrowUp") $("search")?.focus(); });
    }
    if (plain && ["Home", "End", "PageUp", "PageDown"].includes(key) && all.length) {
      const to = key === "Home" ? 0 : key === "End" ? all.length - 1 : index + (key === "PageDown" ? LIST_PAGE : -LIST_PAGE);
      return take(() => all[Math.max(0, Math.min(all.length - 1, to))].focus());
    }
    if (s && plain && (key === "ArrowRight" || key === "Enter")) return take(() => enterSession(s, target));
    if (s && endSessionKey(event, key)) return take(() => confirmEndSession(s, target));
    if (s && letter("p")) return take(() => pinSession(s));
    if (s && letter("r") && window.SessionholicLabels?.eligible?.(s)) return take(() => window.SessionholicLabels.open(s, target));
    if (s && letter("t") && !sessionOneShot(s) && !state.launchBusy) return take(() => openSessionTerminal(s));
  }
  if (!editing && plain && (key === "/" || code === "Slash")) return take(() => { $("search")?.focus(); $("search")?.select?.(); });
  if (!editing && plain && (code === "BracketLeft" || code === "BracketRight" || key === "[" || key === "]"))
    return take(() => stepSessionCategory(code === "BracketRight" || key === "]" ? 1 : -1));
  const open = !!state.selected && !!$("session-layout") && !$("session-layout").hidden && (!phoneLayout() || state.detailShown);
  const nothing = !target || target === document.body || target === document.documentElement;
  const here = open && (nothing || !!target?.closest?.("#detail"));
  if (target?.id === "chat-input" && here && plain) {
    const empty = !target.value && !target.selectionStart && !target.selectionEnd;
    if (key === "ArrowLeft" && empty) return take(() => keyboardBack());
    if (key === "PageUp" || key === "PageDown") return take(() => scrollConversation(key));
  }
  if (here && !editing) {
    if (plain && ["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(key) && $("messages")?.clientHeight)
      return take(() => scrollConversation(key));
    if (plain && key === "ArrowLeft") return take(() => keyboardBack());
    const control = !!target?.closest?.("button, a, summary, [role=button]");
    if ((key === "Enter" && plain && !control) || letter("i")) {
      const input = $("chat-input");
      if (input && !input.disabled) return take(() => input.focus({ preventScroll: true }));
    }
    const s = selectedSession();
    if (s && endSessionKey(event, key)) return take(() => confirmEndSession(s, target));
  }
  // Nothing focused on the list: ↑↓ start at the open session's card, or the first.
  if (nothing && !open && plain && (key === "ArrowDown" || key === "ArrowUp")) {
    const all = cards();
    const card = all.find((node) => node.dataset?.sessionKey === state.selected) || all[0];
    if (card) return take(() => card.focus());
  }
  const back = (key === "Escape" && plain && !editing) || (event.metaKey && key === "[");
  if (!back || !state.selected || !$("session-layout") || $("session-layout").hidden) return false;
  return take(() => keyboardBack());
}
// PgUp/PgDn in the list move this many cards.
const LIST_PAGE = 5;
// Back from a conversation: to the list on a phone layout, to its card beside the conversation.
function keyboardBack() {
  state.inputFocusFor = null;
  // A split pane as narrow as a phone has no list behind it: back there would stop its live updates.
  if (mobileStartOnList() && state.detailShown) backToList();
  else if (state.dockSolo) backFromTerminal();
  else restoreSelectedCardFocus();
}
// → or Enter on a card: the session opens as its click opens it (a question is read to answer)
// with its input focused, at once or once its state says it takes text (updateChatComposer);
// until then, for a read-only session, and for one that needs an answer (1–9 choose on its
// question card), the conversation has the focus. A click or Space keeps the card focused.
function enterSession(s, card = null) {
  state.inputFocusFor = groupOf(s) === "needs_input" ? null : s.key;
  if (typeof card?.click === "function") card.click();
  else select(s.key);
  if (state.selected !== s.key) { if (state.selectionPending?.key !== s.key) state.inputFocusFor = null; return; }
  // A phone layout focuses on showing the conversation (setDetailShown).
  if (!phoneLayout() && !focusPendingInput()) $("messages")?.focus?.({ preventScroll: true });
}
function focusPendingInput() {
  const input = $("chat-input");
  if (!state.inputFocusFor || state.inputFocusFor !== state.selected || !input || input.disabled) return false;
  state.inputFocusFor = null;
  input.focus?.({ preventScroll: true });
  return true;
}
// The focus is on the open conversation (or nowhere), not on the list or another control.
function conversationHasFocus() {
  const node = document.activeElement;
  return !node || node === document.body || !!node.closest?.("#detail");
}
// ↑↓ a few lines, PgUp/PgDn most of a screen, Home the oldest loaded, End the newest.
function scrollConversation(key) {
  const list = $("messages");
  if (!list?.clientHeight) return;
  if (key === "End") { scrollMessagesToEnd(); return; }
  const page = Math.max(40, Math.round(list.clientHeight * 0.85));
  const step = { ArrowUp: -60, ArrowDown: 60, PageUp: -page, PageDown: page }[key];
  // The reader's own scroll: readingScroll unpins it from the end.
  list.scrollTop = key === "Home" ? 0 : Math.max(0, list.scrollTop + step);
}
// [ ] step through the tabs; the new tab's first card takes the focus (↑↓ go on from there).
function stepSessionCategory(step) {
  const categories = sessionCategories().map(([id]) => id);
  const index = Math.max(0, categories.indexOf(state.sessionCategory));
  const category = categories[(index + step + categories.length) % categories.length];
  setSessionCategory(category);
  const first = $("groups")?.querySelectorAll?.(".card")?.[0];
  (first || $(`session-category-${category}`))?.focus?.();
}
// Ctrl+C or Ctrl+X (not with text selected: that is a copy), Delete, Backspace or ⌘⌫.
function endSessionKey(event, key) {
  const code = String(event.code || "");
  if (event.altKey || event.shiftKey) return false;
  if (event.ctrlKey && !event.metaKey) {
    const lower = String(key).toLowerCase();
    if (!(lower === "c" || lower === "x" || code === "KeyC" || code === "KeyX")) return false;
    const selection = window.getSelection?.();
    return !(selection && selection.isCollapsed === false && String(selection).length > 0);
  }
  return !event.ctrlKey && (key === "Delete" || key === "Backspace");
}

// ---------- 세션 종료 (keyboard) ----------
// One confirmation for ending a session from the keyboard: its run ended (the same checked
// request as 세션 관리 › 실행 종료) and then off the list (목록에서 지우기). What the run allows
// is read first; a session that cannot be ended is offered the list part only, and Codex's
// running answer can be stopped alone. Enter takes the focused choice once it is known.
let endSession = null;
function closeEndSession(force = false) {
  if (!force && endSession?.busy) return;
  const previous = endSession;
  clearTimeout(previous?.terminationTimer);
  endSession = null;
  const dialog = $("end-session-dialog");
  if (dialog?.open) dialog.close();
  if (!force && previous?.trigger?.isConnected !== false) previous?.trigger?.focus?.({ preventScroll: true });
}
async function confirmEndSession(s, trigger = null) {
  if (!s || !state.authenticated || endSession?.busy) return;
  if (botRequestForNative(sourceOf(s))) { toast("봇 요청 세션은 봇 요청 화면에서 관리합니다."); return; }
  closeEndSession(true);
  let dialog = $("end-session-dialog");
  if (!dialog) {
    dialog = el("dialog", "plan-dialog sheet end-session-dialog"); dialog.id = "end-session-dialog";
    dialog.setAttribute("aria-labelledby", "end-session-title");
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeEndSession(); });
    document.body.append(dialog);
  }
  const source = sourceOf(s);
  if (!source.id && s.agent === "claude" && s.kind === "interactive" && /^[0-9A-Za-z-]{8,64}$/.test(s.sessionId || "")) source.id = s.sessionId;
  const context = { s, source, trigger, authEpoch: state.authEpoch, busy: false, preview: null, used: false };
  endSession = context;
  const top = el("div", "dialog-top");
  const cancel = button("취소", "sheet-done", () => closeEndSession()); cancel.id = "end-session-cancel";
  top.append(el("p", "eyebrow", "세션 종료"), cancel);
  const title = el("h2", "", "이 세션을 끝낼까요?"); title.id = "end-session-title"; title.tabIndex = -1;
  const body = el("div", "dialog-body end-session-body");
  const status = el("p", "end-session-status", "실행 상태를 확인하고 있습니다…");
  status.id = "end-session-status"; status.setAttribute("role", "status");
  const terminate = button("실행 종료하고 정리", "primary danger", () => endSessionRun(context));
  terminate.id = "end-session-terminate"; terminate.disabled = true;
  const removed = sessionRemoved(s);
  const remove = button(removed ? "이미 목록에서 지운 세션입니다" : "목록에서만 지우기", "secondary", () => endSessionRemove(context));
  remove.id = "end-session-remove"; remove.disabled = removed;
  const interrupt = button("응답만 중단", "secondary", () => endSessionInterrupt(context));
  interrupt.id = "end-session-interrupt"; interrupt.hidden = true;
  body.append(el("p", "end-session-name", cardTitle(s)), el("p", "muted", `${s.hostLabel || s.host} · ${s.agent === "claude" ? "Claude" : "Codex"}`),
    status, terminate, remove, interrupt,
    el("p", "muted end-session-note", "목록에서 지운 세션은 필터의 '지운 세션 포함'에서 다시 표시할 수 있습니다. 대화 기록은 남습니다."));
  const handle = el("div", "sheet-handle"); handle.setAttribute("aria-hidden", "true");
  dialog.replaceChildren(handle, top, title, body);
  sheet("end-session-dialog").open();
  // Enter does nothing until the run's choices are known (the title holds the focus).
  title.focus?.({ preventScroll: true });
  if (terminationRecord(s)) {
    status.textContent = "이전 종료 요청이 있습니다. 기존 결과를 확인하고 남은 정리만 다시 시도합니다.";
    terminate.textContent = "종료 결과 확인 · 남은 정리"; terminate.disabled = false; terminate.focus?.();
    scheduleTerminationRead(context);
    return;
  }
  try {
    const result = await api("/api/session/preview", { method: "POST", body: { source }, authEpoch: context.authEpoch });
    if (endSession !== context) return;
    context.preview = result;
    if (result.termination) {
      adoptTermination(context, result.termination);
      status.textContent = terminationCopy(result.termination);
      terminate.textContent = "종료 결과 확인 · 남은 정리"; terminate.disabled = false;
      return;
    }
    const end = result.capabilities?.terminate, stop = result.capabilities?.interrupt;
    terminate.disabled = !end?.supported;
    if (end?.alreadyEnded) terminate.textContent = "끝난 세션 정리";
    interrupt.hidden = !stop?.supported;
    status.textContent = end?.supported ? (end.alreadyEnded ? end.effect : `${end.effect || "원본 실행을 종료합니다."} 이어서 터미널과 목록을 정리합니다.`)
      : `실행 종료: ${end?.reason || "현재 실행에서 지원하지 않습니다."}`;
    (end?.supported ? terminate : removed ? cancel : remove).focus?.();
  } catch (err) {
    if (endSession !== context || err.staleAuth || err.unauthorized) return;
    status.textContent = `${err.message || "실행 상태를 확인하지 못했습니다."} 목록에서만 지울 수 있습니다.`;
    (removed ? cancel : remove).focus?.();
  }
}
function endSessionBusy(context, busy) {
  context.busy = busy;
  for (const item of $("end-session-dialog")?.querySelectorAll?.("button") || []) item.disabled = busy;
  if (!busy) {
    const pending = !!terminationRecord(context.s);
    $("end-session-terminate").disabled = !pending && (context.used || !context.preview?.capabilities?.terminate?.supported);
    if (pending) $("end-session-terminate").textContent = "종료 결과 확인 · 남은 정리";
    $("end-session-remove").disabled = sessionRemoved(context.s);
  }
}
// The card after this one (or before, at the end) takes the focus once it is off the list.
function cardAfter(s) {
  const all = [...($("groups")?.querySelectorAll?.(".card") || [])];
  const index = all.findIndex((node) => node.dataset?.sessionKey === s.key);
  return index < 0 ? null : (all[index + 1] || all[index - 1] || null)?.dataset?.sessionKey || null;
}
function focusCardKey(key) {
  const card = key && [...($("groups")?.querySelectorAll?.(".card") || [])].find((node) => node.dataset?.sessionKey === key);
  (card || $("search"))?.focus?.({ preventScroll: true });
}
async function endSessionRun(context) {
  if (endSession !== context || context.busy || (!terminationRecord(context.s) &&
      (context.used || !context.preview?.capabilities?.terminate?.supported))) return;
  context.used = true;
  endSessionBusy(context, true);
  $("end-session-status").textContent = context.preview?.capabilities?.terminate?.alreadyEnded ? "끝난 세션을 정리하고 있습니다…" : "실행을 끝내고 있습니다…";
  const next = cardAfter(context.s);
  try {
    const result = await terminateAndCleanup(context);
    if (endSession !== context) return;
    $("end-session-status").textContent = terminationCopy(result);
    if (result.confirmed !== true || result.cleanup?.complete !== true) {
      if (result.confirmed === true) poll(false);
      return;
    }
    endSessionBusy(context, false);
    closeEndSession(true);
    toast(terminationCopy(result));
    focusCardKey(next);
    window.SessionholicGoals?.refresh?.();
    poll(false);
  } catch (err) {
    if (endSession === context && !err.staleAuth && !err.unauthorized)
      $("end-session-status").textContent = err.dispatchState === "not_started" && !err.terminationPending
        ? notStartedCopy(err)
        : "종료 결과를 확인 중입니다. 창을 닫아도 서버에서 확인을 이어갑니다.";
  } finally {
    if (endSession === context) { endSessionBusy(context, false); scheduleTerminationRead(context); }
  }
}
async function endSessionRemove(context) {
  if (endSession !== context || context.busy || sessionRemoved(context.s)) return;
  endSessionBusy(context, true);
  const next = cardAfter(context.s);
  const removed = await removeSession(context.s, true);
  if (endSession !== context) return;
  endSessionBusy(context, false);
  if (!removed) return;
  closeEndSession(true);
  focusCardKey(next);
}
async function endSessionInterrupt(context) {
  if (endSession !== context || context.busy || !context.preview?.capabilities?.interrupt?.supported) return;
  endSessionBusy(context, true);
  $("end-session-status").textContent = "응답을 멈추고 있습니다…";
  try {
    const result = await api("/api/session/action", { method: "POST", body: { source: context.source, action: "interrupt",
      targetProof: context.preview.targetProof, requestId: requestId() }, authEpoch: context.authEpoch, csrfRetry: false });
    if (endSession !== context) return;
    if (result.confirmed === true) { endSessionBusy(context, false); closeEndSession(); toast("현재 응답을 중단했습니다. 대화 기록은 남아 있습니다."); poll(false); return; }
    $("end-session-status").textContent = result.reason || "응답 중단을 확인하지 못했습니다. 자동으로 다시 요청하지 않습니다.";
  } catch (err) {
    if (endSession === context && !err.staleAuth && !err.unauthorized)
      $("end-session-status").textContent = "응답 중단 결과를 확인하지 못했습니다. 요청을 자동으로 다시 보내지 않습니다.";
  } finally {
    if (endSession === context) endSessionBusy(context, false);
  }
}

// ---------- 단축키 도움말 ----------
// ? (or the keyboard hint under the list) shows the shortcuts; closing returns the focus.
function openShortcuts(trigger = null) {
  state.shortcutsTrigger = trigger && trigger !== document.body ? trigger : null;
  sheet("shortcuts-dialog").open();
  $("shortcuts-close")?.focus?.({ preventScroll: true });
}
function closeShortcuts() {
  closeSheet("shortcuts-dialog");
  const trigger = state.shortcutsTrigger;
  state.shortcutsTrigger = null;
  if (trigger?.isConnected !== false) trigger?.focus?.({ preventScroll: true });
}
// The one-line hint under the list, only where a hardware keyboard is (or was seen).
function renderKeyboardHint() {
  const hint = $("keyboard-hint");
  if (hint) hint.hidden = !keyboardPresent();
}
function chatReceiptCopy(receipt) {
  if (receipt?.submitBlocked) return receipt.reason;
  if (receipt?.dispatchState === "not_started")
    return `${receipt.reason || "메시지 전송 조건을 확인해 주세요."} 메시지는 전송되지 않았습니다. 초안과 첨부는 유지됩니다.`;
  if (receipt?.status === "failed" && receipt.confirmed === true)
    return receipt.failureCode === "server_overloaded"
      ? "응답 서버가 혼잡해 응답이 중단됐습니다. 메시지는 전달됐습니다. 잠시 후 이어서 요청해 주세요."
      : "요청 처리 중 오류가 발생했습니다. 대화를 확인해 주세요.";
  if (receipt?.responseObserved === true) return "원래 대화에 메시지와 후속 응답이 기록됐습니다.";
  if (receipt?.responseObserved === false) {
    if (receipt.readbackConfirmed === true) return "원래 대화에 메시지가 기록됐습니다.";
    if (receipt.status === "queued" && receipt.deliveryVerified === true) return "Claude 입력 대기열에서 확인했습니다.";
    if (receipt.status === "unknown" && receipt.acknowledged === true)
      return "터미널에 입력했습니다. 원래 대화 수신은 아직 확인되지 않았습니다.";
  }
  const labels = {
    accepted: "메시지를 접수했습니다. 작업 완료는 대화에서 확인해 주세요.",
    queued: "메시지를 접수했습니다. 답변은 대화에서 확인해 주세요.",
    completed: "응답이 끝났습니다. 목표 완료 여부는 결과와 완료 조건을 확인해 주세요.",
    interrupted: "접수했던 작업이 중단되었습니다. 대화를 확인한 뒤 새 메시지를 보내 주세요.",
    unknown: "이전 메시지의 전달 여부를 확인 중입니다. 새 메시지는 계속 작성하고 보낼 수 있습니다.",
    failed: "메시지를 접수하지 못했습니다. 초안은 유지됩니다.",
  };
  return labels[receipt?.status] || "";
}
// The last receipt's message reached the conversation (its bubble went): what
// the composer said about it being taken is no longer news.
function receiptSettled(entry) {
  return !entry.pending && !!entry.receipt?.requestId && entry.settledRequestId === entry.receipt.requestId;
}
function receiptSuperseded(entry) {
  const receipt = entry.receipt;
  if (entry.source?.agent !== "codex" || receipt?.status !== "failed" || receipt.confirmed !== true ||
      receipt.dispatchState === "not_started" || !receipt.requestId || !receipt.turnId) return false;
  if (entry.resolvedFailureRequestId === receipt.requestId) return true;
  const data = entry.data;
  if (!data || data.stale || chatKey(data.route || {}) !== chatKey(entry.source) || !Array.isArray(data.turns)) return false;
  const index = data.turns.findIndex((turn) => turn.id === receipt.turnId);
  if (index < 0 || !data.turns.slice(index + 1).some((turn) => typeof turn.id === "string" &&
      turn.id !== receipt.turnId && ["inProgress", "completed", "interrupted", "failed"].includes(turn.status))) return false;
  // Remember proven later progress when the bounded history pages out this turn.
  // Preserve the failure receipt itself; this resolves only its composer notice.
  entry.resolvedFailureRequestId = receipt.requestId;
  return true;
}
function receiptNotice(entry) {
  const status = entry.receipt?.status;
  const phase = entry.data?.phase;
  if (receiptSuperseded(entry)) return "";
  // A refusal keeps saying the draft was not sent; anything else waits while
  // the agent asks something (the phase says so).
  if (phase === "needs_input" && entry.receipt?.dispatchState !== "not_started" && status !== "failed") return "";
  if (receiptSettled(entry) && ["accepted", "queued"].includes(status) &&
      entry.receipt?.responseObserved !== true) return "";
  // Its request ended and the agent now works on a newer one (typed in the
  // terminal, say): the phase says what is going on.
  if (["completed", "interrupted"].includes(status) && phase === "working") return "";
  return chatReceiptCopy(entry.receipt);
}
function syncChatAttachInline(attachInline, attach, compact = compactSessionLayout()) {
  if (!attachInline || !attach) return;
  const disabled = compact ? !state.authenticated : attach.disabled;
  if (attachInline.disabled !== disabled) attachInline.disabled = disabled;
  const label = compact ? "입력 도구와 첨부" : "사진 또는 파일 첨부";
  if (attachInline.getAttribute?.("aria-label") !== label) {
    attachInline.setAttribute("aria-label", label);
    attachInline.title = label;
  }
}

function updateChatComposer(entry, selected = selectedSession() || null, { deferResize = false } = {}) {
  persistChatDraft(entry);
  if (!currentChat(entry, selected) || $("chat-composer")?.dataset.source !== chatKey(entry.source)) return;
  updateModelControls(entry, selected);
  const supported = chatSupported(entry, selected);
  const connectable = chatCanConnect(entry, selected);
  const oneShot = chatOneShot(entry, selected);
  $("chat-composer").classList.toggle?.("is-busy", entry.data?.phase === "working" || entry.sending || !!entry.uploads);
  $("chat-composer").classList.toggle?.("is-error", !!entry.error || entry.receipt?.status === "failed" && !receiptSuperseded(entry));
  $("chat-composer").classList.toggle?.("is-unknown", !!entry.pending && !entry.sending);
  const retainedDraft = sentDraftHidden(entry);
  setClass($("chat-composer"), "is-sent-draft", retainedDraft);
  const offline = networkOffline();
  const blocked = offline || !(supported || connectable) || entry.sending || chatPendingBlocks(entry) || !!entry.uploads || !!entry.uploadQueue?.length || !!entry.commandBusy;
  const recovery = chatRecovery(entry, selected);
  const gateOn = !supported && !connectable && !recovery && terminalRequired(entry, selected);
  $("chat-recovery").hidden = !chatRecoveryVisible(entry, connectable ? null : recovery);
  $("chat-recovery-text").textContent = recovery?.reason || (recovery?.action === "resume_session" ? "대화 기록과 초안을 유지하고 같은 세션을 다시 엽니다." : "");
  $("chat-recover").textContent = entry.recovering ? "연결 확인 중…" : recovery?.action === "refresh_host" ? "기기 연결 다시 확인" : "세션 다시 열기";
  $("chat-recover").disabled = offline || !!entry.recovering || state.launchBusy;
  const gateReason = entry.data?.capability?.reason || "보내려면 먼저 터미널을 여세요.";
  $("chat-terminal-gate").hidden = !gateOn;
  $("chat-terminal-gate-text").textContent = gateOn ? gateReason : "";
  $("chat-open-terminal").disabled = offline || state.launchBusy;
  // Reads and pending sends never lock drafting or dictation. The request and
  // its receipt retain an immutable copy; only the same unresolved message is blocked.
  const input = $("chat-input");
  // Keep the submitted draft in the request, with an actually empty editable field.
  // WebKit can discard the first replacement when beforeinput clears an old value.
  if (retainedDraft) {
    if (input.value === entry.text && input.value) input.value = "";
    input.dataset.retainedDraft = "1";
  } else if (input.dataset.retainedDraft && !entry.composing) {
    if (!input.value) input.value = entry.text;
    delete input.dataset.retainedDraft;
  }
  input.placeholder = chatPlaceholder(oneShot);
  // Drafting belongs to this conversation, not to a transient send capability.
  // A refresh/offline read must never blur IME or interrupt speech recognition.
  input.disabled = !state.authenticated || oneShot || !!botRequestForNative(entry.source);
  input.readOnly = false;
  input.setAttribute("aria-disabled", String(input.disabled || input.readOnly));
  $("chat-attach").disabled = offline || !chatAttachmentsSupported(entry, selected) || entry.sending || !!entry.uploads;
  $("chat-clipboard").disabled = $("chat-attach").disabled;
  syncChatAttachInline($("chat-attach-inline"), $("chat-attach"));
  // A word still composing does not lock it: the send commits it first (buildChatComposer).
  $("chat-send").disabled = blocked || (!entry.text.trim() && !entry.attachments.length);
  // A listening mic always stays pressable, so a locked input can still end it.
  $("chat-mic").disabled = !dictationListening(input) && (input.disabled || input.readOnly || entry.composing);
  for (const id of ["chat-quick", "chat-quick-inline", "chat-delegate"])
    if ($(id)) $(id).disabled = blocked || input.disabled || input.readOnly || entry.composing;
  renderChatSuggestions(entry, selected, !blocked && !input.disabled && !input.readOnly && !entry.composing);
  for (const id of ["chat-reference", "chat-reference-inline"])
    if ($(id)) $(id).disabled = input.disabled || input.readOnly || entry.composing || draftIsPending(entry);
  renderDictation();
  $("chat-send").textContent = entry.connecting ? "연결 중…" : entry.sending ? "전송 중" : "보내기";
  $("chat-send").setAttribute("aria-label", "메시지 보내기");
  $("chat-key-hint").hidden = oneShot || !!entry.expanded || !keyboardPresent();
  $("chat-check").disabled = offline || entry.checking;
  $("chat-terminal").disabled = state.launchBusy || oneShot;
  $("chat-terminal").hidden = oneShot;
  if (sessionComposerTerminal(selected)) $("chat-terminal").hidden = true;
  const native = terminalInfo(state.terminal).nativeSource;
  $("chat-native-open").hidden = !native || chatKey(native) === chatKey(entry.source) || !state.terminalAlive;
  const openTerminalRow = terminalForSession(selected);
  $("chat-terminal-close").hidden = !openTerminalRow;
  if (openTerminalRow) $("chat-terminal-close").textContent = terminalCloseCopy(openTerminalRow).action;
  const phase = entry.data?.phase;
  const phaseCopy = phase === "working" ? (entry.source.agent === "codex" ? "작업 중 · 지금 보내도 CLI가 이어서 반영합니다." : "작업 중 · 전달 시점은 연결된 에이전트와 터미널 상태에 따릅니다.") : phase === "needs_input" ? (promptAnswerable(entry.data?.prompt) ? "답변·승인 필요 · 위 카드에서 답해 주세요." : "답변·승인 필요 · 터미널에서 처리해 주세요.") : entry.data?.terminalConnection?.connected && supported ? "터미널에 연결됨 · 실행 상태는 터미널에서 확인하세요." : entry.expanded ? "위의 실제 세션에 메시지를 전달합니다." : "";
  const budgetNote = state.chatPollCount >= CHAT_POLL_MAX ? CHAT_CHECKS_PAUSED : "";
  // The gate itself says what to do; the status line only adds that a refused
  // message was not sent.
  const unsupportedCopy = oneShot ? ONE_SHOT_NO_INPUT : (gateOn || recovery) ? (entry.receipt?.dispatchState === "not_started"
    ? "메시지는 전송되지 않았습니다. 초안과 첨부는 유지됩니다." : "") : !supported && entry.attachments.length
    ? "첨부는 이 작업 폴더에 저장됐습니다. 첨부의 ‘경로’를 복사해 터미널에 붙여넣으세요."
    : entry.data?.capability?.reason || "직접 입력을 지원하지 않습니다. 터미널을 사용해 주세요.";
  const dictating = state.dictation?.field === input;
  const missingClaudeId = claudeWithoutId(selected) && !selected.sessionId;
  const statusCopy = offline ? "오프라인입니다. 초안은 유지됩니다. 연결 후 상태를 확인하고 보내 주세요." : entry.connecting ? "같은 대화에 연결하고 있습니다…" : (dictating && entry.dictationNotice) || entry.error || (oneShot ? ONE_SHOT_NO_INPUT : entry.dictationNotice || entry.notice || (entry.uploads ? `첨부 ${entry.uploads}개를 올리고 있습니다…` : !entry.data ? (missingClaudeId ? CLAUDE_NO_SEND : "메시지 전송 환경을 확인하고 있습니다…") : !supported && connectable ? receiptNotice(entry) || "보내면 이 대화를 다시 연결합니다." : !supported ? unsupportedCopy : receiptNotice(entry) || phaseCopy));
  // The paused-check note adds only what the line does not say yet ("상태 다시 확인" twice was).
  const statusText = statusCopy + (budgetNote && !statusCopy.includes("상태 다시 확인") ? budgetNote : budgetNote ? CHAT_CHECKS_PAUSED_SHORT : "");
  if ($("chat-status").textContent !== statusText) $("chat-status").textContent = statusText;
  $("chat-status").setAttribute("data-attention", String(!!(offline || chatHostOffline(entry, selected) || entry.error || entry.receipt?.status === "unknown")));
  const deliveryVisible = updateChatDeliveryEvidence(entry);
  const chips = $("chat-attachments");
  // While a bubble resends its own message, another draft's files stay as they are.
  const draftSent = draftIsPending(entry);
  chips.hidden = draftSent && deliveryVisible;
  const attachmentsLabel = $("chat-attachments-label");
  attachmentsLabel.hidden = chips.hidden || !entry.attachments.length;
  const selectedCaption = draftSent
    ? `전송 요청 첨부 ${entry.attachments.length}개 · 결과 미확인`
    : `전송 전 첨부 ${entry.attachments.length}개 · 업로드 완료`;
  if (attachmentsLabel.textContent !== selectedCaption) attachmentsLabel.textContent = selectedCaption;
  chips.setAttribute("aria-label", selectedCaption);
  renderAttachmentTiles(entry, chips);
  if (deferResize) queueChatInputResize(entry, input);
  else resizeChatInput(entry, selected);
  // Entered from the keyboard before its state said it takes text: the input once it does,
  // unless the focus went elsewhere meanwhile (back to the list, another control).
  if (state.inputFocusFor && state.inputFocusFor === selected?.key && conversationHasFocus()) focusPendingInput();
}
// Attachment tiles: a row that scrolls sideways. Images show a local preview
// (an object URL of the picked file, memory only, revoked once the tile is
// gone); uploads show a progress ring.
function attachmentThumb(entry, key, file) {
  entry.thumbs ||= new Map();
  if (!String(file?.type || "").startsWith("image/") || entry.thumbs.has(key)) return;
  try {
    const url = URL.createObjectURL?.(file);
    if (url) entry.thumbs.set(key, url);
  } catch {
    /* no preview for this file */
  }
}
function revokeThumb(entry, key) {
  const url = entry.thumbs?.get(key);
  if (!url) return;
  entry.thumbs.delete(key);
  try {
    URL.revokeObjectURL?.(url);
  } catch {
    /* already released */
  }
}
function pruneThumbs(entry) {
  if (!entry.thumbs?.size) return;
  const live = new Set([...entry.attachments.map((item) => item.id), ...(entry.uploadQueue || []).map((item) => item.key)]);
  for (const key of [...entry.thumbs.keys()]) if (!live.has(key)) revokeThumb(entry, key);
}
function attachmentTile(entry, file, { key, uploading = null } = {}) {
  const image = String(file.type || "").startsWith("image/") || /\.(png|jpe?g|gif|webp|heic|bmp)$/i.test(file.name || "");
  const tile = el("div", `chat-attachment${image ? " is-image" : " is-file"}${uploading ? " is-uploading" : ""}`);
  tile.dataset.key = key;
  const thumb = entry.thumbs.get(key);
  const preview = el("span", "chat-attachment-preview");
  preview.setAttribute("aria-hidden", "true");
  if (thumb) {
    const img = el("img");
    img.src = thumb;
    img.alt = "";
    img.decoding = "async";
    preview.append(img);
  } else preview.append(el("span", "chat-attachment-ext", (String(file.name || "").split(".").pop() || "").slice(0, 4).toUpperCase()));
  tile.append(preview);
  tile.append(el("span", "chat-attachment-name", `${file.name || "첨부파일"} · ${formatBytes(file.size)}`));
  if (uploading) {
    const ring = el("span", "upload-ring");
    ring.setAttribute("role", "progressbar");
    ring.setAttribute("aria-label", `${file.name || "첨부파일"} 올리는 중`);
    tile.uploadRing = ring;
    tile.append(ring);
    setUploadProgress(tile, uploading);
    if (uploading.state === "failed") {
      ring.hidden = true;
      const retry = button("다시 올리기", "chat-attachment-copy", () => entry.terminalId ? uploadTerminalFiles() : uploadChatFiles(entry));
      retry.disabled = !!entry.uploads || !!entry.sending || networkOffline();
      tile.append(retry);
    }
    const cancel = button("×", "chat-attachment-remove", () => {
      if (entry.uploads) cancelUploads(entry);
      else {
        entry.uploadQueue = entry.uploadQueue.filter((item) => item !== uploading);
        revokeThumb(entry, key);
        if (!entry.uploadQueue.length) entry.error = entry.inputError = "";
        updateUploadEntry(entry);
      }
    });
    cancel.setAttribute("aria-label", entry.uploads ? "첨부파일 올리기 취소" : `${file.name || "첨부파일"} 제거`);
    cancel.disabled = !!entry.sending;
    tile.append(cancel);
    return tile;
  }
  const remove = button("×", "chat-attachment-remove", () => {
    if (entry.sending || entry.pending) return;
    entry.attachments = entry.attachments.filter((item) => item.id !== file.id);
    revokeThumb(entry, file.id);
    entry.revision++;
    if (entry.terminalId) {
      if (!entry.attachments.length && !entry.uploadQueue.length) entry.error = "";
      persistTerminalDraft(entry.terminal);
      renderTerminalAttachments();
    } else updateChatComposer(entry);
  });
  remove.setAttribute("aria-label", `${file.name || "첨부파일"} 제거`);
  remove.disabled = entry.sending || !!entry.pending;
  tile.append(remove);
  if (file.path) {
    const copy = button("경로", "chat-attachment-copy", async () => {
      try { await navigator.clipboard.writeText(file.path); toast("실제 세션의 첨부 경로를 복사했습니다. 같은 작업의 터미널에 붙여넣을 수 있습니다."); }
      catch { toast("클립보드에 접근할 수 없습니다."); }
    });
    copy.setAttribute("aria-label", `${file.name || "첨부파일"} 실제 경로 복사`);
    copy.title = "실제 첨부 경로 복사";
    tile.append(copy);
  }
  return tile;
}
function setUploadProgress(tile, item) {
  const ring = tile?.uploadRing;
  if (!ring) return;
  const percent = item.state === "uploading" && Number.isFinite(item.progress) ? Math.round(item.progress * 100) : null;
  ring.style?.setProperty?.("--progress", `${percent ?? 0}%`);
  setClass(ring, "is-waiting", percent === null);
  if (percent === null) ring.removeAttribute?.("aria-valuenow");
  else ring.setAttribute("aria-valuenow", String(percent));
}
function renderAttachmentTiles(entry, box = $("chat-attachments")) {
  entry.thumbs ||= new Map();
  entry.uploadQueue ||= [];
  pruneThumbs(entry);
  const revision = entry.uploadQueue.length ? null : JSON.stringify([entry.attachments,
    entry.attachments.map((file) => entry.thumbs.get(file.id)), !!entry.sending, !!entry.pending]);
  if (revision !== null && box.attachmentEntry === entry && box.attachmentRevision === revision &&
      box.children.length === entry.attachments.length) return;
  box.attachmentEntry = entry; box.attachmentRevision = revision;
  const tiles = [
    ...entry.attachments.map((file) => attachmentTile(entry, file, { key: file.id })),
    ...entry.uploadQueue.map((item) => attachmentTile(entry, item.file, { key: item.key, uploading: item })),
  ];
  for (const item of entry.uploadQueue) item.tile = tiles.find((tile) => tile.dataset.key === item.key) || null;
  box.replaceChildren(...tiles);
}
// The browser may keep a phone's File upload pending across sleep or a network
// change. Bound the whole exchange (including response JSON), and keep cancellation
// available until it settles. Retry only an explicit pre-write CSRF refusal.
const UPLOAD_TIMEOUT_MS = 120000;
const UPLOAD_TIMEOUT_MESSAGE = "첨부 응답이 늦어 기다리기를 멈췄습니다. 다시 올리거나 취소해 주세요.";
async function sendUpload(file, headers, onProgress, { signal, authEpoch = state.authEpoch, csrfRetry = true, path = "/api/chat/upload", timeoutMs = UPLOAD_TIMEOUT_MS } = {}) {
  const response = await new Promise((resolve, reject) => {
    let request = null, timer = null, finished = false;
    const controller = new AbortController();
    const finish = (error, result) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      signal?.removeEventListener?.("abort", cancel);
      if (error) { reject(error); request?.abort?.(); controller.abort(); }
      else resolve(result);
    };
    const cancel = () => finish(new Error("첨부파일 올리기를 취소했습니다."));
    const timeout = () => finish(new Error(UPLOAD_TIMEOUT_MESSAGE));
    if (signal?.aborted) { cancel(); return; }
    signal?.addEventListener?.("abort", cancel, { once: true });
    timer = setTimeout(timeout, timeoutMs);
    if (typeof XMLHttpRequest !== "function") {
      fetch(path, { method: "POST", credentials: "same-origin", cache: "no-store",
        body: file, headers, signal: controller.signal })
        .then(async (r) => ({ status: r.status, ok: r.ok, data: await r.json().catch(() => ({})) }))
        .then((result) => finish(null, result), () => finish(new Error("첨부파일을 올리지 못했습니다. 연결 후 다시 올려 주세요.")));
      return;
    }
    try {
      request = new XMLHttpRequest();
      request.open("POST", path);
      request.timeout = timeoutMs;
      for (const [name, value] of Object.entries(headers)) request.setRequestHeader(name, value);
      request.upload?.addEventListener?.("progress", (event) => {
        if (!finished && event.lengthComputable && event.total > 0) onProgress(event.loaded / event.total);
      });
      request.addEventListener("load", () => {
        let data = {};
        try { data = JSON.parse(request.responseText || "{}") || {}; } catch { /* invalid response */ }
        finish(null, { status: request.status, ok: request.status >= 200 && request.status < 300, data });
      });
      request.addEventListener("error", () => finish(new Error("첨부파일을 올리지 못했습니다. 연결 후 다시 올려 주세요.")));
      request.addEventListener("abort", cancel);
      request.addEventListener("timeout", timeout);
      request.send(file);
    } catch (error) { finish(error); }
  });
  assertAuthEpoch(authEpoch);
  if (csrfRetry && response.status === 403 && response.data?.code === "csrf_expired" && !signal?.aborted) {
    await refreshCsrf(authEpoch, headers["X-CSRF-Token"]);
    if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
    return sendUpload(file, { ...headers, "X-CSRF-Token": state.csrf }, onProgress,
      { signal, authEpoch, csrfRetry: false, path, timeoutMs });
  }
  return response;
}
function updateUploadEntry(entry) {
  if (entry.terminalId) renderTerminalAttachments();
  else updateChatComposer(entry);
}
function cancelUploads(entry) {
  entry.uploadController?.abort();
  entry.uploadQueue = [];
  entry.error = entry.inputError = "";
  entry.notice = "첨부파일 올리기를 취소했습니다.";
  updateUploadEntry(entry);
}
function stopChatPolling() {
  if (state.launcherChatView) {
    clearTimeout(state.launcherChatView.timer);
    state.launcherChatView = null;
  }
  clearTimeout(state.chatPollTimer);
  state.chatPollTimer = null;
  state.chatPollRun++;
  state.chatPollCount = 0;
}
const CHAT_POLL_MAX = 240;
// Phone status lines hold two lines with the keyboard up; a timed-out read with the checks
// paused said "다시 시도" and "상태 다시 확인" both and took three at the large text size.
const CHAT_CHECKS_PAUSED = " 자동 상태 확인을 잠시 멈췄습니다. 상태 다시 확인을 눌러 주세요.";
const CHAT_CHECKS_PAUSED_SHORT = " 자동 확인은 멈췄습니다.";
const CHAT_STATE_TIMEOUT = "응답이 늦어 기다리기를 멈췄습니다. 연결을 확인한 뒤 상태 다시 확인을 눌러 주세요.";
function chatPollDelay(count) {
  // Live updates announce changes; polling is then only a safety net.
  if (eventsHealthy()) return EVENTS_SAFETY_MS.chat;
  // Fast while a reply is likely, then slower; long turns keep being followed.
  return count < 10 ? 3000 : count < 30 ? 5000 : count < 90 ? 10000 : 20000;
}
function scheduleChatPoll(s, entry, selected = selectedSession() || null) {
  if (!currentChat(entry, selected)) return;
  clearTimeout(state.chatPollTimer);
  const connecting = entry.data?.capability?.connecting === true;
  if (connecting && !entry.connectingPoll) state.chatPollCount = 0;
  entry.connectingPoll = connecting;
  const reconnecting = chatRecovery(entry, selected)?.action === "refresh_host";
  // A bubble still waiting for its message keeps the conversation followed, so it
  // goes when the message (or an answer after it) shows, or when it times out.
  if (networkOffline() || !chatVisible() || state.chatPollCount >= CHAT_POLL_MAX ||
      (!entry.pending && !(entry.error && entry.error !== entry.inputError) && !entry.data?.prompt &&
       !chatReadUnavailable(entry) && !reconnecting &&
       !connecting &&
       !(entry.receipt?.readbackConfirmed === true && entry.receipt.responseObserved === false) &&
       !["working", "needs_input"].includes(entry.data?.phase) &&
       !(entry.outbox || []).some(outboxAwaitsAgent))) return;
  const run = state.chatPollRun;
  state.chatPollTimer = setTimeout(() => {
    if (run !== state.chatPollRun || !currentChat(entry) || !chatVisible()) return;
    state.chatPollCount++;
    loadChatState(s, false);
  }, connecting ? 1000 : reconnecting ? Math.min(5000, chatPollDelay(state.chatPollCount)) : chatPollDelay(state.chatPollCount));
}
function applyChatReceipt(entry, receipt, selected) {
  if (!receipt) return;
  const settled = ["accepted", "queued", "completed", "interrupted", "failed"].includes(receipt.status) &&
    !(receipt.status === "queued" && receipt.responseObserved === false);
  const earlier = entry.outbox?.find((item) => item.pending?.requestId === receipt.requestId);
  if (earlier) {
    markOutbox(entry, receipt.requestId, receipt);
    if (settled) { delete earlier.pending; persistChatDraft(entry); }
    return;
  }
  if (entry.pending && receipt.requestId !== entry.pending.requestId) return;
  if (entry.receipt?.requestId === receipt.requestId && entry.receipt.responseObserved === true &&
      receipt.readbackConfirmed === true) receipt = { ...receipt, responseObserved: true };
  if (entry.receipt?.requestId === receipt.requestId && entry.receipt.readbackConfirmed === true &&
      receipt.responseObserved === false && receipt.readbackConfirmed !== true) return;
  if (receipt.status === "unknown" && entry.receipt?.requestId === receipt.requestId &&
      (entry.receipt.confirmed === true || entry.receipt.readbackConfirmed === true)) return;
  const fallback = entry.pending?.attachmentDetails ||
    (entry.receipt?.requestId === receipt.requestId ? entry.receipt.attachments : []);
  entry.receipt = { ...receipt, attachments: attachmentMetadata(Array.isArray(receipt.attachments) ? receipt.attachments : fallback) };
  markOutbox(entry, receipt.requestId, entry.receipt);
  if (!entry.pending || !settled) return;
  // Only the draft that was sent is cleared; a resend from a bubble leaves
  // any other draft in the editor.
  if (!entry.composing && !entry.pending.preserveDraft && (receipt.status !== "failed" || receipt.confirmed === true) && entry.revision === entry.pending.revision &&
      draftIsPending(entry)) {
    entry.text = "";
    entry.attachments = [];
    if (currentChat(entry, selected)) {
      $("chat-input").value = "";
      resizeChatInput(entry, selected);
    }
  }
  // The user can already be writing the next message while the receipt is on
  // its way. Keep those words, and remove only the files in the accepted send.
  if (!entry.pending.preserveDraft && (receipt.status !== "failed" || receipt.confirmed === true)) {
    const sentIds = new Set(entry.pending.attachments || []);
    entry.attachments = entry.attachments.filter((file) => !sentIds.has(file.id));
    pruneThumbs(entry);
  }
  entry.pending = null;
  entry.notice = "";
  if (entry.error !== entry.inputError) entry.error = "";
  persistChatDraft(entry);
}
const CHAT_RECHECK_RETRY_MS = 3000;
async function loadChatState(s, manual = false, { join = false } = {}) {
  if (window.SessionholicAcpChat?.skipsChat?.(s)) return { status: "skipped" };
  const authEpoch = state.authEpoch;
  const identity = conversationIdentity(s);
  // Found once before the read and once after it (the selection may change meanwhile).
  let selected = selectedSession() || null;
  if (conversationIdentity(selected) !== identity) return;
  const entry = chatEntry(s);
  if (!currentChat(entry, selected) || !chatVisible() || networkOffline()) return;
  // Without an id the session has no chat state; its transcript (if named) is read directly.
  if (claudeWithoutId(s)) return { status: "skipped" };
  const source = entry.source;
  if (entry.checking) {
    if (join) {
      if (entry.stateReadIdentity === identity && entry.stateReadAuthEpoch === state.authEpoch)
        return entry.stateReadPromise;
      // A different cwd/transcript is a new read, not a retry of the old view.
      await entry.stateReadPromise;
      return loadChatState(s, manual, { join: true });
    }
    if (manual) entry.recheckQueued = true;
    return;
  }
  entry.checking = true;
  let complete;
  entry.stateReadPromise = new Promise((resolve) => { complete = resolve; });
  entry.stateReadIdentity = identity;
  entry.stateReadAuthEpoch = state.authEpoch;
  let outcome = { status: "skipped" };
  const epoch = entry.stateEpoch;
  let readFailed = false;
  // A read clears its own (and a send's) errors; an input error (a file too
  // large, too many files, too long a message) stays until the user acts again.
  const clearError = () => { if (entry.error !== entry.inputError) entry.error = ""; };
  if (manual) { state.chatPollCount = 0; clearError(); }
  updateChatComposer(entry, selected);
  try {
    const lastRequestId = entry.pending?.requestId ||
      (entry.receipt?.dispatchState === "not_started" || ["completed", "interrupted", "failed"].includes(entry.receipt?.status) ? null : entry.receipt?.requestId);
    const requestIds = submissionRequestIds(entry, lastRequestId);
    let data = await api("/api/chat/state", { method: "POST", body: {
      source, ...(lastRequestId ? { requestId: lastRequestId } : {}),
      ...(requestIds.length ? { requestIds } : {}),
    } });
    selected = selectedSession() || null;
    if (!state.authenticated || state.chats.get(chatKey(entry.source)) !== entry) return;
    const current = currentChat(entry, selected);
    if (epoch !== entry.stateEpoch || entry.source !== source || current && conversationIdentity(selected) !== identity) return;
    if (source.agent === "claude") {
      const route = data.route;
      if (!route) return;
      if (source.sessionId && route.sessionId == null) {
        // A legacy response can inherit only the scope of its own still-selected request.
        if (!current || chatKey(route) !== chatKey({ ...source, sessionId: undefined })) return;
        data = { ...data, route: { ...route, sessionId: source.sessionId } };
      } else if (chatKey(route) !== chatKey(source) || source.sessionId && route.sessionId !== source.sessionId) return;
    }
    entry.data = data;
    if (chatRecovery(entry, selected)?.action !== "refresh_host") clearConnectionNotice(entry);
    outcome = { status: "success", data };
    clearError();
    for (const receipt of data.receipts || []) {
      if (unconfirmedChatRequests(entry).some((pending) => pending.requestId === receipt.requestId) ||
          (entry.receipt?.dispatchState !== "not_started" && receipt.requestId === entry.receipt?.requestId))
        applyChatReceipt(entry, receipt, selected);
    }
    renderPrompt(s, data, selected);
    if (chatReadSupported(entry, data)) {
      rememberConversation(s, data.messages, data);
      if (currentChat(entry, selected)) {
        renderMessages(s, data.messages);
        conversationSyncNotice(s, data.stale ? "stale" : "");
      }
    }
    // A phase the read changed redraws the board: the selected row is found again after it.
    if (noteLivePhase(s, data, selected, authEpoch)) selected = selectedSession() || null;
    scheduleChatPoll(s, entry, selected);
  } catch (err) {
    selected = selectedSession() || null;
    readFailed = true;
    outcome = { status: "failed", error: err };
    if (!err.unauthorized && !err.staleAuth && epoch === entry.stateEpoch &&
        currentChat(entry, selected) && conversationIdentity(selected) === identity)
      conversationSyncNotice(s, "failed");
    if (!err.unauthorized && !err.staleAuth && epoch === entry.stateEpoch) {
      // A connection problem that just started shows the bars (its notice is in them).
      if (!entry.error && currentChat(entry, selected)) revealChrome();
      entry.error = err.timeout ? CHAT_STATE_TIMEOUT : `${err.message} 상태 다시 확인을 눌러 주세요.`;
    }
    // A transient failure keeps following the session with the same backoff (also when the
    // polling stopped meanwhile: scheduleChatPoll follows only the conversation on screen).
    if (currentChat(entry, selected) && !err.unauthorized && !err.staleAuth) scheduleChatPoll(s, entry, selected);
  } finally {
    entry.checking = false;
    complete(outcome);
    entry.stateReadPromise = null;
    updateChatComposer(entry, selected);
    const recheck = entry.recheckQueued || epoch !== entry.stateEpoch;
    entry.recheckQueued = false;
    // A read asked for while this one ran (a return to the screen, a live update) still
    // happens: at once, or shortly after this one failed, so the old screen never stays.
    if (recheck && currentChat(entry) && chatVisible() && !networkOffline()) {
      const refresh = () => {
        const current = selectedSession();
        if (currentChat(entry, current) && chatVisible()) loadChatState(current, false);
      };
      if (!readFailed) queueMicrotask(refresh);
      else setTimeout(refresh, CHAT_RECHECK_RETRY_MS);
    }
  }
  return outcome;
}
// Whether the editor still holds exactly the message in flight.
function draftIsPending(entry) {
  const pending = entry.pending;
  return !!pending && entry.text === pending.text && entry.attachments.length === pending.attachments.length &&
    entry.attachments.every((item, index) => item.id === pending.attachments[index]);
}
function openBatchWork(s, entry) {
  if (!currentChat(entry) || conversationIdentity(selectedSession()) !== conversationIdentity(s)) return;
  const identity = conversationIdentity(s), epoch = state.authEpoch;
  // Preserve an unfinished plan created by an older version; never silently resend it.
  try {
    if (localStorage.getItem(BATCH_PREFIX + encodeURIComponent(identity))) return openLegacyBatchWork(s, entry);
  } catch { /* the server keeps new plans independently of local storage */ }
  let dialog = $("batch-work-dialog");
  if (!dialog) { dialog = el("dialog", "plan-dialog work-group-dialog"); dialog.id = "batch-work-dialog"; dialog.setAttribute("aria-labelledby", "batch-work-title"); document.body.append(dialog); }
  dialog.id = "batch-work-dialog";
  dialog.replaceChildren();
  const nonce = dialog.batchNonce = (dialog.batchNonce || 0) + 1;
  const valid = () => dialog.open && dialog.batchNonce === nonce && state.authenticated && epoch === state.authEpoch && currentChat(entry) && conversationIdentity(selectedSession()) === identity;
  const top = el("div", "dialog-top"), title = el("h2", null, "여러 대화에 작업 보내기"); title.id = "batch-work-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id)));
  const body = el("div", "reference-body"), editor = el("div", "batch-editor"), preview = el("div", "batch-preview");
  const note = el("p", "work-context-scope"); note.id = "batch-work-note"; note.setAttribute("role", "status");
  editor.id = "batch-work-editor"; preview.id = "batch-work-preview";
  const fields = []; let record = null, busy = false, reviewing = false;
  const rows = () => allSessions().filter((row) => ["codex", "claude"].includes(row.agent) && row.id && row.cwd && !botRequestForNative(sourceOf(row)) && !row.stale);
  const targetFor = (task) => {
    const matches = rows().filter((row) => chatKey(sourceOf(row)) === chatKey(task.source));
    const target = matches.length === 1 ? matches[0] : null;
    return target && conversationIdentity(target) === task.identity && target.cwd === task.source.cwd ? target : null;
  };
  const newField = () => {
    const wrapper = el("div", "batch-task"), target = el("select"), text = el("textarea");
    target.setAttribute("aria-label", "작업을 보낼 대화"); text.setAttribute("aria-label", "보낼 작업 내용");
    text.placeholder = "이 대화에 맡길 일을 적어 주세요"; text.rows = 3; text.maxLength = 8000;
    const first = el("option", null, "대화 선택"); first.value = ""; target.append(first);
    for (const row of rows()) {
      const option = el("option", null, [row.title || "제목 없는 대화", row.hostLabel || row.host, AGENTS[row.agent] || row.agent].filter(Boolean).join(" · "));
      option.value = conversationIdentity(row); target.append(option);
    }
    const remove = button("이 작업 지우기", "quiet", () => { if (fields.length <= 2) return; const index = fields.findIndex((field) => field.wrapper === wrapper); if (index >= 0) fields.splice(index, 1); wrapper.remove(); });
    wrapper.append(target, text, remove); editor.append(wrapper); fields.push({ wrapper, target, text });
  };
  const labels = { ready: "전송 전", sending: "전송 중", accepted: "전달됨 · 응답 확인 전", answered: "응답 종료 · 결과 확인 필요", interrupted: "응답 중단 또는 실패 · 원문 확인", unknown: "전송 결과 확인 필요", rejected: "전송 거절됨", skipped: "확인 후 건너뜀" };
  const request = async (path, extra = {}) => {
    const result = await api(path, { method: "POST", body: { source: entry.source, ...extra }, authEpoch: epoch, csrfRetry: false });
    if (valid()) record = result.record || null;
    return result;
  };
  const control = async (action, requestId) => {
    if (!valid() || busy) return;
    busy = true; draw(); let failure = "";
    try { await request("/api/batch/control", { action, ...(requestId ? { requestId } : {}) }); }
    catch (error) { failure = error.message || "실행 상태를 확인하지 못했습니다."; }
    finally { busy = false; if (valid()) { draw(); if (failure) note.textContent = failure; poll(); } }
  };
  const draw = () => {
    const editing = !record, active = !!record?.running;
    editor.hidden = !editing; preview.hidden = editing; add.hidden = review.hidden = !editing;
    begin.hidden = !reviewing; back.hidden = !reviewing;
    const unresolved = record?.tasks.some((task) => ["unknown", "sending"].includes(task.status));
    const ready = record?.tasks.some((task) => task.status === "ready");
    resume.hidden = editing || reviewing || active || !ready || unresolved;
    stop.hidden = editing || reviewing || !active;
    check.hidden = editing || reviewing || active || !record?.tasks.some((task) => ["unknown", "accepted"].includes(task.status));
    clear.hidden = editing || reviewing || active || unresolved;
    for (const item of [add, review, begin, back, resume, check, stop, clear]) item.disabled = busy;
    if (record) {
      preview.replaceChildren(...record.tasks.map((task) => {
        const section = el("section", "batch-task");
        section.append(el("strong", null, task.title), el("small", "work-context-scope", `${task.source.host} · ${task.source.agent} · ${task.source.cwd}`), el("p", "batch-task-text", task.text));
        if (!reviewing) {
          section.append(el("p", "work-context-scope", `${labels[task.status] || "상태 확인 필요"}${task.reason ? ` · ${task.reason}` : ""}`));
          const open = button("대화 열기", "work-context-origin", () => { const target = targetFor(task); if (valid() && target) { closeSheet(dialog.id); select(target.key); } });
          section.append(open);
          if (task.status === "unknown" && !active) section.append(button("원문 확인 후 이 건 건너뛰기", "work-context-origin", () => control("skip", task.requestId)));
        }
        return section;
      }));
    }
    note.textContent = reviewing ? "대상과 내용을 확인한 뒤 시작하세요. 서버가 쉬고 있는 대화에 차례로 전송합니다." :
      editing ? "각 대화에 맡길 내용을 적어 주세요. 시작하면 작업 내용과 전송 상태가 서버에 저장되며 브라우저를 닫아도 계속됩니다." :
      active ? "서버가 작업을 전달하고 있습니다. 브라우저를 닫아도 계속되며 중단을 누르면 남은 전송을 멈춥니다." :
      unresolved ? "확인되지 않은 전송이 있어 나머지를 멈췄습니다. 결과를 확인해 주세요." :
      ready ? "남은 작업은 직접 재개할 때 보냅니다." : "전달 결과입니다. 실제 작업의 진행과 완료는 각 대화에서 확인하세요.";
  };
  const add = button("작업 추가", "secondary", () => { if (fields.length < 8) newField(); else note.textContent = "한 번에 8개까지 보낼 수 있습니다."; }); add.id = "batch-work-add";
  const review = button("실행 내용 확인", "secondary", () => {
    if (!valid()) return;
    const tasks = [], seen = new Set();
    for (const field of fields) {
      const matches = rows().filter((row) => conversationIdentity(row) === field.target.value), target = matches.length === 1 ? matches[0] : null;
      const text = String(field.text.value || "").trim();
      if (!target || !text || new TextEncoder().encode(text).length > 8000 || seen.has(field.target.value)) { note.textContent = "서로 다른 대화와 8KiB 이하의 작업 내용을 각각 선택해 주세요."; return; }
      seen.add(field.target.value); tasks.push({ identity: field.target.value, source: { ...sourceOf(target), cwd: target.cwd }, title: target.title || "제목 없는 대화", text, requestId: requestId(), status: "ready" });
    }
    record = { id: requestId(), tasks }; reviewing = true; draw();
  }); review.id = "batch-work-review";
  const begin = button("모두 시작", "primary", async () => {
    if (!valid() || busy || !record || !reviewing) return;
    for (const task of record.tasks) {
      const target = targetFor(task), local = target && state.chats.get(chatKey(sourceOf(target)));
      if (!target || (local && (local.pending || local.sending || local.commandBusy || local.uploads || local.uploadQueue?.length || local.outbox?.length || local.composing || local.checking))) {
        note.textContent = target ? "대상 대화에서 다른 입력이 진행 중입니다." : "대상 대화나 작업 폴더가 바뀌었습니다."; return;
      }
    }
    busy = true; draw(); let failure = "";
    try { await request("/api/batch/start", { record }); reviewing = false; }
    catch (error) { failure = error.message || "시작 여부를 확인하지 못했습니다. 창을 다시 열어 확인하세요."; }
    finally { busy = false; if (valid()) { draw(); if (failure) note.textContent = failure; poll(); } }
  }); begin.id = "batch-work-start";
  const back = button("수정하기", "quiet", () => { record = null; reviewing = false; draw(); }); back.id = "batch-work-back";
  const resume = button("남은 작업 시작", "primary", () => control("resume")); resume.id = "batch-work-resume";
  const stop = button("남은 전송 중단", "secondary", () => control("stop")); stop.id = "batch-work-stop";
  const check = button("전송·응답 상태 확인", "secondary", async () => {
    if (!valid() || busy) return; busy = true; draw(); let failure = "";
    try { await request("/api/batch/check"); }
    catch (error) { failure = error.message || "전송 결과를 확인하지 못했습니다."; }
    finally { busy = false; if (valid()) { draw(); if (failure) note.textContent = failure; } }
  }); check.id = "batch-work-check";
  const clear = button("기록 지우고 새로 작성", "quiet", () => control("clear")); clear.id = "batch-work-clear";
  body.append(note, editor, preview, add, review, begin, back, resume, check, stop, clear); dialog.append(top, body);
  newField(); newField(); sheet(dialog.id).open();
  const poll = () => {
    if (!valid() || !(record?.running || record?.tasks.some((task) => task.status === "sending"))) return;
    setTimeout(async () => {
      if (!valid() || busy || !(record?.running || record?.tasks.some((task) => task.status === "sending"))) return;
      try { await request("/api/batch/get"); if (valid()) { draw(); poll(); } }
      catch { if (valid()) note.textContent = "서버의 실행 상태를 확인하지 못했습니다. 다시 열어 확인해 주세요."; }
    }, 2000);
  };
  busy = true; draw();
  request("/api/batch/get").then(() => { busy = false; if (valid()) { draw(); poll(); } })
    .catch((error) => { busy = true; if (valid()) note.textContent = error.message || "서버의 실행 기록을 확인하지 못했습니다."; });
}
function openLegacyBatchWork(s, entry) {
  if (!currentChat(entry) || conversationIdentity(selectedSession()) !== conversationIdentity(s)) return;
  const identity = conversationIdentity(s), epoch = state.authEpoch, key = BATCH_PREFIX + encodeURIComponent(identity);
  let dialog = $("batch-work-dialog");
  if (!dialog) { dialog = el("dialog", "plan-dialog work-group-dialog"); dialog.id = "batch-work-dialog"; dialog.setAttribute("aria-labelledby", "batch-work-title"); document.body.append(dialog); }
  dialog.id = "batch-work-dialog"; dialog.replaceChildren();
  const nonce = dialog.batchNonce = (dialog.batchNonce || 0) + 1;
  const valid = () => dialog.open && dialog.batchNonce === nonce && state.authenticated && epoch === state.authEpoch && currentChat(entry) &&
    conversationIdentity(selectedSession()) === identity;
  const top = el("div", "dialog-top"), title = el("h2", null, "여러 대화에 작업 보내기"); title.id = "batch-work-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id)));
  const body = el("div", "reference-body"), editor = el("div", "batch-editor"), preview = el("div", "batch-preview");
  const note = el("p", "work-context-scope"); note.id = "batch-work-note"; note.setAttribute("role", "status");
  editor.id = "batch-work-editor"; preview.id = "batch-work-preview";
  const fields = []; let record = null, running = false, stopRequested = false;
  const withLock = async (action) => {
    if (!globalThis.navigator?.locks?.request) { note.textContent = "이 브라우저에서는 여러 창의 동시 실행을 확인할 수 없어 시작하지 않았습니다."; return; }
    try {
      return await navigator.locks.request(BATCH_PREFIX + "execution", { ifAvailable: true }, async (lock) => {
        if (!lock) { if (valid()) note.textContent = "다른 창에서 작업을 전달 중입니다. 끝난 뒤 다시 확인해 주세요."; return; }
        if (valid()) return action();
      });
    } catch { if (valid()) note.textContent = "동시 실행 상태를 확인하지 못했습니다. 각 대화의 결과를 확인해 주세요."; }
  };
  const rows = () => allSessions().filter((row) => ["codex", "claude"].includes(row.agent) && row.id && row.cwd &&
    !botRequestForNative(sourceOf(row)) && !row.stale);
  const read = () => {
    try {
      const raw = localStorage.getItem(key);
      if (!raw || raw.length > 100000) return null;
      const value = JSON.parse(raw), statuses = ["ready", "sending", "accepted", "answered", "interrupted", "unknown", "rejected", "skipped"];
      if (value?.version !== 1 || value.owner !== identity || !/^[A-Za-z0-9_-]{8,100}$/.test(value.id || "") || !Number.isInteger(value.revision) || value.revision < 1 ||
          !Number.isFinite(value.at) || value.at > Date.now() + 60000 || Date.now() - value.at > DRAFT_TTL ||
          !Array.isArray(value.tasks) || value.tasks.length < 2 || value.tasks.length > 8 ||
          value.tasks.some((item) => !item || typeof item.identity !== "string" || !item.source ||
            typeof item.source.cwd !== "string" || typeof item.title !== "string" || typeof item.text !== "string" ||
            !item.text.trim() || new TextEncoder().encode(item.text).length > 8000 ||
            !/^[A-Za-z0-9_-]{8,100}$/.test(item.requestId || "") || !statuses.includes(item.status)) ||
          new Set(value.tasks.map((task) => task.requestId)).size !== value.tasks.length ||
          new Set(value.tasks.map((task) => task.identity)).size !== value.tasks.length) return null;
      return value;
    } catch { return null; }
  };
  const save = () => {
    if (!state.authenticated || epoch !== state.authEpoch || !draftRecoveryEnabled()) return false;
    try {
      const raw = localStorage.getItem(key), existing = read();
      if (raw && !existing) return false;
      if (existing && (existing.id !== record.id || existing.revision !== record.revision) || !existing && record.revision !== 0) return false;
      const next = { ...record, at: Date.now(), revision: record.revision + 1 };
      localStorage.setItem(key, JSON.stringify(next));
      const check = read();
      if (!check || check.id !== next.id || check.revision !== next.revision) return false;
      record = next; return true;
    } catch { return false; }
  };
  const targetFor = (task) => {
    const matches = rows().filter((row) => chatKey(sourceOf(row)) === chatKey(task.source));
    const target = matches.length === 1 ? matches[0] : null;
    return target && conversationIdentity(target) === task.identity && target.cwd === task.source.cwd &&
      JSON.stringify(sourceOf(target)) === JSON.stringify(Object.fromEntries(Object.entries(task.source).filter(([name]) => name !== "cwd"))) ? target : null;
  };
  const newField = () => {
    const wrapper = el("div", "batch-task"), target = el("select"), text = el("textarea");
    target.setAttribute("aria-label", "작업을 보낼 대화"); text.setAttribute("aria-label", "보낼 작업 내용");
    text.placeholder = "이 대화에 맡길 일을 적어 주세요"; text.rows = 3; text.maxLength = 8000;
    const first = el("option", null, "대화 선택"); first.value = ""; target.append(first);
    for (const row of rows()) {
      const option = el("option", null, [row.title || "제목 없는 대화", row.hostLabel || row.host, AGENTS[row.agent] || row.agent].filter(Boolean).join(" · "));
      option.value = conversationIdentity(row); target.append(option);
    }
    const remove = button("이 작업 지우기", "quiet", () => {
      if (fields.length <= 2) return;
      const index = fields.findIndex((field) => field.wrapper === wrapper); if (index >= 0) fields.splice(index, 1);
      wrapper.remove();
    });
    wrapper.append(target, text, remove); editor.append(wrapper); fields.push({ wrapper, target, text });
  };
  const showEditor = () => {
    editor.hidden = false; preview.hidden = true; add.hidden = review.hidden = false;
    begin.hidden = back.hidden = resume.hidden = check.hidden = stop.hidden = clear.hidden = true;
    note.textContent = "각 대화에 맡길 내용을 적어 주세요. 쉬고 있는 대화에만 보냅니다. 같은 폴더에서 동시 수정은 충돌할 수 있으며, 잠그면 이 기기의 실행 기록이 지워집니다.";
  };
  const statusText = { ready: "전송 전", sending: "전송 중", accepted: "전달됨 · 응답 확인 전", answered: "응답 종료 · 결과 확인 필요",
    interrupted: "응답 중단 또는 실패 · 원문 확인", unknown: "전송 결과 확인 필요", rejected: "전송 거절됨", skipped: "확인 후 건너뜀 · 실제 전송 여부 별도 확인" };
  const showRecord = (reviewing = false) => {
    editor.hidden = true; preview.hidden = false; add.hidden = review.hidden = true;
    preview.replaceChildren(...record.tasks.map((task) => {
      const section = el("section", "batch-task");
      section.append(el("strong", null, task.title), el("small", "work-context-scope", `${task.source.host} · ${task.source.agent} · ${task.source.cwd}`),
        el("p", "batch-task-text", task.text));
      if (!reviewing) {
        section.append(el("p", "work-context-scope", `${statusText[task.status] || "상태 확인 필요"}${task.reason ? ` · ${task.reason}` : ""}`));
        const open = button("대화 열기", "work-context-origin", () => {
          const target = targetFor(task); if (!valid() || !target) return;
          closeSheet(dialog.id); select(target.key);
        });
        open.disabled = running; section.append(open);
        if (task.status === "unknown") {
          const skip = button("원문 확인 후 이 건 건너뛰기", "work-context-origin", () => withLock(() => {
            if (!valid() || running || task.status !== "unknown") return;
            task.status = "skipped";
            if (!save()) { task.status = "unknown"; note.textContent = "기록을 저장하지 못했습니다. 다시 확인해 주세요."; return; }
            showRecord();
          }));
          skip.disabled = running; section.append(skip);
        }
      }
      return section;
    }));
    const unknown = record.tasks.some((task) => ["unknown", "sending"].includes(task.status));
    const ready = record.tasks.some((task) => task.status === "ready");
    begin.hidden = !reviewing; back.hidden = !reviewing;
    resume.hidden = reviewing || !ready || unknown || running;
    check.hidden = reviewing || running || !record.tasks.some((task) => ["unknown", "sending", "accepted"].includes(task.status));
    stop.hidden = reviewing || !running;
    clear.hidden = reviewing || running || unknown;
    note.textContent = reviewing ? "대상과 내용을 확인한 뒤 시작하세요. 쉬고 있는 대화에 순서대로 보내며 각 대화는 받은 뒤 작업합니다." :
      running ? "작업을 전달하고 있습니다. 창을 닫거나 중단하면 아직 보내지 않은 작업부터 멈춥니다." :
      unknown ? "확인되지 않은 전송이 있어 나머지를 멈췄습니다. 결과를 확인해 주세요." :
      ready ? "남은 작업은 직접 재개할 때 보냅니다." : "전달 결과입니다. 실제 작업의 진행과 완료는 각 대화에서 확인하세요.";
  };
  const run = async () => {
    if (!valid() || running || !record || record.tasks.some((task) => ["unknown", "sending"].includes(task.status))) return;
    running = true; stopRequested = false; showRecord();
    for (let index = 0; index < record.tasks.length; index++) {
      if (!valid() || stopRequested) break;
      let task = record.tasks[index];
      if (task.status !== "ready") continue;
      const target = targetFor(task), local = target && state.chats.get(chatKey(sourceOf(target)));
      if (!target || (local && (local.pending || local.sending || local.commandBusy || local.uploads ||
          local.uploadQueue?.length || local.outbox?.length || local.composing || local.checking))) {
        task.status = "rejected"; task.reason = target ? "대상 대화에서 다른 입력이 진행 중입니다." : "대상 대화나 작업 폴더가 바뀌었습니다."; save(); break;
      }
      task.status = "sending";
      if (!save()) { task.status = "ready"; note.textContent = "실행 기록을 저장하지 못해 전송하지 않았습니다."; break; }
      task = record.tasks[index]; showRecord();
      try {
        const result = await api("/api/chat/send", { method: "POST", authEpoch: epoch, csrfRetry: false,
          body: { source: task.source, requestId: task.requestId, text: task.text, attachments: [], requireIdle: true } });
        if (!valid()) return;
        task.status = ["accepted", "queued", "completed"].includes(result.status) && result.receipt?.confirmed === true ? "accepted" :
          result.status === "failed" ? (result.receipt?.confirmed === true ? "interrupted" : "rejected") : "unknown";
        task.reason = result.receipt?.reason || "";
      } catch (error) {
        if (!valid()) return;
        task.status = error.dispatchState === "not_started" ? "rejected" : "unknown";
        task.reason = error.message || "전송 결과를 확인하지 못했습니다.";
      }
      if (!save()) { task.status = "unknown"; note.textContent = "전송 결과를 저장하지 못했습니다. 각 대화에서 확인해 주세요."; break; }
      showRecord();
      if (task.status !== "accepted") break;
    }
    running = false; if (valid()) showRecord();
  };
  const add = button("작업 추가", "secondary", () => { if (fields.length < 8) newField(); else note.textContent = "한 번에 8개까지 보낼 수 있습니다."; });
  add.id = "batch-work-add";
  const review = button("실행 내용 확인", "secondary", () => {
    if (!valid()) return;
    const tasks = [], seen = new Set();
    for (const field of fields) {
      const matches = rows().filter((row) => conversationIdentity(row) === field.target.value), target = matches.length === 1 ? matches[0] : null;
      const text = String(field.text.value || "").trim();
      if (!target || !text || new TextEncoder().encode(text).length > 8000 || seen.has(field.target.value)) {
        note.textContent = "서로 다른 대화와 8KiB 이하의 작업 내용을 각각 선택해 주세요."; return;
      }
      seen.add(field.target.value);
      tasks.push({ identity: field.target.value, source: { ...sourceOf(target), cwd: target.cwd },
        title: target.title || "제목 없는 대화", text, requestId: requestId(), status: "ready" });
    }
    record = { version: 1, owner: identity, id: requestId(), revision: 0, at: Date.now(), tasks };
    showRecord(true);
  });
  review.id = "batch-work-review";
  const begin = button("모두 시작", "primary", () => withLock(() => {
    if (!valid() || running || !record || !draftRecoveryEnabled()) { note.textContent = "초안 보관을 켠 뒤 시작해 주세요."; return; }
    if (!save()) { note.textContent = "실행 기록을 저장하지 못해 시작하지 않았습니다."; return; }
    return run();
  }));
  begin.id = "batch-work-start";
  const back = button("수정하기", "quiet", showEditor); back.id = "batch-work-back";
  const resume = button("남은 작업 시작", "primary", () => withLock(run)); resume.id = "batch-work-resume";
  const stop = button("남은 전송 중단", "secondary", () => { stopRequested = true; note.textContent = "현재 전송을 확인한 뒤 남은 작업을 멈춥니다."; });
  stop.id = "batch-work-stop";
  const check = button("전송·응답 상태 확인", "secondary", () => withLock(async () => {
    if (!valid() || running || !record) return;
    running = true; check.disabled = true; note.textContent = "전송 결과를 확인하고 있습니다…";
    for (let index = 0; index < record.tasks.length; index++) {
      const task = record.tasks[index];
      if (!["unknown", "sending", "accepted"].includes(task.status)) continue;
      if (!targetFor(task)) continue;
      try {
        const result = await api("/api/chat/state", { method: "POST", body: { source: task.source, requestId: task.requestId }, authEpoch: epoch });
        if (!valid()) return;
        const receipt = (result.receipts || []).find((item) => item.requestId === task.requestId);
        if (receipt?.confirmed === true && receipt.status === "completed") task.status = "answered";
        else if (receipt?.confirmed === true && ["interrupted", "failed"].includes(receipt.status)) task.status = "interrupted";
        else if (receipt?.confirmed === true && ["accepted", "queued"].includes(receipt.status)) task.status = "accepted";
      } catch { if (!valid()) return; }
      if (!save()) break;
    }
    running = false; check.disabled = false; if (valid()) showRecord();
  }));
  check.id = "batch-work-check";
  const clear = button("기록 지우고 새로 작성", "quiet", () => withLock(() => {
    if (!valid() || running || record?.tasks.some((task) => ["unknown", "sending"].includes(task.status))) return;
    try { localStorage.removeItem(key); } catch { note.textContent = "기록을 지우지 못했습니다."; return; }
    record = null; showEditor();
  }));
  clear.id = "batch-work-clear";
  body.append(note, editor, preview, add, review, begin, back, resume, check, stop, clear); dialog.append(top, body);
  newField(); newField();
  record = read();
  if (record) {
    for (const task of record.tasks) if (task.status === "sending") task.status = "unknown";
    showRecord();
  } else {
    let hasInvalidRecord = false;
    try { hasInvalidRecord = !!localStorage.getItem(key); } catch { /* no saved record */ }
    if (hasInvalidRecord) {
      editor.hidden = preview.hidden = add.hidden = review.hidden = begin.hidden = back.hidden = resume.hidden = check.hidden = stop.hidden = true;
      clear.hidden = false;
      note.textContent = "저장된 실행 기록을 읽지 못했습니다. 각 대화의 결과를 확인한 뒤 기록을 지울 수 있습니다.";
    } else showEditor();
  }
  sheet(dialog.id).open();
}
function openConversationProfiles(s, entry) {
  if (!currentChat(entry) || conversationIdentity(selectedSession()) !== conversationIdentity(s)) return;
  const identity = conversationIdentity(s), epoch = state.authEpoch, cwd = s.cwd;
  let dialog = $("conversation-profiles-dialog");
  if (!dialog) { dialog = el("dialog", "plan-dialog work-group-dialog"); dialog.id = "conversation-profiles-dialog"; dialog.setAttribute("aria-labelledby", "conversation-profiles-title"); document.body.append(dialog); }
  dialog.id = "conversation-profiles-dialog"; dialog.replaceChildren();
  const nonce = dialog.profileNonce = (dialog.profileNonce || 0) + 1;
  const valid = () => dialog.open && dialog.profileNonce === nonce && state.authenticated && state.authEpoch === epoch && currentChat(entry) &&
    conversationIdentity(selectedSession()) === identity && selectedSession()?.cwd === cwd;
  const top = el("div", "dialog-top"), title = el("h2", null, "모델·작업 프로필"); title.id = "conversation-profiles-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id)));
  const body = el("div", "reference-body"), saved = el("select"), name = el("input"), model = el("select"), effort = el("select");
  saved.id = "conversation-profile-list"; saved.setAttribute("aria-label", "저장한 프로필");
  name.id = "conversation-profile-name"; name.maxLength = 80; name.placeholder = "프로필 이름"; name.setAttribute("aria-label", "프로필 이름");
  model.id = "conversation-profile-model"; model.setAttribute("aria-label", "모델");
  effort.id = "conversation-profile-effort"; effort.setAttribute("aria-label", "에포트");
  const note = el("p", "work-context-scope"); note.id = "conversation-profile-note"; note.setAttribute("role", "status");
  const rawProfiles = prefs.get("conversationProfiles", []);
  let profiles = Array.isArray(rawProfiles) ? rawProfiles.filter((row) => row && typeof row.name === "string" && row.name.length <= 80 &&
    typeof row.host === "string" && typeof row.agent === "string" && typeof row.cwd === "string" &&
    typeof row.model === "string" && typeof row.effort === "string").slice(0, 50) : [];
  let models = [], busy = false, startRequest = null;
  const accountHome = s.home || (s.agent === "claude" ? ".claude" : "");
  const inScope = (row) => row.host === s.host && row.agent === s.agent && row.cwd === cwd && (!row.home || row.home === accountHome);
  const scoped = () => profiles.filter(inScope);
  const drawProfiles = (selectedName = "") => {
    const first = el("option", null, "새 프로필"); first.value = "";
    saved.replaceChildren(first, ...scoped().map((row) => { const option = el("option", null, row.name); option.value = row.name; return option; }));
    saved.value = selectedName;
  };
  const drawEfforts = (chosen = "") => {
    const found = models.find((row) => row.model === model.value), items = found?.efforts || [];
    effort.replaceChildren(...items.map((value) => { const option = el("option", null, value); option.value = value; return option; }));
    effort.value = items.includes(chosen) ? chosen : items.includes(found?.defaultEffort) ? found.defaultEffort : items[0] || "";
  };
  const save = button("프로필 저장", "secondary", () => {
    if (!valid() || busy || !cwd) return;
    const label = name.value.trim(), found = models.find((row) => row.model === model.value);
    if (!label || !found?.efforts?.includes(effort.value)) { note.textContent = "이름과 지원되는 모델·에포트를 선택해 주세요."; return; }
    if (profiles.some((row) => row.name === label && inScope(row))) {
      note.textContent = "같은 이름이 있습니다. 기존 프로필을 삭제한 뒤 저장해 주세요."; return;
    }
    if (profiles.length >= 50) { note.textContent = "프로필은 50개까지 저장할 수 있습니다."; return; }
    const next = [...profiles, { name: label, host: s.host, agent: s.agent, home: accountHome, cwd, model: model.value, effort: effort.value }];
    prefs.set("conversationProfiles", next);
    const stored = prefs.get("conversationProfiles", []);
    if (!Array.isArray(stored) || !stored.some((row) => row.name === label && inScope(row))) {
      note.textContent = "이 브라우저에 프로필을 저장하지 못했습니다."; return;
    }
    profiles = next; drawProfiles(label); note.textContent = "이 브라우저에 저장했습니다. 적용을 누르면 다음 입력부터 사용합니다.";
  });
  save.id = "conversation-profile-save"; save.disabled = true;
  const remove = button("선택한 프로필 삭제", "quiet", () => {
    if (!valid() || busy || !saved.value) return;
    const label = saved.value, next = profiles.filter((row) => !(row.name === label && inScope(row)));
    prefs.set("conversationProfiles", next);
    const stored = prefs.get("conversationProfiles", []);
    if (!Array.isArray(stored) || stored.some((row) => row.name === label && inScope(row))) {
      note.textContent = "이 브라우저의 프로필을 삭제하지 못했습니다."; return;
    }
    profiles = next; drawProfiles(); note.textContent = "이 브라우저의 프로필을 삭제했습니다.";
  });
  remove.id = "conversation-profile-delete";
  const apply = button("현재 대화에 적용", "primary", async () => {
    if (!valid() || busy || !cwd) return;
    const found = models.find((row) => row.model === model.value), chosenModel = model.value, chosenEffort = effort.value;
    if (!found?.efforts?.includes(chosenEffort)) { note.textContent = "지원되는 모델과 에포트를 선택해 주세요."; return; }
    busy = true; apply.disabled = save.disabled = true; note.textContent = "모델 설정을 적용하고 있습니다…";
    const modelApplied = await executeChatCommand(entry, "model", chosenModel);
    if (!valid()) return;
    if (!modelApplied) { note.textContent = entry.error || "모델 설정을 적용하지 못했습니다."; busy = false; apply.disabled = save.disabled = false; return; }
    const effortApplied = await executeChatCommand(entry, "effort", chosenEffort);
    if (!valid()) return;
    note.textContent = effortApplied ? "다음 메시지부터 선택한 모델과 에포트를 사용합니다." : `모델은 적용했지만 에포트는 확인하지 못했습니다. ${entry.error || "다시 확인해 주세요."}`;
    busy = false; apply.disabled = save.disabled = false;
  });
  apply.id = "conversation-profile-apply"; apply.disabled = true;
  const prompt = el("textarea"); prompt.id = "conversation-profile-prompt"; prompt.rows = 3; prompt.maxLength = 8000;
  prompt.placeholder = "새 대화에서 시작할 작업"; prompt.setAttribute("aria-label", "새 대화에서 시작할 작업");
  const start = button("이 설정으로 새 대화 시작", "secondary", async () => {
    if (!valid() || busy || !cwd) return;
    const chosenModel = model.value, chosenEffort = effort.value, text = String(prompt.value || "").trim();
    if (!models.find((row) => row.model === chosenModel)?.efforts?.includes(chosenEffort) || !text || new TextEncoder().encode(text).length > 8000) {
      note.textContent = "지원되는 모델·에포트와 새 대화에서 시작할 작업을 입력해 주세요."; return;
    }
    const signature = JSON.stringify([chosenModel, chosenEffort, text]);
    if (startRequest && startRequest.signature !== signature) { note.textContent = "이전 실행의 결과를 먼저 확인해 주세요."; return; }
    if (!startRequest) startRequest = { requestId: requestId(), signature };
    busy = true; start.disabled = save.disabled = apply.disabled = true;
    note.textContent = "새 대화를 시작하고 있습니다…";
    try {
      const result = await api("/api/chat/profile-session", { method: "POST", authEpoch: epoch, csrfRetry: false,
        body: { source: entry.source, model: chosenModel, effort: chosenEffort, prompt: text, requestId: startRequest.requestId } });
      if (!valid()) return;
      if (result.status === "opened" && result.terminal) {
        note.textContent = result.initialDelivery === "unknown" ? "터미널을 열었지만 첫 작업의 전달 여부는 확인되지 않았습니다. 터미널에서 확인해 주세요." : "새 대화 터미널을 열었습니다. 첫 작업의 진행 상태를 확인하세요.";
        start.hidden = true;
        const open = button("새 대화 터미널 열기", "primary", () => { closeSheet(dialog.id); openTerminal(result.terminal); });
        body.append(open); refreshTerminals();
      } else {
        if (result.requestId) startRequest.requestId = result.requestId;
        clearUnknown.hidden = false;
        note.textContent = result.reason || "시작 여부를 확인하지 못했습니다. 터미널과 작업 목록을 확인해 주세요.";
      }
    } catch (error) {
      if (error.dispatchState === "not_started") startRequest = null;
      else clearUnknown.hidden = false;
      if (valid()) note.textContent = error.message || "시작 여부를 확인하지 못했습니다. 터미널과 작업 목록을 확인해 주세요.";
    }
    finally { busy = false; if (valid()) { start.disabled = save.disabled = apply.disabled = false; } }
  });
  start.id = "conversation-profile-start"; start.disabled = true;
  const clearUnknown = button("목록 확인 후 미확인 요청 정리", "quiet", async () => {
    if (!valid() || busy || !startRequest) return;
    busy = true; clearUnknown.disabled = true;
    try {
      await api("/api/chat/profile-clear", { method: "POST", authEpoch: epoch, csrfRetry: false,
        body: { source: entry.source, requestId: startRequest.requestId } });
      if (valid()) { startRequest = null; clearUnknown.hidden = true; note.textContent = "요청을 정리했습니다. 실제 시작 여부는 확인한 터미널과 작업 목록을 기준으로 해 주세요."; }
    } catch (error) { if (valid()) note.textContent = error.message || "요청을 정리하지 못했습니다."; }
    finally { busy = false; clearUnknown.disabled = false; }
  });
  clearUnknown.id = "conversation-profile-clear"; clearUnknown.hidden = true;
  model.addEventListener("change", () => drawEfforts());
  saved.addEventListener("change", () => {
    const row = scoped().find((item) => item.name === saved.value);
    if (!row) { name.value = ""; return; }
    name.value = row.name;
    if (!models.some((item) => item.model === row.model)) { note.textContent = "이 계정에서 저장된 모델을 확인하지 못했습니다."; return; }
    model.value = row.model; drawEfforts(row.effort);
    if (effort.value !== row.effort) note.textContent = "저장한 에포트를 지원하지 않아 선택지를 다시 확인해 주세요.";
    else note.textContent = "적용하면 이 대화의 다음 메시지부터 사용합니다.";
  });
  body.append(el("p", "work-context-scope", `${s.hostLabel || s.host} · ${AGENTS[s.agent] || s.agent} · ${sessionAccountLabel(s)} · ${cwd || "작업 폴더 확인 필요"}. 프로필은 이 브라우저에 저장합니다.`), saved, name, model, effort, note, save, apply, remove,
    el("p", "work-context-scope", "새 대화는 위 기기·계정·폴더와 설정으로 열고 입력한 작업을 바로 시작합니다."), prompt, start, clearUnknown);
  dialog.append(top, body); sheet(dialog.id).open(); drawProfiles();
  if (!cwd) { note.textContent = "작업 폴더를 확인한 뒤 사용해 주세요."; return; }
  note.textContent = "현재 계정의 모델 선택지를 확인하고 있습니다…";
  api("/api/chat/command", { method: "POST", body: { source: entry.source, command: "models" }, authEpoch: epoch }).then((result) => {
    if (!valid()) return;
    models = (Array.isArray(result.models) ? result.models : []).filter((row) => row && typeof row.model === "string" && Array.isArray(row.efforts) && row.efforts.length);
    model.replaceChildren(...models.map((row) => { const option = el("option", null, row.label || row.model); option.value = row.model; return option; }));
    const current = result.next?.model ? result.next : result.current || {};
    model.value = models.some((row) => row.model === current.model) ? current.model : models[0]?.model || "";
    drawEfforts(current.effort); save.disabled = apply.disabled = start.disabled = !models.length;
    note.textContent = models.length ? "선택한 모델과 에포트를 저장하거나 현재 대화에 적용하세요." : "지원되는 모델·에포트를 확인하지 못했습니다.";
  }).catch((error) => { if (valid()) note.textContent = error.message || "모델을 확인하지 못했습니다."; });
}
function openConversationFork(s, entry) {
  if (!["codex", "claude"].includes(s.agent) || !currentChat(entry) || conversationIdentity(selectedSession()) !== conversationIdentity(s)) return;
  const identity = conversationIdentity(s), epoch = state.authEpoch;
  let dialog = $("conversation-fork-dialog");
  if (!dialog) { dialog = el("dialog", "plan-dialog work-group-dialog"); dialog.id = "conversation-fork-dialog"; dialog.setAttribute("aria-labelledby", "conversation-fork-title"); document.body.append(dialog); }
  dialog.id = "conversation-fork-dialog"; dialog.replaceChildren();
  const nonce = dialog.forkNonce = (dialog.forkNonce || 0) + 1;
  const valid = () => dialog.open && dialog.forkNonce === nonce && state.authenticated && epoch === state.authEpoch && currentChat(entry) &&
    conversationIdentity(selectedSession()) === identity;
  const top = el("div", "dialog-top"), title = el("h2", null, "대화 분기"); title.id = "conversation-fork-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id)));
  const body = el("div", "reference-body"), points = el("select"), note = el("p", "work-context-scope");
  points.id = "conversation-fork-point"; points.setAttribute("aria-label", "분기할 대화 지점");
  const latest = el("option", null, "현재까지의 대화"); latest.value = ""; points.append(latest);
  const completed = new Set((entry.data?.turns || []).filter((turn) => turn.status === "completed" && typeof turn.id === "string").map((turn) => turn.id));
  const messages = entry.conversation?.identity === identity && entry.conversation.authEpoch === epoch ? entry.conversation.messages : [];
  const shown = new Set();
  for (const message of s.agent === "codex" ? [...messages].reverse() : []) {
    if (message.role !== "assistant" || !completed.has(message.turnId) || shown.has(message.turnId)) continue;
    shown.add(message.turnId);
    const label = String(message.text || "완료된 답변").replace(/\s+/g, " ").slice(0, 100);
    const option = el("option", null, `이 답변까지 · ${label}`); option.value = message.turnId; points.append(option);
    if (shown.size >= 20) break;
  }
  const pending = entry.commandRequest?.command === "fork" && entry.commandRequest.status !== "applied" ? entry.commandRequest : null;
  if (pending?.value && !shown.has(pending.value)) { const option = el("option", null, "이전 분기 요청 지점"); option.value = pending.value; points.append(option); }
  points.value = pending?.value || ""; points.disabled = !!pending;
  points.hidden = s.agent === "claude";
  note.id = "conversation-fork-note"; note.setAttribute("role", "status");
  note.textContent = pending ? "이전에 요청한 분기의 결과를 확인합니다." : s.agent === "claude"
    ? "현재까지의 대화를 같은 기기의 새 터미널에서 엽니다. 첫 메시지 뒤 새 대화가 저장되며 파일은 복사되지 않습니다."
    : "같은 기기와 작업 폴더에서 선택한 대화까지 복제합니다. 파일은 복사되지 않으며 원본 작업이 끝나 있어야 합니다.";
  const clearUnknown = button("목록 확인 후 요청 정리", "quiet", () => {
    if (!valid() || entry.commandBusy || entry.commandRequest?.command !== "fork" || entry.commandRequest.status !== "unknown") return;
    entry.commandRequest = null; entry.error = entry.inputError = ""; entry.notice = "";
    persistChatDraft(entry); closeSheet(dialog.id);
    toast("분기 요청을 정리했습니다. 실제 생성 여부는 세션 목록에서 확인해 주세요.");
  });
  clearUnknown.id = "conversation-fork-clear"; clearUnknown.hidden = !pending;
  const submit = button(pending ? "분기 결과 확인" : "분기 만들기", "primary", async () => {
    if (!valid() || submit.disabled) return;
    const value = points.value || null;
    submit.disabled = true; note.textContent = "분기 결과를 확인하고 있습니다…";
    const result = await executeChatCommand(entry, "fork", value, { returnResult: true });
    if (!valid()) return;
    if (result?.status === "opened" && result.terminal) {
      note.textContent = result.reason || "분기 터미널을 열었습니다.";
      submit.hidden = true; clearUnknown.hidden = true;
      const open = button("분기 터미널 열기", "primary", () => { closeSheet(dialog.id); openTerminal(result.terminal); });
      body.append(open);
    } else if (result?.status === "created" && result.id) {
      note.textContent = `새 대화를 만들었습니다. 세션 목록을 새로고침해 확인하세요. (${result.id})`;
      submit.hidden = true; clearUnknown.hidden = true; points.disabled = true;
    } else {
      note.textContent = entry.error || "분기 결과를 확인하지 못했습니다.";
      if (entry.commandRequest?.command === "fork" && entry.commandRequest.status === "unknown") {
        points.disabled = true; submit.textContent = "분기 결과 확인"; clearUnknown.hidden = false;
      }
      submit.disabled = false;
    }
  });
  submit.id = "conversation-fork-submit";
  body.append(el("p", null, `${s.title || "현재 대화"} · ${s.hostLabel || s.host} · ${sessionAccountLabel(s)}`), points, note, submit, clearUnknown);
  dialog.append(top, body); sheet(dialog.id).open();
}
function openChatCapabilities(s, entry) {
  if (!currentChat(entry) || conversationIdentity(selectedSession()) !== conversationIdentity(s)) return;
  const data = entry.data, exact = data && chatKey(data.route || {}) === chatKey(entry.source);
  const lines = !exact ? ["현재 대화의 기능을 아직 확인하지 못했습니다."] : [
    `대화 읽기: ${chatReadSupported(entry) ? "확인됨" : "확인 필요"}`,
    `메시지 전송: ${chatSupported(entry, s) ? "가능" : chatCanConnect(entry, s) ? "연결 후 가능" : "현재 확인 필요"}`,
    `첨부: ${data.capability?.attachments === true ? "지원 확인" : data.capability?.attachments === false ? "지원하지 않음" : "확인 필요"}`,
    `연결 상태: ${s.stale || data.stale || networkOffline() ? "최신 상태 확인 필요" : "현재 상태 기준"}`,
    "대화 분기: Codex는 완료된 지점, Claude는 현재까지의 대화를 분기할 수 있습니다.",
  ];
  openActionSheet({ title: "이 대화에서 가능한 기능", preview: lines.join("\n"), actions: [{ label: "닫기", run: () => {} }] });
}
function openTaskPlan(s, entry, input) {
  if (!currentChat(entry) || entry.composing || draftIsPending(entry) || input.disabled || input.readOnly) return;
  const identity = conversationIdentity(s), epoch = state.authEpoch, editor = entry.editorEpoch, revision = entry.revision;
  let dialog = $("task-plan-dialog");
  if (!dialog) { dialog = el("dialog", "plan-dialog work-group-dialog"); dialog.id = "task-plan-dialog"; dialog.setAttribute("aria-labelledby", "task-plan-title"); document.body.append(dialog); }
  dialog.id = "task-plan-dialog"; dialog.replaceChildren();
  const valid = () => dialog.open && state.authenticated && epoch === state.authEpoch && currentChat(entry) &&
    conversationIdentity(selectedSession()) === identity && entry.editorEpoch === editor && entry.revision === revision &&
    $("chat-input") === input && !input.disabled && !input.readOnly && !entry.composing && !draftIsPending(entry);
  const top = el("div", "dialog-top"), title = el("h2", null, "목표를 작업으로 나누기");
  title.id = "task-plan-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id)));
  const body = el("div", "reference-body"), goal = el("textarea"), preview = el("pre", "reference-preview");
  goal.id = "task-plan-goal"; goal.rows = 4; goal.maxLength = 4000; goal.setAttribute("aria-label", "나눌 목표");
  preview.id = "task-plan-preview";
  const notice = el("p", "work-context-scope", "이 대화에 작업 제안을 요청할 초안을 만듭니다. 제안을 검토한 뒤 각 대상 대화에서 참조해 수동으로 전달하세요.");
  const build = () => String(goal.value || "").trim() ? `다음 목표를 실행 가능한 작업으로 나누어 제안해 주세요. 각 작업의 목적, 필요한 맥락, 의존 관계와 완료 기준을 적고, 병렬 수행 가능 여부와 미확인 사항을 구분해 주세요. 제안을 검토하기 전에는 다른 에이전트를 실행하거나 작업을 보내지 마세요.\n\n목표:\n${goal.value.trim()}` : "";
  const add = button("초안에 넣기", "primary", () => {
    const text = build();
    if (!valid() || !text) { notice.textContent = "목표와 현재 초안 상태를 다시 확인해 주세요."; return; }
    const start = input.selectionStart ?? input.value.length, end = input.selectionEnd ?? start;
    const before = input.value.slice(0, start), after = input.value.slice(end);
    const addition = `${before && !before.endsWith("\n") ? "\n\n" : ""}${text}${after && !after.startsWith("\n") ? "\n\n" : ""}`;
    if (new TextEncoder().encode(before + addition + after).length > 32768) { notice.textContent = "초안은 32KiB를 넘을 수 없습니다."; return; }
    closeSheet(dialog.id); insertChatText(entry, input, addition, { warm: false });
  });
  add.id = "task-plan-add"; add.disabled = true;
  goal.addEventListener("input", () => { preview.textContent = build(); add.disabled = !preview.textContent; });
  body.append(notice, goal, preview, add); dialog.append(top, body); sheet(dialog.id).open(); goal.focus?.({ preventScroll: true });
}
function openResults(s, entry) {
  const context = window.SessionholicContext, list = $("messages"), identity = conversationIdentity(s), epoch = state.authEpoch;
  if (!context || !currentChat(entry) || list?.conversationSource !== chatKey(entry.source)) return;
  const messages = (list.conversationRows || []).map((item) => item.message);
  const items = context.collectEvidence(messages);
  let dialog = $("results-dialog");
  if (!dialog) {
    dialog = el("dialog", "plan-dialog results-dialog"); dialog.id = "results-dialog";
    dialog.setAttribute("aria-labelledby", "results-title"); document.body.append(dialog);
  }
  dialog.id = "results-dialog"; dialog.replaceChildren();
  const valid = () => state.authenticated && epoch === state.authEpoch && currentChat(entry) &&
    conversationIdentity(selectedSession()) === identity && $("messages")?.conversationSource === chatKey(entry.source);
  const top = el("div", "dialog-top"), title = el("h2", null, "결과물·검증"); title.id = "results-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id, "detail-session-menu")));
  const body = el("div", "results-body");
  const scope = entry.conversation?.identity === identity && entry.conversation.authEpoch === epoch ? entry.conversation : {};
  body.append(el("p", "work-context-scope", `불러온 대화의 답변에서 발췌했습니다. 파일 존재와 검증 성공은 별도 확인이 필요합니다.${scope.olderOmitted ? " 이전 대화 일부 제외." : ""}${scope.stale || s.stale ? " 최신 내용 미확인." : ""}`));
  if (!items.length) body.append(el("p", "work-context-empty", "불러온 답변에 명시된 결과물이나 검증 기록이 없습니다."));
  for (const item of items) {
    const section = el("section", "results-item"), message = messages[item.index];
    section.append(el("strong", null, item.excerpt.ts ? `답변 · ${new Date(item.excerpt.ts * 1000).toLocaleString("ko-KR")}` : `답변 ${item.index + 1}`));
    for (const artifact of item.artifacts) {
      if (artifact.type === "link") {
        const link = el("a", "work-context-origin", artifact.label); link.href = artifact.target;
        link.target = "_blank"; link.rel = "noopener noreferrer"; section.append(link);
      } else section.append(el("span", "results-file", artifact.label));
      section.append(button("이 결과를 초안에 참조", "work-context-origin", () => {
        const input = $("chat-input");
        if (!valid() || !input || input.disabled || input.readOnly || entry.composing || draftIsPending(entry)) return;
        const ref = context.referenceText({ title: s.title, host: s.hostLabel || s.host,
          agent: AGENTS[s.agent] || s.agent, account: sessionAccountLabel(s) },
        { label: "답변에 명시된 결과물", text: artifact.target }, { stale: !!scope.stale || !!s.stale });
        const start = input.selectionStart ?? input.value.length, end = input.selectionEnd ?? start;
        const before = input.value.slice(0, start), after = input.value.slice(end);
        const text = `${before && !before.endsWith("\n") ? "\n\n" : ""}${ref}${after && !after.startsWith("\n") ? "\n\n" : ""}`;
        if (new TextEncoder().encode(before + text + after).length > 32768) { toast("초안과 참조를 합쳐 32KiB를 넘을 수 없습니다."); return; }
        closeSheet(dialog.id); insertChatText(entry, input, text, { warm: false });
      }));
    }
    if (item.verification) section.append(el("p", "work-context-verification", `답변의 검증 기록\n${item.verification}`));
    section.append(button("원문 위치", "work-context-origin", () => {
      if (!valid()) return;
      closeSheet(dialog.id); openContextExcerpt(s, entry, item.excerpt, message);
    }));
    body.append(section);
  }
  dialog.append(top, body); sheet(dialog.id).open();
}
// Use the board's existing revisioned goal store; grouping never starts a session.
function openWorkGroup(s) {
  if (!s || !state.authenticated || !["codex", "claude"].includes(s.agent)) return;
  const epoch = state.authEpoch, identity = conversationIdentity(s);
  let dialog = $("work-group-dialog");
  if (!dialog) {
    dialog = el("dialog", "plan-dialog work-group-dialog"); dialog.id = "work-group-dialog";
    dialog.setAttribute("aria-labelledby", "work-group-title"); document.body.append(dialog);
  }
  dialog.id = "work-group-dialog";
  const nonce = dialog.groupNonce = (dialog.groupNonce || 0) + 1;
  const valid = () => dialog.open && dialog.groupNonce === nonce && state.authenticated && state.authEpoch === epoch &&
    allSessions().filter((row) => conversationIdentity(row) === identity).length === 1;
  dialog.replaceChildren();
  const top = el("div", "dialog-top"), title = el("h2", null, "같은 일에 묶기"); title.id = "work-group-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id)));
  const body = el("div", "reference-body"), picker = el("select"), name = el("input"), list = el("div", "reference-list");
  picker.id = "work-group-picker"; picker.setAttribute("aria-label", "작업 선택");
  name.id = "work-group-name"; name.placeholder = "새 작업 이름"; name.maxLength = 160; name.setAttribute("aria-label", "새 작업 이름");
  list.id = "work-group-sessions";
  const note = el("p", "work-context-scope", "세션을 연결할 뿐 새 실행을 시작하거나 메시지를 보내지 않습니다.");
  note.id = "work-group-note"; note.setAttribute("role", "status");
  const details = el("details", "reference-handoff"), fields = el("div", "reference-body"), values = {};
  details.append(el("summary", null, "작업 내용과 확인 기록"));
  for (const [key, label, limit] of [["current", "현재 상황", 2000], ["next", "다음 할 일·나눈 작업", 2000],
    ["completionCriteria", "완료 조건", 8000], ["evidence", "직접 확인한 근거", 8000], ["waitingReason", "대기 이유", 2000]]) {
    const wrapper = el("label", "delegation-field"), field = el("textarea");
    field.id = `work-group-${key}`; field.rows = 2; field.maxLength = limit;
    wrapper.append(el("span", null, label), field); fields.append(wrapper); values[key] = field;
  }
  const status = el("select"); status.id = "work-group-status"; status.setAttribute("aria-label", "작업 상태");
  for (const [value, label] of [["todo", "할 일"], ["in_progress", "진행 중"], ["waiting", "대기"], ["review", "확인 필요"], ["done", "직접 확인 후 완료"]]) {
    const option = el("option", null, label); option.value = value; status.append(option);
  }
  fields.append(status, el("p", "work-context-scope", "답변과 검증 기록은 자동으로 완료 처리하지 않습니다. 완료는 조건과 직접 확인한 근거를 적고 선택하세요."));
  details.append(fields);
  const refOf = (row) => ({ host: row.host, agent: row.agent, id: row.id || row.sessionId,
    home: row.home || (row.agent === "claude" ? ".claude" : ".codex") });
  const keyOf = (ref) => JSON.stringify([ref.host, ref.agent, ref.home || (ref.agent === "claude" ? ".claude" : ".codex"), ref.id]);
  const selected = new Map([[keyOf(refOf(s)), { ref: refOf(s), identity }]]);
  let goals = [], busy = false, uncertain = false;
  const groupResults = el("details", "group-results"), groupResultList = el("div", "group-results-list");
  const groupResultNote = el("p", "work-context-scope", "연결된 대화의 답변에서 결과물과 검증 기록을 찾아 보여줍니다.");
  groupResultNote.setAttribute("role", "status"); groupResultList.id = "group-results-list";
  let groupResultRun = 0;
  const loadGroupResults = button("연결된 대화의 결과 불러오기", "secondary", async () => {
    const goal = goals.find((item) => item.id === picker.value), run = ++groupResultRun;
    if (!valid() || !goal) return;
    const current = () => valid() && run === groupResultRun && picker.value === goal.id;
    groupResultList.replaceChildren(); loadGroupResults.disabled = true;
    for (const ref of goal.sessions) {
      if (!current()) return;
      const matches = allSessions().filter((row) => keyOf(refOf(row)) === keyOf(ref));
      const target = matches.length === 1 ? matches[0] : null;
      const section = el("section", "results-item");
      section.append(el("strong", null, target?.title || `${ref.host} · ${ref.agent} · ${ref.id}`));
      groupResultList.append(section);
      if (!target || target.agent === "claude" && target.id && target.sessionId && target.id !== target.sessionId) {
        section.append(el("p", "work-context-scope", "대화 식별을 확인하지 못해 결과를 읽지 않았습니다.")); continue;
      }
      const targetIdentity = conversationIdentity(target), currentTarget = () => {
        const latest = allSessions().filter((row) => keyOf(refOf(row)) === keyOf(ref));
        return current() && latest.length === 1 && conversationIdentity(latest[0]) === targetIdentity;
      };
      section.append(el("small", "work-context-scope", [target.hostLabel || target.host, AGENTS[target.agent] || target.agent, sessionAccountLabel(target)].filter(Boolean).join(" · ")));
      groupResultNote.textContent = `${target.title || "연결된 대화"}의 결과를 읽는 중…`;
      try {
        if (networkOffline()) throw new Error("연결이 끊겨 결과를 읽지 못했습니다.");
        const source = sourceOf(target), params = new URLSearchParams({ ...source, id: target.agent === "claude" ? target.sessionId || target.id : target.id });
        const data = await api(`/api/read?${params}`, { authEpoch: epoch });
        if (!current()) return;
        if (!currentTarget()) { section.append(el("p", "work-context-scope", "대화 식별이 바뀌어 결과를 표시하지 않았습니다.")); continue; }
        if (data.error || !Array.isArray(data.messages)) throw new Error(data.error || "대화를 읽지 못했습니다.");
        const results = window.SessionholicContext?.collectEvidence(data.messages) || [];
        section.append(el("p", "work-context-scope", `답변에서 발췌 · 파일 존재와 검증 성공은 별도 확인${data.stale || target.stale ? " · 최신 내용 미확인" : ""}${data.olderOmitted ? " · 이전 대화 일부 제외" : ""}`));
        if (!results.length) section.append(el("p", "work-context-empty", "읽은 답변에 결과물이나 검증 기록이 없습니다."));
        for (const item of results) {
          if (item.excerpt.ts) section.append(el("small", "work-context-scope", `답변 · ${new Date(item.excerpt.ts * 1000).toLocaleString("ko-KR")}`));
          for (const artifact of item.artifacts) {
            if (artifact.type === "link") {
              const link = el("a", "work-context-origin", artifact.label); link.href = artifact.target; link.target = "_blank"; link.rel = "noopener noreferrer"; section.append(link);
            } else section.append(el("span", "results-file", artifact.label));
          }
          if (item.verification) section.append(el("p", "work-context-verification", `답변의 검증 기록\n${item.verification}`));
        }
        section.append(button("원문 대화 열기", "work-context-origin", () => {
          if (!currentTarget()) return;
          closeSheet(dialog.id); select(target.key);
        }));
      } catch (error) {
        if (!current()) return;
        section.append(el("p", "work-context-scope", error.message || "결과를 읽지 못했습니다."));
      }
    }
    if (current()) { groupResultNote.textContent = "각 대화의 답변에서 발췌했습니다. 작업 완료 여부는 원문에서 확인하세요."; loadGroupResults.disabled = false; loadGroupResults.textContent = "결과 다시 불러오기"; }
  });
  loadGroupResults.id = "group-results-load";
  groupResults.append(el("summary", null, "연결된 대화의 결과물·검증"), groupResultNote, loadGroupResults, groupResultList);
  const save = button("묶기", "primary", async () => {
    if (!valid() || busy || uncertain) return;
    const goal = goals.find((item) => item.id === picker.value), titleText = String(name.value || "").trim();
    if (!goal && !titleText) { note.textContent = "새 작업 이름을 입력해 주세요."; return; }
    if (status.value === "done" && (!values.completionCriteria.value.trim() || !values.evidence.value.trim())) {
      note.textContent = "완료 조건과 직접 확인한 근거를 입력해 주세요."; return;
    }
    if (status.value === "waiting" && !values.waitingReason.value.trim()) { note.textContent = "대기 이유를 입력해 주세요."; return; }
    const refs = new Map((goal?.sessions || []).map((ref) => [keyOf(ref), ref]));
    for (const [key, item] of selected) refs.set(key, refs.get(key) || item.ref);
    if (refs.size < 2) { note.textContent = "함께 묶을 다른 세션을 하나 이상 선택해 주세요."; return; }
    if (refs.size > 64) { note.textContent = "한 작업에는 세션을 64개까지 연결할 수 있습니다."; return; }
    for (const [key, item] of selected) {
      const rows = allSessions().filter((row) => keyOf(refOf(row)) === key);
      if (rows.length !== 1 || conversationIdentity(rows[0]) !== item.identity ||
          (rows[0].agent === "claude" && rows[0].id && rows[0].sessionId && rows[0].id !== rows[0].sessionId)) {
        note.textContent = "선택한 세션의 식별자가 바뀌었거나 중복됩니다. 다시 열어 확인해 주세요."; return;
      }
    }
    busy = true; save.disabled = true; note.textContent = "작업 연결을 저장하고 있습니다…";
    const payload = { ...(goal ? { revision: goal.revision } : { title: titleText }), sessions: [...refs.values()],
      status: status.value || "todo", ...Object.fromEntries(Object.entries(values).map(([key, field]) => [key, field.value.trim()])),
      actor: { type: "user", label: "사용자" }, reason: goal ? "같은 일에 세션 연결" : "같은 일에 세션 묶기" };
    try {
      const result = await api(goal ? `/api/goals/${encodeURIComponent(goal.id)}` : "/api/goals", { method: "POST", body: payload, authEpoch: epoch, csrfRetry: false });
      if (!valid()) return;
      if (!result?.goal?.id) throw new Error("저장 결과를 확인하지 못했습니다.");
      closeSheet(dialog.id); toast("세션을 같은 일에 묶었습니다.");
    } catch (error) {
      if (!valid()) return;
      uncertain = !error.status || error.status >= 500;
      note.textContent = uncertain ? "저장 결과를 확인하지 못했습니다. 다시 열어 기존 작업 목록을 확인해 주세요." : error.message || "작업을 저장하지 못했습니다.";
    } finally { busy = false; if (valid()) save.disabled = uncertain; }
  });
  save.id = "work-group-save"; save.disabled = true;
  const drawSessions = () => {
    const goal = goals.find((item) => item.id === picker.value);
    groupResultRun++; groupResults.hidden = !goal; groupResultList.replaceChildren(); loadGroupResults.disabled = false;
    groupResultNote.textContent = "연결된 대화의 답변에서 결과물과 검증 기록을 찾아 보여줍니다.";
    name.hidden = !!goal;
    for (const [key, field] of Object.entries(values)) field.value = goal?.[key] || "";
    status.value = goal?.status || "todo";
    list.replaceChildren();
    for (const row of allSessions().filter((item) => ["codex", "claude"].includes(item.agent) && !botRequestForNative(sourceOf(item))).slice(0, 100)) {
      const ref = refOf(row), key = keyOf(ref), label = el("label", "work-group-option"), check = el("input");
      check.type = "checkbox"; check.checked = selected.has(key) || !!goal?.sessions?.some((item) => keyOf(item) === key);
      check.disabled = key === keyOf(refOf(s)) || !!goal?.sessions?.some((item) => keyOf(item) === key);
      check.addEventListener("change", () => { if (check.checked) selected.set(key, { ref, identity: conversationIdentity(row) }); else selected.delete(key); });
      const copy = el("span"); copy.append(el("strong", null, row.title || "제목 없는 대화"),
        el("small", null, [row.hostLabel || row.host, AGENTS[row.agent] || row.agent, sessionAccountLabel(row)].filter(Boolean).join(" · ")));
      label.append(check, copy); list.append(label);
    }
  };
  picker.addEventListener("change", drawSessions);
  groupResults.hidden = true;
  body.append(note, picker, name, list, groupResults, details, save); dialog.append(top, body); sheet(dialog.id).open();
  api("/api/goals", { authEpoch: epoch }).then((data) => {
    if (!valid()) return;
    if (!Array.isArray(data.goals)) throw new Error("작업 목록을 확인하지 못했습니다.");
    goals = data.goals.filter((item) => item && !item.archived && typeof item.id === "string" && Array.isArray(item.sessions));
    const first = el("option", null, "새 작업 만들기"); first.value = "";
    picker.replaceChildren(first, ...goals.map((goal) => { const option = el("option", null, goal.title); option.value = goal.id; return option; }));
    picker.value = ""; drawSessions(); save.disabled = false;
  }).catch((error) => { if (valid()) note.textContent = error.message || "작업 목록을 읽지 못했습니다."; });
}
// Sends the editor's draft, or `message` ({ text, attachments }) when a
// bubble resends what it showed; the editor is then left as it is.
// A reference copies only an explicitly selected excerpt into the current draft.
// It does not create, send to, or reconnect either conversation.
function openReferencePicker(s, entry, input) {
  const context = window.SessionholicContext;
  if (!context || !currentChat(entry) || entry.composing || draftIsPending(entry) || input.disabled || input.readOnly) return;
  const owner = conversationIdentity(s), epoch = state.authEpoch, editorEpoch = entry.editorEpoch, revision = entry.revision;
  let dialog = $("reference-dialog");
  if (!dialog) {
    dialog = el("dialog", "plan-dialog reference-dialog"); dialog.id = "reference-dialog";
    dialog.setAttribute("aria-labelledby", "reference-title"); document.body.append(dialog);
  }
  dialog.id = "reference-dialog";
  const nonce = dialog.referenceNonce = (dialog.referenceNonce || 0) + 1;
  const valid = () => dialog.referenceNonce === nonce && dialog.open && state.authenticated && epoch === state.authEpoch &&
    entry.editorEpoch === editorEpoch && entry.revision === revision && !entry.composing && !draftIsPending(entry) &&
    currentChat(entry) && conversationIdentity(selectedSession()) === owner && $("chat-input") === input && !input.disabled && !input.readOnly;
  dialog.replaceChildren();
  const top = el("div", "dialog-top"), title = el("h2", null, "대화 참조"); title.id = "reference-title";
  const back = button("뒤로", "text-button", () => {
    if (!valid()) return;
    if (step === 2) { readRun++; selectedText = ""; choices.replaceChildren(); setStep(1); }
    else if (step === 3) setStep(2);
    note.focus?.({ preventScroll: true });
  });
  back.id = "reference-back";
  top.append(back, title, button("닫기", "text-button", () => closeSheet(dialog.id, "chat-reference-inline")));
  const body = el("div", "reference-body"), search = el("input");
  search.id = "reference-search"; search.type = "search"; search.placeholder = "대화·기기·프로젝트 검색";
  search.setAttribute("aria-label", "참조할 대화 검색");
  const list = el("div", "reference-list"), choices = el("div", "reference-choices"), preview = el("pre", "reference-preview");
  list.id = "reference-sessions"; choices.id = "reference-choices"; preview.id = "reference-preview";
  const note = el("p", "work-context-scope");
  note.id = "reference-note"; note.setAttribute("role", "status"); note.tabIndex = -1;
  const handoff = el("details", "reference-handoff"), fields = el("div", "reference-body");
  handoff.append(el("summary", null, "인계·작업 계획 덧붙이기"));
  const handoffFields = [["목표", "reference-goal"], ["현재 상황", "reference-current"], ["다음 할 일", "reference-next"], ["완료 기준", "reference-criteria"]].map(([label, id]) => {
    const wrapper = el("label", "delegation-field"), field = el("textarea");
    field.id = id; field.rows = 2; field.maxLength = 2000; wrapper.append(el("span", null, label), field); fields.append(wrapper); return [label, field];
  });
  fields.append(el("p", "work-context-scope", "받을 대화에서 열어 작성하세요. 업무를 나누어 적고 이 대화에 수동으로 전달할 수 있습니다. 새 대화에서 사용하면 원본 복제가 아닌 발췌 인계입니다."));
  handoff.append(fields);
  const prepared = () => {
    const extra = handoffFields.map(([label, field]) => [label, String(field.value || "").trim()]).filter(([, value]) => value);
    return [selectedText, extra.length ? `[인계]\n${extra.map(([label, value]) => `${label}: ${value}`).join("\n")}\n[/인계]` : ""].filter(Boolean).join("\n\n");
  };
  const add = button("초안에 넣기", "primary", () => {
    if (!valid() || !selectedText || !selectedCurrent()) { note.textContent = "대화 또는 초안이 바뀌었습니다. 다시 열어 확인해 주세요."; return; }
    const before = input.value.slice(0, input.selectionStart ?? input.value.length);
    const after = input.value.slice(input.selectionEnd ?? input.value.length);
    const text = `${before && !before.endsWith("\n") ? "\n\n" : ""}${prepared()}${after && !after.startsWith("\n") ? "\n\n" : ""}`;
    if (new TextEncoder().encode(before + text + after).length > 32768) { note.textContent = "초안과 참조를 합쳐 32KiB를 넘을 수 없습니다."; return; }
    closeSheet(dialog.id);
    insertChatText(entry, input, text, { warm: false });
    input.focus?.({ preventScroll: true });
  });
  add.id = "reference-add"; add.disabled = true;
  let selectedText = "", readRun = 0, selectedCurrent = () => false, step = 1, sourceNote = "";
  const setStep = (next) => {
    step = next;
    back.hidden = next === 1;
    search.hidden = list.hidden = next !== 1;
    choices.hidden = next !== 2;
    preview.hidden = handoff.hidden = add.hidden = next !== 3;
    note.textContent = next === 1 ? "1/3 · 가져올 대화를 선택하세요." : next === 2
      ? (sourceNote || "2/3 · 가져올 내용을 선택하세요.")
      : "3/3 · 입력창에 넣을 내용입니다. 보낼 때까지 수정할 수 있습니다.";
  };
  for (const [, field] of handoffFields) field.addEventListener("input", () => { preview.textContent = prepared(); });
  const listSessions = () => {
    const query = String(search.value || "").trim().toLocaleLowerCase();
    const sessions = allSessions().filter((row) => ["codex", "claude"].includes(row.agent) &&
      !botRequestForNative(sourceOf(row)) && [row.title, row.hostLabel, row.host, row.project, row.agent, sessionAccountLabel(row)]
        .some((value) => String(value || "").toLocaleLowerCase().includes(query)))
      .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)).slice(0, 50);
    list.replaceChildren(...sessions.map((target) => {
      const option = button("", "reference-session", () => readTarget(target));
      option.append(el("strong", null, target.title || "제목 없는 대화"),
        el("small", null, [target.hostLabel || target.host, AGENTS[target.agent] || target.agent, sessionAccountLabel(target)].filter(Boolean).join(" · ")));
      return option;
    }));
    if (!sessions.length) list.append(el("p", "work-context-scope", "조건에 맞는 대화가 없습니다."));
  };
  const readTarget = async (target) => {
    if (!valid()) return;
    const targetIdentity = conversationIdentity(target), run = ++readRun;
    const targetCurrent = () => valid() && run === readRun && allSessions().filter((row) => conversationIdentity(row) === targetIdentity).length === 1;
    selectedText = ""; add.disabled = true; preview.textContent = ""; choices.replaceChildren();
    sourceNote = ""; setStep(2);
    note.textContent = "선택한 대화를 읽는 중…";
    note.focus?.({ preventScroll: true });
    try {
      const cached = state.chats.get(chatKey(sourceOf(target)))?.conversation;
      let data;
      if (networkOffline()) {
        if (!cached || cached.authEpoch !== epoch || cached.identity !== targetIdentity) throw new Error("오프라인에서 저장된 대화를 찾지 못했습니다.");
        data = { ...cached, stale: true };
      } else {
        const source = sourceOf(target);
        const params = new URLSearchParams({ ...source, id: target.agent === "claude" ? target.sessionId || target.id : target.id });
        data = await api(`/api/read?${params}`, { authEpoch: epoch });
      }
      if (!targetCurrent()) return;
      if (data.error || !Array.isArray(data.messages)) throw new Error(data.error || "대화를 읽지 못했습니다.");
      const scope = { olderOmitted: data.olderOmitted === true, stale: !!data.stale || !!target.stale || networkOffline() };
      const options = context.referenceChoices(data.messages, scope);
      sourceNote = `2/3 · ${target.title || "제목 없는 대화"} · 가져올 내용을 선택하세요.${scope.stale ? " 최신 내용 미확인." : ""}${scope.olderOmitted ? " 이전 대화 일부 제외." : ""}`;
      note.textContent = sourceNote;
      if (!options.length) { choices.append(el("p", "work-context-scope", "참조할 대화 내용이 없습니다.")); return; }
      for (const option of options) {
        const row = button("", "reference-choice", () => {
          if (!targetCurrent()) return;
          selectedText = context.referenceText({ title: target.title, host: target.hostLabel || target.host,
            agent: AGENTS[target.agent] || target.agent, account: sessionAccountLabel(target) }, option, scope);
          selectedCurrent = targetCurrent;
          preview.textContent = prepared(); add.disabled = !selectedText; setStep(3); note.focus?.({ preventScroll: true });
        });
        row.append(el("strong", null, option.label), el("span", null, Array.from(option.text).slice(0, 100).join("")));
        choices.append(row);
      }
    } catch (error) {
      if (targetCurrent()) note.textContent = error.message || "대화를 읽지 못했습니다.";
    }
  };
  search.addEventListener("input", () => {
    readRun++; selectedText = ""; add.disabled = true; preview.textContent = ""; choices.replaceChildren();
    note.textContent = "1/3 · 가져올 대화를 선택하세요.";
    listSessions();
  });
  body.append(note, search, list, choices, preview, handoff, add); dialog.append(top, body);
  setStep(1); listSessions(); sheet(dialog.id).open();
  if (!mobileDevice()) search.focus?.({ preventScroll: true });
}
function openDelegation(s, entry) {
  const identity = conversationIdentity(s), epoch = state.authEpoch;
  const ready = () => currentChat(entry) && conversationIdentity(selectedSession()) === identity &&
    state.authenticated && epoch === state.authEpoch && !networkOffline() && chatCanSend(entry) &&
    !entry.pending && !entry.sending && !entry.uploads && !entry.composing && !entry.commandBusy;
  if (!ready() || !window.SessionholicDelegation) return;
  let dialog = $("delegation-dialog");
  if (!dialog) {
    dialog = el("dialog", "plan-dialog delegation-dialog"); dialog.id = "delegation-dialog";
    dialog.setAttribute("aria-labelledby", "delegation-title"); document.body.append(dialog);
  }
  dialog.id = "delegation-dialog";
  dialog.replaceChildren();
  const top = el("div", "dialog-top"), title = el("h2", null, "작업 맡기기"); title.id = "delegation-title";
  top.append(title, button("닫기", "text-button", () => closeSheet(dialog.id, "chat-delegate")));
  const body = el("div", "delegation-body"), kind = el("select"), task = el("textarea"), completion = el("textarea");
  kind.id = "delegation-kind"; task.id = "delegation-task"; completion.id = "delegation-completion";
  task.rows = 3; task.maxLength = 4000; completion.rows = 2; completion.maxLength = 1000;
  for (const [value, label] of Object.entries(window.SessionholicDelegation.KINDS)) {
    const option = el("option", null, label); option.value = value; kind.append(option);
  }
  kind.value = "review";
  completion.value = "결과·근거·실행한 검증과 미확인 사항을 이 대화에 돌려주기";
  const field = (label, node) => { const wrapper = el("label", "delegation-field"); wrapper.append(el("span", null, label), node); body.append(wrapper); };
  body.append(el("p", null, `받는 작업 · ${s.title || "현재 대화"} · ${s.hostLabel || s.host} · ${sessionAccountLabel(s)}`));
  field("종류", kind); field("맡길 일", task); field("완료 기준", completion);
  const include = el("input"), edits = el("input"); include.type = edits.type = "checkbox";
  include.id = "delegation-materials"; edits.id = "delegation-edits";
  const saved = entry.conversation?.identity === identity && entry.conversation.authEpoch === epoch ? entry.conversation.messages : [];
  const projection = window.SessionholicContext?.project(saved);
  const material = [projection?.lastRequest?.text, projection?.lastResult?.text].filter(Boolean).join("\n\n");
  include.disabled = !material;
  field("불러온 최근 요청·답변 발췌도 전달", include); field("이 요청 범위의 원본 수정도 요청", edits);
  body.append(el("p", "work-context-scope", "기존 초안·첨부는 보내지 않습니다. 수정 여부는 에이전트에 전달할 요청이며 CLI의 권한 설정은 그대로입니다."));
  const preview = el("pre", "delegation-preview"), notice = el("p", "work-context-scope"); preview.id = "delegation-preview";
  notice.setAttribute("role", "status");
  let used = false;
  const build = () => window.SessionholicDelegation.buildRequest({ kind: kind.value, task: task.value,
    completion: completion.value, materials: include.checked ? material : "", allowEdits: edits.checked });
  const submit = button("위임 요청 보내기", "primary", async () => {
    if (used || !ready()) { notice.textContent = "대상이나 전송 상태가 바뀌었습니다. 현재 대화에서 다시 열어 주세요."; return; }
    let text;
    try { text = build(); } catch (err) { notice.textContent = err.message; return; }
    used = true; submit.disabled = true; closeSheet(dialog.id);
    return sendChat(entry, { text, attachments: [], preserveDraft: true });
  });
  submit.id = "delegation-send";
  const update = () => {
    try { preview.textContent = build(); notice.textContent = "현재 대화에 이 요청을 보냅니다. 실제 하위 작업 지원 여부와 결과는 이 대화에서 확인하세요."; submit.disabled = used || !ready(); }
    catch (err) { preview.textContent = "맡길 일을 적으면 전송할 내용을 확인할 수 있습니다."; notice.textContent = err.message; submit.disabled = true; }
  };
  for (const node of [kind, task, completion, include, edits]) { node.addEventListener("input", update); node.addEventListener("change", update); }
  body.append(el("strong", null, "전송할 내용"), preview, notice, submit); dialog.append(top, body);
  update(); sheet(dialog.id).open(); task.focus?.({ preventScroll: true });
}
async function sendChat(entry, message = null) {
  flushChatDraft();
  if (!message && state.dictation?.nano && dictationListening($("chat-input"))) return;
  if (networkOffline()) { updateChatComposer(entry); return; }
  // What a finished dictation said gives way to what the send says.
  if (!message && !dictationListening($("chat-input"))) entry.dictationNotice = "";
  const text = message ? String(message.text || "") : entry.text;
  const attachments = (message ? message.attachments || [] : entry.attachments).slice();
  if (!message && currentChat(entry) && /^\/[a-z]+(?:\s|$)/.test(text.trim())) {
    return runSlashCommand(entry, text.trim(), attachments);
  }
  if (!currentChat(entry) || !chatCanSend(entry) || entry.composing || entry.sending || chatPendingBlocks(entry, text, attachments) || entry.uploads || (!message && entry.uploadQueue?.length) ||
      (!text.trim() && !attachments.length)) return;
  if (new TextEncoder().encode(text).length > 32768 || attachments.length > MAX_ATTACHMENTS) {
    entry.error = entry.inputError = `메시지는 32KiB, 첨부는 ${MAX_ATTACHMENTS}개까지 보낼 수 있습니다. 초안은 유지됩니다.`;
    updateChatComposer(entry);
    return;
  }
  // The draft is what is sent: words still being heard never land after it.
  closeQuickReplies();
  if (!message) stopDictation({ abort: true, park: true, field: $("chat-input") });
  // Keep the exact source and idempotency key even if selection changes during transport.
  const authEpoch = state.authEpoch;
  const pending = { requestId: requestId(), revision: entry.revision, source: entry.source,
    ...(message && (message.preserveDraft === true || entry.text !== text || entry.attachments.length !== attachments.length ||
      !entry.attachments.every((file, index) => file.id === attachments[index]?.id)) ? { preserveDraft: true } : {}),
    text, attachments: attachments.map((item) => item.id),
    attachmentDetails: attachmentMetadata(attachments) };
  if (entry.pending) {
    let previous = entry.outbox.find((item) => item.requestId === entry.pending.requestId);
    if (!previous) {
      previous = { requestId: entry.pending.requestId, text: entry.pending.text,
        attachments: entry.pending.attachmentDetails || [], state: "uncertain", status: "unknown", at: Date.now() };
      entry.outbox.push(previous);
    }
    previous.pending = { ...entry.pending, preserveDraft: true };
  }
  entry.pending = pending;
  entry.error = "";
  entry.notice = "";
  // The bubble shows at once and becomes the transcript message when recorded.
  entry.outbox = (entry.outbox || []).filter((item) => item.state !== "failed");
  entry.outbox.push({ requestId: pending.requestId, text: pending.text, attachments: pending.attachmentDetails,
    attachmentObjects: attachments, state: "sending", status: "", reason: "", at: Date.now(),
    ...outboxOrigin(entry.conversation?.messages) });
  return dispatchChat(entry, pending, authEpoch);
}
function recoverChatSend(entry, item) {
  const pending = entry.pending?.requestId === item.requestId ? entry.pending : item.pending;
  if (!pending || item.state !== "uncertain" || pending.source?.agent !== "codex" ||
      networkOffline() || !currentChat(entry) || !chatCanSend(entry) || entry.sending ||
      chatKey(pending.source) !== chatKey(entry.source) || pending.source?.sessionId !== entry.source?.sessionId) return;
  item.state = "sending";
  return dispatchChat(entry, pending, state.authEpoch, true);
}
async function dispatchChat(entry, pending, authEpoch, recovering = false) {
  entry.stateEpoch++;
  entry.sending = true;
  entry.connecting = !chatSupported(entry) && chatCanConnect(entry);
  persistChatDraft(entry);
  updateChatComposer(entry);
  refreshConversationView(entry, true);
  // Whether the message may be in the transcript now (내 질문 is read again a while after).
  let sent = false, dispatched = false;
  try {
    if (entry.connecting) {
      const connection = await api("/api/chat/connect", { method: "POST", body: {
        source: pending.source, requestId: pending.requestId,
      }, authEpoch });
      assertAuthEpoch(authEpoch);
      if (!state.authenticated || state.chats.get(chatKey(entry.source)) !== entry || connection.connected !== true ||
          connection.source && pending.source.agent === "claude" && chatKey(connection.source) !== chatKey(entry.source))
        throw new Error("대화 연결을 확인하지 못했습니다.");
      if (networkOffline()) throw new Error("기기 연결이 끊겼습니다.");
      entry.connecting = false;
      if (connection.terminalId) refreshTerminals();
      updateChatComposer(entry);
      refreshConversationView(entry);
    }
    dispatched = true;
    const result = await api("/api/chat/send", { method: "POST", body: {
      source: pending.source, requestId: pending.requestId, text: pending.text, attachments: pending.attachments,
      ...(recovering ? { recoverReceipt: true } : {}),
    }, authEpoch });
    if (!state.authenticated || state.chats.get(chatKey(entry.source)) !== entry) return;
    if (!result?.status) throw new Error("메시지 전송 결과가 비어 있습니다.");
    if (result.receipt?.requestId && result.receipt.requestId !== pending.requestId)
      throw new Error("요청 확인 번호가 일치하지 않습니다.");
    const status = recovering && result.status === "failed" && result.receipt?.confirmed !== true ? "unknown" : result.status;
    applyChatReceipt(entry, { ...result.receipt, requestId: pending.requestId, status: status || "unknown" });
    sent = result.status !== "failed";
    if (["accepted", "queued", "completed"].includes(result.status) &&
        (result.receipt?.responseObserved == null || result.receipt.readbackConfirmed === true)) haptic("success");
    // A Claude send may have attached the session's board terminal: its marks show it now.
    if (pending.source?.agent === "claude" && result.receipt?.terminalId) refreshTerminals();
  } catch (err) {
    if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
      haptic("error");
      const submitBlocked = err.code === "claude_submit_not_started";
      if (!submitBlocked && !recovering && (!dispatched || err.dispatchState === "not_started")) {
        applyChatReceipt(entry, { requestId: pending.requestId, status: "failed", confirmed: false,
          dispatchState: "not_started", reason: err.message });
        entry.error = `${err.message} 메시지는 전송되지 않았습니다. 초안과 첨부는 유지됩니다.`;
        // The terminal closed since the last read: offer the button at once
        // (the read that follows says the same).
        if (err.code === "terminal_required" && entry.data)
          entry.data = { ...entry.data, capability: { ...(entry.data.capability || {}), supported: false, action: "open_terminal" } };
        if (err.code === "csrf_expired") {
          try {
            // Refresh credentials once; keep the current editor mounted and
            // require a new explicit send rather than replaying this request.
            await refreshCsrf(authEpoch);
            assertAuthEpoch(authEpoch);
            entry.receipt.reason = "접속 설정을 갱신했습니다. 내용을 확인한 뒤 보내기를 다시 눌러 주세요.";
            entry.error = "";
          } catch (refreshError) {
            if (authEpoch === state.authEpoch && !refreshError.unauthorized && !refreshError.staleAuth) {
              entry.receipt.reason = "접속 설정을 갱신하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.";
              entry.error = chatReceiptCopy(entry.receipt);
            }
          }
        }
      } else {
        // HTTP status alone cannot establish whether the native runtime started.
        sent = true;
        const receipt = { requestId: pending.requestId, status: "unknown", attachments: pending.attachmentDetails,
          ...(submitBlocked ? { submitBlocked: true, reason: err.message } : {}) };
        // A status read may already have settled this same send before its
        // HTTP response was lost. Keep that evidence and the next draft.
        if (unconfirmedChatRequests(entry).some((request) => request.requestId === pending.requestId)) {
          applyChatReceipt(entry, receipt);
          entry.error = chatReceiptCopy(receipt);
        }
      }
    }
  } finally {
    entry.stateEpoch++;
    entry.sending = false;
    entry.connecting = false;
    if (entry.receipt?.requestId === pending.requestId) markOutbox(entry, pending.requestId, entry.receipt);
    else if (entry.pending?.requestId === pending.requestId || entry.outbox?.some((item) =>
      item.pending?.requestId === pending.requestId && item.state === "sending"))
      markOutbox(entry, pending.requestId, { status: "unknown" });
    updateChatComposer(entry);
    refreshConversationView(entry);
    // The result (sent, refused or unknown) is read in the composer's status.
    if (currentChat(entry)) revealChrome();
    const s = selectedSession();
    if (currentChat(entry) && s) { state.chatPollCount = 0; loadChatState(s, true); }
    if (sent) queueQuestionsRefresh(entry);
  }
}
// --- Sent-from-here bubbles (outbox) ------------------------------------------
// Memory only, per conversation. "sending" until the server answers; then
// "sent" (accepted or queued), "uncertain" (no answer: that message cannot be
// duplicated) or "failed" (never started: the draft or retry bubble retains it).
const OUTBOX_LABELS = { connecting: "연결 중…", sending: "전송 중…", uncertain: "전송 확인 중", sent: "서버 접수 · 대화 반영 대기", recorded: "대화 반영 확인",
  terminal: "터미널 입력 · 대화 수신 미확인", queued: "대기 중 · Claude 입력 대기열", failed: "보내지 못함" };
const OUTBOX_SETTLED_MS = 3 * 60 * 1000;
const OUTBOX_MAX_MS = 15 * 60 * 1000;
// A transcript may record a message a little before the browser's clock says
// it was sent (clocks of the phone and the agent host differ slightly).
const OUTBOX_CLOCK_SLACK_MS = 30 * 1000;
// A read shows the newest CONVERSATION_MESSAGES questions and answers with every row after
// the oldest of them (tool records, notes), 400 rows at most (collector.recent_window).
const CONVERSATION_MESSAGES = 80;
// Settled messages remembered per conversation: a read shows no more user messages than this.
const OUTBOX_CLAIM_LIMIT = CONVERSATION_MESSAGES;
const OUTBOX_ATTACHMENT_LINE = /^첨부 파일:/;
const OUTBOX_ATTACHMENT_ONLY = new Set(["[이미지 첨부]", "[파일 첨부]"]);
// Claude Code records a pasted image path as "[Image #1]" in the prompt (before,
// after or instead of the words) and may show a long paste as
// "[Pasted text #1 +12 lines]"; the board's own words never contain them.
const CLAUDE_INPUT_TOKEN = /\[(?:Image|Pasted text|Pasted image) #\d+(?: \+\d+ lines?)?\]/g;
const CLAUDE_IMAGE_TOKEN = /[ \t]*\[(?:Image|Pasted image) #\d+\][ \t]*/g;
// A sent bubble waits this long for its own message before an answer recorded
// after it settles it while the agent still works (a message sent mid-turn is
// recorded when the agent takes it, after the rest of the answer in progress).
const OUTBOX_REPLY_GRACE_MS = 60 * 1000;
function outboxText(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}
// A transcript user message as a bubble compares it: the body without Claude
// Code's input tokens and the "첨부 파일: …" lines the server appends for
// attachments, and the possible attachment counts (native attachments and
// those lines, which a transcript may record once or twice for the same file).
function outboxShape(message) {
  const lines = String(message?.text || "").replace(CLAUDE_INPUT_TOKEN, " ").split("\n");
  let marked = 0;
  while (lines.length) {
    const last = lines[lines.length - 1].trim();
    if (last && !OUTBOX_ATTACHMENT_LINE.test(last)) break;
    lines.pop();
    if (last) marked++;
  }
  const native = attachmentMetadata(message?.attachments).length;
  const truncated = message?.truncated === true;
  let body = outboxText(lines.join("\n"));
  if (truncated) body = body.replace(/\s*…$/, "");
  if ((native || marked) && OUTBOX_ATTACHMENT_ONLY.has(body)) body = "";
  return { body, counts: new Set([native + marked, Math.max(native, marked)]), truncated };
}
// A transcript row's stable identifier: Codex rows from /api/chat/state name
// their item; /api/read and Claude rows carry none.
function outboxRowId(message) {
  return typeof message?.itemId === "string" && message.itemId ? message.itemId : null;
}
// A message as every read path shows it (role, text and time), whatever
// attachment details or identifiers that path adds.
function outboxPrint(message) {
  return JSON.stringify([message?.role || "", message?.text || "", message?.ts ?? null]);
}
// What a bubble keeps of the conversation it was sent into, so a message that
// was already there never counts as the one it sent: the user rows' item ids
// when that read named them, and the message count with the last message.
function outboxOrigin(messages) {
  const list = Array.isArray(messages) ? messages : [];
  const named = list.some((message) => outboxRowId(message));
  return { base: list.length, anchor: list.length ? outboxPrint(list[list.length - 1]) : null,
    known: named ? list.filter((message) => message?.role === "user").map(outboxRowId).filter(Boolean) : null };
}
// Where the messages sent after this bubble start: just after the last message
// it saw (found again even when the server's window moved), else its count.
function outboxCut(item, messages) {
  const base = Math.max(0, Number(item.base) || 0);
  if (!base || !item.anchor) return base;
  if (base <= messages.length && outboxPrint(messages[base - 1]) === item.anchor) return base;
  for (let index = messages.length - 1; index >= 0; index--)
    if (outboxPrint(messages[index]) === item.anchor) return index + 1;
  return base;
}
// Whether a transcript user message (row: { message, index, shape, id, taken })
// is the one this bubble sent (view: { codex, cut, known, loose } of this
// read). A message already there at the send never is. Codex names it by
// request id, and nothing else settles a Codex bubble; otherwise it is a
// message after those the bubble saw, with the same body and attachment
// count, and not recorded before the send (the clock slack only narrows it
// further). A loose view (the Claude safety net) skips the body comparison.
function outboxMatches(item, row, view = {}) {
  const known = view.known || null;
  if (row.id && known?.has(row.id)) return false;
  const clientId = row.message?.clientId;
  if (typeof clientId === "string" && clientId) return clientId === item.requestId;
  if (view.codex || row.taken) return false;
  if (!(row.id && known) && row.index < (view.cut ?? (Number(item.base) || 0))) return false;
  if (!outboxAfterSend(item, row.message)) return false;
  if (view.loose) return true;
  const body = outboxText(item.text);
  // A cut long message keeps only its beginning (and loses the attachment lines).
  if (row.shape.truncated) return !!row.shape.body && body.startsWith(row.shape.body);
  return row.shape.body === body && row.shape.counts.has(item.attachments?.length || 0);
}
// Not recorded before the send (a message without a time may be after it).
function outboxAfterSend(item, message) {
  const ts = Number(message?.ts);
  return !(Number.isFinite(ts) && ts > 0 && ts * 1000 < item.at - OUTBOX_CLOCK_SLACK_MS);
}
// A bubble the server took (accepted, or a later turn status): not one still
// sending, unconfirmed, refused, or queued behind the running turn.
function outboxDelivered(item) {
  return item.state === "sent" && item.status !== "queued";
}
// A bubble whose message the agent has yet to show: it keeps "작업 중" after
// it. A refused one, or one whose request already ended, does not.
function outboxAwaitsAgent(item) {
  return item.state !== "failed" && !item.settledAt;
}
// The same on /api/chat/state and /api/read: attachment details differ between
// them (state names the board's files), the time and text do not.
function outboxClaimKey(row) {
  return JSON.stringify([row.message?.ts ?? null, row.message?.text || ""]);
}
function outboxState(receipt) {
  if (!receipt) return "uncertain";
  if (receipt.dispatchState === "not_started") return "failed";
  if (receipt.status === "failed") return receipt.confirmed === true ? "sent" : "failed";
  if (["accepted", "queued", "completed", "interrupted"].includes(receipt.status)) return "sent";
  return "uncertain";
}
function markOutbox(entry, requestId, receipt) {
  const item = entry.outbox?.find((value) => value.requestId === requestId);
  if (!item) return;
  if (item.nativeReadback && (item.recorded || item.status === "queued") && receipt?.status === "unknown") return;
  item.state = outboxState(receipt);
  item.status = receipt?.status || "unknown";
  item.nativeReadback ||= typeof receipt?.responseObserved === "boolean";
  item.terminalAcknowledged ||= receipt?.acknowledged === true;
  item.reason = item.state === "failed" ? String(receipt?.reason || "") : "";
  if (item.state === "failed" || ["completed", "interrupted"].includes(receipt?.status)) item.settledAt ||= Date.now();
  // The server found the message in the conversation it read. Found only in Claude's input
  // queue (status "queued", deliveryVerified) it is delivered but not shown yet: the bubble
  // stays ("대기 중") until the conversation shows it.
  if (item.state !== "failed" && receipt?.readbackConfirmed === true) item.recorded = true;
}
// Drops bubbles whose message reached the transcript, settled ones the
// transcript never showed, and anything older than OUTBOX_MAX_MS. Each
// transcript message settles at most one bubble, in the order they were
// sent, and stays claimed on later renders (from either read path) so it
// never settles another. Every bubble is first matched by its own text; a
// delivered Claude bubble left over then takes the next new user message
// (Claude Code may record the words differently), or goes once the agent
// answered after it (`working`: the conversation's agent still works).
// Returns whether a bubble went.
function settleOutbox(entry, messages, { working = false, claimed = null } = {}) {
  if (!entry) return false;
  const now = Date.now();
  entry.outboxClaims = (entry.outboxClaims || []).filter((claim) => now - claim.at < OUTBOX_MAX_MS);
  if (!entry.outbox?.length) return false;
  const list = Array.isArray(messages) ? messages : [];
  const rows = [];
  list.forEach((message, index) => {
    if (message?.role === "user") rows.push({ message, index, shape: outboxShape(message), id: outboxRowId(message), taken: false });
  });
  for (const claim of entry.outboxClaims) {
    const row = rows.find((value) => !value.taken && (claim.id && value.id ? claim.id === value.id
      : outboxClaimKey(value) === claim.key && (value.message.ts != null || value.index >= claim.base)));
    if (row) row.taken = true;
  }
  const codex = entry.source?.agent === "codex";
  const settled = new Set();
  const views = new Map();
  const claim = (item, row, view) => {
    row.taken = true;
    settled.add(item);
    claimed?.add(row.message);
    entry.outboxClaims.push({ id: row.id, key: outboxClaimKey(row), base: view.cut, at: now });
  };
  for (const item of entry.outbox) {
    if (item.state === "failed") continue;
    const view = { codex, cut: outboxCut(item, list), known: Array.isArray(item.known) ? new Set(item.known) : null };
    views.set(item, view);
    if (item.nativeReadback || !codex && capsHost(entry.source?.host)?.platform === "windows") {
      if (item.recorded) settled.add(item);
      continue;
    }
    const row = rows.find((value) => outboxMatches(item, value, view));
    if (row) {
      // Exact native client identity proves delivery even if its HTTP receipt
      // was lost. Text equality or the arrival of an answer never does.
      if (row.message.clientId === item.requestId &&
          (entry.pending?.requestId === item.requestId || item.pending)) {
        const status = ["completed", "interrupted", "failed"].includes(row.message.turnStatus) ? row.message.turnStatus : "accepted";
        applyChatReceipt(entry, { requestId: item.requestId, status, confirmed: true,
          readbackConfirmed: true, turnId: row.message.turnId });
      }
      claim(item, row, view);
    }
  }
  for (const item of entry.outbox) {
    if (settled.has(item) || item.state === "failed") continue;
    if (item.nativeReadback || !codex && capsHost(entry.source?.host)?.platform === "windows") continue;
    const view = { ...views.get(item), loose: true };
    if (!codex && outboxDelivered(item)) {
      const row = rows.find((value) => outboxMatches(item, value, view));
      if (row) { claim(item, row, view); continue; }
    }
    // The server read the conversation and found the message there.
    if (item.recorded) { settled.add(item); continue; }
    if (!codex && outboxDelivered(item)) {
      // An answer recorded after the send itself (no clock slack: an answer the
      // bubble's view of the conversation had not caught yet is no reply).
      const answered = list.slice(view.cut).some((message) => {
        const ts = Number(message?.ts);
        return message?.role === "assistant" && !(Number.isFinite(ts) && ts > 0 && (ts + 1) * 1000 <= item.at);
      });
      if (answered && (!working || now - item.at > OUTBOX_REPLY_GRACE_MS)) settled.add(item);
    }
  }
  if (entry.outboxClaims.length > OUTBOX_CLAIM_LIMIT)
    entry.outboxClaims.splice(0, entry.outboxClaims.length - OUTBOX_CLAIM_LIMIT);
  const before = entry.outbox.length;
  entry.outbox = entry.outbox.filter((item) => {
    const keep = item.pending || entry.pending?.requestId === item.requestId || !settled.has(item) &&
      !(item.state !== "failed" && item.settledAt && now - item.settledAt > OUTBOX_SETTLED_MS) &&
      now - item.at < OUTBOX_MAX_MS;
    // The composer's "접수했습니다" note was about this message; the conversation
    // now says the rest.
    if (!keep && item.state !== "failed" && entry.receipt?.requestId === item.requestId)
      entry.settledRequestId = item.requestId;
    return keep;
  });
  return entry.outbox.length !== before;
}
// Resends exactly what the failed bubble showed. Another draft in the editor
// stays there, unsent; an empty editor gets the message back so a second
// refusal still leaves it to edit.
function retryOutbox(entry, item) {
  if (!currentChat(entry) || entry.sending || entry.pending || entry.uploads || entry.composing) return;
  const message = { text: String(item.text || ""), attachments: (item.attachmentObjects || []).slice() };
  if (!message.text.trim() && !message.attachments.length) {
    entry.outbox = (entry.outbox || []).filter((value) => value !== item);
    refreshConversationView(entry);
    return;
  }
  if (!entry.text.trim() && !entry.attachments.length) {
    entry.text = message.text;
    entry.attachments = message.attachments.slice();
    entry.revision++;
    const input = $("chat-input");
    if (input && $("chat-composer")?.dataset.source === chatKey(entry.source)) input.value = entry.text;
  }
  // sendChat replaces the failed bubble once the resend starts.
  sendChat(entry, message);
}
// 전달을 확인하지 못했거나(uncertain) 보내지 못한(failed) 말풍선을 이 기기에서 지운다. 보낸 요청을 취소하지는
// 못한다: 이미 도착했다면 대화에 그대로 나타난다. 지운 요청 번호는 더 확인하지 않고, 보내는 중인 것은 지우지 않는다.
function discardOutbox(entry, item) {
  if (!entry?.outbox?.includes(item) || !["uncertain", "failed"].includes(item.state)) return false;
  if (entry.sending && entry.pending?.requestId === item.requestId) return false;
  entry.outbox = entry.outbox.filter((value) => value !== item);
  if (entry.pending?.requestId === item.requestId) {
    // 그 말은 입력창에 가려진 채 남아 있다(draftIsPending): 말풍선과 함께 지워야 초안으로 되살아나지 않는다.
    if (!entry.composing && !entry.pending.preserveDraft && entry.revision === entry.pending.revision && draftIsPending(entry)) {
      entry.text = "";
      entry.attachments = [];
      entry.revision++;
      if (currentChat(entry)) { $("chat-input").value = ""; resizeChatInput(entry); }
    }
    entry.pending = null;
  }
  if (entry.receipt?.requestId === item.requestId) entry.receipt = null;
  if (entry.error !== entry.inputError) entry.error = "";
  persistChatDraft(entry);
  toast(item.state === "failed" ? "보내지 못한 메시지를 지웠습니다." : "화면에서 지웠습니다. 이미 전달된 메시지는 대화에 남습니다.");
  if (currentChat(entry)) { updateChatComposer(entry); refreshConversationView(entry); }
  return true;
}
function outboxDiscardButton(entry, item) {
  const discard = button("지우기", "msg-retry msg-recovery msg-discard", () => discardOutbox(entry, item));
  discard.setAttribute("aria-label", item.state === "failed" ? "보내지 못한 메시지 지우기" : "전송 확인 중인 메시지를 화면에서 지우기");
  return discard;
}
function outboxRows(list, entry) {
  list.outboxNodes ||= new Map();
  const rows = [];
  const keep = new Set();
  for (const item of entry.outbox || []) {
    keep.add(item.requestId);
    let row = list.outboxNodes.get(item.requestId);
    if (!row) {
      row = el("article", "msg user is-outbox");
      const bubble = el("div", "bubble");
      if (item.text) bubble.append(el("span", "msg-body", item.text));
      if (item.attachments?.length)
        bubble.append(attachmentGroup(item.attachments, `첨부 ${item.attachments.length}개`, { showCaption: false }));
      const status = el("p", "msg-delivery");
      status.setAttribute("role", "status");
      // 입력창에 포커스가 있을 때 이 줄의 버튼을 누르면 포커스가 빠지며 접혀 있던 위쪽 막대가 펴지고(setTyping),
      // 목록이 밀려 누름이 버튼을 벗어난다. 포커스를 그대로 두면 첫 누름에 동작한다.
      status.addEventListener("mousedown", (event) => { if (event.target?.closest?.("button")) event.preventDefault(); });
      row.append(bubble, status);
      row.deliveryStatus = status;
      list.outboxNodes.set(item.requestId, row);
    }
    const name = entry.connecting && entry.pending?.requestId === item.requestId ? "connecting"
      : item.state === "sent" && item.status === "queued" ? "queued"
      : item.state === "sent" && item.recorded ? "recorded"
      : item.state === "uncertain" && item.terminalAcknowledged ? "terminal" : item.state;
    const className = `msg user is-outbox is-${item.state}`;
    if (row.className !== className) row.className = className;
    const revision = `${name}|${item.reason}`;
    if (row.deliveryRevision !== revision) {
      row.deliveryRevision = revision;
      // The reason stays in the composer's status line above the kept draft.
      row.deliveryStatus.title = item.state === "failed" ? item.reason : "";
      if (item.state === "failed") {
        const retry = button("다시 보내기", "msg-retry", () => retryOutbox(entry, item));
        retry.setAttribute("aria-label", "보내지 못한 메시지 다시 보내기");
        row.deliveryStatus.replaceChildren(el("span", "msg-delivery-text", OUTBOX_LABELS.failed + (item.reason ? ` · ${item.reason}` : "")), retry,
          outboxDiscardButton(entry, item));
      } else {
        row.deliveryStatus.replaceChildren(el("span", "msg-delivery-text", OUTBOX_LABELS[name] || OUTBOX_LABELS.uncertain));
        if (name === "uncertain") {
          row.deliveryStatus.append(button("상태 확인", "msg-retry msg-recovery", () => {
            const s = selectedSession();
            if (s && currentChat(entry, s)) {
              state.chatPollCount = 0;
              return loadChatState(s, true);
            }
          }));
          if (entry.source?.agent === "codex") {
            const recover = button("전송 복구", "msg-retry msg-recovery", () => recoverChatSend(entry, item));
            recover.title = "기존 요청 번호로 확인하고, 아직 도착하지 않았으면 한 번 보냅니다.";
            row.deliveryStatus.append(recover);
          }
          if (item.text) row.deliveryStatus.append(button("복사", "msg-retry msg-recovery", () => copyText(item.text, "메시지를 복사했습니다.")));
          row.deliveryStatus.append(outboxDiscardButton(entry, item));
        } else if (name === "terminal") row.deliveryStatus.append(outboxDiscardButton(entry, item));
      }
    }
    rows.push(row);
  }
  for (const key of [...list.outboxNodes.keys()]) if (!keep.has(key)) list.outboxNodes.delete(key);
  return rows;
}
// "··· 작업 중 · 12분 34초" at the end of a conversation that waits on its
// working agent (renderMessages decides), counted from an exact workingSince
// (epoch seconds); without one (Claude) it says "··· 작업 중" alone.
function workingRow(list) {
  if (list.workingRow) return list.workingRow;
  const row = el("article", "msg assistant msg-working");
  row.setAttribute("role", "status");
  const bubble = el("div", "bubble working-bubble");
  const dots = el("span", "working-dots");
  dots.setAttribute("aria-hidden", "true");
  dots.append(el("i"), el("i"), el("i"));
  // The ticking time is not announced every second; the status is.
  row.workingTime = el("span", "working-time");
  row.workingTime.setAttribute("aria-live", "off");
  const label = el("span", "working-label", "작업 중");
  label.append(row.workingTime);
  bubble.append(dots, label);
  row.append(bubble);
  list.workingRow = row;
  return row;
}
// Under an hour minutes and seconds ("12분 34초"), then hours and minutes.
function formatElapsed(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  if (total < 60) return `${total}초`;
  if (total < 3600) return `${Math.floor(total / 60)}분 ${total % 60}초`;
  const minutes = Math.floor((total % 3600) / 60);
  return `${Math.floor(total / 3600)}시간${minutes ? ` ${minutes}분` : ""}`;
}
function workingElapsedText(since, now = Date.now()) {
  return Number.isFinite(since) && since > 0 ? ` · ${formatElapsed(now / 1000 - since)}` : "";
}
function stopWorkingClock() {
  clearTimeout(state.workingTimer);
  state.workingTimer = null;
}
// Updates the shown working time, then once a second while the conversation
// is on screen: not on a phone's list, behind a terminal or on a hidden page
// (visibilitychange and setDetailShown stop and restart it). Reduced motion
// stops only the dots; the time keeps counting.
function tickWorking() {
  stopWorkingClock();
  const list = $("messages");
  const row = list?.workingRow;
  if (!row || ![...(list.children || [])].includes(row)) return;
  const text = workingElapsedText(list.workingSince);
  if (row.workingTime.textContent !== text) row.workingTime.textContent = text;
  if (!text || !chatVisible()) return;
  state.workingTimer = setTimeout(tickWorking, 1000 - (Date.now() % 1000) + 20);
}
// An interactive Claude row can lack both a worker id and a transcript id.
const CLAUDE_UNREADABLE = "이 Claude 세션은 아직 대화 기록 ID를 알 수 없어 여기서 읽을 수 없습니다. " +
  "잠시 뒤 다시 열거나 터미널에서 확인해 주세요.";
const CLAUDE_NO_SEND = "이 Claude 세션은 세션 ID가 없어 여기서 보낼 수 없습니다. 터미널에서 이어가 주세요.";
function claudeWithoutId(s) {
  return s?.agent === "claude" && !s.nativeSource && !sourceOf(s).id;
}
// Re-renders the open conversation from what is already on screen (new
// bubble states, the working indicator), optionally scrolling to the end.
function refreshConversationView(entry, toEnd = false) {
  const list = $("messages");
  const s = selectedSession();
  if (!s || !list || !currentChat(entry) || list.conversationSource !== chatKey(entry.source)) return;
  renderMessages(s, null, list.conversationErrorText || "", toEnd);
}
async function uploadChatFiles(entry, files = []) {
  if (!currentChat(entry) || !chatAttachmentsSupported(entry) || entry.sending || entry.uploads) return;
  entry.uploadQueue ||= [];
  if (entry.attachments.length + entry.uploadQueue.length + files.length > MAX_ATTACHMENTS) {
    entry.error = entry.inputError = `한 메시지에는 첨부 파일을 ${MAX_ATTACHMENTS}개까지 추가할 수 있습니다.`;
    updateChatComposer(entry); return;
  }
  for (const file of files) {
    const item = { key: `upload-${requestId()}`, file, state: "waiting", progress: null };
    attachmentThumb(entry, item.key, file);
    entry.uploadQueue.push(item);
  }
  if (!entry.uploadQueue.length) return;
  const authEpoch = state.authEpoch, controller = new AbortController();
  entry.uploadController = controller;
  entry.uploads = entry.uploadQueue.length;
  entry.error = entry.inputError = entry.notice = "";
  updateChatComposer(entry);
  try {
    while (entry.uploadQueue.length && !controller.signal.aborted) {
      const item = entry.uploadQueue[0], file = item.file;
      assertAuthEpoch(authEpoch);
      if (networkOffline()) throw new Error("연결이 끊겼습니다. 선택한 파일을 다시 올리거나 취소해 주세요.");
      const limit = entry.data.maxAttachmentBytes || 20 * 1024 * 1024;
      if (!Number.isFinite(file.size) || file.size < 1 || file.size > limit)
        throw new Error(`${file.name || "파일"}: 1바이트 이상, 최대 ${formatBytes(limit)}까지 첨부할 수 있습니다. 파일을 제거한 뒤 다시 선택해 주세요.`);
      item.state = "uploading"; item.progress = 0;
      updateChatComposer(entry);
      const response = await sendUpload(file, { "Content-Type": "application/octet-stream", "X-CSRF-Token": state.csrf,
        "X-Chat-Source": encodeURIComponent(JSON.stringify(entry.source)),
        "X-File-Name": encodeURIComponent(file.name || `clipboard-${Date.now()}.${file.type?.split("/")[1]?.replace("jpeg", "jpg") || "bin"}`) },
      (ratio) => { item.progress = ratio; setUploadProgress(item.tile, item); }, { signal: controller.signal, authEpoch });
      assertAuthEpoch(authEpoch);
      if (controller.signal.aborted) break;
      if (response.status === 401) { showLogin(); return; }
      const data = response.data || {};
      if (!response.ok || !data.attachment?.id) throw new Error(data.error || "첨부파일을 올리지 못했습니다. 다시 올려 주세요.");
      if (!state.authenticated || state.chats.get(chatKey(entry.source)) !== entry) return;
      const thumb = entry.thumbs.get(item.key);
      if (thumb) { entry.thumbs.delete(item.key); entry.thumbs.set(data.attachment.id, thumb); }
      entry.uploadQueue.shift();
      entry.attachments.push(data.attachment);
      entry.uploads = entry.uploadQueue.length;
      entry.revision++;
      updateChatComposer(entry);
    }
  } catch (err) {
    if (authEpoch !== state.authEpoch || err.staleAuth) return;
    if (!controller.signal.aborted) {
      entry.error = entry.inputError = err.message;
      for (const item of entry.uploadQueue) item.state = "failed";
    }
  } finally {
    if (entry.uploadController === controller) entry.uploadController = null;
    entry.uploads = 0;
    if (authEpoch === state.authEpoch) updateChatComposer(entry);
  }
}
// ---------- 빠른 답장 ----------
// Selecting a phrase inserts it in the draft and sends through the normal chat flow. This
// browser keeps its own list (설정 › 빠른 답장); until it is edited, these defaults.
const QUICK_REPLIES_DEFAULT = ["계속 진행해 줘.", "좋아, 그렇게 해 줘.", "테스트 돌리고 결과 알려 줘.",
  "커밋하고 푸시해 줘.", "지금까지 한 일을 짧게 정리해 줘."];
const QUICK_REPLY_LIMIT = 12;
const QUICK_REPLY_LENGTH = 200;
function quickRepliesKey() {
  return INSTANCE.storagePrefix + "quickReplies";
}
function quickReplyLines(text) {
  return String(text || "").split("\n").map((line) => Array.from(line.replace(/[\x00-\x1f\x7f-\x9f]/g, " ").trim())
    .map((char) => char.length === 1 && char.charCodeAt(0) >= 0xd800 && char.charCodeAt(0) <= 0xdfff ? "�" : char)
    .slice(0, QUICK_REPLY_LENGTH).join("")).filter(Boolean).slice(0, QUICK_REPLY_LIMIT);
}
function rememberQuickReplyEdits() {
  if (state.quickRepliesEditor && $("quick-replies")) state.quickRepliesUnsaved = {
    text: $("quick-replies").value, baseValue: state.quickRepliesEditor.value, revision: state.quickRepliesEditor.revision };
}
function quickReplies() {
  if (Array.isArray(state.quickRepliesShared?.quickReplies)) return state.quickRepliesShared.quickReplies.slice();
  if (state.quickRepliesLocal) return state.quickRepliesLocal.slice();
  try {
    const saved = JSON.parse(localStorage.getItem(quickRepliesKey()) || "null");
    if (Array.isArray(saved))
      return saved.filter((text) => typeof text === "string" && text.trim())
        .flatMap((text) => quickReplyLines(text)).slice(0, QUICK_REPLY_LIMIT);
  } catch {
    // Unreadable storage: the defaults.
  }
  return QUICK_REPLIES_DEFAULT.slice();
}
function saveQuickReplies(text) {
  const rows = quickReplyLines(text);
  try {
    localStorage.setItem(quickRepliesKey(), JSON.stringify(rows));
    state.quickRepliesError = "";
  } catch {
    state.quickRepliesError = state.quickRepliesShared?.quickReplies != null
      ? "보드에는 저장됐습니다. 이 기기의 임시 복사만 보관하지 못했습니다."
      : "이 기기에 문구를 보관하지 못했습니다. 현재 화면에서는 사용할 수 있습니다.";
  }
  state.quickRepliesLocal = rows;
  renderQuickReplySettings();
  return rows;
}
function renderQuickReplySettings(text = "") {
  const status = $("quick-replies-status");
  if (status) status.textContent = text || (state.quickRepliesSaving ? "다른 기기와 공유할 문구를 저장하고 있습니다…"
    : state.quickRepliesError || (state.quickRepliesShared?.quickReplies != null ? "보드에 저장됨 · 모든 기기에서 공유합니다."
      : "기존 문구입니다. 저장하면 모든 기기에서 공유합니다."));
  for (const id of ["quick-replies-save", "quick-replies"]) if ($(id)) $(id).disabled = !!state.quickRepliesSaving;
}
function adoptQuickReplyPreferences(data) {
  if (data?.ok !== true || !Number.isInteger(data.revision) || data.revision < 0 ||
      data.quickReplies !== null && (!Array.isArray(data.quickReplies) || data.quickReplies.length > QUICK_REPLY_LIMIT ||
        data.quickReplies.some((row) => typeof row !== "string" || !row.trim() || Array.from(row).length > QUICK_REPLY_LENGTH))) {
    if (data?.ok === false) { state.quickRepliesError = data.error || "공유 문구를 읽지 못했습니다."; renderQuickReplySettings(); }
    return false;
  }
  if (state.quickRepliesShared && data.revision < state.quickRepliesShared.revision) return false;
  state.quickRepliesShared = { revision: data.revision, quickReplies: data.quickReplies?.slice() ?? null };
  const editor = state.quickRepliesEditor, input = $("quick-replies");
  if ($("settings-dialog")?.open && editor && input && !state.quickRepliesSaving) {
    if (input.value === editor.value) {
      input.value = quickReplies().join("\n"); editor.value = input.value; editor.revision = data.revision;
    } else if (editor.revision === null) editor.revision = data.revision;
    else if (editor.revision !== data.revision)
      state.quickRepliesError = "다른 기기에서 문구를 바꿨습니다. 편집 내용은 유지됩니다. 최신 문구를 불러온 뒤 다시 편집해 주세요.";
  }
  renderQuickReplySettings();
  return true;
}
async function loadQuickReplyPreferences({ replaceEditor = false } = {}) {
  const authEpoch = state.authEpoch;
  const editor = state.quickRepliesEditor, text = $("quick-replies")?.value;
  if (!state.authenticated || networkOffline()) return false;
  try {
    const data = await api("/api/preferences", { authEpoch });
    if (authEpoch !== state.authEpoch || !state.authenticated) return false;
    const enabled = data?.air15Dictation === true;
    if (enabled !== state.air15Dictation) {
      stopDictation({ abort: true });
      dropParkedDictation("preferences");
    }
    state.air15Dictation = enabled;
    if ($("nano-storage")) $("nano-storage").hidden = !enabled;
    state.voicePending = false;
    renderDictation();
    const replacing = replaceEditor && state.quickRepliesEditor === editor && $("quick-replies")?.value === text;
    if (replacing && editor) editor.value = text;
    state.quickRepliesError = "";
    const adopted = adoptQuickReplyPreferences(data);
    if (adopted && replacing) state.quickRepliesUnsaved = null;
    return adopted;
  } catch (err) {
    if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
      state.quickRepliesError = err.message; renderQuickReplySettings();
    }
    return false;
  }
}
function saveSharedQuickReplies() {
  if (state.quickRepliesSaving) return state.quickRepliesSaving;
  const input = $("quick-replies"), editor = state.quickRepliesEditor;
  if (!input || !editor || !state.authenticated) return Promise.resolve(false);
  const text = input.value, authEpoch = state.authEpoch;
  const rows = quickReplyLines(text);
  const revision = editor.revision;
  if (networkOffline() || revision === null) {
    state.quickRepliesError = "연결 후 최신 문구를 불러온 뒤 저장해 주세요. 편집 내용은 유지됩니다.";
    renderQuickReplySettings(); return Promise.resolve(false);
  }
  state.quickRepliesError = "";
  const saving = (async () => {
    try {
      const data = await api("/api/preferences/quick-replies", { method: "POST", body: { quickReplies: rows, revision }, authEpoch });
      if (authEpoch !== state.authEpoch || !state.authenticated || state.quickRepliesEditor !== editor) return false;
      if (data?.ok !== true || JSON.stringify(data.quickReplies) !== JSON.stringify(rows) || !adoptQuickReplyPreferences(data))
        throw new Error("저장 결과를 확인하지 못했습니다. 최신 문구를 다시 불러와 확인해 주세요.");
      saveQuickReplies(rows.join("\n"));
      input.value = rows.join("\n"); editor.value = input.value; editor.revision = data.revision;
      state.quickRepliesUnsaved = null;
      return true;
    } catch (err) {
      if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
        state.quickRepliesError = `${err.message} 편집 내용은 유지됩니다.`;
      }
      return false;
    } finally {
      if (state.quickRepliesSaving === saving) { state.quickRepliesSaving = null; renderQuickReplySettings(); }
    }
  })();
  state.quickRepliesSaving = saving;
  renderQuickReplySettings();
  return saving;
}
// 추천 답변: up to three replies the user may send next, above the editor once an answer ends.
// The answer's own `👉 a | b | c` line (as 원이 writes it) wins; otherwise the board is asked once
// per answer (suggestions.py, off unless the host turns it on). A tap sends like a quick reply.
const SUGGESTION_RETRY_MS = 2500;
const SUGGESTION_TRIES = 24;  // 60 seconds: longer than the board's 45 second model limit
const SUGGESTION_AGAIN_MS = 60000;  // an answer whose request failed or timed out is asked again after this
const SUGGESTION_ATTEMPTS = 3;
const SUGGESTION_TAIL = 6000;
// Only a closing `👉 a | b | c` line offers replies: a 👉 used inside the answer is not one.
function answerSuggestedReplies(text) {
  const line = String(text || "").split("\n").map((item) => item.trim()).filter(Boolean).at(-1) || "";
  return /^👉/u.test(line) && line.includes("|")
    ? line.replace(/^👉️?/u, "").split("|").map((item) => item.trim()).filter(Boolean).slice(0, 3) : [];
}
// The end of a text cut by code unit, without a lone surrogate (half an emoji) at its start.
function textTail(text, size) {
  return String(text || "").slice(-size).replace(/^[\uDC00-\uDFFF]/, "");
}
function lastExchange(entry) {
  const list = $("messages");
  if (list?.conversationSource !== chatKey(entry.source)) return null;
  const rows = (list.conversationRows || []).map((row) => row.message).filter((m) => m && ["user", "assistant"].includes(m.role));
  const answer = rows.at(-1);
  if (answer?.role !== "assistant" || !String(answer.text || "").trim()) return null;
  const question = rows.slice(0, -1).reverse().find((m) => m.role === "user");
  return { question: String(question?.text || ""), answer: String(answer.text), message: answer };
}
// A long answer reaches the page cut to its start; its end (where a question or a 👉 line is)
// is read from the saved record as 전체 보기 does. On any failure the start stands in.
async function suggestionAnswer(s, message, authEpoch) {
  const text = String(message.text || "");
  if (!message.truncated || !/^[a-f0-9]{64}$/.test(message.bodyHash || "") || !Number.isInteger(message.fullLength)) return text;
  let scan = Number.isInteger(message.recordOffset) ? message.recordOffset : 0, recent = !Number.isInteger(message.recordOffset);
  try {
    for (let page = 0; page < 8; page++) {
      const params = new URLSearchParams({ ...questionSource(s), bodyHash: message.bodyHash, offset: String(scan),
        textOffset: String(Math.max(0, message.fullLength - SUGGESTION_TAIL)), recent: recent ? "1" : "0" });
      const data = await api(`/api/history/message?${params}`, { authEpoch });
      if (data?.readOnly !== true || data.error) break;
      if (data.forwardFallback === true && recent) { recent = false; scan = 0; continue; }
      if (typeof data.text === "string" && data.bodyHash === message.bodyHash) return data.text;
      if (!Number.isInteger(data.nextOffset) || data.nextOffset <= scan) break;
      scan = data.nextOffset;
    }
  } catch {
    /* the start of the answer stands in */
  }
  return text;
}
function renderChatSuggestions(entry, selected, ready) {
  const box = $("chat-suggestions");
  if (!box) return;
  // Nothing while a message just sent still waits for the agent: the previous answer's replies are stale.
  const exchange = ready && !entry.text.trim() && !entry.attachments.length && !entry.sending && !entry.pending &&
    !(entry.outbox || []).some(outboxAwaitsAgent) &&
    !["working", "needs_input"].includes(entry.data?.phase) && !!selected && sessionCategoryOf(selected) !== "bot" &&
    !chatOneShot(entry, selected) ? lastExchange(entry) : null;
  let replies = [];
  if (exchange) {
    replies = exchange.message.truncated ? [] : answerSuggestedReplies(exchange.answer);
    const key = JSON.stringify([chatKey(entry.source), exchange.question, exchange.answer]);
    const job = entry.suggestions?.key === key ? entry.suggestions : null;
    if (!replies.length && job) replies = job.replies;
    if (!replies.length && (exchange.message.truncated || state.capabilities?.suggestedReplies === true) && !state.suggestionsOff &&
        (!job || (job.againAt && Date.now() >= job.againAt && job.attempts < SUGGESTION_ATTEMPTS)))
      requestChatSuggestions(entry, key, exchange, selected, (job?.attempts || 0) + 1);
  }
  const signature = JSON.stringify(replies);
  box.hidden = !replies.length;
  if (box.dataset.signature === signature) return;
  box.dataset.signature = signature;
  box.replaceChildren(...replies.map((reply) => {
    const chip = button(reply, "chat-suggestion", () => sendSuggestedReply(entry, reply));
    chip.addEventListener("pointerdown", (event) => event.preventDefault());
    return chip;
  }));
}
async function requestChatSuggestions(entry, key, exchange, selected, attempts = 1) {
  const job = entry.suggestions = { key, replies: [], attempts, againAt: 0 };
  const authEpoch = state.authEpoch;
  const answer = await suggestionAnswer(selected, exchange.message, authEpoch);
  if (entry.suggestions !== job || authEpoch !== state.authEpoch) return;
  job.replies = answerSuggestedReplies(answer);
  const body = { source: entry.source, question: textTail(exchange.question, 2000), answer: textTail(answer, SUGGESTION_TAIL) };
  let settled = !!job.replies.length || state.capabilities?.suggestedReplies !== true;
  for (let tries = 0; !settled && tries < SUGGESTION_TRIES; tries++) {
    let data;
    try {
      data = await api("/api/chat/suggestions", { method: "POST", body, authEpoch });
    } catch {
      break;
    }
    if (entry.suggestions !== job || authEpoch !== state.authEpoch) return;
    if (data?.status === "off") state.suggestionsOff = true;
    if (data?.status === "ready")
      job.replies = (Array.isArray(data.replies) ? data.replies : []).filter((item) => typeof item === "string" && item).slice(0, 3);
    // "failed" is final on the board too; only no reply (an error or a timeout) is asked again later.
    settled = data?.status !== "pending";
    if (!settled) await new Promise((resolve) => setTimeout(resolve, SUGGESTION_RETRY_MS));
    if (entry.suggestions !== job) return;
  }
  if (!settled) job.againAt = Date.now() + SUGGESTION_AGAIN_MS;
  if (entry.suggestions === job && currentChat(entry)) updateChatComposer(entry);
}
function sendSuggestedReply(entry, reply) {
  const input = $("chat-input");
  if (!currentChat(entry) || !input || input.disabled || input.readOnly || networkOffline() || !chatCanSend(entry) ||
      entry.composing || entry.sending || entry.pending || entry.uploads || entry.commandBusy) return;
  // The chips show only over an empty draft: stray spaces or line breaks are not sent with the reply.
  if (!entry.text.trim()) { input.value = ""; entry.text = ""; }
  insertChatText(entry, input, reply);
  return sendChat(entry);
}
function openQuickReplies(entry, input, trigger) {
  const ready = () => currentChat(entry) && input === $("chat-input") && !input.disabled && !input.readOnly &&
    !networkOffline() && chatCanSend(entry) && !entry.composing && !entry.sending && !entry.pending &&
    !entry.uploads && !entry.commandBusy;
  if (!ready()) return;
  const choose = (text) => {
    closeQuickReplies();
    // The session, editor or send state may have changed while the choices were open.
    if (!ready()) return;
    insertChatText(entry, input, text);
    // A phone's or an iPad's on-screen keyboard would come up over the reply it just sent.
    if (document.activeElement !== input && !mobileDevice()) input.focus?.({ preventScroll: true });
    return sendChat(entry);
  };
  // A saved prompt goes in as a block of its own; one marked [입력창] waits there to be edited.
  const choosePrompt = (prompt) => {
    closeQuickReplies();
    if (!ready()) return;
    insertPromptText(entry, input, prompt.body);
    if (document.activeElement !== input && (prompt.mode === "insert" || !mobileDevice())) input.focus?.({ preventScroll: true });
    return prompt.mode === "insert" ? undefined : sendChat(entry);
  };
  const replies = quickReplies(), prompts = savedPrompts();
  // Compact sessions expose a direct button; keep its choices above the editor even
  // before typing, instead of opening a bottom sheet over the small viewport.
  const composer = compactSessionLayout() || touchDevice() && document.activeElement === input
    ? input.closest?.(".chat-composer") : null;
  if (composer) {
    const same = state.quickRepliesOpen?.input === input;
    closeQuickReplies();
    if (same) return;
    const panel = el("div", "chat-quick-options");
    panel.id = "chat-quick-options";
    panel.setAttribute("role", "group");
    panel.setAttribute("aria-label", "빠른 답장 · 문구를 선택하면 바로 전송");
    const add = (text, run) => {
      const item = button(text, "action-item", run);
      for (const type of ["pointerdown", "mousedown"])
        item.addEventListener(type, (event) => event.preventDefault());
      panel.append(item);
      return item;
    };
    for (const text of replies) add(text, () => choose(text));
    for (const prompt of prompts) add(savedPromptLabel(prompt), () => choosePrompt(prompt)).className += " saved-prompt";
    if (!replies.length && !prompts.length) add("설정 › 빠른 답장에서 문구를 추가해 주세요", () => {}).disabled = true;
    add("닫기", closeQuickReplies);
    trigger?.setAttribute?.("aria-expanded", "true");
    trigger?.setAttribute?.("aria-haspopup", "false");
    trigger?.setAttribute?.("aria-controls", panel.id);
    state.quickRepliesOpen = { panel, input, trigger };
    composer.append(panel);
    return;
  }
  // Chosen or cancelled, the keyboard goes back to the input, not to the closed tools menu.
  // A phone or an iPad goes back to the button: the input would bring up its on-screen keyboard.
  trigger?.setAttribute?.("aria-haspopup", "dialog");
  const actions = [...replies.map((text) => ({ label: text, run: () => choose(text) })),
    ...prompts.map((prompt) => ({ label: prompt.title, run: () => choosePrompt(prompt),
      detail: (prompt.mode === "insert" ? "입력창에만 넣기 · " : "") + prompt.body.split("\n").find((line) => line.trim()).trim() }))];
  openActionSheet({ eyebrow: "문구를 선택하면 바로 전송", title: "빠른 답장", trigger: mobileDevice() ? trigger : input || trigger,
    actions: actions.length ? actions : [{ label: "설정 › 빠른 답장에서 문구를 추가해 주세요", disabled: true, run() {} }] });
}
function closeQuickReplies() {
  const opened = state.quickRepliesOpen;
  state.quickRepliesOpen = null;
  opened?.panel.remove?.();
  opened?.trigger?.setAttribute?.("aria-expanded", "false");
}
// ---------- 저장 프롬프트 ----------
// Longer prompts beside the quick replies: a short title and a body of several lines each,
// kept on the board for every device. 설정 edits them as one text: a "## 제목" line opens each
// prompt and the lines under it are its body; "[입력창]" ending a title inserts without sending.
const PROMPT_LIMIT = 20;
const PROMPT_TITLE_LENGTH = 40;
const PROMPT_BODY_LENGTH = 4000;
const PROMPTS_BYTES = 61440;
const PROMPT_INSERT_MARK = "[입력창]";
const PROMPT_HEADING = /^##[ \t]+(.*)$/;
// Each code unit of a lone surrogate half (paired ones are one character of Array.from).
const loneSurrogate = (char) => char.length === 1 && char.charCodeAt(0) >= 0xd800 && char.charCodeAt(0) <= 0xdfff;
function savedPrompts() {
  return (state.savedPrompts?.prompts || []).map((prompt) => ({ ...prompt }));
}
function savedPromptLabel(prompt) {
  return prompt.mode === "insert" ? `${prompt.title} · 입력창에만` : prompt.title;
}
function savedPromptText(prompts = savedPrompts()) {
  return prompts.map((prompt) => `## ${prompt.title}${prompt.mode === "insert" ? " " + PROMPT_INSERT_MARK : ""}\n${prompt.body}`)
    .join("\n\n");
}
// The editor's text as the board stores it, or the first problem in words. The board checks the
// same rules again (session_labels.SavedPrompts).
function parseSavedPrompts(text) {
  const prompts = [];
  for (const line of String(text || "").replace(/\r\n?/g, "\n").split("\n")) {
    const heading = PROMPT_HEADING.exec(line);
    if (heading) {
      let title = heading[1].trim(), mode = "send";
      if (title.endsWith(PROMPT_INSERT_MARK)) { title = title.slice(0, -PROMPT_INSERT_MARK.length).trim(); mode = "insert"; }
      prompts.push({ title, lines: [], mode });
    } else if (prompts.length) prompts.at(-1).lines.push(line);
    else if (line.trim()) return { error: "첫 프롬프트는 \"## 제목\" 줄로 시작해 주세요." };
  }
  if (prompts.length > PROMPT_LIMIT) return { error: `저장 프롬프트는 ${PROMPT_LIMIT}개까지 저장할 수 있습니다.` };
  const rows = [];
  for (const [index, { title, lines, mode }] of prompts.entries()) {
    const number = `${index + 1}번째 프롬프트`, body = lines.join("\n").trim();
    if (!title || Array.from(title).length > PROMPT_TITLE_LENGTH ||
        /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/.test(title) || Array.from(title).some(loneSurrogate))
      return { error: `${number}의 제목은 제어문자 없이 ${PROMPT_TITLE_LENGTH}자 이내로 적어 주세요.` };
    if (!body) return { error: `${number}에 보낼 본문을 적어 주세요.` };
    if (Array.from(body).length > PROMPT_BODY_LENGTH || /[\x00-\x08\x0b-\x1f\x7f-\x9f]/.test(body) ||
        Array.from(body).some(loneSurrogate))
      return { error: `${number}의 본문은 제어문자 없이 ${PROMPT_BODY_LENGTH}자 이내로 적어 주세요.` };
    // sendChat takes a message opening like "/model" for one of the board's own commands.
    if (/^\/[a-z]+(?:\s|$)/.test(body)) return { error: `${number}의 본문이 /영문으로 시작해 보드 명령으로 처리됩니다. 앞에 다른 글자를 넣어 주세요.` };
    rows.push({ title, body, mode });
  }
  return { prompts: rows };
}
// A prompt is a block of its own: beside other words of the draft, an empty line on each side.
function insertPromptText(entry, input, text) {
  const start = input.selectionStart ?? input.value.length, end = input.selectionEnd ?? start;
  const before = input.value.slice(0, start), after = input.value.slice(end);
  const gap = (side, edge) => !side.trim() || edge(side, "\n\n") ? "" : edge(side, "\n") ? "\n" : "\n\n";
  insertChatText(entry, input, gap(before, (value, mark) => value.endsWith(mark)) + text +
    gap(after, (value, mark) => value.startsWith(mark)));
}
function rememberSavedPromptEdits() {
  if (state.savedPromptsEditor && $("saved-prompts")) state.savedPromptsUnsaved = {
    text: $("saved-prompts").value, baseValue: state.savedPromptsEditor.value, revision: state.savedPromptsEditor.revision };
}
function renderSavedPromptSettings() {
  const status = $("saved-prompts-status");
  if (status) status.textContent = state.savedPromptsSaving ? "다른 기기와 공유할 프롬프트를 저장하고 있습니다…"
    : state.savedPromptsError || (!state.savedPrompts ? "보드의 프롬프트를 불러오는 중입니다."
      : state.savedPrompts.prompts.length ? `보드에 저장됨 · ${state.savedPrompts.prompts.length}개 · 모든 기기에서 공유합니다.`
        : "저장한 프롬프트가 없습니다. 저장하면 모든 기기에서 공유합니다.");
  for (const id of ["saved-prompts-save", "saved-prompts"]) if ($(id)) $(id).disabled = !!state.savedPromptsSaving;
}
function validSavedPrompts(data) {
  return data?.ok === true && Number.isInteger(data.revision) && data.revision >= 0 && Array.isArray(data.prompts) &&
    data.prompts.length <= PROMPT_LIMIT && data.prompts.every((prompt) => prompt && typeof prompt.title === "string" &&
      prompt.title.trim() && typeof prompt.body === "string" && prompt.body.trim() && ["send", "insert"].includes(prompt.mode));
}
function adoptSavedPrompts(data) {
  if (!validSavedPrompts(data)) {
    if (data?.ok === false) { state.savedPromptsError = data.error || "저장 프롬프트를 읽지 못했습니다."; renderSavedPromptSettings(); }
    return false;
  }
  if (state.savedPrompts && data.revision < state.savedPrompts.revision) return false;
  state.savedPrompts = { revision: data.revision,
    prompts: data.prompts.map(({ title, body, mode }) => ({ title, body, mode })) };
  const editor = state.savedPromptsEditor, input = $("saved-prompts");
  if ($("settings-dialog")?.open && editor && input && !state.savedPromptsSaving) {
    if (input.value === editor.value) {
      input.value = savedPromptText(); editor.value = input.value; editor.revision = data.revision;
    } else if (editor.revision === null) editor.revision = data.revision;
    else if (editor.revision !== data.revision)
      state.savedPromptsError = "다른 기기에서 프롬프트를 바꿨습니다. 편집 내용은 유지됩니다. 최신 프롬프트를 불러온 뒤 다시 편집해 주세요.";
  }
  renderSavedPromptSettings();
  return true;
}
// The list's poll names the revision; a newer one than this page holds is read once.
function savedPromptsAnnounced(summary) {
  if (summary?.ok !== true || !Number.isInteger(summary.revision)) return;
  state.savedPromptsSeen = summary.revision;
  if (summary.revision !== state.savedPrompts?.revision) loadSavedPrompts();
}
function loadSavedPrompts({ replaceEditor = false, followUp = true } = {}) {
  if (state.savedPromptsLoading && !replaceEditor) return state.savedPromptsLoading;
  const authEpoch = state.authEpoch;
  const editor = state.savedPromptsEditor, text = $("saved-prompts")?.value;
  if (!state.authenticated || networkOffline()) return Promise.resolve(false);
  const loading = (async () => {
    try {
      const data = await api("/api/prompts", { authEpoch });
      if (authEpoch !== state.authEpoch || !state.authenticated) return false;
      const replacing = replaceEditor && state.savedPromptsEditor === editor && $("saved-prompts")?.value === text;
      if (replacing && editor) editor.value = text;
      state.savedPromptsError = "";
      const adopted = adoptSavedPrompts(data);
      if (adopted && replacing) state.savedPromptsUnsaved = null;
      return adopted;
    } catch (err) {
      if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
        state.savedPromptsError = err.message; renderSavedPromptSettings();
      }
      return false;
    } finally {
      if (state.savedPromptsLoading === loading) state.savedPromptsLoading = null;
    }
  })();
  state.savedPromptsLoading = loading;
  // A revision named while this read was on its way is read after it (once; the next poll asks again).
  loading.then(() => {
    if (followUp && authEpoch === state.authEpoch && state.savedPrompts && state.savedPromptsSeen > state.savedPrompts.revision &&
        !state.savedPromptsLoading) loadSavedPrompts({ followUp: false });
  });
  return loading;
}
function saveSharedPrompts() {
  if (state.savedPromptsSaving) return state.savedPromptsSaving;
  const input = $("saved-prompts"), editor = state.savedPromptsEditor;
  if (!input || !editor || !state.authenticated) return Promise.resolve(false);
  const authEpoch = state.authEpoch, revision = editor.revision;
  const parsed = parseSavedPrompts(input.value);
  if (parsed.error) {
    state.savedPromptsError = `${parsed.error} 편집 내용은 유지됩니다.`;
    renderSavedPromptSettings(); return Promise.resolve(false);
  }
  if (networkOffline() || revision === null) {
    state.savedPromptsError = "연결 후 최신 프롬프트를 불러온 뒤 저장해 주세요. 편집 내용은 유지됩니다.";
    renderSavedPromptSettings(); return Promise.resolve(false);
  }
  const body = { prompts: parsed.prompts, revision };
  if (new TextEncoder().encode(JSON.stringify(body)).length > PROMPTS_BYTES) {
    state.savedPromptsError = "저장 프롬프트 전체가 60KB를 넘습니다. 일부를 줄인 뒤 다시 저장해 주세요. 편집 내용은 유지됩니다.";
    renderSavedPromptSettings(); return Promise.resolve(false);
  }
  state.savedPromptsError = "";
  const saving = (async () => {
    try {
      const data = await api("/api/prompts", { method: "POST", body, authEpoch });
      if (authEpoch !== state.authEpoch || !state.authenticated || state.savedPromptsEditor !== editor) return false;
      if (data?.ok !== true || JSON.stringify(data.prompts) !== JSON.stringify(parsed.prompts) || !adoptSavedPrompts(data))
        throw new Error("저장 결과를 확인하지 못했습니다. 최신 프롬프트를 다시 불러와 확인해 주세요.");
      input.value = savedPromptText(); editor.value = input.value; editor.revision = data.revision;
      state.savedPromptsUnsaved = null;
      return true;
    } catch (err) {
      if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
        state.savedPromptsError = `${err.message} 편집 내용은 유지됩니다.`;
      }
      return false;
    } finally {
      if (state.savedPromptsSaving === saving) { state.savedPromptsSaving = null; renderSavedPromptSettings(); }
    }
  })();
  state.savedPromptsSaving = saving;
  renderSavedPromptSettings();
  return saving;
}
// A Claude background conversation without a board terminal: its connection opens as its user
// starts a message (typing, the mic or a quick reply; chat.py warm), so the send then pastes at
// once instead of waiting for the attach. Once a minute at most; nothing is typed by it.
const WARM_SPACING_MS = 60000;
// The terminal a send pastes into, as the server picks it: a live one linked to this session
// for sure (not a 새 세션 link guessed from start times, nor one only started from it).
function sendTerminalFor(s) {
  const key = chatKey(sourceOf(s));
  return state.terminals.find((terminal) => {
    const info = terminalInfo(terminal);
    return terminal.alive !== false && !terminal.closed && info.linkConfidence !== "estimated" &&
      info.nativeSource?.host && chatKey(info.nativeSource) === key;
  }) || null;
}
function warmChat(entry) {
  if (Date.now() - (entry.warmedAt || 0) < WARM_SPACING_MS || entry.source?.agent !== "claude") return;
  // Not more than every few seconds while typing (a terminal already open is the usual answer).
  if (Date.now() - (entry.warmCheckedAt || 0) < 5000) return;
  entry.warmCheckedAt = Date.now();
  const s = allSessions().find((session) => chatKey(sourceOf(session)) === chatKey(entry.source));
  // A finished session is not woken by typing; its send opens the connection as before.
  if (s?.kind !== "background" || s.phase === "done" || sendTerminalFor(s)) return;
  entry.warmedAt = Date.now();
  api("/api/chat/warm", { method: "POST", body: { source: entry.source } }).catch(() => {
    // The send opens it then, as before.
  });
}
function insertChatText(entry, input, text, { warm = true } = {}) {
  if (!text || !currentChat(entry) || input.disabled || input.readOnly) return;
  if (warm) warmChat(entry);
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? start;
  input.value = input.value.slice(0, start) + text + input.value.slice(end);
  input.setSelectionRange?.(start + text.length, start + text.length);
  entry.text = input.value;
  entry.inputCollapsed = false;
  entry.revision++;
  updateChatComposer(entry);
}
function pasteChat(entry, event, input) {
  const clipboard = event.clipboardData;
  const files = [...(clipboard?.files || [])];
  if (!files.length) {
    for (const item of clipboard?.items || []) {
      if (item.kind === "file") {
        const file = item.getAsFile?.();
        if (file) files.push(file);
      }
    }
  }
  if (!files.length) return; // Native text paste retains browser selection and IME behavior.
  event.preventDefault();
  if (!currentChat(entry)) return;
  if (entry.composing) {
    entry.notice = "한글 입력을 마친 뒤 사진·파일을 다시 붙여넣어 주세요.";
    updateChatComposer(entry);
    return;
  }
  // Text-only paste stays native. For mixed file/text pastes, preserve the text
  // even when the file cannot be uploaded yet, and explain the skipped file.
  insertChatText(entry, input, clipboard.getData("text/plain"));
  const blocked = networkOffline() ? "오프라인이라 파일을 추가하지 못했습니다. 연결 후 다시 붙여넣어 주세요."
    : entry.uploads ? "첨부를 올리고 있습니다. 완료된 뒤 파일을 다시 붙여넣어 주세요."
    : entry.sending ? "전송 결과를 확인한 뒤 파일을 다시 붙여넣어 주세요."
    : !chatAttachmentsSupported(entry) ? "이 세션은 파일 첨부를 지원하지 않습니다. 터미널에서 파일을 확인해 주세요."
    : "";
  if (blocked) {
    entry.notice = blocked;
    updateChatComposer(entry);
    return;
  }
  uploadChatFiles(entry, files);
}
async function readChatClipboard(entry, input, files, editorEpoch = entry.editorEpoch) {
  const editorCurrent = () => currentChat(entry) && entry.editorEpoch === editorEpoch;
  if (networkOffline()) { updateChatComposer(entry); return; }
  if (!editorCurrent() || !chatAttachmentsSupported(entry) || entry.sending || entry.uploads) return;
  if (entry.composing) {
    entry.notice = "한글 입력을 마친 뒤 붙여넣기를 눌러 주세요.";
    updateChatComposer(entry);
    return;
  }
  const revision = entry.revision;
  const stateEpoch = entry.stateEpoch;
  const inputValue = input.value;
  const selection = [input.selectionStart, input.selectionEnd];
  const canApply = () => {
    if (!editorCurrent()) return false;
    if (networkOffline() || entry.composing || entry.revision !== revision ||
        entry.stateEpoch !== stateEpoch || input.value !== inputValue ||
        input.selectionStart !== selection[0] || input.selectionEnd !== selection[1]) {
      entry.notice = "입력 중 내용이나 선택 위치가 바뀌어 클립보드를 붙이지 않았습니다. 입력을 마친 뒤 다시 눌러 주세요.";
      updateChatComposer(entry);
      return false;
    }
    return true;
  };
  let clipboardError;
  const richReadSupported = typeof navigator.clipboard?.read === "function";
  try {
    if (!richReadSupported) throw new Error("clipboard unavailable");
    const items = await navigator.clipboard.read();
    const attachments = [];
    const texts = [];
    for (const item of items) {
      if (item.types.includes("text/plain")) texts.push(await (await item.getType("text/plain")).text());
      const image = item.types.find((type) => type.startsWith("image/"));
      if (image) {
        const blob = await item.getType(image);
        attachments.push(new File([blob], `clipboard-${Date.now()}-${attachments.length}.${image.split("/")[1].replace("jpeg", "jpg")}`, { type: image }));
      }
    }
    if (!canApply()) return;
    if (!texts.length && !attachments.length) throw new Error("clipboard empty");
    entry.notice = "";
    if (texts.length && input.disabled) {
      entry.notice = "이 세션의 텍스트 입력은 터미널에서 처리해 주세요. 사진·파일은 첨부한 뒤 경로를 복사할 수 있습니다.";
      updateChatComposer(entry);
    } else insertChatText(entry, input, texts.join("\n"));
    await uploadChatFiles(entry, attachments);
    if (texts.length && input.disabled) {
      entry.notice = "이 세션의 텍스트 입력은 터미널에서 처리해 주세요. 사진·파일은 첨부한 뒤 경로를 복사할 수 있습니다.";
      updateChatComposer(entry);
    }
    return;
  } catch (err) { clipboardError = err; }
  if (!canApply()) return;
  // Some mobile browsers expose text reads while rich image reads are unavailable.
  // A single bounded fallback preserves the same editor/source and never opens a
  // delayed file picker after transient browser user activation has expired.
  try {
    if (typeof navigator.clipboard?.readText !== "function") throw new Error("clipboard unavailable");
    const text = await navigator.clipboard.readText();
    if (!canApply()) return;
    if (!text) throw new Error("clipboard empty");
    if (input.disabled) {
      entry.notice = "이 세션의 텍스트 입력은 터미널에서 처리해 주세요. 사진·파일은 첨부한 뒤 경로를 복사할 수 있습니다.";
      updateChatComposer(entry);
      return;
    }
    insertChatText(entry, input, text);
    entry.notice = "클립보드 텍스트를 붙여넣었습니다. 사진은 첨부에서 선택할 수 있습니다.";
    updateChatComposer(entry);
    return;
  } catch (err) {
    if (["NotAllowedError", "SecurityError"].includes(err.name)) clipboardError = err;
  }
  {
    if (!editorCurrent()) return;
    const permissionDenied = ["NotAllowedError", "SecurityError"].includes(clipboardError?.name);
    entry.notice = `${permissionDenied ? "브라우저가 클립보드 읽기를 허용하지 않았습니다." : !richReadSupported ? "이 브라우저는 클립보드 버튼 붙여넣기를 지원하지 않습니다." : "이 클립보드 내용을 버튼으로 읽을 수 없습니다."} 입력칸을 길게 눌러 붙여넣거나 첨부에서 사진·파일을 선택해 주세요.`;
    updateChatComposer(entry);
  }
}
async function recoverChatSession(s) {
  if (!state.authenticated || state.selected !== s.key || state.launchBusy || networkOffline()) return;
  const entry = chatEntry(s);
  const recovery = chatRecovery(entry);
  if (!recovery || entry.recovering) return;
  if (recovery.action === "resume_session") {
    return preparePlan({ resume: true, inline: true });
  }
  const authEpoch = state.authEpoch;
  entry.recovering = true;
  entry.error = "";
  updateChatComposer(entry);
  try {
    await api("/api/refresh", { method: "POST", body: { host: s.host, snapshot: false }, authEpoch });
    assertAuthEpoch(authEpoch);
    await poll(false);
    assertAuthEpoch(authEpoch);
    if (currentChat(entry) && !chatHostOffline(entry)) {
      state.chatPollCount = 0;
      await loadChatState(selectedSession(), true, { join: true });
    }
  } catch (err) {
    if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth)
      entry.error = err.message || "기기 연결을 확인하지 못했습니다. 초안은 유지됩니다.";
  } finally {
    if (authEpoch === state.authEpoch) { entry.recovering = false; updateChatComposer(entry); }
  }
}
function openChatTerminal(s) {
  if (state.selected !== s.key || state.launchBusy) return;
  const bot = botRequestForNative(sourceOf(s));
  if (bot) { selectBotRequest(botGroupKey(bot)); return; }
  if (chatOneShot(chatEntry(s))) { toast(ONE_SHOT_NO_INPUT); return; }
  state.detailModes.set(conversationIdentity(s), "terminal");
  renderDetailMode();
  if (state.terminalAlive && terminalMatchesOpenDetail(state.terminal, s)) {
    openTerminal(state.terminal, { inline: inlineTerminalRef(s) });
    return;
  }
  // The session already has a live board terminal (its "터미널 열림" mark): that one opens,
  // never a second connection to the same session.
  const open = terminalForOpenDetail(s);
  if (open && terminalMatchesOpenDetail(open, s)) {
    openTerminal(open, { inline: inlineTerminalRef(s) });
    return;
  }
  if (chatRecovery(chatEntry(s))) return recoverChatSession(s);
  if (s.nativeSource) { toast("이 실행의 터미널이 종료됐습니다. 새로고침 후 세션 목록에서 선택해 주세요."); return; }
  if (open) toast("기존 터미널의 연결을 확인하지 못해, 같은 대화에 연결하는 방법을 확인합니다.");
  preparePlan({ inline: true });
}
function openNativeChat(terminal) {
  const info = terminalInfo(terminal);
  const source = info.nativeSource;
  if (!source?.host || !source.agent || !source.id || !state.authenticated) return;
  const isClaudeLauncher = isInteractiveClaudeLauncher(info);
  const listed = isClaudeLauncher && launcherDetailSession(terminal);
  if (isClaudeLauncher && !listed) return;
  const key = listed?.key || [source.host, source.agent, source.home || "", source.id].join("|");
  // This identity comes only from the server-owned launched terminal metadata.
  // The user explicitly selects it; the original source never changes underneath a draft.
  if (!isClaudeLauncher && !allSessions().some((s) => s.key === key)) {
    state.nativeSessions.set(key, { ...source, key, nativeSource: true,
      title: info.title || "이어가는 작업", hostLabel: hostLabel(source.host),
      account: sessionAccountLabel({ ...source, account: info.account }),
      phase: "idle", project: "이어가는 실제 세션", updatedAt: Date.now() / 1000 });
  }
  if (boardCovered()) returnToBoard({ selectLaunchedSource: false });
  return select(key);
}
// --- Tool records: consecutive tool rows fold into one line -----------------
// "도구 실행 7개 · 명령 4 · 파일 수정 2" opens to one line per record, and a
// record opens once more to its full text. Groups and records are reused
// across reads, so what is open stays open while a turn adds records.
const TOOL_KIND_LABELS = { command: "명령", edit: "파일 수정", read: "파일 읽기", search: "검색",
  mcp: "MCP", agent: "에이전트", question: "질문", other: "기타" };
const CLAUDE_TOOL_KINDS = { Bash: "command", BashOutput: "command", KillShell: "command", KillBash: "command",
  Edit: "edit", MultiEdit: "edit", Write: "edit", NotebookEdit: "edit", Read: "read", NotebookRead: "read",
  Grep: "search", Glob: "search", LS: "search", WebSearch: "search", WebFetch: "search", ToolSearch: "search",
  Task: "agent", Agent: "agent" };
// The collector names each record's kind (toolKind); a read without it is
// told apart by the text the collector writes ("$ …", "파일 수정 · …", "Bash · …").
function toolKindOf(message) {
  if (Object.prototype.hasOwnProperty.call(TOOL_KIND_LABELS, message?.toolKind)) return message.toolKind;
  const text = String(message?.text || "");
  if (text.startsWith("$ ")) return "command";
  if (text.startsWith("파일 수정")) return "edit";
  if (text.startsWith("웹 검색")) return "search";
  const name = text.split(" · ")[0].trim();
  if (name.startsWith("mcp__")) return "mcp";
  return CLAUDE_TOOL_KINDS[name] || "other";
}
function toolItemNode(message) {
  const node = button("", "tool-item", () => {
    node.full = !node.full;
    setClass(node, "is-full", node.full);
    node.setAttribute("aria-expanded", String(node.full));
  });
  node.setAttribute("aria-expanded", "false");
  node.append(el("span", "tool-item-text", String(message.text || "")));
  return node;
}
// Claude's AskUserQuestion in the transcript: its own row (never folded into tool records), drawn
// as closed choice blocks with what was chosen. While it waits, the question card answers it.
function askChoiceBlocks(ask) {
  return ask.questions.map((question, index) => {
    const options = question.options.map((option, at) => ({ id: String(at), label: option.label,
      ...(option.description ? { effect: option.description } : {}) }));
    const picked = ask.status === "answered" && typeof question.answer === "string" ? question.answer : "";
    const parts = picked ? picked.split(", ") : [];
    let selected = options.filter((option) => parts.includes(option.label)).map((option) => option.id);
    if (picked && !selected.length) { options.push({ id: "typed", label: picked }); selected = ["typed"]; }
    return { v: 1, type: "choice", id: `ask-${index}`, title: question.header || "질문", question: question.question,
      options, selected, status: ask.status === "answered" ? "answered" : "expired",
      ...(question.multiSelect ? { multiple: true } : {}), fallback: question.question };
  });
}
function askRecordItem(key, message) {
  const ask = message.ask;
  const row = el("article", "msg tool ask-record");
  if (ask.status === "open" || typeof AgentBlocks === "undefined") {
    const box = el("div", "ask-record-open");
    box.append(el("strong", null, ask.status === "open" ? "답을 기다리는 질문" : "질문"));
    for (const question of ask.questions) box.append(el("p", null, question.question));
    row.append(box);
  } else row.append(AgentBlocks.render(askChoiceBlocks(ask), { disabled: true, onAction() {} }));
  const item = { key, message, row, role: "ask", truncated: false };
  row.messageItem = item;
  return item;
}
function toolGroupTitle(items) {
  return `도구 실행 ${items.length}개`;
}
function toolGroupKinds(items) {
  const counts = new Map();
  for (const item of items) counts.set(item.kind, (counts.get(item.kind) || 0) + 1);
  const order = Object.keys(TOOL_KIND_LABELS);
  return [...counts].sort((a, b) => b[1] - a[1] || order.indexOf(a[0]) - order.indexOf(b[0]))
    .map(([kind, count]) => `${TOOL_KIND_LABELS[kind] || TOOL_KIND_LABELS.other} ${count}`).join(" · ");
}
function setToolGroupOpen(row, open) {
  row.open = !!open;
  setClass(row, "is-open", row.open);
  row.toolToggle.setAttribute("aria-expanded", String(row.open));
  row.toolList.hidden = !row.open;
}
function toolGroupNode() {
  const row = el("article", "msg tool tool-group");
  const toggle = button("", "tool-group-toggle", () => setToolGroupOpen(row, !row.open));
  const icon = el("span", "tool-group-icon");
  icon.setAttribute("aria-hidden", "true");
  const chevron = el("span", "tool-group-chevron");
  chevron.setAttribute("aria-hidden", "true");
  row.toolTitle = el("span", "tool-group-title");
  row.toolKinds = el("span", "tool-group-kinds");
  toggle.append(icon, row.toolTitle, row.toolKinds, chevron);
  row.toolToggle = toggle;
  row.toolList = el("div", "tool-group-list");
  row.append(toggle, row.toolList);
  setToolGroupOpen(row, false);
  // The long-press menu copies every record of the group.
  row.messageItem = { key: "", message: { role: "tool", text: "", ts: null }, row, role: "tool", truncated: false,
    group: true, items: [] };
  const more = button("", "msg-more", () => openMessageMenu(row));
  more.setAttribute("aria-label", "도구 실행 기록 메뉴");
  more.setAttribute("aria-haspopup", "dialog");
  more.title = "도구 실행 기록 메뉴";
  row.moreButton = more;
  row.append(more);
  return row;
}
function updateToolGroup(row, items) {
  const box = row.toolList;
  const previous = row.messageItem.items;
  // Another group can move the records while leaving the cached items intact.
  const children = box.children;
  if (previous.length === items.length && children.length === items.length &&
    previous.every((item, index) => item === items[index] && children[index] === item.row)) return;
  const title = toolGroupTitle(items);
  const kinds = toolGroupKinds(items);
  if (row.toolTitle.textContent !== title) row.toolTitle.textContent = title;
  if (row.toolKinds.textContent !== `· ${kinds}`) row.toolKinds.textContent = `· ${kinds}`;
  row.toolToggle.setAttribute("aria-label", `${title}, ${kinds}`);
  // Records already shown stay mounted, so their own open state survives.
  const nodes = items.map((item) => item.row);
  for (const child of [...box.children]) if (!nodes.includes(child)) box.removeChild(child);
  nodes.forEach((node, index) => {
    if (box.children[index] !== node) box.insertBefore(node, box.children[index] || null);
  });
  Object.assign(row.messageItem, { key: items[0].key, items, message: { role: "tool",
    text: items.map((item) => item.message.text || "").join("\n"), ts: items[0].message.ts ?? null } });
  // Every record remembers its group, for when the group's first record leaves.
  for (const item of items) item.inGroup = row;
}
// The conversation's rows with each run of tool records as one group. A group
// belongs to its first record (the same object while later records join it).
// When the server's window moves past that record, the group of a record
// still shown carries on, opened or not; one group is never drawn twice.
function toolGroupRows(list, rows) {
  const desired = [];
  const used = new Set();
  for (let index = 0; index < rows.length;) {
    if (rows[index].role !== "tool") { desired.push(rows[index++].row); continue; }
    const items = [];
    while (index < rows.length && rows[index].role === "tool") items.push(rows[index++]);
    if (!items[0].toolGroup || used.has(items[0].toolGroup)) {
      const earlier = items.map((item) => item.inGroup).filter(Boolean);
      let node = earlier.find((group) => !used.has(group));
      if (!node) {
        node = toolGroupNode();
        if (earlier.some((group) => group.open)) setToolGroupOpen(node, true);
      }
      items[0].toolGroup = node;
    }
    used.add(items[0].toolGroup);
    updateToolGroup(items[0].toolGroup, items);
    desired.push(items[0].toolGroup);
  }
  return desired;
}
// What a user bubble shows: the board's own "첨부 파일: <경로>" lines (added
// when it sends files) become chips named by the file, and "[이미지 첨부]"
// alone is left out when chips say it. No attachment path is drawn.
const ATTACHMENT_PATH_LINE = /^첨부 파일: (.+)$/;
const IMAGE_NAME = /\.(png|jpe?g|gif|webp|heic|heif|bmp|svg)$/i;
function userMessageParts(message) {
  const text = String(message?.text || "");
  const chips = attachmentMetadata(message?.attachments);
  const lines = text.split("\n");
  const names = [];
  while (lines.length) {
    const match = lines[lines.length - 1].trim().match(ATTACHMENT_PATH_LINE);
    if (!match) break;
    let path = match[1].trim();
    if (path.startsWith('"')) {
      try { path = String(JSON.parse(path)); } catch { path = path.replace(/^"|"$/g, ""); }
    }
    // A Windows PC's path separates its folders with backslashes.
    path = path.replace(/\\/g, "/");
    // Only the board's attachment store; a typed "첨부 파일: …" line stays text.
    if (!path.includes(`/${INSTANCE.attachmentsDir}/`)) break;
    names.unshift(path.slice(path.lastIndexOf("/") + 1) || "첨부파일");
    lines.pop();
  }
  for (const name of names) {
    if (chips.some((file) => file.name === name)) continue;
    const kind = IMAGE_NAME.test(name) ? "image" : "file";
    const chip = { id: null, name, type: "", size: null, kind, source: "sessionholic" };
    // A transcript chip that could not name its file takes the name from the path.
    const unnamed = chips.findIndex((file) => file.source === "native" && file.kind === kind &&
      GENERIC_ATTACHMENT_NAMES.has(String(file.name).trim().toLowerCase()));
    if (unnamed >= 0) chips[unnamed] = chip;
    else chips.push(chip);
  }
  let body = names.length ? lines.join("\n").replace(/\s+$/, "") : text;
  // Claude Code's "[Image #1]" stands for an image the chips already show.
  if (chips.some((file) => file.kind === "image")) {
    const words = body.replace(CLAUDE_IMAGE_TOKEN, " ");
    if (words !== body) body = words.trim();
  }
  if (chips.length && OUTBOX_ATTACHMENT_ONLY.has(body.trim())) body = "";
  return { body, attachments: chips };
}
// Long machine-delivered prompts often contain instructions around the task.
// Keep the exact text available without guessing which parts are the task.
function renderDeliveredText(container, text, truncated = false, { first = false } = {}) {
  const chars = Array.from(text || "");
  if (chars.length <= 700) { container.textContent = text || ""; return; }
  const details = el("details", `delivered-prompt${first ? " delivered-prompt-first" : ""}`);
  const summary = el("summary", "delivered-prompt-toggle", first ? "긴 첫 요청 · 원문 펼치기" : "긴 전달 내용 · 펼치기");
  const full = el("div", "delivered-prompt-full", text);
  details.append(summary, full);
  if (first) {
    container.append(details, el("div", "delivered-prompt-first-note", "봇의 실행 지시가 포함될 수 있습니다."));
    return;
  }
  const preview = el("div", "delivered-prompt-preview", truncated
    ? chars.slice(0, 400).join("") + "…"
    : chars.slice(0, 200).join("") + "\n\n… 중간 생략 …\n\n" + chars.slice(-400).join(""));
  container.append(details, preview);
}
function cancelHistorySearch() {
  const search = state.historySearch;
  search.run++; search.controller?.abort(); search.controller = null;
  if (search.busy) search.status = "검색을 멈췄습니다. 찾은 내용은 유지됩니다.";
  search.busy = false;
}
function renderHistorySearch() {
  const search = state.historySearch, panel = $("body-search-panel");
  if (!panel) return;
  panel.hidden = !search.mode;
  $("groups").hidden = search.mode;
  $("search-body")?.setAttribute?.("aria-pressed", String(search.mode));
  if ($("search")) {
    $("search").placeholder = search.mode ? "저장 대화 본문 검색 · 2글자 이상" : "세션·프로젝트 검색";
    $("search").setAttribute("aria-label", search.mode ? "저장 대화 본문 검색" : "세션·프로젝트·기기 검색");
  }
  if (!search.mode) return;
  $("body-search-start").disabled = search.busy || search.hits.size >= 500;
  $("body-search-start").textContent = search.cursor ? "계속 검색" : "본문 검색";
  $("body-search-stop").hidden = !search.busy;
  $("body-search-status").textContent = search.status || "모든 목록의 저장 대화 본문을 검색합니다. 검색어를 2글자 이상 입력해 주세요.";
  const results = $("body-search-results"), desired = [...search.hits.values()].map((hit) => {
    if (!hit.row) {
      hit.row = button("", "body-search-result", () => openHistoryHit(hit));
      hit.row.append(el("strong", null, hit.title || "제목 없는 대화"),
        el("span", "body-search-meta", `${hit.hostLabel || hit.source.host} · ${hit.role === "user" ? "나" : "에이전트"}${hit.ts ? " · " + clock(hit.ts) : ""}`),
        el("span", "body-search-snippet", hit.snippet));
    }
    return hit.row;
  });
  for (const row of [...results.children]) if (!desired.includes(row)) results.removeChild(row);
  desired.forEach((row, index) => { if (results.children[index] !== row) results.insertBefore(row, results.children[index] || null); });
}
async function startHistorySearch({ more = false } = {}) {
  const search = state.historySearch;
  if (search.busy || !search.mode || !state.authenticated) return;
  const query = search.query.trim();
  if (query.length < 2 || query.length > 160 || networkOffline()) {
    search.status = networkOffline() ? "연결 후 본문을 검색해 주세요." : "검색어를 2~160자로 입력해 주세요.";
    renderHistorySearch(); return;
  }
  const authEpoch = state.authEpoch, run = ++search.run;
  search.busy = true; search.controller = new AbortController();
  if (!more) { search.hits.clear(); search.errors.clear(); search.cursor = null; search.skipped = 0; }
  const current = () => authEpoch === state.authEpoch && state.authenticated && search.mode && search.run === run && search.query === query;
  search.status = "저장 대화 본문을 검색하고 있습니다…"; renderHistorySearch();
  try {
    for (let page = 0; page < 60 && current(); page++) {
      const params = new URLSearchParams({ q: query, includeRemoved: state.showRemoved ? "1" : "0", ...(search.cursor ? { cursor: search.cursor } : {}) });
      const data = await api(`/api/history/search?${params}`, { authEpoch, signal: search.controller.signal });
      if (!current()) return;
      if (data.readOnly !== true || !Array.isArray(data.hits) || data.hits.length > 60 || !Array.isArray(data.errors) ||
          !Number.isInteger(data.scanned) || !Number.isInteger(data.total) || data.scanned < 0 || data.scanned > data.total ||
          data.cursor !== null && typeof data.cursor !== "string") throw new Error("본문 검색 응답을 확인하지 못했습니다.");
      for (const hit of data.hits) {
        if (!hit?.source || !/^[a-f0-9]{64}$/.test(hit.bodyHash || "") || typeof hit.snippet !== "string" ||
            !Number.isInteger(hit.recordOffset) || hit.recordOffset < 0) throw new Error("본문 검색 결과가 올바르지 않습니다.");
        const key = JSON.stringify([hit.source, hit.bodyHash, hit.recordOffset]);
        if (!search.hits.has(key)) search.hits.set(key, hit);
        if (search.hits.size >= 500) break;
      }
      for (const error of data.errors) search.errors.set(JSON.stringify(error.source), error);
      search.skipped = (search.skipped || 0) + (data.skipped || 0);
      search.status = `${data.scanned}/${data.total}개 대화 확인 · ${search.hits.size}개 메시지 찾음` +
        (search.errors.size ? ` · ${search.errors.size}개 대화는 연결·저장 기록을 확인해야 합니다.` : "") +
        (search.skipped ? " · 읽지 못한 기록 일부가 있습니다." : "");
      if (data.cursor && data.cursor === search.cursor) throw new Error("검색 위치가 진행되지 않아 중단했습니다.");
      search.cursor = data.cursor; renderHistorySearch();
      if (!search.cursor || search.hits.size >= 500) break;
    }
    if (current() && search.hits.size >= 500) search.status += " 결과가 많아 500개까지만 표시합니다. 검색어를 좁혀 주세요.";
    else if (current() && search.cursor) search.status += " 계속 검색으로 이전 기록을 이어서 확인할 수 있습니다.";
  } catch (err) {
    if (current() && !err.unauthorized && !err.staleAuth && err.name !== "AbortError") {
      if (err.code === "history_catalog_changed") search.cursor = null;
      search.status = `${err.message} 찾은 내용은 유지됩니다.`;
    }
  } finally {
    if (search.run === run && authEpoch === state.authEpoch) { search.busy = false; renderHistorySearch(); }
  }
}
async function readArchivedHit(hit) {
  const search = state.historySearch, authEpoch = state.authEpoch;
  const key = JSON.stringify([hit.source, hit.bodyHash, hit.recordOffset]);
  const current = () => state.authenticated && state.authEpoch === authEpoch && search.mode && search.hits.get(key) === hit;
  if (!current() || !hit.row || hit.row.disabled) return;
  if (hit.preview) {
    hit.preview.remove();
    hit.preview = null;
    return;
  }
  hit.row.disabled = true;
  try {
    const params = new URLSearchParams({ ...questionSource(hit.source), bodyHash: hit.bodyHash,
      offset: String(hit.recordOffset), textOffset: "0", recent: "0" });
    const data = await api(`/api/history/message?${params}`, { authEpoch });
    if (!current()) return;
    if (data.readOnly !== true || data.error || data.bodyHash !== hit.bodyHash || data.recordOffset !== hit.recordOffset ||
        data.textOffset !== 0 || typeof data.text !== "string" || data.text.length > 131072) throw new Error();
    hit.preview = el("span", "body-search-snippet", (data.nextTextOffset == null ? "읽기 전용" : "읽기 전용 · 앞부분") + " · 접기\n" + data.text);
    hit.row.append(hit.preview);
  } catch {
    if (current()) toast("이 기록을 열 수 없습니다. 접근 권한과 저장 상태를 확인해 주세요.");
  } finally { hit.row.disabled = false; }
}
function openHistoryHit(hit) {
  if (!state.authenticated) return;
  const s = allSessions().find((row) => chatKey(sourceOf(row)) === chatKey(hit.source) &&
    (!hit.source.sessionId || row.sessionId === hit.source.sessionId));
  if (!s) return readArchivedHit(hit);
  const entry = chatEntry(s); entry.historyPreview = { ...hit, item: null };
  prepareSessionListFor(s); select(s.key);
  queueMicrotask(() => {
    if (!currentChat(entry) || !entry.historyPreview) return;
    historyPreviewRow(s, entry); refreshConversationView(entry);
    loadLongMessage(s, entry.historyPreview.item);
  });
}
function longMessageControls(s, entry, item) {
  if (!entry || !['user', 'assistant'].includes(item.role) || !item.message.truncated && !item.history) return;
  const hash = item.message.bodyHash;
  const identity = conversationIdentity(s);
  if (item.longEntry && item.longEntry !== entry || item.longIdentity && item.longIdentity !== identity) {
    item.row.removeChild(item.longControls); item.longControls = null; item.longSignature = null;
  }
  item.longEntry = entry;
  item.longIdentity = identity;
  if (!item.longControls) {
    const bar = el("div", "msg-long-controls");
    item.longStatus = el("span", "msg-long-status"); item.longStatus.setAttribute("role", "status");
    item.longLoad = button("전체 보기", "secondary", () => loadLongMessage(s, item));
    item.longFold = button("접기", "secondary", () => {
      const cached = entry.fullMessages.get(hash);
      if (!cached) return;
      cached.controller?.abort(); cached.run++; cached.busy = false; cached.visible = false;
      longMessageControls(s, entry, item);
    });
    bar.append(item.longStatus, item.longLoad, item.longFold); item.row.append(bar); item.longControls = bar;
  }
  const full = entry.fullMessages.get(hash);
  const visible = full?.visible && !!full.text;
  item.displayMessage = visible ? { ...item.message, text: full.text, truncated: !full.complete } : null;
  item.truncated = visible ? !full.complete : item.message.truncated === true;
  item.longLoad.hidden = !!(visible && full.complete);
  item.longLoad.disabled = !!full?.busy;
  item.longLoad.textContent = full?.busy ? "불러오는 중…" : full?.text && !full.complete ? "다음 부분 불러오기" : "전체 보기";
  item.longFold.hidden = !full?.visible && !full?.busy;
  item.longStatus.textContent = full?.error || (full?.busy ? "저장된 본문을 읽고 있습니다." : visible && !full.complete
    ? `${Array.from(full.text).length.toLocaleString()}자를 불러왔습니다.` : visible ? "전체 본문" : "");
  item.longStatus.hidden = !item.longStatus.textContent;
  if (item.truncatedNote) item.truncatedNote.hidden = !!visible;
  const signature = JSON.stringify([!!visible, visible ? full.text : null, visible ? full.complete : null]);
  if (item.longSignature !== signature) {
    item.longSignature = signature;
    const message = item.displayMessage || item.message;
    item.bubble.replaceChildren();
    if (item.role === "assistant" && typeof MessageFormat !== "undefined")
      MessageFormat.render(item.bubble, message.text || "", { onCopy: (text) => copyText(text, "코드를 복사했습니다.") });
    else if (item.role === "user") {
      const shown = userMessageParts(message);
      if (item.delivered && !visible) {
        if (shown.body) renderDeliveredText(item.bubble, shown.body, message.truncated === true, { first: item.firstBotPrompt });
        if (shown.attachments.length) item.bubble.append(attachmentGroup(shown.attachments, `첨부 ${shown.attachments.length}개`, { showCaption: false }));
      } else if (shown.attachments.length) {
        if (shown.body) item.bubble.append(el("span", "msg-body", shown.body));
        item.bubble.append(attachmentGroup(shown.attachments, `첨부 ${shown.attachments.length}개`, { showCaption: false }));
      } else item.bubble.textContent = shown.body;
    }
    else item.bubble.textContent = message.text || "";
  }
}
async function loadLongMessage(s, item) {
  const entry = chatEntry(s), hash = item.message.bodyHash, authEpoch = state.authEpoch;
  if (!currentChat(entry) || networkOffline()) return;
  if (!/^[a-f0-9]{64}$/.test(hash || "")) {
    toast("메시지 정보를 갱신합니다. 다시 전체 보기를 눌러 주세요.");
    loadDetail(s, true); return;
  }
  let full = entry.fullMessages.get(hash);
  if (!full) {
    full = { text: "", complete: false, visible: true, busy: false, run: 0, scanOffset: item.message.recordOffset || 0,
      recent: !Number.isInteger(item.message.recordOffset),
      textOffset: 0, recordOffset: null, error: "", controller: null };
    entry.fullMessages.set(hash, full);
  }
  if (full.busy) return;
  full.visible = true;
  if (full.complete) { longMessageControls(s, entry, item); return; }
  full.busy = true; full.error = ""; const run = ++full.run; full.controller = new AbortController();
  const current = () => authEpoch === state.authEpoch && state.authenticated && currentChat(entry) &&
    state.chats.get(chatKey(entry.source)) === entry && full.run === run;
  longMessageControls(s, entry, item);
  try {
    for (let page = 0; page < 32 && current(); page++) {
      const params = new URLSearchParams({ ...questionSource(s), bodyHash: hash,
        offset: String(full.recordOffset ?? full.scanOffset), textOffset: String(full.textOffset), recent: full.recent ? "1" : "0" });
      const data = await api(`/api/history/message?${params}`, { authEpoch, signal: full.controller.signal });
      if (!current()) return;
      if (data.readOnly !== true) throw new Error("저장 기록 응답을 확인하지 못했습니다.");
      if (data.error) throw new Error(data.error);
      if (data.forwardFallback === true && full.recent) { full.recent = false; full.scanOffset = 0; continue; }
      if (typeof data.text === "string") {
        if (data.bodyHash !== hash || data.textOffset !== full.textOffset || !Number.isInteger(data.recordOffset) ||
            !Number.isInteger(data.fullLength) || data.fullLength < 0 || Array.from(data.text).length > 65536 ||
            data.nextTextOffset !== null && (!Number.isInteger(data.nextTextOffset) || data.nextTextOffset <= full.textOffset))
          throw new Error("본문 응답을 확인하지 못했습니다.");
        if (new TextEncoder().encode(full.text + data.text).length > 2 * 1024 * 1024) throw new Error("이 화면에서 펼칠 수 있는 길이를 넘었습니다. 원본 기록에서 확인해 주세요.");
        full.text += data.text; full.recordOffset = data.recordOffset; full.fullLength = data.fullLength;
        full.textOffset = data.nextTextOffset ?? data.fullLength; full.complete = data.nextTextOffset === null;
        break;
      }
      if (!Number.isInteger(data.nextOffset) || data.nextOffset <= full.scanOffset)
        throw new Error("저장된 본문을 찾지 못했습니다. 대화를 새로고침한 뒤 다시 시도해 주세요.");
      full.scanOffset = data.nextOffset;
      if (page === 31) full.error = "긴 기록을 계속 찾으려면 전체 보기를 다시 눌러 주세요.";
    }
  } catch (err) {
    if (current() && !err.unauthorized && !err.staleAuth && err.name !== "AbortError") full.error = err.message;
  } finally {
    if (authEpoch === state.authEpoch && full.run === run) {
      full.busy = false;
      if (currentChat(entry)) longMessageControls(s, entry, item);
    }
  }
}
function historyPreviewRow(s, entry) {
  const preview = entry?.historyPreview;
  if (!preview) return null;
  if (!preview.item) {
    const row = el("section", "history-message-preview");
    // A search hit by default; a question opened from 내 질문 says so.
    row.setAttribute("aria-label", preview.label || "검색한 저장 메시지");
    const heading = el("div", "history-preview-heading");
    heading.append(el("strong", null, preview.label || "검색한 메시지 · 저장 기록"), button("닫기", "secondary", () => {
      if (entry.historyPreview === preview) { entry.historyPreview = null; refreshConversationView(entry); }
    }));
    const bubble = el("div", "bubble"); row.append(heading, bubble);
    preview.item = { row, bubble, role: preview.role, history: true, truncated: true,
      message: { role: preview.role, text: preview.snippet, bodyHash: preview.bodyHash,
        recordOffset: preview.recordOffset, truncated: true, fullLength: preview.fullLength } };
    row.append(button("본문 복사", "secondary", () => copyText(messagePlainText(preview.item),
      preview.item.truncated ? "불러온 부분을 복사했습니다." : "전체 본문을 복사했습니다.")));
  }
  longMessageControls(s, entry, preview.item);
  return preview.item.row;
}
// The preview sits at the top of the conversation: it is brought into view, and the
// conversation stops following its end so the next read does not carry the reader away.
function showHistoryPreview(entry) {
  const list = $("messages"), row = entry.historyPreview?.item?.row;
  if (!list || !row || ![...list.children].includes(row)) return;
  list.pendingView = null;
  list.pinned = false;
  const box = rowBox(list, row);
  setMessagesScroll(list, Math.max(0, (box ? box.top : 0) - 8));
  rememberConversationView();
  renderJump();
}

// --- 내 질문: the user's own messages in this session's saved record --------------------
// The conversation shows its newest 80 questions and answers only; the ones asked before stay
// reachable here. Read when a conversation opens, when the sheet opens and a while after a
// send from here, never on the conversation's polling. Newest first, 300 a page.
const QUESTIONS_PAGE = 300;
const QUESTIONS_AFTER_SEND_MS = 4000;
const QUESTIONS_MIN_GAP_MS = 15000;
const QUESTION_PREVIEW_LABEL = "내 질문 · 저장 기록";
// A bot's conversation holds many people's messages (Slack), not this user's questions.
function questionsSupported(s) {
  return !!s && sessionCategoryOf(s) !== "bot" && !(claudeWithoutId(s) && !s.sessionId) && !window.SessionholicAcpChat?.skipsChat?.(s);
}
function questionsOf(entry, s) {
  const q = entry?.questions;
  return q && q.identity === conversationIdentity(s) && q.authEpoch === state.authEpoch ? q : null;
}
// The count on the line above the conversation ("질문 12개", "+" while more remain), or ""
// before the saved list was read or when it could not be.
function questionsCount(q) {
  const total = q?.loaded && !q.failed ? q.items.length : 0;
  return total ? `질문 ${total}개${q.complete ? "" : "+"}` : "";
}
// Whether the conversation on screen is a read that left older rows out (its olderOmitted).
function conversationOlderOmitted(s, entry) {
  const cached = entry?.conversation;
  return cached?.olderOmitted === true && cached.identity === conversationIdentity(s) &&
    cached.authEpoch === state.authEpoch;
}
// What the line above a cut conversation says; where to find the questions before it only
// while the count that opens them is shown (not for a bot, nor a device whose list is unreadable).
function conversationWindowText(s, entry) {
  const count = questionsSupported(s) ? questionsCount(questionsOf(entry, s)) : "";
  return `최근 질문·답변 ${CONVERSATION_MESSAGES}개까지 보입니다.` +
    (count ? ` 그보다 앞의 질문은 위의 '${count}'에서 찾을 수 있습니다.` : "");
}
// The saved-record reads (내 질문·전체 보기) take only host/agent/id/home/sessionId: the
// execution kind and cwd sourceOf adds for a listed Claude conversation were refused (400).
function questionSource(s) {
  const { kind, cwd, ...source } = sourceOf(s);
  return { ...source, ...(s.agent === "claude" && s.sessionId ? { sessionId: s.sessionId } : {}) };
}
const questionKey = (item) => `${item.recordOffset}:${item.bodyHash}`;
const questionText = (text) => String(text || "").replace(/\s+/g, " ").trim();
function validQuestions(data) {
  if (data?.readOnly !== true || !Array.isArray(data.questions) || data.questions.length > QUESTIONS_PAGE ||
      typeof data.complete !== "boolean" || data.before != null && !Number.isInteger(data.before))
    throw new Error("질문 목록 응답을 확인하지 못했습니다.");
  return data.questions.map((item) => {
    if (!item || !/^[a-f0-9]{64}$/.test(item.bodyHash || "") || typeof item.snippet !== "string" ||
        !Number.isInteger(item.recordOffset) || item.recordOffset < 0 || !Number.isInteger(item.fullLength) ||
        item.fullLength < 0 || item.ts != null && !Number.isFinite(item.ts))
      throw new Error("질문 목록이 올바르지 않습니다.");
    return { bodyHash: item.bodyHash, snippet: item.snippet, recordOffset: item.recordOffset,
      ts: item.ts ?? null, fullLength: item.fullLength };
  });
}
async function loadQuestions(s, { more = false } = {}) {
  const entry = chatEntry(s);
  if (!currentChat(entry) || !questionsSupported(s) || networkOffline()) return;
  let q = questionsOf(entry, s);
  // One read of a conversation's questions at a time: a second ask joins the one going.
  if (q?.loading) return q.loading;
  if (more && (!q || q.complete || !Number.isInteger(q.before))) return;
  const identity = conversationIdentity(s), authEpoch = state.authEpoch;
  if (!q) q = entry.questions = { identity, authEpoch, items: [], complete: false, before: null, loaded: false,
    failed: false, error: "", readAt: 0, loading: null, more: false, rows: new Map() };
  const params = new URLSearchParams({ ...questionSource(s), ...(more ? { before: String(q.before) } : {}) });
  const current = () => authEpoch === state.authEpoch && state.authenticated && entry.questions === q &&
    state.chats.get(chatKey(entry.source)) === entry && conversationIdentity(selectedSession()) === identity;
  q.more = more;
  q.error = "";
  q.loading = (async () => {
    try {
      // The server allows questions reads apart from 전체 보기 and body search (its own limit).
      const data = await api(`/api/history/questions?${params}`, { authEpoch });
      if (!current()) return;
      const items = validQuestions(data);
      // A page that says there is more but not where it ends is the last one: no dead button.
      const complete = data.complete || !Number.isInteger(data.before);
      if (more) {
        const seen = new Set(q.items.map(questionKey));
        q.items = q.items.concat(items.filter((item) => !seen.has(questionKey(item))));
      } else q.items = items;
      q.complete = complete;
      q.before = complete ? null : data.before;
      q.loaded = true;
      q.failed = false;
    } catch (err) {
      if (!current() || err.unauthorized || err.staleAuth) return;
      q.error = err.message;
      // Unreadable here (a Windows device's session, a record that is gone): the count goes
      // quietly. A list already read stays; the sheet says why it was not read again.
      if (!q.loaded) q.failed = true;
    } finally {
      q.loading = null;
      q.more = false;
      q.readAt = Date.now();
      if (current()) { renderQuestionPin(); renderQuestionsSheet(); }
    }
  })();
  renderQuestionsSheet();
  return q.loading;
}
// A while after a send from here, the list is read again (once for a burst of sends, and
// not sooner than QUESTIONS_MIN_GAP_MS after the last read).
function queueQuestionsRefresh(entry) {
  const s = selectedSession();
  if (!s || !currentChat(entry, s) || !questionsSupported(s)) return;
  const identity = conversationIdentity(s);
  const readAt = questionsOf(entry, s)?.readAt || 0;
  clearTimeout(entry.questionsTimer);
  entry.questionsTimer = setTimeout(() => {
    entry.questionsTimer = null;
    const shown = selectedSession();
    if (shown && currentChat(entry, shown) && conversationIdentity(shown) === identity) loadQuestions(shown);
  }, Math.max(QUESTIONS_AFTER_SEND_MS, readAt + QUESTIONS_MIN_GAP_MS - Date.now()));
}
// The newest message of the user's on screen: a send from here not in the transcript yet,
// or the conversation's last user row.
function latestShownQuestion(entry, s) {
  const sent = (entry.outbox || []).filter((item) => item.state !== "failed" && (item.text || item.attachments?.length)).at(-1);
  if (sent) return { text: sent.text || "", ts: Math.floor(sent.at / 1000), files: sent.attachments?.length || 0, sent: true };
  const list = $("messages");
  const rows = list?.conversationSource === chatKey(sourceOf(s)) ? list.conversationRows || [] : [];
  for (let index = rows.length - 1; index >= 0; index--) {
    if (rows[index].role !== "user") continue;
    const message = rows[index].message, shown = userMessageParts(message);
    return { text: shown.body, raw: message.text, ts: Number.isFinite(message.ts) ? message.ts : null,
      bodyHash: message.bodyHash || null, files: shown.attachments.length };
  }
  return null;
}
function sameQuestion(local, remote) {
  if (local.bodyHash) return local.bodyHash === remote.bodyHash;
  const a = questionText(local.raw ?? local.text), b = questionText(remote.snippet).replace(/…$/, "");
  return !!b && (a === b || b.length >= 200 && a.startsWith(b));
}
// The newer of the saved list's first question and the one on screen.
function lastQuestion(entry, s, q = questionsOf(entry, s)) {
  const local = latestShownQuestion(entry, s), remote = q?.items[0];
  if (!remote) return local;
  const saved = { text: remote.snippet, ts: remote.ts, files: 0 };
  if (!local) return saved;
  if (local.sent || sameQuestion(local, remote)) return { ...local, ts: local.ts ?? remote.ts };
  // The conversation is read more often than the list, so its question is the newer one,
  // unless both have a time and the list's is later.
  return Number.isFinite(local.ts) && Number.isFinite(remote.ts) && remote.ts > local.ts ? saved : local;
}
function questionSummary(question) {
  const text = Array.from(questionText(question.text)).slice(0, 300).join("");
  return text || (question.files ? `첨부 ${question.files}개` : "내용 없음");
}
function buildQuestionPin() {
  const pin = el("section", "question-pin");
  pin.id = "question-pin";
  pin.hidden = true;
  pin.setAttribute("aria-label", "내 마지막 질문");
  const summary = button("", "question-pin-summary", toggleQuestionPin);
  summary.id = "question-pin-summary";
  summary.setAttribute("aria-expanded", "false");
  // On a tablet the keyboard stays up while the line folds or unfolds.
  summary.addEventListener("pointerdown", (event) => { if (touchDevice() && editingText()) event.preventDefault(); });
  const time = el("span", "question-pin-time");
  time.id = "question-pin-time";
  const text = el("span", "question-pin-text");
  text.id = "question-pin-text";
  summary.append(el("span", "question-pin-label", "내 질문"), time, text);
  const count = button("", "question-pin-count", openQuestions);
  count.id = "question-pin-count";
  count.hidden = true;
  count.setAttribute("aria-haspopup", "dialog");
  pin.append(summary, count);
  return pin;
}
// The line above the conversation: shown once a question of the user's is known, its count
// once the saved list was read. Changes keep the reader's place (keepReadingPlace).
function renderQuestionPin(s = selectedSession() || null) {
  const pin = $("question-pin");
  if (!pin || !s || state.selected !== s.key || $("detail").dataset.key !== s.key) return;
  const entry = chatEntry(s);
  if (!currentChat(entry, s)) return;
  const q = questionsOf(entry, s);
  const last = questionsSupported(s) ? lastQuestion(entry, s, q) : null;
  const text = last ? questionSummary(last) : "";
  // Another question folds the line again.
  if (pin.questionText !== text) pin.expanded = false;
  const expanded = !!last && !!pin.expanded;
  const total = q?.loaded && !q.failed ? q.items.length : 0;
  const count = total ? `${questionsCount(q)} ›` : "";
  const time = last ? clock(last.ts) : "";
  const revision = JSON.stringify([!!last, text, time, count, expanded]);
  if (pin.dataset.revision === revision) return;
  keepReadingPlace(() => {
    pin.dataset.revision = revision;
    pin.questionText = text;
    pin.hidden = !last;
    setClass(pin, "is-expanded", expanded);
    const timeNode = $("question-pin-time"), textNode = $("question-pin-text"), countNode = $("question-pin-count");
    timeNode.textContent = time;
    timeNode.hidden = !time;
    textNode.textContent = text;
    $("question-pin-summary").setAttribute("aria-expanded", String(expanded));
    countNode.textContent = count;
    countNode.hidden = !count;
    countNode.setAttribute("aria-label", `내 질문 ${total}개${q?.complete ? "" : " 이상"} 모두 보기`);
  });
}
function toggleQuestionPin() {
  const pin = $("question-pin");
  if (!pin || pin.hidden) return;
  pin.expanded = !pin.expanded;
  renderQuestionPin();
}
function openQuestions() {
  const s = selectedSession();
  if (!s || !state.authenticated || !questionsSupported(s)) return;
  $("questions-dialog").dataset.identity = conversationIdentity(s);
  $("questions-eyebrow").textContent = s.title || "이 세션";
  renderQuestionsSheet({ force: true });
  sheet("questions-dialog").open();
  loadQuestions(s);
}
function closeQuestions() {
  closeSheet("questions-dialog", "question-pin-count");
}
function renderQuestionsSheet({ force = false } = {}) {
  const dialog = $("questions-dialog"), s = selectedSession();
  if (!dialog || !s || (!dialog.open && !force) || dialog.dataset.identity !== conversationIdentity(s)) return;
  const q = questionsOf(chatEntry(s), s);
  const items = q?.items || [];
  const rows = q?.rows || new Map();
  const desired = items.map((item) => {
    const key = questionKey(item);
    if (!rows.has(key)) {
      const row = button("", "questions-row", () => openQuestion(item));
      row.append(el("span", "questions-row-time", item.ts ? clock(item.ts) : "시각 미확인"),
        el("span", "questions-row-text", questionText(item.snippet) || "내용 없음"));
      rows.set(key, row);
    }
    return rows.get(key);
  });
  const list = $("questions-list"), keep = new Set(desired);
  for (const row of [...list.children]) if (!keep.has(row)) list.removeChild(row);
  desired.forEach((row, index) => { if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null); });
  $("questions-status").textContent = !q || (q.loading && !q.loaded) ? "질문을 불러오고 있습니다…"
    : q.failed ? `질문 목록을 불러오지 못했습니다. ${q.error}`.trim()
    : !items.length ? "이 세션에서 보낸 질문이 아직 없습니다."
    : `최신순 · ${items.length}개${q.complete ? "" : "+"}${q.error ? ` · ${q.error}` : ""}`;
  const more = $("questions-more");
  more.hidden = !q?.loaded || q.complete || !Number.isInteger(q.before);
  more.disabled = !!q?.loading;
  more.textContent = q?.loading && q.more ? "불러오는 중…" : "더 이전 질문 불러오기";
}
// A question from the sheet opens as the saved-record preview at the top of the
// conversation (as a body-search hit does), with its full text read from the record.
function openQuestion(item) {
  const s = selectedSession();
  if (!s || !state.authenticated) return;
  const entry = chatEntry(s);
  if (!questionsOf(entry, s)) return;
  closeQuestions();
  entry.historyPreview = { source: questionSource(s), bodyHash: item.bodyHash, role: "user", snippet: item.snippet,
    recordOffset: item.recordOffset, fullLength: item.fullLength, ts: item.ts, label: QUESTION_PREVIEW_LABEL, item: null };
  historyPreviewRow(s, entry);
  refreshConversationView(entry);
  showHistoryPreview(entry);
  return loadLongMessage(s, entry.historyPreview.item);
}
function renderMessages(s, messages, error = "", fresh = false, options = {}) {
  const list = options.list || $("messages");
  if (!list) return;
  const source = chatKey(sourceOf(s));
  const entry = options.readOnly ? null : state.chats.get(source) || null;
  const historyNotice = messages?.length ? "" : conversationHistoryNotice(s, entry);
  const previous = list.conversationSource === source ? list.conversationRows || [] : [];
  // A failed refresh never removes a conversation that was already readable.
  if (messages == null || (error && !messages.length && previous.length))
    messages = previous.map((item) => item.message);
  // Bot execution details stay in the original session; this view follows its chat.
  if (sessionCategoryOf(s) === "bot")
    messages = messages.filter((message) => ["user", "assistant"].includes(message.role));
  const selectedText = window.getSelection?.();
  const readingSelection = selectedText && !selectedText.isCollapsed &&
    (list.contains?.(selectedText.anchorNode) || list.contains?.(selectedText.focusNode));
  // Pinned (or within 50px of the end): stays at the newest message, also when the
  // list was laid out at another size (hidden, a question card, the keyboard).
  const stick = !readingSelection &&
    (list.pendingView ? list.pendingView.pinned :
      fresh || pinnedToEnd(list) || list.scrollHeight - list.scrollTop - list.clientHeight < 50);
  if (stick) list.pinned = true;
  const scroll = list.scrollTop;
  const previousKeys = new Set(previous.map((item) => item.key));
  const oldWarningHeight = list.conversationError && [...list.children].includes(list.conversationError)
    ? list.conversationError.offsetHeight || 0 : 0;
  const firstBotPrompt = sessionCategoryOf(s) === "bot" && !conversationOlderOmitted(s, entry);
  // Compare plain rows without serializing their bodies. Rich rows keep the full key.
  let overlap = 0;
  const keys = messages.map((message, index) => {
    const old = previous[index], prior = old?.plain;
    if (prior && !message.ask && !message.attachments?.length &&
        prior.text === message.text && prior.role === message.role && prior.ts === message.ts &&
        prior.truncated === message.truncated && prior.bodyHash === message.bodyHash &&
        prior.model === message.model && prior.effort === message.effort &&
        prior.first === (firstBotPrompt && index === 0 && message.role === "user")) {
      if (index === overlap) overlap++;
      return old.key;
    }
    return JSON.stringify([message.role, message.text, message.ts || null,
    attachmentMetadata(message.attachments), message.truncated === true, message.bodyHash || null,
    message.model || null, message.effort || null, firstBotPrompt && index === 0 && message.role === "user",
    message.ask ? JSON.stringify(message.ask) : null]);
  });
  // The server's window drops whole rows at its start (a question or answer
  // with the rows after it, any number at once): the rows on
  // screen are first lined up with the new ones where they overlap most, so
  // two rows with the same key (the same first command of two Codex turns,
  // which have no time) each keep their own row and tool group.
  let shift = 0;
  for (let start = 0; start < previous.length && previous.length - start > overlap; start++) {
    let length = 0;
    while (start + length < previous.length && length < keys.length && previous[start + length].key === keys[length]) length++;
    if (length > overlap) { overlap = length; shift = start; }
  }
  const available = new Map();
  for (let index = shift ? 0 : overlap; index < previous.length; index++) {
    if (index >= shift && index < shift + overlap) continue;
    const item = previous[index];
    if (!available.has(item.key)) available.set(item.key, []);
    available.get(item.key).push(item);
  }
  const rows = messages.map((message, index) => {
    const key = keys[index];
    const retained = index < overlap ? previous[shift + index] : available.get(key)?.shift();
    if (retained) { longMessageControls(s, entry, retained); return retained; }
    const role = ["user", "assistant", "tool", "system"].includes(message.role) ? message.role : "system";
    const delivered = role === "user" && ["agent", "bot"].includes(sessionCategoryOf(s));
    // A tool record is one line of its group (toolGroupNode), not a row of its own.
    if (role === "tool" && message.ask) return askRecordItem(key, message);
    if (role === "tool") return { key, message, row: toolItemNode(message), role, truncated: false, kind: toolKindOf(message) };
    const row = el("article", `msg ${role}`);
    if (role !== "system") {
      const label = el("div", "msg-label");
      label.append(el("strong", null, role === "user" ? delivered ? "전달된 요청" : "나" : AGENTS[s.agent] || "에이전트"));
      if (role === "assistant") {
        row.modelLabel = el("span", "msg-model");
        label.append(row.modelLabel);
      }
      if (message.ts) label.append(el("span", null, clock(message.ts)));
      row.append(label);
      row.msgLabel = label;
    }
    const bubble = el("div", "bubble");
    if (role === "assistant" && typeof MessageFormat !== "undefined") {
      MessageFormat.render(bubble, message.text || "", {
        onCopy: (text) => copyText(text, "코드를 복사했습니다."),
      });
    } else if (role === "user") {
      // The board's own "첨부 파일: <경로>" lines become chips, never paths.
      const shown = userMessageParts(message);
      if (delivered) {
        if (shown.body) renderDeliveredText(bubble, shown.body, message.truncated === true,
          { first: firstBotPrompt && index === 0 });
        if (shown.attachments.length) bubble.append(attachmentGroup(shown.attachments, `첨부 ${shown.attachments.length}개`, { showCaption: false }));
      } else if (shown.attachments.length) {
        if (shown.body) bubble.append(el("span", "msg-body", shown.body));
        bubble.append(attachmentGroup(shown.attachments, `첨부 ${shown.attachments.length}개`, { showCaption: false }));
      } else bubble.textContent = shown.body;
    } else bubble.textContent = message.text || "";
    row.append(bubble);
    // The server keeps at most 4,000 characters per message; say so instead of
    // letting a partial copy pass for the whole answer.
    const truncated = message.truncated === true;
    if (truncated) {
      const total = Number.isInteger(message.fullLength) ? ` · 전체 ${message.fullLength.toLocaleString()}자` : "";
      row.truncatedNote = el("p", "msg-truncated", `긴 메시지라 앞부분만 표시합니다${total}. 전체 보기로 나머지를 불러올 수 있습니다.`);
      row.append(row.truncatedNote);
    }
    // Copy, code copy, selection and the terminal live in a menu: long press
    // on touch, right click or this button (shown on hover) with a mouse.
    const item = { key, message, row, bubble, role, delivered, firstBotPrompt: firstBotPrompt && index === 0,
      truncated, truncatedNote: row.truncatedNote };
    row.messageItem = item;
    if (role !== "system" && !options.readOnly) {
      const more = button("", "msg-more", () => openMessageMenu(row));
      more.setAttribute("aria-label", "메시지 메뉴");
      more.setAttribute("aria-haspopup", "dialog");
      more.title = "메시지 메뉴";
      row.moreButton = more;
      row.append(more);
    }
    longMessageControls(s, entry, item);
    return item;
  });
  rows.forEach((item, index) => {
    const m = item.message;
    if (!item.plain && !m.ask && !m.attachments?.length)
      item.plain = { text: m.text, role: m.role, ts: m.ts, truncated: m.truncated, bodyHash: m.bodyHash,
        model: m.model, effort: m.effort, first: firstBotPrompt && index === 0 && m.role === "user" };
  });
  const sameRows = overlap === keys.length && overlap === previous.length;
  if (!sameRows) groupMessageRows(rows);
  // Only the newest answer can show the separately observed session settings; older
  // answers use their own recorded metadata and never inherit the current model.
  let latest = rows.length - 1;
  while (latest >= 0 && rows[latest].role !== "assistant") latest--;
  while (latest > 0 && sameSpeaker(rows[latest - 1], rows[latest])) latest--;
  rows.forEach((item, index) => {
    if (!item.row.modelLabel) return;
    const recorded = [item.message.model, item.message.effort].filter((value) => typeof value === "string" && value);
    const settings = index === latest && !recorded.length ? entry?.data?.modelSettings : null;
    const observed = [settings?.model, settings?.effort].filter((value) => typeof value === "string" && value);
    const parts = recorded.length ? recorded : observed;
    const prefix = recorded.length ? "" : settings?.observed === "last_response" ? "최근 응답 " : "현재 ";
    const label = parts.length ? `(${prefix}${parts.join(" · ")})` : "";
    if (item.row.modelLabel.textContent !== label) item.row.modelLabel.textContent = label;
  });
  const desired = toolGroupRows(list, rows);
  const preview = historyPreviewRow(s, entry);
  if (preview) desired.unshift(preview);
  // This board's own sends that the transcript does not show yet, then the
  // working indicator, always after the transcript.
  let tail = [];
  let working = false;
  // Transcript messages that settled one of this board's bubbles in this render.
  const claimed = new Set();
  if (entry) {
    const live = entry.data && chatKey(entry.data.route || {}) === source ? entry.data : null;
    // A Claude row without an id is never read; its listed phase still says it works.
    const observed = observedSessionRuntime(s);
    const phaseWorking = observed ? observed.phase === "working" : live ? live.phase === "working" : claudeWithoutId(s) && s.phase === "working";
    // The composer's receipt note follows a bubble that went (renderMessages
    // also runs for /api/read, which no composer update follows).
    if (settleOutbox(entry, messages, { working: phaseWorking, claimed })) updateChatComposer(entry);
    tail = outboxRows(list, entry);
    // The phase stays "working" while a background agent still runs tools after
    // its answer, so the row shows only while the conversation waits on the
    // agent: it ends with a message of the user's (one sent from here and not
    // refused or ended included), with tool records, or nothing has been read yet.
    const lastRole = (entry.outbox || []).some(outboxAwaitsAgent) ? "user" : rows.at(-1)?.role;
    working = !historyNotice && phaseWorking && (!lastRole || lastRole === "user" || lastRole === "tool" || lastRole === "ask");
    // Only an exact start (Codex's running turn) is counted; Claude's newest
    // prompt time is an approximation and shows no time.
    list.workingSince = live && live.workingSinceApprox !== true ? live.workingSince ?? null : null;
    if (working) tail.push(workingRow(list));
  }
  if (error) {
    // A Codex account without its app-server daemon: listed from its state DB, readable
    // once the daemon runs. "앱 서버 켜기" starts it on that host.
    const serverOff = !options.readOnly && s.agent === "codex" && s.appServer === "off";
    const errorKey = error + (serverOff ? "\0off" : "");
    if (!list.conversationError || list.conversationErrorText !== errorKey || list.conversationSource !== source) {
      const warning = el("div", `conversation-read-error${serverOff ? " app-server-off" : ""}`);
      warning.setAttribute("role", "status");
      warning.append(el("p", "detail-error", error));
      if (serverOff) {
        warning.append(el("p", "detail-note", "켜면 이 계정의 Codex 앱 서버가 이 기기에서 계속 실행되고, 이 계정의 다음 Codex 세션도 같은 앱 서버를 씁니다."),
          button("앱 서버 켜기", "primary app-server-start", (event) => startAppServer(s, event?.currentTarget)));
      } else {
        warning.append(button("대화 다시 불러오기", "secondary", () => {
          if (options.retry) return options.retry();
          const current = selectedSession();
          if (current?.key === s.key) loadDetail(current, !list.conversationRows?.length);
        }));
      }
      list.conversationError = warning;
      list.conversationErrorText = errorKey;
    }
    desired.unshift(list.conversationError);
  } else {
    list.conversationError = null;
    list.conversationErrorText = "";
    if (historyNotice) {
      const note = list.conversationHistoryNotice ||= el("section", "conversation-history-notice");
      note.setAttribute("role", "status");
      if (note.dataset.notice !== historyNotice) {
        note.replaceChildren(el("strong", "", "일회성 실행 · 기록 저장 안 함"), el("p", "", historyNotice));
        note.dataset.notice = historyNotice;
      }
      desired.unshift(note);
    } else if (claudeWithoutId(s) && !s.sessionId) {
      // One explanation instead of a read error here and another in the composer.
      list.conversationUnreadable ||= el("p", "group-empty conversation-unreadable", CLAUDE_UNREADABLE);
      desired.unshift(list.conversationUnreadable);
    } else if (!rows.length && !tail.length) {
      list.conversationEmpty ||= el("p", "group-empty", "저장된 대화를 아직 찾지 못했습니다.");
      desired.push(list.conversationEmpty);
    }
  }
  // The read left older rows out (the server's olderOmitted): say so above the conversation.
  if (conversationOlderOmitted(s, entry)) {
    const notice = list.conversationWindowNotice ||= el("p", "conversation-window-notice");
    const text = conversationWindowText(s, entry);
    if (notice.textContent !== text) notice.textContent = text;
    desired.unshift(notice);
  }
  desired.push(...tail);
  // Keep the live card mounted as rows change around it, including during IME composition.
  if (list.promptCard) desired.push(list.promptCard);
  const sameChildren = list.children.length === desired.length &&
    desired.every((child, index) => list.children[index] === child);
  // While reading back, the first row on screen that stays keeps its place:
  // rows dropped above it (the server's window moving during a turn) or
  // a grown tool group no longer push the text being read up.
  const keep = new Set(desired);
  let anchor = null;
  let anchorOffset = 0;
  if (!stick && !sameChildren) {
    for (const child of [...list.children]) {
      if (!keep.has(child)) continue;
      const box = rowBox(list, child);
      if (!box) break;
      if (box.top + box.height > list.scrollTop) {
        anchor = child;
        anchorOffset = box.top - list.scrollTop;
        break;
      }
    }
  }
  // Keep unchanged text nodes mounted: mobile selections and expanded tool
  // records survive reads, including new messages appended during a turn.
  if (!sameChildren) {
    for (const child of [...list.children]) {
      if (!keep.has(child)) list.removeChild(child);
    }
    for (let index = 0; index < desired.length; index++) {
      if (list.children[index] !== desired[index])
        list.insertBefore(desired[index], list.children[index] || null);
    }
  }
  list.conversationSource = source;
  list.conversationRows = rows;
  const warningHeight = error ? list.conversationError.offsetHeight || 0 : 0;
  const anchorBox = anchor && !stick ? rowBox(list, anchor) : null;
  if (stick) stickMessagesToEnd(list);
  else if (anchorBox) setMessagesScroll(list, anchorBox.top - anchorOffset);
  else if (!sameChildren) setMessagesScroll(list, scroll + warningHeight - oldWarningHeight);
  if (!options.readOnly) {
    if (working) tickWorking();
    else stopWorkingClock();
  }
  // While reading back, count what arrived below instead of jumping to it. A
  // row that only got its time (Codex's final answer takes its turn's end) is
  // not new, nor this board's own message that took the place of its bubble.
  if (!stick && previous.length && !sameRows) {
    const before = new Set(previous);
    const loose = (item) => JSON.stringify([item.message.role, item.message.text, attachmentMetadata(item.message.attachments)]);
    const gone = new Map();
    for (const item of previous) {
      if (rows.includes(item)) continue;
      gone.set(loose(item), (gone.get(loose(item)) || 0) + 1);
    }
    let added = 0;
    for (const item of rows) {
      if (before.has(item) || previousKeys.has(item.key)) continue;
      const replaced = gone.get(loose(item)) || 0;
      if (replaced) { gone.set(loose(item), replaced - 1); continue; }
      if (item.message.role !== "tool" && !claimed.has(item.message)) added++;
    }
    if (added) list.unread = (list.unread || 0) + added;
  } else if (stick) list.unread = 0;
  restoreConversationView(list);
  if (list.pendingView && typeof requestAnimationFrame === "function") requestAnimationFrame(() => restoreConversationView(list));
  if (options.readOnly) return;
  renderJump();
  // A new question of the user's (sent from here or read in the transcript) shows above.
  renderQuestionPin(s);
  renderWorkContext(s, entry, messages);
}

// A row's top and height in the conversation's own scrolled content, or null
// without layout. .messages is not positioned, so a row's offsetTop counts from
// an ancestor above it; the distance between the two boxes on screen (plus the
// list's scroll) does not. Without boxes (tests), offsetTop.
function rowBox(list, row) {
  const outer = list.getBoundingClientRect?.();
  const inner = row.getBoundingClientRect?.();
  if (Number.isFinite(outer?.top) && Number.isFinite(inner?.top) && Number.isFinite(inner?.height))
    return { top: inner.top - outer.top - (list.clientTop || 0) + list.scrollTop, height: inner.height };
  if (!Number.isFinite(row.offsetTop) || !Number.isFinite(row.offsetHeight)) return null;
  return { top: row.offsetTop, height: row.offsetHeight };
}

// Consecutive messages of one speaker form a group: only the first keeps the
// name and time, and the gap between them narrows (style.css: .is-cont).
// Rows are reused across reads, so this runs on every render.
const GROUP_GAP_SECONDS = 300;
function sameSpeaker(a, b) {
  if (!a || !b || a.role !== b.role || !["user", "assistant"].includes(a.role)) return false;
  if (a.role === "assistant" && ["model", "effort"].some((key) =>
    (a.message?.[key] || "") !== (b.message?.[key] || ""))) return false;
  const first = a.message?.ts;
  const next = b.message?.ts;
  // A timed row after untimed ones (Codex's final answer after its progress
  // notes, which have no time of their own) shows its name and time again.
  if (!Number.isFinite(first) && Number.isFinite(next)) return false;
  return !(Number.isFinite(first) && Number.isFinite(next) && next - first > GROUP_GAP_SECONDS);
}
function groupMessageRows(rows) {
  rows.forEach((item, index) => {
    const continued = sameSpeaker(rows[index - 1], item);
    setClass(item.row, "is-cont", continued);
    setClass(item.row, "has-next", sameSpeaker(item, rows[index + 1]));
    if (item.row.msgLabel) item.row.msgLabel.hidden = continued;
  });
}
async function copyText(text, done) {
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch {
    toast("클립보드에 접근할 수 없습니다. 메뉴의 ‘텍스트 선택’으로 골라 복사해 주세요.");
  }
}
function messagePlainText(item) {
  const message = item?.displayMessage || item?.message;
  const text = message?.text || "";
  if (item?.role === "user") return userMessageParts(message).body;
  return item?.role === "assistant" && typeof MessageFormat !== "undefined" ? MessageFormat.plainText(text) : text;
}
function messageActions(s, item) {
  const actions = [];
  const text = messagePlainText(item);
  if (item.group && text.trim()) {
    actions.push({ label: `도구 기록 ${item.items.length}개 모두 복사`, run: () => copyText(text, "도구 실행 기록을 복사했습니다.") });
  } else if (text.trim()) {
    actions.push({ label: item.truncated ? "표시된 부분 복사" : "복사", run: () => copyText(text, item.truncated
      ? "표시된 부분만 복사했습니다. 전체 보기로 나머지를 불러올 수 있습니다." : "메시지 본문을 복사했습니다.") });
  }
  const code = item.role === "assistant" && typeof MessageFormat?.codeBlocks === "function"
    ? MessageFormat.codeBlocks(item.message.text || "") : [];
  if (code.length) {
    actions.push({ label: code.length > 1 ? `코드 ${code.length}개 모두 복사` : "코드 복사",
      run: () => copyText(code.join("\n"), "코드를 복사했습니다.") });
  }
  if (text.trim() && !item.group) actions.push({ label: "텍스트 선택", run: () => selectMessageText(item.row) });
  if (chatEntry(s).data && !state.launchBusy && (!s.nativeSource || terminalForSession(s)))
    actions.push({ label: "터미널에서 보기", run: () => openChatTerminal(s) });
  return actions;
}
function openMessageMenu(row, at = null) {
  const item = row?.messageItem;
  const s = selectedSession();
  if (!item || !s || chatKey(sourceOf(s)) !== $("messages")?.conversationSource) return;
  const speaker = item.role === "user" ? "내 메시지" : item.group ? toolGroupTitle(item.items)
    : item.role === "tool" ? "도구 실행 기록" : `${AGENTS[s.agent] || "에이전트"}의 답변`;
  const preview = messagePlainText(item).replace(/\s+/g, " ").trim().slice(0, 140);
  openActionSheet({ eyebrow: item.message.ts ? clock(item.message.ts) : "", title: speaker, preview,
    actions: messageActions(s, item), at, trigger: row.moreButton || null });
}
// "텍스트 선택": the bubble becomes selectable (touch turns selection off so a
// long press opens the menu) and its text is selected for the handles.
function selectMessageText(row) {
  const bubble = row?.querySelector?.(".bubble");
  if (!bubble) return;
  setClass(row, "is-selecting", true);
  try {
    const range = document.createRange();
    range.selectNodeContents(bubble);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  } catch {
    /* the bubble stays selectable by hand */
  }
}
// Long press opens a message's menu; on phones a tap on the conversation shows
// or hides its bars. Both share the list's one set of pointer listeners.
function bindMessageGestures(list) {
  const rowOf = (target) => {
    const row = target?.closest?.(".msg");
    return row?.messageItem ? row : null;
  };
  let tap = null;
  bindPressMenu(list, rowOf, openMessageMenu, {
    onDown(event) {
      // A selection made from the menu ends when another message is touched.
      const row = rowOf(event.target);
      for (const item of list.conversationRows || [])
        if (item.row !== row && String(item.row.className || "").includes("is-selecting")) setClass(item.row, "is-selecting", false);
      // A finger on the list ends the board's own smooth scroll.
      list.autoScrollUntil = 0;
      // A touch that stops a moving list only stops it.
      const settled = Date.now() - (list.lastScrollAt || 0) >= GESTURE.scrollSettleMs;
      tap = touchDevice() && event.pointerType !== "mouse" && event.isPrimary !== false && settled
        ? { id: event.pointerId, x: event.clientX, y: event.clientY, at: Date.now(), target: event.target } : null;
    },
    onMove(event) {
      if (tap && event.pointerId === tap.id &&
          Math.hypot((event.clientX || 0) - tap.x, (event.clientY || 0) - tap.y) > GESTURE.tapSlopPx) tap = null;
      return false;
    },
    onUp(event, cancelled, fired) {
      const down = tap;
      tap = null;
      // While typing, the input's folded layout stays; a scroll ends in pointercancel.
      if (cancelled || chatTyping() || !isChromeTap(down, event, { fired })) return;
      toggleChrome();
    },
  });
}
function updateReadNotice(data) {
  const pane = $("detail");
  let note = pane.querySelector(".stale-notice");
  if (!data.stale) return;
  if (!note) {
    note = el("div", "stale-notice");
    pane.querySelector(".detail-head").after(note);
  }
  note.textContent = `기기에 연결되지 않아 ${data.fetchedAt ? `${ago(data.fetchedAt)} 저장한` : "저장된"} 대화를 표시합니다. 실행 상태는 연결 후 확인해 주세요.`;
}

// Mobile browser Back moves history before notifying the page. Keep one root entry
// available so an open dialog can consume Back and the first root Back can warn.
const MOBILE_BACK_EXIT_MS = 2200;
let mobileExitTimer = null, mobileDialogOrder = [];
function mobileBackEnabled() {
  const nav = globalThis.navigator;
  return !window.SessionholicWorkspace?.embedded &&
    (/Android/i.test(String(nav?.userAgent || "")) || (phoneLayout() && (nav?.standalone === true || window.matchMedia?.("(display-mode: standalone)")?.matches)));
}
function armMobileRootBack() {
  if (!mobileBackEnabled()) return;
  const entry = window.history.state;
  if (!entry?.[INSTANCE.historyKey] || entry.view !== "list" || entry.mobileRootGuard || state.detailShown || state.terminalVisible) return;
  window.history.pushState({ ...entry, mobileRootGuard: true }, "");
  state.historyCursor = window.history.state;
}
function cancelMobileExit() {
  if (mobileExitTimer === null) return;
  clearTimeout(mobileExitTimer); mobileExitTimer = null;
  armMobileRootBack();
}
function dismissLocalMobileOverlay() {
  if (state.dictation && !$('dictation-overlay')?.hidden) {
    state.dictation.sendWhenDone = null;
    stopDictation({ field: state.dictation.field });
    return true;
  }
  const open = [...(document.querySelectorAll?.("dialog[open]") || [])].filter((dialog) => dialog.open);
  if (!open.length) {
    if (state.quickRepliesOpen) { closeQuickReplies(); return true; }
    return false;
  }
  const focused = document.activeElement?.closest?.("dialog[open]");
  const dialog = [...mobileDialogOrder].reverse().find((item) => open.includes(item)) || (open.includes(focused) ? focused : open[open.length - 1]);
  const event = new Event("cancel", { cancelable: true });
  if (dialog.dispatchEvent(event) && dialog.open) dialog.close();
  return true;
}
function handleMobileHistoryBack(event) {
  if (!mobileBackEnabled()) return false;
  const previous = state.historyCursor;
  if (!previous?.[INSTANCE.historyKey]) return false;
  if (dismissLocalMobileOverlay() || window.SessionholicWorkspace?.dismissActiveDialog?.()) {
    window.history.pushState(previous, "");
    state.historyCursor = window.history.state;
    return true;
  }
  if (previous.mobileRootGuard && !event.state?.mobileRootGuard && previous.view === "list") {
    state.historyCursor = event.state;
    if (previous.sessionholicGoals?.tab === "goals") {
      window.SessionholicGoals?.openTab?.("sessions", { history: false, clearSelection: true });
      armMobileRootBack();
    } else {
      toast("한 번 더 뒤로 가면 나갑니다.");
      clearTimeout(mobileExitTimer);
      mobileExitTimer = setTimeout(() => { mobileExitTimer = null; armMobileRootBack(); }, MOBILE_BACK_EXIT_MS);
    }
    return true;
  }
  return false;
}
function initMobileBack() {
  if (!mobileBackEnabled()) return;
  armMobileRootBack();
  document.addEventListener("pointerdown", cancelMobileExit, true);
  document.addEventListener("keydown", (event) => { if (event.key !== "Escape") cancelMobileExit(); }, true);
  if (typeof MutationObserver === "function") {
    new MutationObserver((changes) => {
      for (const { target } of changes) {
        if (target.tagName !== "DIALOG") continue;
        mobileDialogOrder = mobileDialogOrder.filter((dialog) => dialog !== target);
        if (target.open) { mobileDialogOrder.push(target); cancelMobileExit(); }
      }
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["open"], subtree: true });
  }
}
window.SessionholicMobileBack = { record: () => { if (mobileBackEnabled()) state.historyCursor = window.history.state; }, prepare: cancelMobileExit };

function navigateView(view, replace = false, extra = {}) {
  if (!replace && view !== "list") cancelMobileExit();
  let current = window.history.state;
  if (mobileStartOnList() && !replace && view !== "list" &&
      (!current?.[INSTANCE.historyKey] || !Number.isInteger(current.listDepth) ||
       current.view !== "list" && current.listDepth <= 0)) {
    navigateView("list", true);
    current = window.history.state;
  }
  if (!replace && current?.[INSTANCE.historyKey] && current.view === view) return;
  // `notice` belongs to the one entry a notification opened.
  const { notice, mobileRootGuard, ...kept } = current || {};
  const depth = view === "list" ? 0 : replace ? (current?.listDepth || 0)
    : current?.[INSTANCE.historyKey] && Number.isInteger(current.listDepth) ? current.listDepth + 1 : 0;
  const navigationId = replace && current?.[INSTANCE.historyKey] && current.navigationId ? current.navigationId : requestId();
  const parentDetailId = view === "terminal" && current?.[INSTANCE.historyKey] && current.view === "detail" ? current.navigationId : null;
  window.history[replace ? "replaceState" : "pushState"](
    { ...kept, ...extra, ...(replace && view === "list" && mobileRootGuard ? { mobileRootGuard: true } : {}), [INSTANCE.historyKey]: true, view, listDepth: depth, navigationId, parentDetailId },
    "",
  );
  // A new entry drops the entries ahead of it, in the browser and for forward swipes.
  if (!replace) state.forwardEntries.length = 0;
  state.historyCursor = window.history.state;
  state.launchNavigationEntries?.add(navigationId);
}
function backToList() {
  // The list stepped aside for a docked terminal: back brings it, the terminal steps aside.
  if (state.dockSolo) {
    backFromTerminal();
    return;
  }
  rememberConversationView();
  if (!state.selectedBotRequest && window.SessionholicGoals?.backFromSession?.()) return;
  stopChatPolling();
  if (
    window.history.state?.[INSTANCE.historyKey] &&
    window.history.state.view === "detail" &&
    (!mobileStartOnList() || window.history.state.listDepth > 0)
  )
    window.history.back();
  else {
    setDetailShown(false, { direction: "pop", focus: true });
    if (mobileStartOnList()) { navigateView("list", true); window.SessionholicWorkspace?.showList?.(); }
  }
}
function backFromTerminal() {
  if (state.inlineTerminal) { leaveInlineTerminal(); return; }
  // Opening beside the board replaces its history entry; a fresh page has no entry to go
  // back to. Hiding that pane is local and keeps the conversation and run available.
  if (state.docked) {
    undock();
    return;
  }
  if (
    window.history.state?.[INSTANCE.historyKey] &&
    window.history.state.view === "terminal" &&
    (!mobileStartOnList() || window.history.state.listDepth > 0)
  )
    window.history.back();
  else {
    returnToBoard({ selectLaunchedSource: !mobileStartOnList() });
    if (mobileStartOnList()) {
      setDetailShown(false); navigateView("list", true); window.SessionholicWorkspace?.showList?.();
    }
  }
}
// Forward swipes need the entries this page left by going back (the browser lists none):
// one step back remembers the entry it left, one step forward to it forgets it, and
// anything else (a jump, a closed terminal, an entry the board did not make) starts over.
function noteHistoryMove(next) {
  const previous = state.historyCursor;
  const entries = state.forwardEntries;
  const ours = (entry) => !!entry?.[INSTANCE.historyKey] && Number.isInteger(entry.listDepth);
  if (!ours(previous) || !ours(next)) entries.length = 0;
  else if (next.listDepth === previous.listDepth - 1 && !state.closedTerminalNavigation &&
      !state.closedHistory?.has(previous.navigationId)) entries.push(previous);
  else if (next.listDepth === previous.listDepth + 1 && entries[entries.length - 1]?.navigationId === next.navigationId)
    entries.pop();
  else entries.length = 0;
}

// --- Edge swipes: back and forward from the screen's edges ---------------------
// An iOS home-screen app has no browser swipe: a drag from the left edge goes back (a
// phone conversation to the list, a terminal covering the board to what it covered) and
// one from the right edge goes forward to a screen this page left by going back. The
// screen on top follows the finger over the one beneath (style.css "Edge swipes");
// released past half the screen or flicked, the slide finishes and the usual back
// (backToList, backFromTerminal) or history.forward() runs without a second slide.
// Safari tabs keep their own edge swipe and Android its back button.
function edgeSwipeEnabled() {
  return state.edgeSwipe === true || (globalThis.navigator?.standalone === true && touchDevice());
}
// The swipe a touch at x on a screen `width` wide starts: "back" at the left edge, "forward"
// at the right one, or null. back/forward: whether this screen has somewhere to go.
function edgeSwipeStart({ x = 0, width = 0, back = false, forward = false } = {}) {
  if (back && x >= 0 && x <= GESTURE.edgeBackPx) return "back";
  if (forward && width > 0 && x >= width - GESTURE.edgeForwardPx && x <= width) return "forward";
  return null;
}
// What a drag from an edge is once past the slop: "swipe" (sideways, away from its edge),
// "cancel" (steeper, or toward the edge), or null while undecided.
function edgeSwipeIntent(dx, dy, direction) {
  const ax = Math.abs(dx);
  const ay = Math.abs(dy);
  if (Math.max(ax, ay) < GESTURE.pressSlopPx) return null;
  if (ax < ay * GESTURE.edgeRatio) return "cancel";
  return (direction === "back" ? dx > 0 : dx < 0) ? "swipe" : "cancel";
}
// Where a released swipe ends: "commit" or "cancel". distance: px dragged away from the
// edge; velocity: px/ms away from it (negative: back toward the edge).
function edgeSwipeRelease({ distance = 0, velocity = 0, width = 0 } = {}) {
  if (velocity <= -GESTURE.edgeFlickSpeed || distance <= GESTURE.pressSlopPx) return "cancel";
  if (velocity >= GESTURE.edgeFlickSpeed) return "commit";
  return distance >= Math.max(1, width) * GESTURE.edgeCommitRatio ? "commit" : "cancel";
}
// Px from rest of the screen on top ("over") and the one beneath ("under") once a swipe went
// `distance` of `width`: back moves the top one out to the right, forward brings the next one
// in from there; the one beneath shifts by edgeParallax, as in a slide.
function edgeSwipeOffsets(direction, distance, width) {
  const size = Math.max(1, width);
  const progress = Math.min(1, Math.max(0, distance / size));
  const back = direction === "back";
  const over = (back ? progress : 1 - progress) * size;
  const under = -(back ? 1 - progress : progress) * size * GESTURE.edgeParallax;
  return { over: Math.round(over) || 0, under: Math.round(under) || 0 };
}
function goalsShown() {
  return !!document.body?.classList?.contains?.("goals-active");
}
// The screen a back swipe leaves ("detail": a phone conversation; "terminal": a terminal
// covering the board) or null. Never past this page's first entry, nor beside a docked
// terminal; a work item's conversation sits inside its board, with no list beneath.
function edgeBackLayer() {
  const entry = window.history.state;
  if (!entry?.[INSTANCE.historyKey] || !(entry.listDepth > 0)) return null;
  if (state.terminalVisible) return boardCovered() ? "terminal" : null;
  return phoneLayout() && state.detailShown && !goalsShown() ? "detail" : null;
}
// The screen a forward swipe brings back: the last entry left by going back, when it is the
// next one and shows as it did (a phone conversation, a still open terminal that covers the
// board); null otherwise.
function edgeForwardLayer() {
  const next = state.forwardEntries[state.forwardEntries.length - 1];
  const entry = window.history.state;
  if (!next || !entry?.[INSTANCE.historyKey] || next.listDepth !== entry.listDepth + 1 || state.terminalVisible ||
      state.closedHistory?.has(next.navigationId) || typeof window.history.forward !== "function") return null;
  if (next.view === "terminal") return state.terminal && dockWidth() === 0 ? "terminal" : null;
  if (next.view !== "detail") return null;
  return phoneLayout() && !state.detailShown && !goalsShown() && (state.selected || state.selectedBotRequest) ? "detail" : null;
}
// Touches the board leaves alone: a sheet or menu is open, text is edited or selected, a
// screen is still sliding, a card's swipe is open, or a swipe is still settling.
function edgeSwipeBlocked(event) {
  if (state.edge || state.swipeOpen || document.documentElement?.dataset?.nav) return true;
  if (document.querySelector?.("dialog[open]")) return true;
  if (editingText() || event?.target?.closest?.("input, textarea, select, [contenteditable]")) return true;
  try {
    const selection = window.getSelection?.();
    return !!selection && selection.isCollapsed === false;
  } catch {
    return false;
  }
}
const EDGE_CLASSES = ["edge-peek", "edge-settling", "edge-over-detail", "edge-over-terminal"];
function showEdgeSwipe(swipe, distance) {
  swipe.distance = distance;
  const { over, under } = edgeSwipeOffsets(swipe.direction, distance, swipe.width);
  const style = document.documentElement?.style;
  style?.setProperty?.("--edge-over-x", `${over}px`);
  style?.setProperty?.("--edge-under-x", `${under}px`);
}
function startEdgePeek(swipe) {
  state.edge = swipe;
  swipe.phase = "drag";
  const classes = document.body?.classList;
  classes?.add("edge-peek");
  classes?.add(`edge-over-${swipe.layer}`);
  // The list beneath a phone conversation shows as it will after going back; the
  // conversation floats over it until the swipe ends.
  if (swipe.layer === "detail") classes?.remove("show-detail");
  showEdgeSwipe(swipe, 0);
}
function endEdgePeek() {
  const swipe = state.edge;
  if (!swipe) return;
  state.edge = null;
  clearTimeout(swipe.timer);
  const classes = document.body?.classList;
  for (const name of EDGE_CLASSES) classes?.remove(name);
  if (swipe.layer === "detail" && state.detailShown) classes?.add("show-detail");
  const style = document.documentElement?.style;
  style?.removeProperty?.("--edge-over-x");
  style?.removeProperty?.("--edge-under-x");
}
// A released swipe finishes its slide either way; a committed one then navigates.
function settleEdgeSwipe(swipe, outcome) {
  if (state.edge !== swipe) return;
  swipe.phase = "settle";
  clearTimeout(swipe.timer);
  document.body?.classList?.add("edge-settling");
  showEdgeSwipe(swipe, outcome === "commit" ? swipe.width : 0);
  const done = () => {
    if (state.edge !== swipe) return;
    if (outcome === "commit") commitEdgeSwipe(swipe);
    else endEdgePeek();
  };
  if (prefersReducedMotion()) done();
  else swipe.timer = setTimeout(done, GESTURE.edgeSettleMs);
}
// Navigates with the screens already in place: popstate (or a change made at once) shows
// the new screen without a slide and ends the swipe. With no entry to go to (no popstate),
// the screens slide back.
const EDGE_HISTORY_WAIT_MS = 1000;
function commitEdgeSwipe(swipe) {
  swipe.phase = "commit";
  swipe.timer = setTimeout(() => {
    if (state.edge !== swipe) return;
    state.forwardEntries.length = 0;
    settleEdgeSwipe(swipe, "cancel");
  }, EDGE_HISTORY_WAIT_MS);
  if (swipe.direction === "forward") window.history.forward();
  else if (swipe.layer === "terminal") backFromTerminal();
  else backToList();
  if (state.edge === swipe && swipe.direction === "back" &&
      !(swipe.layer === "terminal" ? state.terminalVisible : state.detailShown)) endEdgePeek();
}
// Document listeners in the capture phase, before the terminal's scroll, the pull to refresh
// and the lists. A touch only becomes a swipe in touchmove (its start stays a tap for the back
// button or a bubble under it); from then on the page does not scroll and nothing else sees it.
function bindEdgeSwipe(root) {
  let drag = null;
  const screenWidth = () => window.innerWidth || document.documentElement?.clientWidth || 0;
  // A swipe on screen springs back; one still undecided is forgotten.
  const drop = () => {
    const current = drag;
    drag = null;
    if (current && state.edge === current && current.phase === "drag") settleEdgeSwipe(current, "cancel");
  };
  root.addEventListener("touchstart", (event) => {
    // A second finger (a pinch) ends the swipe.
    if (drag) {
      drop();
      return;
    }
    if (event.touches?.length !== 1 || !edgeSwipeEnabled() || edgeSwipeBlocked(event)) return;
    const { clientX: x, clientY: y } = event.touches[0];
    const width = screenWidth();
    const back = x <= GESTURE.edgeBackPx ? edgeBackLayer() : null;
    const forward = x >= width - GESTURE.edgeForwardPx ? edgeForwardLayer() : null;
    const direction = edgeSwipeStart({ x, width, back: !!back, forward: !!forward });
    if (!direction) return;
    drag = { direction, layer: direction === "back" ? back : forward, x, y, width, distance: 0, phase: null,
      samples: [[Date.now(), x]] };
  }, { capture: true, passive: true });
  root.addEventListener("touchmove", (event) => {
    if (!drag) return;
    if (event.touches?.length !== 1) {
      drop();
      return;
    }
    // Ended by a history change meanwhile.
    if (drag.phase && state.edge !== drag) {
      drag = null;
      return;
    }
    const touch = event.touches[0];
    const dx = touch.clientX - drag.x;
    if (!drag.phase) {
      const intent = edgeSwipeIntent(dx, touch.clientY - drag.y, drag.direction);
      if (!intent) return;
      // Steeper, the wrong way, or already a scroll (no longer cancelable): not a swipe.
      if (intent === "cancel" || event.cancelable === false || edgeSwipeBlocked(event)) {
        drag = null;
        return;
      }
      startEdgePeek(drag);
    }
    drag.samples.push([Date.now(), touch.clientX]);
    if (drag.samples.length > 6) drag.samples.shift();
    showEdgeSwipe(drag, Math.max(0, drag.direction === "back" ? dx : -dx));
    if (event.cancelable) event.preventDefault();
    event.stopPropagation?.();
  }, { capture: true, passive: false });
  const lift = (event, cancelled) => {
    const current = drag;
    if (!current || event?.touches?.length) return;
    drag = null;
    if (state.edge !== current || current.phase !== "drag") return;
    // The lifted finger does not also tap what is under it.
    state.edgeClickUntil = Date.now() + 400;
    const now = Date.now();
    const recent = current.samples.filter(([time]) => now - time < 100);
    const moved = recent.length >= 2
      ? (recent[recent.length - 1][1] - recent[0][1]) / Math.max(1, recent[recent.length - 1][0] - recent[0][0]) : 0;
    const velocity = current.direction === "back" ? moved : -moved;
    settleEdgeSwipe(current, cancelled ? "cancel"
      : edgeSwipeRelease({ distance: current.distance, velocity, width: current.width }));
  };
  root.addEventListener("touchend", (event) => lift(event, false), { capture: true, passive: true });
  root.addEventListener("touchcancel", (event) => lift(event, true), { capture: true, passive: true });
  root.addEventListener("click", (event) => {
    if (Date.now() >= state.edgeClickUntil) return;
    state.edgeClickUntil = 0;
    event.preventDefault();
    event.stopPropagation();
  }, true);
}

function capsHost(name) {
  return state.capabilities?.hosts?.find((h) => h.name === name);
}
function capsAgent(host, agent) {
  return capsHost(host)?.agents?.find((a) => a.id === agent);
}
function accountDisplay(profile, fallback) {
  if (profile?.label) return profile.label;
  if (profile?.scopeLabel && profile?.accountLabel) return `${profile.scopeLabel} · ${profile.accountLabel}`;
  if (profile?.accountLabel) return profile.accountLabel;
  if (typeof fallback === "string" && fallback && !/^(?:\.codex|codex:|\.claude)/.test(fallback)) return fallback;
  return "현재 계정 설정";
}
const CODEX_PLANS = { free: "Free", go: "Go", plus: "Plus", pro: "Pro", prolite: "Pro Lite", promax: "Pro Max",
  team: "Team", business: "Business", enterprise: "Enterprise", edu: "Edu" };
// The account a Codex home is signed in to, as its daemon said (collector login): its email and
// plan; an API key or another kind by name. Empty when not known (a PC, an older Codex).
function codexLoginLabel(login) {
  if (!login || typeof login !== "object") return "";
  if (login.kind === "apiKey") return "API 키";
  if (typeof login.email !== "string" || !login.email) return "";
  return [login.email, CODEX_PLANS[login.plan] || ""].filter(Boolean).join(" · ");
}
function sessionAccountLabel(s) {
  // A Codex session names the account its home actually runs on, before the setting's name.
  const login = s.agent === "codex" ? codexLoginLabel(s.login) : "";
  if (login) return login;
  const profile = capsAgent(s.host, s.agent)?.accounts?.find((account) => account.id === accountOf(s));
  return accountDisplay(profile, s.account);
}
function accountRouteKey(s) {
  return JSON.stringify([s.host, s.agent, accountOf(s)]);
}
function targetLabel(route) {
  if (!route) return "";
  const host = capsHost(route.host);
  const agent = capsAgent(route.host, route.agent);
  const account = agent?.accounts?.find((a) => a.id === route.account);
  return [
    host?.label || route.host,
    agent?.label || AGENTS[route.agent] || route.agent,
    accountDisplay(account, route.account),
  ]
    .filter(Boolean)
    .join(" · ");
}
function hostLabel(name) {
  return capsHost(name)?.label || name || "대상 기기";
}
function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes}B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = "B";
  for (const next of units) {
    value /= 1024;
    unit = next;
    if (value < 1024 || next === "TB") break;
  }
  return `${value.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}${unit}`;
}
async function preparePlan({ resume = false, inline = false } = {}) {
  const s = selectedSession();
  if (!s) return;
  if (chatOneShot(chatEntry(s))) { toast(ONE_SHOT_NO_INPUT); return; }
  const bot = botRequestForNative(sourceOf(s));
  if (bot) { selectBotRequest(botGroupKey(bot)); return; }
  if (state.launchBusy || $("plan-dialog").open) {
    $(state.launchBusy ? "plan-dialog" : "plan-cancel").focus();
    return;
  }
  if (resume && chatRecovery(chatEntry(s))?.action !== "resume_session") return;
  // Only the session's own host, agent and account: another device or account is no longer offered.
  const target = { host: s.host, agent: s.agent, account: accountOf(s) };
  const run = ++state.planRun;
  state.plan = null;
  state.planInline = inline ? inlineTerminalRef(s) : null;
  const inlineRef = state.planInline;
  $("plan-title").textContent = "이어서 할 준비를 확인합니다";
  $("plan-error").textContent = "";
  $("plan-body").replaceChildren(
    progress("대화와 실행 환경을 확인하고 있습니다…"),
  );
  $("plan-launch").disabled = true;
  $("plan-launch").textContent = "터미널 열기 ↗";
  $("plan-close").disabled = false;
  $("plan-cancel").disabled = false;
  sheet("plan-dialog").open();
  try {
    const plan = await api("/api/plan", {
      method: "POST",
      body: { source: sourceOf(s), target, ...(resume ? { resume: true } : {}) },
    });
    if (run !== state.planRun || !$("plan-dialog").open) return;
    if (inlineRef && !inlineTerminalCurrent(inlineRef)) { closePlan(); return; }
    state.plan = plan;
    renderPlan(s, plan, target);
    // Returning to the same session's own terminal needs no second confirmation.
    if (plan.allowed && ["attach", "reconnect"].includes(plan.mode) && !(plan.warnings || []).length)
      await launchPlan();
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth && run === state.planRun && $("plan-dialog").open) {
      $("plan-title").textContent = "준비를 완료하지 못했습니다";
      $("plan-body").replaceChildren();
      $("plan-error").textContent = err.message;
    }
  }
}
function progress(text) {
  const node = el("div", "plan-progress");
  node.append(el("span", "spinner"), el("span", null, text));
  return node;
}
function renderPlan(s, plan, target) {
  $("plan-title").textContent = plan.allowed
    ? plan.mode === "resume"
      ? "같은 세션을 다시 열까요?"
      : plan.mode === "reconnect"
      ? "열어 둔 터미널로 돌아갑니다"
      : "이 작업으로 돌아갑니다"
    : "지금은 열 수 없습니다";
  const body = $("plan-body");
  body.replaceChildren();
  const route = el("div", "plan-route");
  route.append(
    el("span", null, "현재 작업"),
    el(
      "strong",
      null,
      [s.hostLabel, AGENTS[s.agent], s.account].filter(Boolean).join(" · "),
    ),
    el("span", "plan-route-arrow", "↓"),
    el("span", null, "열 환경"),
    el("strong", null, targetLabel(target)),
  );
  body.append(route);
  if (s.cwd) {
    const commit = s.sessionCommit ? ` · 세션 기록 커밋 ${s.sessionCommit.slice(0, 12)}` : "";
    body.append(el("p", "plan-preserve", `작업 폴더 ${s.cwd}${commit}`));
  }
  if (plan.summary) body.append(el("p", "plan-summary", plan.summary));
  if (!plan.allowed && plan.reason) body.append(el("p", "error", plan.reason));
  const warningItems = [...new Set(plan.warnings || [])];
  if (warningItems.length) {
    const warningList = el("ul", "plan-warnings");
    for (const warning of warningItems)
      warningList.append(el("li", null, String(warning)));
    body.append(warningList);
  }
  body.append(el("p", "plan-preserve", "새 화면을 열어도 기존 작업 기록은 유지됩니다."));
  $("plan-launch").disabled = !plan.allowed;
  $("plan-launch").textContent =
    plan.mode === "resume"
      ? "세션 다시 열기"
      : plan.mode === "reconnect"
      ? "열어 둔 터미널로 ↗"
      : "터미널 열기 ↗";
}
function closePlan() {
  if (state.launchBusy) return;
  state.planRun++;
  state.plan = null;
  state.planInline = null;
  $("plan-dialog").close();
}
async function launchPlan() {
  if (!state.plan?.allowed || state.launchBusy) return;
  const plan = state.plan;
  const inline = state.planInline;
  if (inline && !inlineTerminalCurrent(inline)) { closePlan(); return; }
  const authEpoch = state.authEpoch;
  state.launchBusy = true;
  $("plan-launch").disabled = true;
  $("plan-close").disabled = true;
  $("plan-cancel").disabled = true;
  $("plan-error").textContent = "";
  $("plan-body").append(
    progress("터미널에 연결하고 있습니다…"),
  );
  try {
    const result = await api("/api/launch", {
      method: "POST",
      body: { planId: plan.id, requestId: requestId() }, authEpoch,
    });
    assertAuthEpoch(authEpoch);
    if (!result.terminal?.id)
      throw new Error("터미널 연결 정보를 받지 못했습니다.");
    $("plan-dialog").close();
    state.plan = null;
    state.planInline = null;
    // Its card and conversation header show "터미널 열림" at once.
    rememberTerminal(result.terminal);
    await openTerminal(result.terminal, { inline });
    assertAuthEpoch(authEpoch);
    if (result.goalLinkWarning) notice(result.goalLinkWarning);
    window.SessionholicGoals?.refresh?.();
    if (result.reused)
      toast(
        "열어 둔 터미널에 다시 연결했습니다. 새 요청은 터미널에서 이어가세요.",
      );
    refreshTerminals(authEpoch);
  } catch (err) {
    if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
      if (err.recovery) {
        const recovery = err.recovery;
        const location = hostLabel(recovery.host || plan.target?.host);
        const started = recovery.targetStarted === true ? "대상 작업이 이미 시작됐습니다." : "대상 작업이 이미 시작됐을 수 있습니다.";
        $("plan-error").textContent = `${err.message} ${location}: ${started} 다시 실행하지 말고 보드 목록을 새로고침해 대상 작업을 확인해 주세요.`;
        state.plan = null;
        if (recovery.terminal?.id) {
          const terminal = { ...recovery.terminal };
          terminal.host ||= recovery.host;
          if (!terminalInfo(terminal).nativeSource && recovery.nativeSource) terminal.nativeSource = { ...recovery.nativeSource };
          const existing = state.terminals.findIndex((item) => item.id === terminal.id);
          if (existing < 0) state.terminals.push(terminal);
          else state.terminals[existing] = { ...state.terminals[existing], ...terminal };
          renderTerminals();
        }
      } else $("plan-error").textContent = `${err.message} 원본 작업은 목록에서 다시 확인할 수 있습니다.`;
      $("plan-body").querySelector(".plan-progress")?.remove();
      $("plan-launch").disabled = true;
      $("plan-launch").textContent = "다시 검토해 주세요";
    }
  } finally {
    if (authEpoch === state.authEpoch) {
      state.launchBusy = false;
      $("plan-close").disabled = false;
      $("plan-cancel").disabled = false;
      const s = selectedSession();
      if (s) updateChatComposer(chatEntry(s));
    }
  }
}

function terminalStatus(text, connected = false, { manualReconnect } = {}) {
  state.connected = connected;
  if (connected) state.terminalManualReconnect = false;
  else if (typeof manualReconnect === "boolean") state.terminalManualReconnect = manualReconnect;
  $("terminal-status").textContent = text;
  $("terminal-status").dataset.connected = String(connected);
  for (const node of $("terminal-keys").querySelectorAll("button"))
    node.disabled = !connected || !!state.draftPaste;
  $("draft-paste").disabled = !connected || !!state.draftPaste;
  $("draft-type").disabled = !connected || !!state.draftPaste;
  $("terminal-reconnect").hidden = connected || !state.terminalAlive || !state.terminalManualReconnect;
  renderTerminalAttachments();
  syncCompactConnection();
}
function terminalInfo(terminal) {
  return { ...terminal?.metadata, ...terminal };
}
// A terminal is named after the session it runs once the board knows it (its
// nativeSource): that session's board title, a 제목 수정 alias included. A
// "새 세션" terminal that names no session keeps its launcher label with the
// time it opened, so several of them stay apart.
// sessionsOf: a caller naming many terminals at once hands one list read (once) to all of them.
function terminalTitle(terminal, fallback = "열어 둔 터미널", sessionsOf = allSessions) {
  const info = terminalInfo(terminal);
  if (info.nativeSource?.host) {
    const key = chatKey(info.nativeSource);
    const session = (isInteractiveClaudeLauncher(info) && listedLauncherClaude(terminal, sessionsOf)) ||
      sessionsOf().find((s) => chatKey(sourceOf(s)) === key);
    if (session?.title) return terminalEstimated(terminal) ? `${session.title} · 연결 추정` : session.title;
  }
  const title = info.title || fallback;
  if (info.mode === "new-session" && !info.nativeSource) {
    // What the launcher ended up running, read from its host (launcher_programs).
    const folder = String(info.programCwd || "").split("/").filter(Boolean).pop();
    if (info.program === "claude-agents") return `Claude 에이전트 목록${folder ? ` · ${folder}` : ""}`;
    const started = Number.isInteger(info.createdAt) ? ` · ${clock(info.createdAt)} 시작` : "";
    if (AGENTS[info.program]) return `${AGENTS[info.program]}${started}`;
    return `${title}${started}`;
  }
  return title;
}
// A Claude connection to an existing session: the board opens these to send or answer
// and closes them after ten unused minutes. A Codex connection the user opened stays listed.
function connectionTerminal(terminal) {
  const info = terminalInfo(terminal);
  return info.mode === "attach" && (!info.launchMode || info.launchMode === "attach") && info.agent === "claude";
}
// Two 새 세션 terminals on one host showing the same Claude agent view (same folder):
// every later one repeats the first. {terminal id: the first terminal}.
function duplicateTerminals(terminals) {
  const first = new Map(), repeats = new Map();
  const ordered = [...terminals].sort((a, b) => (terminalInfo(a).createdAt || 0) - (terminalInfo(b).createdAt || 0));
  for (const terminal of ordered) {
    const info = terminalInfo(terminal);
    if (info.mode !== "new-session" || info.program !== "claude-agents") continue;
    const key = [info.host, info.program, info.programCwd || ""].join("|");
    if (first.has(key)) repeats.set(terminal.id, first.get(key));
    else first.set(key, terminal);
  }
  return repeats;
}
// Session titles arrive with each snapshot: open terminals follow them. An open
// sheet is not rebuilt under a finger reaching for 연결 닫기; it renames on reopen.
function renameTerminals() {
  if (!$("terminals-dialog")?.open) renderTerminals();
  if (state.terminal && state.terminalVisible)
    $("terminal-title").textContent = terminalTitle(state.terminal, "진행 중인 작업");
  renderTerminalReturn();
}
function terminalCloseCopy(terminal) {
  const mode = terminal?.mode || terminal?.metadata?.mode;
  if (mode === "attach") return {
    action: "연결 닫기", title: "이 보드의 연결을 닫을까요?", danger: false,
    description: "이 보드의 연결만 닫습니다. 기존 작업에 중단 명령을 보내지 않습니다. 작업 상태는 실행 기기에서 확인하세요.",
    context: "기존 작업에 연결했습니다. 보드로 돌아가거나 브라우저를 닫아도 작업은 유지됩니다.",
    ended: "이 보드의 연결이 종료되었습니다. 기존 작업 상태는 실행 기기에서 확인하세요.",
    done: "연결을 닫았습니다. 기존 작업에 중단 명령을 보내지 않았습니다.",
  };
  if (["new-session", "resume", "handoff", "transfer"].includes(mode)) return {
    action: "터미널 닫기", title: "이 터미널을 닫을까요?", danger: true,
    description: "이 보드의 터미널을 닫습니다. 진행 중인 작업이 중단될 수 있지만 원본 작업의 종료를 보장하지는 않습니다. 작업까지 끝내려면 세션의 '실행 종료하고 정리'를 선택하세요.",
    context: "이 보드에서 연 터미널입니다. 보드로 돌아가거나 브라우저를 닫아도 터미널은 유지됩니다.",
    ended: "터미널을 닫았습니다. 원본 작업 상태는 대화에서 확인하세요.",
    done: "터미널을 닫았습니다. 원본 작업의 종료와 목록 정리는 별도로 확인해야 합니다.",
  };
  return {
    action: "터미널 닫기", title: "이 터미널을 닫을까요?", danger: true,
    description: "실행 종류를 확인하지 못했습니다. 이 터미널을 닫으면 실행 중인 작업에 영향을 줄 수 있습니다. 대화 기록은 남으며, 작업 상태는 실행 기기에서 확인하세요.",
    context: "실행 종류를 확인하지 못했습니다. 보드로 돌아가거나 브라우저를 닫아도 터미널은 유지됩니다.",
    ended: "이 터미널의 연결이 종료되었습니다. 작업 상태는 실행 기기에서 확인하세요.",
    done: "터미널을 닫았습니다. 작업 상태는 실행 기기에서 확인하세요.",
  };
}
// A run on another host: kept in that host's tmux (holdName), it outlasts a dropped connection;
// otherwise it lives in the connection itself.
function terminalHeld(terminal) {
  return !!terminalInfo(terminal).holdName;
}
// A PC Codex terminal's permissions, as the board found them once its TUI joined.
function renderTerminalPermission(terminal) {
  const notice = terminalInfo(terminal).permissionNotice;
  const line = $("terminal-permission");
  line.textContent = typeof notice === "string" ? notice : "";
  line.hidden = !line.textContent;
}
function terminalContextCopy(terminal, copy = terminalCloseCopy(terminal)) {
  const mode = terminal?.mode || terminal?.metadata?.mode;
  const host = capsHost(terminalInfo(terminal).host);
  if (terminalHeld(terminal))
    return `${copy.context} 실행 기기가 잠들거나 연결이 끊겨도 실행은 그 기기에서 계속되고, 다시 연결되면 이어서 보입니다.`;
  if (["new-session", "resume", "handoff", "transfer"].includes(mode) && host && !host.local)
    return `${copy.context} 단, 실행 기기가 잠들거나 연결이 2분 넘게 끊기면 실행이 끝납니다.`;
  return copy.context;
}
// Terminals that run their own CLI (terminal.py RUN_MODES); closing one ends its process.
const RUN_TERMINAL_MODES = ["new-session", "resume", "handoff", "transfer"];
// What an ended terminal says: why, when the board knows (closedReason), and what remains.
function terminalEndedCopy(terminal) {
  const copy = terminalCloseCopy(terminal);
  // A run of its own CLI left resting for hours (the board's idle sweep): its session ended with it.
  if (terminal?.closedReason === "released" && RUN_TERMINAL_MODES.includes(terminal?.mode || terminal?.metadata?.mode))
    return "보드가 오래 쉬던 세션을 정리했어요 · 세션 다시 열기로 같은 대화를 이어갈 수 있어요.";
  // Unread for 10 minutes, or for a minute when the board needed room for another terminal.
  if (terminal?.closedReason === "released")
    return "한동안 보지 않아 이 보드의 연결을 정리했습니다. 현재 실행 상태는 원래 대화에서 다시 확인해 주세요.";
  const host = capsHost(terminalInfo(terminal).host);
  // "connection_ended" is any end of the terminal's run: its own exit or a lost host. A held
  // run outlasts a lost host, so its end is its own.
  if (terminal?.closedReason === "connection_ended" && host && !host.local && !terminalHeld(terminal))
    return `${copy.ended} 실행 기기가 잠들었거나 2분 넘게 연결이 끊겼을 수도 있습니다.`;
  return copy.ended;
}
function terminalLaunchFailure(lines) {
  const text = (lines || []).slice(-60).join("").replace(/\s+/g, "");
  if (text.includes("선택계정과이Mac에로그인된계정이다릅니다") || text.includes("선택계정과기기에로그인된계정이다릅니다"))
    return "선택한 계정과 실행 기기의 실제 로그인 계정이 달라 시작하지 못했습니다. 새 세션에서 계정을 다시 선택하거나 해당 기기의 로그인을 확인해 주세요.";
  return "";
}
function currentTerminalLaunchFailure() {
  const info = terminalInfo(state.terminal);
  if (info.mode !== "new-session" || info.nativeSource || !state.term?.buffer?.active) return "";
  const buffer = state.term.buffer.active, lines = [];
  for (let i = Math.max(0, buffer.length - 60); i < buffer.length; i++) lines.push(buffer.getLine(i)?.translateToString(true) || "");
  return terminalLaunchFailure(lines);
}
// The listed session an ended terminal showed: by the run it attached to, else the one it was opened from.
function sessionForTerminal(terminal) {
  if (!terminal) return null;
  const info = terminalInfo(terminal);
  const listed = isInteractiveClaudeLauncher(info) && listedLauncherClaude(terminal);
  if (listed) return listed;
  const keys = [];
  if (info.nativeSource?.host) keys.push(chatKey(info.nativeSource));
  try {
    const source = JSON.parse(info.sourceKey || "null");
    if (source && typeof source === "object") keys.push(chatKey(source));
  } catch {
    /* no source recorded */
  }
  const sessions = allSessions();
  for (const key of keys) {
    const found = sessions.find((s) => chatKey(sourceOf(s)) === key);
    if (found) return found;
  }
  return null;
}
function recoveryForTerminal(terminal) {
  const info = terminalInfo(terminal);
  let source = info.nativeSource;
  if (!source) try { source = JSON.parse(info.sourceKey || "null"); } catch { /* no source */ }
  return source && recentRecoveries().find((ref) => sameRecoverySource(ref, source)) || null;
}
function showTerminalEnded() {
  clearTerminalMenu();
  const launchFailure = currentTerminalLaunchFailure();
  terminalStatus(launchFailure || terminalEndedCopy(state.terminal));
  // A session closed by its user is not resumed from the board (the plan refuses it).
  const s = state.terminal?.closedReason === "user" ? null : sessionForTerminal(state.terminal) || recoveryForTerminal(state.terminal);
  $("terminal-reopen").textContent = launchFailure ? "새 세션 다시 열기" : "이 세션 다시 열기";
  $("terminal-reopen").hidden = !launchFailure && (!s || sessionOneShot(s) || !!terminalForSession(s));
}
// Opening it again is reviewed like any new terminal (the conversation's plan sheet).
function reopenEndedTerminal() {
  const s = sessionForTerminal(state.terminal);
  if (state.launchBusy || !state.authenticated || state.terminal?.closedReason === "user") return;
  if (currentTerminalLaunchFailure()) {
    returnToBoard({ selectLaunchedSource: false }); openNewSession(); return;
  }
  if (!s) {
    const ref = recoveryForTerminal(state.terminal);
    if (!ref) return;
    returnToBoard({ selectLaunchedSource: false });
    return openRecovery(ref);
  }
  $("terminal-reopen").hidden = true;
  if (state.inlineTerminal) {
    leaveInlineTerminal({ loadChat: false });
    return preparePlan({ inline: true });
  }
  if (window.history.state?.[INSTANCE.historyKey] && window.history.state.view === "terminal") {
    // The way back is asynchronous: the board opens it once back (popstate).
    state.reopenOnReturn = s.key;
    window.history.back();
    return;
  }
  returnToBoard();
  openSessionTerminal(s);
}
function draftKey(terminal) {
  const info = terminalInfo(terminal);
  return info.sourceKey
    ? JSON.stringify([info.sourceKey, info.host || "", info.agent || "", info.account || ""])
    : info.id;
}
function terminalError(text = "") {
  $("terminal-error").textContent = text;
  $("terminal-error").hidden = !text;
}
function stopTerminalReader() {
  cancelDraftPaste();
  clearTerminalMods();
  state.terminalRun++;
  state.terminalAbort?.abort();
  state.terminalAbort = null;
  clearTimeout(state.terminalReconnectTimer);
  state.terminalReconnectTimer = null;
  state.terminalReadStartedAt = 0;
  state.connected = false;
}
function saveDraft() {
  if (state.terminal) {
    state.drafts.set(draftKey(state.terminal), $("terminal-draft").value);
    persistTerminalDraft(state.terminal);
  }
}
function cancelDraftPaste() {
  const pending = state.draftPaste;
  if (!pending) return;
  clearTimeout(pending.compositionTimer);
  pending.cancelled = true;
  pending.resolve?.(false);
  state.draftPaste = null;
}
function settleDraftComposition() {
  const pending = state.draftPaste;
  if (!pending?.resolve || pending.frameQueued) return;
  pending.frameQueued = true;
  // compositionend follows the control update; the frame also coalesces late
  // input notifications. A separate final input event is not required.
  requestAnimationFrame(() => {
    if (state.draftPaste !== pending || pending.cancelled) return;
    pending.frameQueued = false;
    if (!state.composing) pending.resolve(true);
  });
}
function startDraftComposition(event) {
  if (event?.target && event.target !== $("terminal-draft")) return;
  if (anyTerminalMod()) {
    // An input method composing (한글, say) gives no key to combine with: said, not silent.
    clearTerminalMods();
    $("draft-note").textContent = "한글 등 조합 입력에서는 보조키가 풀립니다. 영문 입력으로 바꿔 다시 눌러 주세요.";
  }
  if (state.draftPaste) {
    cancelDraftPaste();
    $("draft-note").textContent = "새 입력을 보관했습니다. 조합이 끝나면 붙여넣기를 눌러 주세요.";
    terminalStatus($("terminal-status").textContent, state.connected);
  }
  state.composing = true;
  state.compositionOwner = state.terminal?.id || null;
  saveDraft();
}
function endDraftComposition(event) {
  if (event?.target && event.target !== $("terminal-draft")) return;
  state.composing = false;
  if (state.compositionOwner && state.compositionOwner !== state.terminal?.id) {
    cancelDraftPaste();
    $("terminal-draft").value = state.drafts.get(draftKey(state.terminal)) || "";
    return;
  }
  saveDraft();
  settleDraftComposition();
}
function inputDraft(event) {
  if (event.target && event.target !== $("terminal-draft")) return;
  if (state.compositionOwner && state.compositionOwner !== state.terminal?.id &&
      (event.isComposing || /Composition/.test(event.inputType || ""))) {
    $("terminal-draft").value = state.drafts.get(draftKey(state.terminal)) || "";
    return;
  }
  if (!event.isComposing) state.compositionOwner = state.terminal?.id || null;
  state.draftRevision++;
  saveDraft();
  // Final input may arrive before the paste click, without compositionend.
  if (event.isComposing === false) {
    state.composing = false;
    settleDraftComposition();
  }
}
function prepareDraftPaste(event) {
  // Retain textarea focus until the explicit click can request an IME commit.
  event.preventDefault();
}
function clipboardFiles(clipboard) {
  const files = [...(clipboard?.files || [])];
  if (!files.length) for (const item of clipboard?.items || []) {
    if (item.kind === "file") { const file = item.getAsFile?.(); if (file) files.push(file); }
  }
  return files;
}
function terminalAttachmentSource(terminal) {
  const info = terminalInfo(terminal), source = info.nativeSource;
  if (terminalEstimated(terminal) || !source?.host || !source.id || !["codex", "claude"].includes(source.agent)) return null;
  return Object.freeze({ ...source });
}
function terminalAttachmentEntry(terminal = state.terminal) {
  if (!terminal?.id) return null;
  let entry = terminalAttachmentDrafts.get(terminal.id);
  if (!entry) {
    entry = { terminalId: terminal.id, terminal, source: null, attachments: [], uploadQueue: [], thumbs: new Map(),
      uploads: 0, sending: false, error: "", revision: 0, authEpoch: state.authEpoch };
    terminalAttachmentDrafts.set(terminal.id, entry);
  }
  entry.terminal = terminal;
  if (!entry.attachments.length && !entry.uploads) entry.source = terminalAttachmentSource(terminal);
  return entry;
}
function validTerminalAttachment(file) {
  return !!file && typeof file.id === "string" && /^[a-f0-9]{32}$/.test(file.id) &&
    typeof file.path === "string" && file.path.length <= 4096 && !/[\x00-\x1f\x7f]/.test(file.path) &&
    (/^\//.test(file.path) || /^[A-Za-z]:[\\/]/.test(file.path));
}
function terminalAttachmentMatches(entry, terminal = state.terminal) {
  const source = terminalAttachmentSource(terminal);
  return !!entry && terminal?.id === entry.terminalId && !!entry.source && !!source &&
    chatKey(entry.source) === chatKey(source);
}
function renderTerminalAttachments() {
  const box = $("terminal-attachments"), actions = $("terminal-attachment-actions");
  if (!box || !actions) return;
  const entry = state.authenticated && state.terminal ? terminalAttachmentEntry() : null;
  const count = entry ? entry.attachments.length + entry.uploadQueue.length : 0;
  const changed = box.hidden !== !count;
  box.hidden = !count; actions.hidden = !count && !entry?.error;
  if (entry) {
    renderAttachmentTiles(entry, box);
    $("terminal-attachment-status").textContent = entry.error || (entry.uploads ? "첨부를 올리고 있습니다… 글은 계속 입력할 수 있습니다."
      : count ? `첨부 ${count}/${MAX_ATTACHMENTS}개 · 보내기 전` : "");
  } else box.replaceChildren();
  const busy = !!entry?.uploads || !!entry?.sending || state.draftPaste?.id === state.terminal?.id;
  $("terminal-attachment-retry").hidden = !entry?.uploadQueue.length || busy;
  $("terminal-attachment-cancel").hidden = !entry?.uploadQueue.length || !!entry?.sending || state.draftPaste?.id === state.terminal?.id;
  $("draft-attach").disabled = !state.authenticated || !state.terminalAlive || !!entry?.sending || !!state.draftPaste;
  for (const id of ["draft-paste", "draft-type"]) $(id).disabled = !state.connected || !!state.draftPaste ||
    !!entry?.uploads || !!entry?.uploadQueue.length;
  if (changed && state.terminalVisible) requestAnimationFrame(fitTerminal);
}
async function uploadTerminalFiles(files = []) {
  if (!state.authenticated || !state.terminal || !state.terminalVisible) return;
  const entry = terminalAttachmentEntry(), authEpoch = state.authEpoch;
  const retained = () => authEpoch === state.authEpoch && state.authenticated && terminalAttachmentDrafts.get(entry.terminalId) === entry;
  if (entry.sending || state.draftPaste) return;
  if (entry.attachments.length + entry.uploadQueue.length + files.length > MAX_ATTACHMENTS) {
    entry.error = `한 번에 첨부 파일을 ${MAX_ATTACHMENTS}개까지 추가할 수 있습니다.`;
    renderTerminalAttachments(); return;
  }
  for (const file of files) {
    const key = `terminal-upload-${requestId()}`;
    attachmentThumb(entry, key, file);
    entry.uploadQueue.push({ key, file, state: "waiting", progress: null });
  }
  if (entry.uploads) { renderTerminalAttachments(); return; }
  if (!entry.uploadQueue.length) return;
  const controller = new AbortController();
  entry.uploadController = controller;
  entry.error = ""; entry.uploads = 1; renderTerminalAttachments();
  try {
    if (networkOffline()) throw new Error("오프라인입니다. 첨부는 남겨 두었습니다. 연결 후 다시 올려 주세요.");
    let terminal = state.terminals.find((item) => item.id === entry.terminalId) || entry.terminal;
    if (!terminalAttachmentSource(terminal)) {
      await refreshTerminals(authEpoch);
      if (!retained()) return;
      terminal = state.terminals.find((item) => item.id === entry.terminalId) || terminal;
    }
    const source = terminalAttachmentSource(terminal);
    if (!source || terminal.alive === false || terminal.closed) throw new Error(estimatedConversation(terminal)
      ? "이 터미널에서는 첨부할 수 없습니다. 채팅 탭의 '이 대화로 채팅 열기'를 누른 뒤 채팅에서 올려 주세요. 첨부는 남겨 두었습니다."
      : "이 터미널의 세션 연결을 확인 중입니다. 첨부는 남겨 두었습니다. 연결 뒤 다시 올려 주세요.");
    if (entry.source && chatKey(entry.source) !== chatKey(source)) throw new Error("터미널의 연결 세션이 바뀌었습니다. 이전 첨부를 제거한 뒤 다시 추가해 주세요.");
    entry.source = source;
    while (entry.uploadQueue.length && retained() && !controller.signal.aborted) {
      const item = entry.uploadQueue[0], file = item.file;
      if (networkOffline()) throw new Error("연결이 끊겼습니다. 남은 첨부를 다시 올려 주세요.");
      if (!Number.isFinite(file.size) || file.size < 1 || file.size > 20 * 1024 * 1024)
        throw new Error(`${file.name || "파일"}: 1바이트부터 20MiB까지 첨부할 수 있습니다. 올리지 않은 첨부를 취소한 뒤 다시 선택해 주세요.`);
      item.state = "uploading"; item.progress = 0; renderTerminalAttachments();
      const response = await sendUpload(file, { "Content-Type": "application/octet-stream", "X-CSRF-Token": state.csrf,
        "X-Chat-Source": encodeURIComponent(JSON.stringify(source)),
        "X-File-Name": encodeURIComponent(file.name || `clipboard-${Date.now()}.${file.type?.split("/")[1]?.replace("jpeg", "jpg") || "bin"}`) }, (ratio) => {
          item.progress = ratio; setUploadProgress(item.tile, item);
        }, { signal: controller.signal, authEpoch });
      if (!retained() || controller.signal.aborted) return;
      if (response.status === 401) { showLogin(); return; }
      const attachment = response.data?.attachment;
      if (!response.ok || !validTerminalAttachment(attachment)) throw new Error(response.data?.error || "첨부 전송을 확인하지 못했습니다. 다시 올려 주세요.");
      const thumb = entry.thumbs.get(item.key);
      if (thumb) { entry.thumbs.delete(item.key); entry.thumbs.set(attachment.id, thumb); }
      entry.attachments.push({ ...attachment, terminalSourceKey: chatKey(source) });
      entry.uploadQueue.shift(); entry.revision++;
      persistTerminalDraft(entry.terminal);
    }
  } catch (err) {
    if (retained() && !controller.signal.aborted) {
      entry.error = err.message || "첨부파일을 올리지 못했습니다. 다시 올려 주세요.";
      for (const item of entry.uploadQueue) item.state = "failed";
    }
  } finally {
    if (entry.uploadController === controller) entry.uploadController = null;
    entry.uploads = 0;
    if (retained()) renderTerminalAttachments();
  }
}
function pasteTerminalFiles(event) {
  const files = clipboardFiles(event.clipboardData);
  if (!files.length) return; // Keep native text paste and its IME/selection behavior.
  const s = selectedSession();
  if (sessionComposerTerminal(s)) {
    event.stopPropagation?.();
    pasteChat(chatEntry(s), event, $("chat-input"));
    return;
  }
  event.preventDefault(); event.stopPropagation?.();
  if (!state.authenticated || !state.terminal || !state.terminalVisible) return;
  const input = $("terminal-draft"), text = event.clipboardData?.getData?.("text/plain") || "";
  const insertText = () => {
    if (!text || state.terminal?.id !== terminalId || input !== $("terminal-draft")) return;
    const start = input.selectionStart ?? input.value.length, end = input.selectionEnd ?? start;
    input.value = input.value.slice(0, start) + text + input.value.slice(end);
    input.setSelectionRange?.(start + text.length, start + text.length);
    dictationTyped(input, { inputType: "insertFromPaste" });
    state.draftRevision++; saveDraft(); resizeDraft();
  };
  const terminalId = state.terminal.id;
  if (text && state.composing) input.addEventListener("compositionend", insertText, { once: true });
  else insertText();
  uploadTerminalFiles(files);
}
function clearTerminalAttachmentDraft(id) {
  const entry = terminalAttachmentDrafts.get(id);
  entry?.uploadController?.abort();
  if (entry) for (const key of [...entry.thumbs.keys()]) revokeThumb(entry, key);
  terminalAttachmentDrafts.delete(id);
}
function bindDraftInput(node) {
  node.addEventListener("input", (event) => {
    dictationTyped(node, event);
    inputDraft(event);
    resizeDraft();
  });
  node.addEventListener("keydown", draftKeydown);
  node.addEventListener("beforeinput", draftBeforeInput);
  node.addEventListener("compositionstart", startDraftComposition);
  node.addEventListener("compositionend", endDraftComposition);
  node.addEventListener("paste", pasteTerminalFiles);
}
// One bundled face keeps Hangul exactly two Latin cells on every device.
// System fonts remain available when the bounded first-open load fails.
const TERMINAL_FONT = '"Sessionholic Terminal", ui-monospace, SFMono-Regular, Menlo, Consolas, D2Coding, "D2Coding ligature", ' +
  '"Nanum Gothic Coding", NanumGothicCoding, "Noto Sans Mono CJK KR", "Source Han Mono K", "Sarasa Mono K", monospace';
let terminalFontsLoading = null;
let terminalFontsReady = false;
function loadTerminalFonts() {
  if (terminalFontsLoading) return terminalFontsLoading;
  const Face = globalThis.FontFace, fonts = document.fonts;
  if (typeof Face !== "function" || typeof fonts?.add !== "function") {
    terminalFontsReady = true;
    return Promise.resolve(false);
  }
  terminalFontsLoading = new Promise((resolve) => {
    let settled = false;
    const finish = (faces) => {
      if (settled) return;
      settled = true; clearTimeout(timer);
      // No font is installed after a timeout: a late change would invalidate
      // xterm's measured cell widths while someone is typing.
      try {
        if (faces) for (const face of faces) fonts.add(face);
      } catch {
        for (const face of faces || []) fonts.delete?.(face);
        faces = null;
      }
      terminalFontsReady = true;
      resolve(!!faces);
    };
    const timer = setTimeout(() => finish(null), 5000);
    try {
      const faces = [["regular", "400"], ["bold", "700"]].map(([style, weight]) =>
        new Face("Sessionholic Terminal", `url("${assetUrl(`/vendor/d2coding-${style}.woff2`)}") format("woff2")`, { weight, style: "normal" }));
      Promise.all(faces.map((face) => face.load())).then(() => finish(faces), () => finish(null));
    } catch { finish(null); }
  });
  return terminalFontsLoading;
}
function clampFontSize(size) {
  return Math.max(GESTURE.pinchMinFont, Math.min(GESTURE.pinchMaxFont, Math.round(Number(size) || TERMINAL_DEFAULT_FONT_SIZE)));
}
// A−/A+ and the pinch share one range and one stored preference.
function setTerminalFontSize(size, { persist = true } = {}) {
  const next = clampFontSize(size);
  const changed = next !== state.fontSize;
  state.fontSize = next;
  if (persist) prefs.set("fontSize", next);
  if (changed && state.term) {
    state.term.options.fontSize = next;
    // A pinch decides beside-or-covering once, at its end (endPinch).
    if (persist) redock();
    fitTerminal();
  }
  return changed;
}
function pinchFontSize(startSize, startDistance, distance) {
  if (!(startDistance > 0) || !(distance > 0)) return clampFontSize(startSize);
  return clampFontSize(startSize * (distance / startDistance));
}
function touchDistance(touches) {
  const [a, b] = [touches[0], touches[1]];
  return a && b ? Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) : 0;
}
function fitTerminal() {
  if (window.SessionholicWorkspace?.visible() === false) return;
  measureTerminalTools();
  if (!state.term || !state.terminalVisible || !state.fit) return;
  let dimensions;
  try {
    // Once the server reports its grid, keep rendering at that grid until it
    // accepts a resize. Passive viewers must not independently rewrap ANSI.
    if (state.terminalScreenSize && state.fit.proposeDimensions)
      dimensions = state.fit.proposeDimensions();
    else {
      state.fit.fit();
      dimensions = { cols: state.term.cols, rows: state.term.rows };
    }
  } catch {
    return;
  }
  if (!dimensions) return;
  const { cols, rows } = dimensions;
  // A tile can transiently have only one row during a keyboard resize.
  // Keep the last valid PTY grid until the server can accept the new size.
  if (!Number.isInteger(cols) || !Number.isInteger(rows) || cols < 2 || cols > 500 || rows < 2 || rows > 300) {
    clearTimeout(state.resizeTimer);
    state.resizePending = null;
    return;
  }
  const terminal = state.terminal, openRun = state.terminalOpenRun;
  const size = `${cols}x${rows}`;
  const previous = state.resizePending;
  if (previous?.terminal === terminal && previous.openRun === openRun && previous.size === size) return;
  clearTimeout(state.resizeTimer);
  const pending = { terminal, openRun, size };
  state.resizePending = pending;
  const current = () => state.terminal === terminal && state.terminalOpenRun === openRun && state.terminalVisible;
  state.resizeTimer = setTimeout(async () => {
    try {
      if (!current() || !state.connected || !terminal || !state.term || state.terminalSizingId !== terminal.id ||
          document.hasFocus?.() === false || window.SessionholicWorkspace?.readingActive() === false) return;
      if (size === state.lastSize) return;
      await api(
        `/api/terminal/${encodeURIComponent(terminal.id)}/resize`,
        {
          method: "POST",
          body: { cols, rows },
        },
      );
      if (current()) state.lastSize = size;
    } catch (err) {
      // An ended terminal has nothing to fit: its own end notice stays.
      if (current() && !err.unauthorized && !err.staleAuth && state.terminalAlive !== false)
        terminalError("터미널 크기를 맞추지 못했습니다. 다시 연결해 주세요.");
    } finally {
      if (state.resizePending === pending) state.resizePending = null;
    }
  }, 180);
}
function activateTerminalSizing() {
  if (!state.terminalVisible || !state.terminal) return;
  state.terminalSizingId = state.terminal.id;
  // A different device may have changed this shared PTY since our last focus.
  state.lastSize = "";
  fitTerminal();
}
function showTerminalScreen(visible) {
  if ($("board-status")) $("board-status").open = false;
  $("terminal-screen").hidden = !visible;
  applyDock();
  syncCompactSessionLayout();
}
function inlineTerminalRef(s) {
  return s ? { key: s.key, identity: conversationIdentity(s) } : null;
}
function inlineTerminalCurrent(ref) {
  if (ref?.terminalId) return launcherWorkspaceCurrent(ref.terminalId);
  const selected = selectedSession();
  return !!ref && !!selected && ref.key === selected.key && ref.identity === conversationIdentity(selected);
}
function terminalMatchesDetail(terminal, s) {
  const info = terminalInfo(terminal);
  if (terminalEstimated(terminal)) return false;
  let source = info.nativeSource;
  if (!source) {
    try { source = JSON.parse(info.sourceKey || "null"); } catch { return false; }
    if (typeof source?.cwd !== "string" || !source.cwd) return false;
  }
  if (sameClaudeConversation(source, s)) return true;
  if ((source?.cwd || null) !== (s.cwd || null)) return false;
  return !!source && sameRecoverySource(source, s) &&
    (s.agent !== "claude" || !s.sessionId || source.sessionId === s.sessionId);
}
function sessionForTerminalDetail(terminal) {
  const source = terminalInfo(terminal).nativeSource;
  const background = source?.agent === "claude" && source.kind === "background";
  const sessions = allSessions();
  const exact = sessions.find((s) => (!background || s.kind === "background") && terminalMatchesDetail(terminal, s));
  // Two conversations reusing one worker id share a card key; the selection would land on
  // the first of them, so the matched one opens by its own conversation (detail) key.
  if (exact?.agent === "claude" && Number.isInteger(exact.listedIndex) &&
      sessions.some((s) => s !== exact && s.key === exact.key && s.sessionId !== exact.sessionId)) {
    const host = state.snapshot?.hosts?.find((item) => item.name === exact.host);
    const row = host?.data?.claude?.[exact.listedIndex];
    if (row && (row.kind === "interactive" || row.kind === "background"))
      return listedSession(host, row, claudeDetailKey(exact.key, row), state.selected);
  }
  if (exact || !background) return exact;
  // A merged background row can share the visible interactive card's key.
  for (const { host, row } of listedClaudeAliases()) {
    if (row.kind !== "background" || !terminalMatchesDetail(terminal, { ...row, host: host.name })) continue;
    const key = claudeDetailKey(listedSessionKey(host, row), row);
    return listedSession(host, row, key, state.selected);
  }
}
function sessionRecordOnly(s) {
  return !s || sessionOneShot(s) || !!botRequestForNative(sourceOf(s));
}
function terminalHasRawDraft(terminal) {
  if (!terminal) return false;
  const files = terminalAttachmentDrafts.get(terminal.id);
  return !!(state.drafts.get(draftKey(terminal)) || state.terminal?.id === terminal.id && $("terminal-draft").value ||
    files?.attachments.length || files?.uploads || files?.uploadQueue.length);
}
function sessionDetailMode(s = selectedSession()) {
  if (sessionRecordOnly(s)) return "chat";
  return state.detailModes.get(conversationIdentity(s)) || "chat";
}
function sessionComposerTerminal(s = selectedSession()) {
  return s && !sessionRecordOnly(s) && state.terminalVisible && state.inlineTerminal?.key === s.key &&
    state.inlineTerminal.identity === conversationIdentity(s) && state.terminalRawComposerId !== state.terminal?.id &&
    terminalMatchesOpenDetail(state.terminal, s) ? state.terminal : null;
}
function syncSessionTerminal(s = selectedSession()) {
  if (!s || !state.authenticated || state.selected !== s.key ||
      conversationIdentity(selectedSession()) !== conversationIdentity(s) || sessionDetailMode(s) !== "terminal" || !state.detailShown ||
      window.SessionholicWorkspace?.visible() === false) return;
  if (state.terminalVisible && state.inlineTerminal?.key === s.key &&
      state.inlineTerminal.identity === conversationIdentity(s) && terminalMatchesOpenDetail(state.terminal, s)) {
    renderDetailMode(); return;
  }
  const terminal = terminalForOpenDetail(s);
  if (terminal && terminalMatchesOpenDetail(terminal, s))
    return openTerminal(terminal, { inline: inlineTerminalRef(s), recordHistory: false, passive: true });
  renderDetailMode();
}
function chooseDetailMode(mode) {
  const s = selectedSession();
  if (!s || !["terminal", "chat"].includes(mode) || mode === "terminal" && sessionRecordOnly(s)) return;
  state.detailModes.set(conversationIdentity(s), mode);
  if (mode === "chat") {
    state.answerOnOpen = null;
    if (state.inlineTerminal) leaveInlineTerminal();
    renderDetailMode();
  } else syncSessionTerminal(s);
  window.SessionholicWorkspace?.changed(); syncEvents();
}
function canToggleConversationView() {
  const s = selectedSession();
  return !!state.authenticated && (!!s && !sessionRecordOnly(s) || launcherWorkspaceCurrent(state.launcherWorkspace?.terminalId));
}
async function toggleConversationView() {
  if (!canToggleConversationView()) return;
  const s = selectedSession(), identity = s ? conversationIdentity(s) : state.launcherWorkspace?.terminalId;
  const epoch = state.authEpoch, field = document.activeElement;
  if (workspaceComposing()) {
    field?.blur?.();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    if (workspaceComposing() || window.SessionholicTerminalIme?.composing(state.term)) {
      toast("입력 조합을 마친 뒤 보기를 전환해 주세요."); return;
    }
  }
  if (epoch !== state.authEpoch || !canToggleConversationView() ||
      identity !== (selectedSession() ? conversationIdentity(selectedSession()) : state.launcherWorkspace?.terminalId)) return;
  window.SessionholicTerminalIme?.flush(state.term);
  if (s) chooseDetailMode(sessionDetailMode() === "terminal" ? "chat" : "terminal");
  else if (state.inlineTerminal) showLauncherChat(identity);
  else {
    const terminal = launcherWorkspaceTerminal();
    if (terminal) openNewSessionTerminal(terminal, { recordHistory: false });
  }
}
function buildModeTabs(choose, chatControls = "messages") {
  const tabs = el("div", "detail-mode-tabs"); tabs.id = "detail-mode-tabs";
  tabs.setAttribute("role", "tablist"); tabs.setAttribute("aria-label", "터미널과 채팅 보기");
  tabs.setAttribute("aria-keyshortcuts", "Alt+0"); tabs.title = "Option+0으로 터미널/채팅 전환";
  for (const [mode, label, controls] of [["terminal", "터미널", "detail-terminal-host"], ["chat", "채팅", chatControls]]) {
    const tab = button(label, "detail-mode-tab", () => choose(mode));
    tab.id = `detail-mode-${mode}`; tab.setAttribute("role", "tab");
    tab.setAttribute("aria-controls", controls); tab.setAttribute("aria-selected", String(mode === "terminal"));
    tab.tabIndex = mode === "terminal" ? 0 : -1;
    tab.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      $(`detail-mode-${event.key === "Home" ? "terminal" : event.key === "End" ? "chat" : mode === "chat" ? "terminal" : "chat"}`)?.focus();
    });
    tabs.append(tab);
  }
  return tabs;
}
function buildDetailModeTabs(s) {
  const identity = conversationIdentity(s), authEpoch = state.authEpoch;
  return buildModeTabs((mode) => {
    if (!state.authenticated || authEpoch !== state.authEpoch || state.selected !== s.key || conversationIdentity(selectedSession()) !== identity) return;
    chooseDetailMode(mode);
  });
}
function launcherWorkspaceCurrent(terminalId) {
  return !!terminalId && state.launcherWorkspace?.terminalId === terminalId &&
    state.launcherWorkspace.authEpoch === state.authEpoch && !state.selected && !state.selectedBotRequest;
}
function isInteractiveClaudeLauncher(info) {
  const source = info.nativeSource;
  return info.mode === "new-session" && source?.agent === "claude" && source.kind === "interactive";
}
// The input bar pastes into the verified Claude pane only when the board confirmed the link
// (the server requires exact). A link guessed from start times (estimated), e.g. a PC Claude
// started over SSH before its exact link, takes the bar like typed keys into the open terminal.
function pinnedClaudeTerminal(info) {
  return isInteractiveClaudeLauncher(info) && info.linkConfidence === "exact";
}
function listedLauncherClaude(terminal, sessionsOf = allSessions) {
  // The terminal carries the transcript ID. Requests must use the collector's listed selector.
  const candidate = (row) => row.kind === "interactive" && !row.recoverySource && !row.nativeSource &&
    terminalMatchesDetail(terminal, row);
  const decision = terminal?.boardLauncher, snapshot = state.snapshot;
  if (decision && decision.bootId === snapshot?.bootId && decision.snapshotVersion === snapshot?.version) {
    if (!decision.listedRow) return null;
    const [host, agent, index] = decision.listedRow;
    const listed = sessionAtListedPosition(sessionsOf(), decision.listedRow);
    if (listed) return candidate(listed) ? listed : null;
    const group = snapshot.hosts?.find((item) => item.name === host);
    const row = group?.data?.[agent]?.[index];
    return row?.boardDuplicateOf && candidate({ ...row, host }) ?
      listedSession(group, row, listedSessionKey(group, row), state.selected) : null;
  }
  const rows = sessionsOf().filter(candidate);
  for (const { host, row } of listedClaudeAliases()) {
    if (rows.length > 1) return null;
    if (candidate({ ...row, host: host.name }))
      rows.push(listedSession(host, row, listedSessionKey(host, row), state.selected));
  }
  return rows.length === 1 ? rows[0] : null;
}
function launcherDetailSession(terminal) {
  const listed = listedLauncherClaude(terminal);
  return listed?.listedKind ? { ...listed, key: claudeDetailKey(listed.key, listed) } : listed;
}
function terminalMatchesOpenDetail(terminal, session) {
  if (!session || !terminalMatchesDetail(terminal, session)) return false;
  const info = terminalInfo(terminal);
  if (isInteractiveClaudeLauncher(info)) {
    const listed = listedLauncherClaude(terminal);
    if (session.listedKind || listed?.listedKind) {
      if (!listed || session.kind !== "interactive" || !session.key) return false;
      const detailKey = session.key.startsWith("claude-detail:") ? session.key : claudeDetailKey(session.key, session);
      return claudeDetailKey(listed.key, listed) === detailKey;
    }
  }
  const kind = info.nativeSource?.kind;
  return !session.listedKind || !kind || session.listedKind === kind;
}
function terminalForOpenDetail(session) {
  if (!session?.listedKind) return terminalForSession(session);
  const exact = state.terminals.filter((terminal) => terminal && terminal.alive !== false && !terminal.closed &&
    terminalMatchesOpenDetail(terminal, session));
  return exact.find((terminal) => isInteractiveClaudeLauncher(terminalInfo(terminal))) || exact[0] || null;
}
function launcherConversation(terminal) {
  const info = terminalInfo(terminal), source = info.nativeSource;
  if (isInteractiveClaudeLauncher(info)) {
    const listed = listedLauncherClaude(terminal);
    return listed ? { ...sourceOf(listed), cwd: listed.cwd, kind: listed.kind } : null;
  }
  return source && terminalMatchesDetail(terminal, source) ? source : null;
}
function launcherWorkspaceTerminal() {
  const id = state.launcherWorkspace?.terminalId;
  return state.terminals.find((terminal) => terminal.id === id) || (state.terminal?.id === id ? state.terminal : null);
}
function showLauncherChat(terminalId) {
  if (!launcherWorkspaceCurrent(terminalId)) return;
  const terminal = launcherWorkspaceTerminal();
  if (!terminal) return;
  state.launcherWorkspace.mode = "chat";
  if (state.inlineTerminal) leaveInlineTerminal({ loadChat: false });
  const started = agentViewConversation(terminal);
  if (launcherConversation(terminal)) {
    state.launcherWorkspace = null;
    openNativeChat(terminal);
    chooseDetailMode("chat");
  } else if (started) {
    // Opened as a list choice would: its own chat, never linked to this terminal's input.
    state.launcherWorkspace = null;
    select(started.key);
    chooseDetailMode("chat");
  } else renderLauncherChat();
  renderDetailMode();
}
function launcherChatViewCurrent(view) {
  const terminal = launcherWorkspaceTerminal();
  return !!view && state.authenticated && view.authEpoch === state.authEpoch && state.launcherChatView === view &&
    terminal?.alive !== false && !terminal?.closed && view.root === $("launcher-chat-waiting") &&
    launcherWorkspaceCurrent(view.terminalId) && state.launcherWorkspace.mode === "chat" && !state.inlineTerminal;
}
function launcherChatCandidates(terminal) {
  const info = terminalInfo(terminal);
  return allSessions().filter((s) => s.host === info.host && s.id && !claudeWithoutId(s) && !sessionOneShot(s) &&
    (!['codex', 'claude'].includes(info.program) || s.agent === info.program) &&
    (s.kind !== 'background' || agentViewSession(info, s)) &&
    (s.agent !== 'codex' || !s.source || ['cli', 'vscode'].includes(s.source)) && s.cwd);
}
// Claude's agent view (`claude agents`) runs each conversation it starts in the background:
// one of its folder (or a worktree below it) started since the terminal opened is its own.
function agentViewSession(info, s) {
  return info.program === 'claude-agents' && s.agent === 'claude' && s.kind === 'background' &&
    (!info.programCwd || folderWithin(s.cwd, info.programCwd)) && Number.isInteger(info.createdAt) &&
    Number.isFinite(s.startedAt) && s.startedAt >= info.createdAt - 5;
}
function folderWithin(path, folder) {
  const base = folder.replace(/[\\/]+$/, "");
  return path === folder || typeof path === "string" && (path.startsWith(base + "/") || path.startsWith(base + "\\"));
}
// The one conversation an agent view started opens by itself on the chat tab, unless a record
// was chosen for this terminal; two or more stay a choice.
function agentViewConversation(terminal) {
  const info = terminalInfo(terminal);
  if (info.program !== 'claude-agents' || info.chatSource) return null;
  const own = launcherChatCandidates(terminal).filter((s) => agentViewSession(info, s));
  return own.length === 1 ? own[0] : null;
}
// The listed conversation the server estimated (start time on the terminal's host) as this
// launcher's own. It is only offered: one press opens it as a list choice would, never as this
// terminal's input or attachment route.
function estimatedConversation(terminal) {
  const info = terminalInfo(terminal);
  if (info.program === "claude-agents") return agentViewConversation(terminal);
  if (!terminalEstimated(terminal) || !info.nativeSource || info.chatSource) return null;
  return allSessions().find((s) => sameRecoverySource(sourceOf(s), info.nativeSource)) || null;
}
function openEstimatedConversation(view) {
  if (!launcherChatViewCurrent(view)) return;
  const started = estimatedConversation(launcherWorkspaceTerminal());
  if (!started) return;
  state.launcherWorkspace = null;
  select(started.key);
  chooseDetailMode("chat");
}
function renderLauncherChat() {
  const terminal = launcherWorkspaceTerminal(), root = $("launcher-chat-waiting");
  if (!terminal || !root || !launcherWorkspaceCurrent(terminal.id) || state.inlineTerminal || state.launcherWorkspace.mode !== "chat") return;
  let view = state.launcherChatView;
  if (!view || view.root !== root || view.terminalId !== terminal.id || view.authEpoch !== state.authEpoch) {
    clearTimeout(view?.timer);
    view = { root, terminalId: terminal.id, authEpoch: state.authEpoch, sourceKey: "", run: 0, failures: 0 };
    state.launcherChatView = view;
    const picker = el("div", "launcher-chat-picker");
    const label = el("label", null, "이 터미널의 대화"); label.htmlFor = "launcher-chat-source";
    view.select = el("select"); view.select.id = "launcher-chat-source";
    view.connect = button("채팅 연결", "primary", () => bindLauncherChat(view));
    view.note = el("p", "detail-note"); view.note.setAttribute("role", "status");
    view.refresh = button("기록 새로고침", "secondary", () => readLauncherChat(view));
    view.list = el("div", "messages launcher-chat-messages"); view.list.setAttribute("role", "log");
    view.list.setAttribute("aria-label", "선택한 대화 기록"); view.list.tabIndex = 0;
    view.estimate = el("div", "launcher-chat-estimate"); view.estimate.hidden = true;
    view.estimateNote = el("p", "detail-note");
    view.open = button("이 대화로 채팅 열기", "primary", () => openEstimatedConversation(view));
    view.estimate.append(view.estimateNote, view.open);
    picker.append(label, view.select, view.connect, view.refresh, view.note);
    root.className = "launcher-chat"; root.replaceChildren(view.estimate, picker, view.list);
  }
  const started = estimatedConversation(terminal);
  view.estimate.hidden = !started;
  if (started) view.estimateNote.textContent =
    `이 터미널에서 시작한 것으로 보이는 대화: ${started.title || started.initialTitle || started.project || "대화"} · ${started.cwd || ""}`;
  const candidates = launcherChatCandidates(terminal), source = terminalInfo(terminal).chatSource;
  const signature = JSON.stringify(candidates.map((s) => [s.key, s.title, s.account, s.project]));
  if (signature !== view.candidates) {
    const chosen = view.select.value;
    const placeholder = el("option", null, "연결할 대화를 선택하세요"); placeholder.value = "";
    const options = candidates.map((s) => {
      const option = el("option", null, `${s.title || s.initialTitle || s.project || '대화'} · ${AGENTS[s.agent] || s.agent} · ${s.account || s.home || '현재 계정'}`);
      option.value = s.key; return option;
    });
    view.select.replaceChildren(placeholder, ...options);
    // The one conversation an agent view started is offered ready to connect (still a press).
    const own = candidates.filter((s) => agentViewSession(terminalInfo(terminal), s));
    const linked = source && candidates.find((s) => sameRecoverySource(sourceOf(s), source));
    view.select.value = candidates.some((s) => s.key === chosen) ? chosen : linked ? linked.key
      : own.length === 1 ? own[0].key : "";
    view.candidates = signature;
  }
  view.connect.disabled = view.saving === true;
  view.select.disabled = view.saving === true;
  view.refresh.hidden = !source;
  if (!view.error) view.note.textContent = source
    ? "선택한 대화의 기록입니다. 입력은 터미널 탭에서 계속할 수 있습니다."
    : "자동 연결을 확인하지 못했습니다. 이 터미널에서 진행 중인 대화를 선택해 주세요. 입력은 터미널 탭에서 계속할 수 있습니다.";
  const key = source ? JSON.stringify(source) : "";
  if (key !== view.sourceKey) {
    clearTimeout(view.timer); view.timer = null; view.run++; view.reading = false;
    view.sourceKey = key; view.source = source; view.messages = null; view.failures = 0; view.loaded = false;
    view.list.replaceChildren(); view.list.conversationSource = null; view.list.conversationRows = [];
    if (source) readLauncherChat(view);
  } else if (source && !view.reading && !view.timer) readLauncherChat(view);
}
async function bindLauncherChat(view) {
  if (!launcherChatViewCurrent(view) || view.saving) return;
  const terminal = launcherWorkspaceTerminal();
  const chosen = launcherChatCandidates(terminal).find((s) => s.key === view.select.value);
  if (!chosen) { view.note.textContent = "연결할 대화를 선택해 주세요."; return; }
  view.saving = true; view.error = ""; renderLauncherChat();
  try {
    const result = await api(`/api/terminal/${encodeURIComponent(view.terminalId)}/conversation`, {
      method: "POST", body: { source: sourceOf(chosen) }, authEpoch: view.authEpoch,
    });
    if (!launcherChatViewCurrent(view)) return;
    if (result.terminal?.id !== view.terminalId || !result.terminal.chatSource ||
        !sameRecoverySource(result.terminal.chatSource, sourceOf(chosen))) throw new Error("선택한 대화의 연결 결과를 확인하지 못했습니다.");
    rememberTerminal(result.terminal);
  } catch (err) {
    if (launcherChatViewCurrent(view)) { view.error = err.message || "대화를 연결하지 못했습니다."; view.note.textContent = view.error; }
  } finally {
    view.saving = false;
    if (launcherChatViewCurrent(view)) renderLauncherChat();
  }
}
async function readLauncherChat(view) {
  if (!launcherChatViewCurrent(view) || !view.source || view.reading) return;
  clearTimeout(view.timer); view.timer = null;
  const run = ++view.run, source = view.source, sourceKey = view.sourceKey;
  const current = () => launcherChatViewCurrent(view) && view.run === run && view.sourceKey === sourceKey;
  view.reading = true; view.refresh.disabled = true;
  try {
    const data = await api("/api/chat/state", { method: "POST", body: { source }, authEpoch: view.authEpoch });
    if (!current()) return;
    if (!Array.isArray(data.messages) || !sameRecoverySource(data.route, source)) throw new Error("선택한 대화의 조회 결과를 확인하지 못했습니다.");
    view.messages = data.messages; view.failures = 0;
    renderMessages(source, view.messages, "", !view.loaded, { list: view.list, readOnly: true });
    view.loaded = true;
  } catch (err) {
    if (!current()) return;
    view.failures++;
    renderMessages(source, view.messages, err.message || "기록을 불러오지 못했습니다.", false,
      { list: view.list, readOnly: true, retry: () => readLauncherChat(view) });
  } finally {
    if (current()) {
      view.reading = false; view.refresh.disabled = false;
      view.timer = setTimeout(() => { view.timer = null; readLauncherChat(view); }, Math.min(30000, 5000 * (1 + view.failures)));
      view.timer?.unref?.();
    }
  }
}
function syncLauncherWorkspace() {
  const id = state.launcherWorkspace?.terminalId;
  // A user already waiting on the chat tab follows only a verified native identity, or the one
  // conversation an agent view started. Never redraw underneath terminal input or infer the
  // conversation from its title.
  if (launcherWorkspaceCurrent(id) && !state.inlineTerminal && state.detailShown &&
      (launcherConversation(launcherWorkspaceTerminal()) ||
       state.launcherWorkspace.mode === "chat" && agentViewConversation(launcherWorkspaceTerminal()))) showLauncherChat(id);
  else if (launcherWorkspaceCurrent(id) && !state.inlineTerminal && state.launcherWorkspace.mode === "chat") renderLauncherChat();
  else if (launcherWorkspaceCurrent(id) && state.inlineTerminal && launcherConversation(launcherWorkspaceTerminal())) {
    renderSessionComposerLink();
  }
}
function renderSessionComposerLink() {
  const target = $("terminal-compose");
  if (!target) return;
  target.hidden = !state.terminalVisible || !!sessionComposerTerminal() && !terminalHasRawDraft(state.terminal) || !launcherConversation(state.terminal);
  target.textContent = sessionComposerTerminal() ? "터미널 초안 가져오기" : "통합 입력 사용";
  target.disabled = !!state.composing || !!state.draftPaste;
}
function useSessionComposer({ mergeDrafts = false, expectedIdentity = null } = {}) {
  const terminal = state.terminal, source = launcherConversation(terminal);
  if (!state.authenticated || !terminal || !source || !state.terminalVisible || state.composing || state.draftPaste) return;
  if (expectedIdentity && expectedIdentity !== `${terminal.id}:${conversationIdentity(source)}`) return;
  const files = terminalAttachmentDrafts.get(terminal.id);
  if (files?.uploads || files?.uploadQueue.length) { toast("첨부 업로드를 마친 뒤 통합 입력으로 이동해 주세요."); return; }
  if (files?.attachments.length && (!terminalAttachmentMatches(files, terminal) ||
      files.attachments.some((file) => !validTerminalAttachment(file) || file.terminalSourceKey !== chatKey(files.source)) ||
      files.source?.cwd !== source.cwd || source.agent === "claude" && files.source?.sessionId !== source.sessionId)) {
    toast("첨부를 올린 세션의 연결이 바뀌었습니다. 원래 터미널에서 첨부를 확인해 주세요."); return;
  }
  const listed = isInteractiveClaudeLauncher(terminalInfo(terminal)) ? launcherDetailSession(terminal) : null;
  const entry = chatEntry(listed || source), text = $("terminal-draft").value;
  if (entry.pending || entry.sending || entry.uploads) {
    toast("전송과 업로드를 마친 뒤 통합 입력으로 이동해 주세요. 초안은 유지됩니다."); return;
  }
  const identity = `${terminal.id}:${conversationIdentity(source)}`;
  const openComposer = () => {
    const inline = () => {
      const selected = selectedSession();
      if (state.terminal?.id !== terminal.id || !terminalMatchesOpenDetail(terminal, selected)) return;
      state.detailModes.set(conversationIdentity(selected), "terminal");
      openTerminal(terminal, { inline: inlineTerminalRef(selected), recordHistory: false });
      state.terminalRawComposerId = null;
      renderDetailMode();
    };
    if (terminalMatchesOpenDetail(terminal, selectedSession())) return inline();
    const opening = openNativeChat(terminal);
    return opening?.then ? opening.then(inline) : inline();
  };
  if (!mergeDrafts && (entry.text && text || entry.attachments.length && files?.attachments.length)) {
    openActionSheet({ title: "두 초안을 어떻게 볼까요?", preview: "같은 세션에 메시지 초안과 터미널 초안이 남아 있습니다. 합쳐도 자동 전송하지 않습니다.",
      actions: [{ label: "초안 합쳐서 이동", run: () => useSessionComposer({ mergeDrafts: true, expectedIdentity: identity }) },
        { label: "메시지 초안 보기", run: () => {
          if (`${state.terminal?.id}:${conversationIdentity(launcherConversation(state.terminal))}` !== identity) return;
          return openComposer();
        } }, { label: "터미널 초안 보기", run: () => {
          if (`${state.terminal?.id}:${conversationIdentity(launcherConversation(state.terminal))}` !== identity) return;
          state.terminalRawComposerId = terminal.id; renderDetailMode();
        } }], trigger: $("terminal-compose") }); return;
  }
  const merged = [...new Map([...entry.attachments, ...(files?.attachments || [])].map((file) => [file.id, file])).values()];
  if (merged.length > MAX_ATTACHMENTS) { toast(`두 초안의 첨부가 ${MAX_ATTACHMENTS}개를 넘습니다. 파일을 줄인 뒤 옮겨 주세요.`); return; }
  stopDictation({ abort: true, field: $("terminal-draft") });
  if (text) { entry.text = [entry.text, text].filter(Boolean).join("\n\n"); entry.revision++; $("terminal-draft").value = ""; state.drafts.delete(draftKey(terminal)); }
  if (files?.attachments.length) {
    entry.attachments = merged.map(({ terminalSourceKey, ...file }) => file);
    for (const [key, url] of files.thumbs) entry.thumbs.set(key, url);
    files.thumbs.clear(); files.attachments = [];
    entry.revision++;
  }
  state.terminalRawComposerId = null;
  saveDraft(); persistChatDraft(entry);
  return openComposer();
}
async function openNewSessionTerminal(terminal, { recordHistory = true, restoreChat = false } = {}) {
  if (window.SessionholicWorkspace?.routeTerminal(terminal)) return;
  if (state.terminalVisible) returnToBoard({ selectLaunchedSource: false, animate: false, loadChat: false });
  if (launcherConversation(terminal)) {
    openNativeChat(terminal);
    if (restoreChat) return;
    const selected = selectedSession();
    if (terminalMatchesOpenDetail(terminal, selected))
      return openTerminal(terminal, { inline: inlineTerminalRef(selected), recordHistory: false });
    return;
  }
  if (!launcherWorkspaceCurrent(terminal.id)) {
    rememberConversationView(); stopChatPolling();
    state.selected = null; state.selectedBotRequest = null;
    state.detailFor = null; state.detailRevision = null; state.detailRun++;
    state.launcherWorkspace = { terminalId: terminal.id, authEpoch: state.authEpoch };
    const head = el("div", "detail-head");
    const back = button("←", "back", backToList); back.setAttribute("aria-label", "세션 목록으로 돌아가기");
    const titles = el("div", "detail-titles");
    titles.append(el("h1", "detail-title", "새 세션"), el("span", "detail-device", hostLabel(terminalInfo(terminal).host)));
    head.append(back, titles);
    const id = terminal.id;
    const tabs = buildModeTabs((mode) => {
      if (!state.authenticated || !launcherWorkspaceCurrent(id)) return;
      if (mode === "chat") showLauncherChat(id);
      else {
        const current = launcherWorkspaceTerminal();
        if (current) openTerminal(current, { inline: { terminalId: id } });
      }
    }, "launcher-chat-waiting");
    const waiting = el("div", "welcome", "아직 연결된 대화가 없습니다. 터미널에서 작업을 시작하면 대화 연결을 확인합니다.");
    waiting.id = "launcher-chat-waiting"; waiting.setAttribute("role", "tabpanel");
    const host = el("div", "detail-terminal-host"); host.id = "detail-terminal-host";
    host.setAttribute("role", "tabpanel"); host.hidden = true;
    $("detail").dataset.key = "";
    $("detail").replaceChildren(head, tabs, waiting, host);
  }
  if (recordHistory) navigateView("detail");
  setDetailShown(true);
  if (restoreChat) { showLauncherChat(terminal.id); return; }
  return openTerminal(terminal, { inline: { terminalId: terminal.id }, recordHistory: false });
}
function renderDetailMode() {
  const active = !!state.inlineTerminal && state.terminalVisible && inlineTerminalCurrent(state.inlineTerminal);
  const s = selectedSession(), work = active || (s ? sessionDetailMode(s) === "terminal" : !!state.launcherWorkspace && state.launcherWorkspace.mode !== "chat");
  setClass($("detail"), "is-terminal-mode", work);
  setClass($("detail"), "is-record-mode", !work);
  setClass($("terminal-screen"), "has-session-composer", !!sessionComposerTerminal(s));
  if ($("detail-terminal-host")) $("detail-terminal-host").hidden = !work;
  if ($("chat-composer")) $("chat-composer").hidden = sessionRecordOnly(s) ||
    work && !!state.inlineTerminal?.key && state.terminalRawComposerId === state.terminal?.id;
  if ($("session-terminal-empty")) $("session-terminal-empty").hidden = active;
  if ($("session-terminal-empty-text")) $("session-terminal-empty-text").textContent =
    "터미널을 열면 이곳에 작업 화면이 표시됩니다. 아래 작성창은 원본 세션의 전송 상태를 확인하며 사용할 수 있습니다.";
  if ($("session-terminal-connect")) $("session-terminal-connect").disabled = networkOffline() || state.launchBusy;
  if ($("detail-mode-terminal")) $("detail-mode-terminal").disabled = !!s && sessionRecordOnly(s);
  for (const mode of ["chat", "terminal"]) {
    const tab = $(`detail-mode-${mode}`);
    if (!tab) continue;
    const selected = mode === "terminal" ? work : !work;
    tab.setAttribute("aria-selected", String(selected)); tab.tabIndex = selected ? 0 : -1;
  }
  if (s && $("chat-composer")?.dataset.source === chatKey(sourceOf(s))) updateChatComposer(chatEntry(s), s);
  renderSessionComposerLink();
  window.SessionholicWorkspace?.changed();
}
function restoreTerminalHome() {
  const screen = $("terminal-screen"), home = $("terminal-home");
  if (screen && home?.parentNode && screen.parentNode !== home.parentNode)
    home.parentNode.insertBefore(screen, home.nextSibling || null);
}
function leaveInlineTerminal({ loadChat = true } = {}) {
  if (!state.inlineTerminal) return;
  const active = document.activeElement;
  if (active?.closest?.("#terminal-screen")) active.blur?.();
  const ref = state.inlineTerminal;
  saveDraft(); stopTerminalReader(); state.inputEpoch++; state.terminalOpenRun++;
  state.inlineTerminal = null; state.terminalVisible = false;
  restoreTerminalHome(); $("terminal-screen").hidden = true;
  document.body.classList?.remove("terminal-inline"); renderDetailMode(); applyDock();
  renderConnectivity(); renderTerminalReturn(); updateThemeColor(); schedule(); syncEvents();
  const s = selectedSession();
  if (s && ref.identity === conversationIdentity(s)) {
    const view = state.conversationViews.get(ref.identity), list = $("messages");
    if (view && list) { list.pendingView = view; requestAnimationFrame(() => { if (!state.inlineTerminal && inlineTerminalCurrent(ref)) restoreConversationView(list); }); }
    if (loadChat && state.authenticated && chatVisible()) loadChatState(s, true);
  }
}
// Docked, the terminal keeps 80 columns (64 at least, where a CLI's boxes still fit) and
// leaves the conversation 420px; the list stays beside them when 820px are left.
// chrome: the viewport's padding, xterm's scrollbar and the dock's border.
const DOCK = { cols: 80, minCols: 64, share: 0.45, minChat: 420, withList: 820, chrome: 34 };
function terminalCellWidth() {
  const size = state.fontSize || TERMINAL_DEFAULT_FONT_SIZE;
  try {
    state.cellCanvas ||= document.createElement("canvas");
    const context = state.cellCanvas.getContext?.("2d");
    if (context) {
      context.font = `${size}px ${TERMINAL_FONT}`;
      const width = context.measureText("W".repeat(32)).width / 32;
      if (width > 0) return width;
    }
  } catch {
    /* estimated below */
  }
  return size * 0.62;
}
// The width a terminal takes beside the conversation on this screen; 0 covers the board.
function dockWidth({ preferred = state.terminalDock } = {}) {
  if (window.SessionholicWorkspace?.managed()) return 0;
  const width = window.innerWidth || 0;
  if (!preferred || width <= 0 || compactSessionLayout() || shortLayout()) return 0;
  const cell = terminalCellWidth();
  const wanted = Math.max(Math.ceil(cell * DOCK.cols) + DOCK.chrome, Math.round(width * DOCK.share));
  const docked = Math.min(wanted, width - DOCK.minChat);
  return docked >= cell * DOCK.minCols + DOCK.chrome ? Math.floor(docked) : 0;
}
function boardCovered() {
  return state.terminalVisible && !state.docked && !state.inlineTerminal;
}
// Beside a terminal whose conversation is not listed yet: no other conversation stays there.
function showDockWaiting() {
  if (state.selected) rememberConversationView();
  stopChatPolling();
  state.selected = null;
  state.selectedBotRequest = null;
  state.detailFor = null;
  state.detailRevision = null;
  state.detailRun++;
  const waiting = el("div", "welcome dock-waiting");
  waiting.append(appMark(), el("h2", null, "이 터미널의 대화는 아직 목록에 없습니다."),
    el("p", null, "새 세션이면 첫 대화가 기록되는 대로 여기에 보입니다."));
  // The list stepped aside for the terminal: a way to it (the terminal steps aside then).
  if (state.dockSolo) waiting.append(button("목록 보기", "secondary", backFromTerminal));
  $("detail").replaceChildren(waiting);
  render();
}
// The conversation a docked terminal belongs beside: for a handoff's or transfer's new run
// only that run's (its source is the one it left); for any other, sessionForTerminal's.
function dockedSessionFor(terminal) {
  if (!terminal) return null;
  const info = terminalInfo(terminal);
  if (!["handoff", "transfer"].includes(info.launchMode || info.mode)) return sessionForTerminal(terminal);
  if (!info.nativeSource?.host) return null;
  const key = chatKey(info.nativeSource);
  return allSessions().find((s) => chatKey(sourceOf(s)) === key) || null;
}
// Docked, beside the terminal stands its own conversation (dockBeside, its key) or, while it
// is not listed, a note saying so (dockBeside null): when it opens, when it docks (a toggle,
// a wider window, a turn to landscape) and once its conversation is listed or linked.
function syncBeside() {
  if (!state.docked || !state.terminal) return;
  const beside = dockedSessionFor(state.terminal);
  if (!beside) {
    state.dockBeside = null;
    if (state.selected || state.selectedBotRequest || !$("detail")?.querySelector?.(".dock-waiting")) showDockWaiting();
    return;
  }
  state.dockBeside = beside.key;
  if (beside.key === state.selected) return;
  // A launch opens its terminal while still busy; showing its conversation is part of it.
  const busy = state.launchBusy;
  state.launchBusy = false;
  try {
    select(beside.key);
  } finally {
    state.launchBusy = busy;
  }
}
// Docked, a key typed with nothing focused belongs to the side last touched.
function boardKeysBlocked() {
  return state.terminalVisible && !(state.docked && state.dockSide === "board");
}
function noteDockSide(side) {
  if (state.docked) state.dockSide = side;
}
// Beside the conversation or over the board: decided on open, resize and font change.
function applyDock() {
  if (state.inlineTerminal) {
    const changed = state.docked;
    state.docked = false; state.dockSolo = false; state.dockWidth = 0;
    document.body.classList?.remove("terminal-docked", "dock-solo");
    document.body.classList?.add("terminal-inline");
    $("app").hidden = false; $("terminal-screen").setAttribute("role", "region");
    renderDetailMode(); renderDockToggle(); renderTerminalReturn();
    return changed;
  }
  const width = state.terminalVisible ? dockWidth() : 0;
  const docked = width > 0;
  const changed = docked !== state.docked;
  // Newly beside the conversation, the terminal has the keys (as when it opens).
  if (changed && docked) state.dockSide = "terminal";
  state.docked = docked;
  state.dockWidth = width;
  document.documentElement.style?.setProperty?.("--dock-w", `${width}px`);
  state.dockSolo = docked && (window.innerWidth || 0) - width < DOCK.withList;
  const classes = document.body?.classList;
  classes?.[docked ? "add" : "remove"]("terminal-docked");
  classes?.[state.dockSolo ? "add" : "remove"]("dock-solo");
  $("app").hidden = state.terminalVisible && !docked;
  // Beside the conversation (the page's main) the terminal is one region of it.
  $("terminal-screen").setAttribute("role", docked ? "region" : "main");
  renderDockToggle();
  renderTerminalReturn();
  if (changed) renderConnectivity();
  if (changed && docked) syncBeside();
  return changed;
}
// Docked, the board stays on screen with its focus (the control that opened the terminal):
// keys typed next belong to the terminal, so that focus is let go.
function releaseBoardFocus() {
  const active = document.activeElement;
  if (state.docked && active?.closest?.("#app")) active.blur?.();
}
// The terminal steps aside for the board, and its history entry gives way to the board's.
// The conversation beside it was already reading: no second read.
function undock() {
  const active = document.activeElement;
  if (active?.closest?.("#terminal-screen")) active.blur?.();
  returnToBoard({ selectLaunchedSource: false, animate: false, loadChat: false });
  if (window.history.state?.[INSTANCE.historyKey] && window.history.state.view === "terminal") navigateView("list", true);
}
// Beside a terminal the board reads on; covered by one it rests (as in openTerminal).
function syncBoardLive() {
  updateThemeColor();
  schedule();
  syncEvents();
  if (boardCovered()) {
    stopChatPolling();
    return;
  }
  const selected = selectedSession();
  if (selected) loadChatState(selected, true);
}
function redock() {
  if (state.terminalVisible && applyDock()) syncBoardLive();
}
function renderDockToggle() {
  const toggle = $("terminal-dock");
  if (toggle) {
    toggle.hidden = !!state.inlineTerminal || !state.terminalVisible || !(dockWidth({ preferred: true }) > 0);
    toggle.textContent = state.docked ? "크게" : "나란히";
    toggle.setAttribute("aria-label", state.docked ? "터미널을 화면 가득 보기" : "터미널을 대화 옆에 보기");
  }
  const back = $("terminal-back");
  if (state.inlineTerminal) { back.textContent = "채팅"; back.setAttribute("aria-label", "같은 작업의 채팅으로 돌아가기"); return; }
  // A phone names the screen back returns to, as iOS does: the conversation the terminal
  // was opened from, or the session list. Wider screens return to the whole board.
  const entry = window.history.state;
  const fromChat = !!(entry?.[INSTANCE.historyKey] && entry.view === "terminal" && entry.parentDetailId);
  const phone = !state.docked && phoneLayout();
  back.textContent = state.docked ? "숨기기" : phone ? (fromChat ? "대화" : "세션") : "보드";
  const label = state.docked ? "터미널 칸 숨기기"
    : phone ? (fromChat ? "대화로 돌아가기" : "세션 목록으로 돌아가기") : back.dataset?.boardLabel;
  if (label) back.setAttribute("aria-label", label);
}
// "크게"/"나란히" is remembered for every terminal on this device.
function toggleDock() {
  state.terminalDock = !state.docked;
  prefs.set("terminalDock", state.terminalDock);
  // Pressed in the terminal's header: its keys stay with it either way.
  state.dockSide = "terminal";
  redock();
  $("terminal-dock").blur?.();
  fitTerminal();
}
// Keeps the toast above the key bar (style.css, section 8).
function measureTerminalTools() {
  const tools = $("terminal-tools");
  if (tools?.offsetHeight) document.documentElement.style?.setProperty?.("--terminal-tools-h", `${tools.offsetHeight}px`);
}
// The terminal library (xterm + fit addon, ~490KB) loads on the first
// terminal open, once; a failed load can be retried by opening again.
function assetVersions() {
  if (state.assetVersions) return state.assetVersions;
  let versions = {};
  try {
    const meta = document.querySelector?.('meta[name="sessionholic-assets"]');
    const parsed = JSON.parse(meta?.getAttribute?.("content") || "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) versions = parsed;
  } catch {
    versions = {};
  }
  state.assetVersions = versions;
  return versions;
}
function assetUrl(path) {
  const version = assetVersions()[path];
  return typeof version === "string" && /^[0-9a-f]{8}$/.test(version) ? `${path}?v=${version}` : path;
}
let xtermLoading = null;
// The stylesheet and both scripts are all required. Each one that loaded is
// remembered, so opening again retries only the ones that failed.
const xtermLoaded = new Set();
function xtermReady() {
  return !!(window.Terminal && window.FitAddon) && xtermLoaded.has("/vendor/xterm.css");
}
function loadXterm() {
  if (xtermLoading) return xtermLoading;
  if (xtermReady()) return loadTerminalFonts();
  const head = document.head;
  if (typeof head?.appendChild !== "function")
    return Promise.reject(new Error("터미널 화면 파일을 불러올 수 없습니다."));
  const add = (path, tag, attributes, loaded = () => true) => new Promise((resolve, reject) => {
    const node = document.createElement(tag);
    Object.assign(node, attributes);
    node.onload = () => {
      if (loaded()) xtermLoaded.add(path);
      resolve();
    };
    node.onerror = () => {
      node.remove?.();
      reject(new Error("터미널 화면 파일을 받지 못했습니다."));
    };
    head.appendChild(node);
  });
  const assets = [
    ["/vendor/xterm.css", "link", { rel: "stylesheet", href: assetUrl("/vendor/xterm.css") }],
    // Inserted scripts with async=false still run in insertion order.
    ["/vendor/xterm.js", "script", { src: assetUrl("/vendor/xterm.js"), async: false }, () => !!window.Terminal],
    ["/vendor/addon-fit.js", "script", { src: assetUrl("/vendor/addon-fit.js"), async: false }, () => !!window.FitAddon],
  ];
  xtermLoading = Promise.all(assets.filter(([path]) => !xtermLoaded.has(path)).map((asset) => add(...asset))).then(async () => {
    if (!window.Terminal || !window.FitAddon) {
      xtermLoaded.delete("/vendor/xterm.js");
      xtermLoaded.delete("/vendor/addon-fit.js");
      throw new Error("터미널 화면 파일이 올바르지 않습니다.");
    }
    if (!xtermReady()) throw new Error("터미널 화면 파일을 받지 못했습니다.");
    await loadTerminalFonts();
  }).catch((err) => {
    xtermLoading = null;
    throw err;
  });
  return xtermLoading;
}
async function openTerminal(terminal, { recordHistory = true, inline = null, passive = false } = {}) {
  if (!passive && window.SessionholicWorkspace?.routeTerminal(terminal)) return;
  if (window.SessionholicWorkspace?.claimTerminal(terminal, { passive }) === false) return;
  if (!inline && terminalInfo(terminal).mode === "new-session") return openNewSessionTerminal(terminal, { recordHistory });
  if (!inline) {
    const exact = sessionForTerminalDetail(terminal);
    if (exact) {
      select(exact.key);
      if (state.selected !== exact.key) return;
      inline = inlineTerminalRef(exact); recordHistory = false;
    }
  }
  if (inline && (!inlineTerminalCurrent(inline) || (inline.terminalId
      ? inline.terminalId !== terminal.id || terminalInfo(terminal).mode !== "new-session"
      : !terminalMatchesOpenDetail(terminal, selectedSession())))) {
    toast("선택한 대화와 터미널의 연결을 확인하지 못했습니다. 열린 터미널 목록에서 확인해 주세요."); return;
  }
  if (inline?.key) state.detailModes.set(inline.identity, "terminal");
  if (state.inlineTerminal) leaveInlineTerminal({ loadChat: false });
  if (inline) {
    rememberConversationView(); state.inlineTerminal = inline;
    $("detail-terminal-host")?.append($("terminal-screen"));
  }
  const docking = !inline && dockWidth() > 0;
  if (!docking) stopChatPolling();
  if (recordHistory && !inline) navigateView("terminal", docking && window.history.state?.[INSTANCE.historyKey] && window.history.state.view === "list");
  const presenting = !state.terminalVisible;
  const openRun = ++state.terminalOpenRun;
  const current = () => openRun === state.terminalOpenRun && state.terminal?.id === terminal.id && state.terminalVisible;
  const changing = state.terminal?.id !== terminal.id;
  saveDraft();
  if (state.composing) {
    $("terminal-draft").blur();
    saveDraft();
  }
  if (changing && $("terminal-draft").cloneNode) {
    // Closing a terminal may clear the composition flag before its final input.
    // Every new terminal identity gets a new control, so old events stay detached.
    const previous = $("terminal-draft");
    const next = previous.cloneNode(true);
    previous.replaceWith(next);
    bindDraftInput(next);
  }
  stopTerminalReader();
  if (changing) resetTerminalScroll();
  if (changing) state.terminalSizingId = null;
  renderTerminalMods();
  state.inputEpoch++;
  state.inputQueue = Promise.resolve();
  state.inputFailed = false;
  clearTerminalMenu();
  state.terminal = terminal;
  state.terminalAlive = terminal.alive !== false && !terminal.closed;
  state.terminalVisible = true;
  window.SessionholicWorkspace?.changed();
  state.dockSide = "terminal";
  renderConnectivity();
  // A phone pushes the terminal like its other screens (and an edge swipe pops it); a wider
  // screen presents it over the board.
  const shown = presenting && !docking && !inline
    ? navTransition(phoneLayout() ? "push" : "present", () => showTerminalScreen(true)) : (showTerminalScreen(true), null);
  if (!inline || document.activeElement?.id !== "chat-input") releaseBoardFocus();
  updateThemeColor();
  if (boardCovered()) closeEvents();
  $("terminal-title").textContent = terminalTitle(terminal, "진행 중인 작업");
  $("terminal-route").textContent = targetLabel(terminalInfo(terminal));
  const nativeHost = terminalInfo(terminal).nativeSource?.host || terminalInfo(terminal).host;
  $("terminal-back").dataset.boardLabel = `${hostLabel(nativeHost)}의 작업을 보드에서 보기`;
  renderDockToggle();
  const copy = terminalCloseCopy(terminal);
  $("terminal-close").textContent = copy.action;
  $("terminal-close").setAttribute("aria-label", copy.action);
  $("terminal-close").className = `terminal-button terminal-close${copy.danger ? " danger-quiet" : ""}`;
  $("terminal-close").disabled = !state.terminalAlive;
  $("terminal-context").textContent = terminalContextCopy(terminal, copy);
  renderTerminalPermission(terminal);
  restoreTerminalDraft(terminal);
  $("terminal-draft").value = state.drafts.get(draftKey(terminal)) || "";
  state.terminalRawComposerId = inline?.key && terminalHasRawDraft(terminal) ? terminal.id : null;
  renderDetailMode();
  state.composing = false;
  state.draftRevision++;
  $("draft-note").textContent = "";
  terminalError();
  renderTerminalReturn();
  $("terminal-reopen").hidden = true;
  state.dockBeside = null;
  syncBeside();
  if (sessionComposerTerminal()) {
    const selected = selectedSession();
    loadChatState(selected, true);
    syncEvents();
  }
  if (!state.terminalAlive) {
    showTerminalEnded();
    return;
  }
  if (!xtermReady() || !terminalFontsReady) {
    const viewport = $("terminal-viewport");
    viewport.classList?.add("is-loading");
    terminalStatus("터미널 화면을 불러오고 있습니다…");
    try {
      await loadXterm();
    } catch {
      if (current()) {
        terminalStatus("터미널 화면을 불러오지 못했습니다.");
        terminalError("터미널 화면 파일을 받지 못했습니다. 연결을 확인한 뒤 보드로 돌아가 다시 열어 주세요.");
      }
      return;
    } finally {
      viewport.classList?.remove("is-loading");
    }
    if (!current()) return;
  }
  // xterm measures its cells on open, so the screen must be visible first.
  if (shown?.updateCallbackDone) {
    await shown.updateCallbackDone.catch(() => {});
    if (!current()) return;
  }
  if (changing || !state.term) {
    state.term?.dispose();
    state.terminalAfter = 0;
    state.terminalEpoch = null;
    state.terminalScreenSize = null;
    state.lastSize = "";
    $("terminal-viewport").replaceChildren();
    state.term = new Terminal({
      cols: 120,
      rows: 30,
      fontFamily: TERMINAL_FONT,
      fontSize: state.fontSize,
      fontWeight: "400",
      fontWeightBold: "400",
      lineHeight: TERMINAL_LINE_HEIGHT,
      letterSpacing: 0,
      minimumContrastRatio: 4.5,
      cursorBlink: true,
      scrollback: 5000,
      screenReaderMode: state.screenReaderMode,
      // ⌥ with a key is Meta (ESC first) for the CLI, not a special character.
      macOptionIsMeta: true,
      convertEol: false,
      allowProposedApi: false,
      theme: {
        background: "#161618",
        foreground: "#ececf1",
        cursor: "#0a84ff",
        selectionBackground: "rgba(142,142,147,0.35)",
      },
    });
    state.fit = new FitAddon.FitAddon();
    state.term.loadAddon(state.fit);
    state.term.open($("terminal-viewport"));
    configureTerminalKeyboard();
    const sender = state.term, terminalId = state.terminal.id;
    // An app that asked for the mouse gets the wheel from xterm itself (tmux
    // forwards it); otherwise the wheel scrolls tmux history instead of
    // reaching the CLI as arrow keys.
    sender.attachCustomKeyEventHandler?.((event) =>
      window.SessionholicTerminalIme?.keyEvent?.(sender, event, xtermKeyEvent) ?? xtermKeyEvent(event));
    state.term.attachCustomWheelEventHandler?.((event) => {
      if ((state.term?.modes?.mouseTrackingMode || "none") !== "none") return true;
      queueTerminalScroll(event.deltaY / terminalLineHeight());
      return false;
    });
    state.term.onData((text) => {
      if (!state.connected || state.term !== sender || state.terminal?.id !== terminalId) return;
      state.terminalScrollLines = 0;
      renderTerminalScroll();
      // xterm's direct key stream follows the pane visible in the terminal.
      sendInput(text, { directKeys: true }).catch(() => {});
    });
    state.term.onBinary((data) => {
      if (state.connected)
        terminalError(
          "이 입력 형식은 지원하지 않습니다. 일반 키보드 입력을 사용해 주세요.",
        );
    });
  }
  requestAnimationFrame(fitTerminal);
  if (document.activeElement?.id === "chat-input" && sessionComposerTerminal() ||
      document.activeElement?.closest?.("#terminal-screen")) activateTerminalSizing();
  renderTerminalReturn();
  terminalStatus("터미널에 연결하고 있습니다…", false, { manualReconnect: false });
  startTerminalReader();
}
const TERMINAL_RETRIES = 6;
const TERMINAL_READ_TIMEOUT_MS = 15000;
const TERMINAL_RECONNECT_MS = 30000;
function resumeTerminalReader() {
  if (!state.authenticated || document.hidden || !state.terminalVisible || !state.terminalAlive ||
      state.terminal?.closed || state.inputFailed || networkOffline() || window.SessionholicWorkspace?.visible() === false) return;
  if (!state.terminalAbort || state.terminalAbort.signal.aborted || state.terminalReconnectTimer !== null ||
      !state.connected && state.terminalRetry > 0 ||
      state.terminalReadStartedAt && Date.now() - state.terminalReadStartedAt >= TERMINAL_READ_TIMEOUT_MS)
    return startTerminalReader();
}
async function startTerminalReader({ manual = false } = {}) {
  if (window.SessionholicWorkspace?.visible() === false) return;
  if (networkOffline()) return;
  if (!state.terminal || !state.terminalVisible || document.hidden) return;
  if (state.inputFailed && !manual) return;
  if (!state.terminalAlive || state.terminal.closed) {
    showTerminalEnded();
    renderTerminalReturn();
    return;
  }
  stopTerminalReader();
  const run = state.terminalRun;
  const id = state.terminal.id;
  const authEpoch = state.authEpoch;
  const controller = new AbortController();
  state.terminalAbort = controller;
  state.inputFailed = false;
  state.inputEpoch++;
  terminalError();
  terminalStatus("터미널에 연결하고 있습니다…", false, { manualReconnect: false });
  // A resumed page needs the current screen, not minutes of queued ANSI history.
  let freshScreen = true;
  while (
    run === state.terminalRun &&
    state.terminalVisible &&
    !document.hidden
  ) {
    try {
      // The server waits at most ten seconds. A lost connection is bounded even
      // on browsers without the native timeout API.
      state.terminalReadStartedAt = Date.now();
      const result = await api(
        `/api/terminal/${encodeURIComponent(id)}/events?after=${state.terminalAfter}&wait=10${state.terminalEpoch ? `&epoch=${encodeURIComponent(state.terminalEpoch)}` : ""}${freshScreen || !state.terminalEpoch ? "&fresh=1" : ""}`,
        { signal: controller.signal, timeout: TERMINAL_READ_TIMEOUT_MS },
      );
      if (run !== state.terminalRun) return;
      state.terminalReadStartedAt = 0;
      // A malformed reply counts as a failed read, so it can never spin this loop.
      if (!result || !Number.isFinite(Number(result.after)))
        throw new Error("터미널 응답 형식이 올바르지 않습니다.");
      freshScreen = false;
      state.terminalRetry = 0;
      const screen = state.term;
      if (Number.isInteger(result.cols) && result.cols >= 2 && result.cols <= 500 &&
          Number.isInteger(result.rows) && result.rows >= 2 && result.rows <= 300 && screen.resize) {
        screen.resize(result.cols, result.rows);
        state.terminalScreenSize = { cols: result.cols, rows: result.rows };
      }
      const commitCursor = () => {
        if (state.terminal?.id !== id || state.term !== screen) return;
        state.terminalAfter = Number.isFinite(Number(result.after))
          ? Number(result.after)
          : state.terminalAfter;
        state.terminalEpoch = result.epoch || state.terminalEpoch;
      };
      if (result.reset) {
        screen.reset();
        if (!result.redrawn) terminalError(
          "최근 출력부터 다시 연결했습니다. 이전 대화는 보드에서 확인할 수 있습니다.",
        );
      }
      const restorePaste = typeof result.bracketedPaste === "boolean" &&
        (result.reset || screen.modes?.bracketedPasteMode !== result.bracketedPaste)
        ? `\x1b[?2004${result.bracketedPaste ? "h" : "l"}` : "";
      if (result.data || restorePaste) {
        const bytes = Uint8Array.from(restorePaste + atob(result.data || ""), (char) =>
          char.charCodeAt(0),
        );
        const written = new Promise((resolve) => screen.write(bytes, resolve));
        // xterm owns the queued bytes now. Reconnecting during its callback
        // must start after them, while a replaced screen keeps its own cursor.
        commitCursor();
        await written;
      } else commitCursor();
      if (run !== state.terminalRun) return;
      state.terminalAlive = result.alive !== false;
      updateTerminalMenu();
      if (!state.terminalAlive) {
        state.terminal.alive = false;
        $("terminal-close").disabled = true;
        showTerminalEnded();
        renderTerminalReturn();
        refreshTerminals();
        return;
      }
      if (!state.inputFailed) {
        terminalStatus("연결됨 · 입력 가능", true);
        fitTerminal();
      }
    } catch (err) {
      if (
        err.name === "AbortError" ||
        run !== state.terminalRun ||
        err.unauthorized || err.staleAuth
      )
        return;
      state.terminalReadStartedAt = 0;
      freshScreen = true;
      // Reading output is cursor based and safe to repeat; queued input is
      // still invalidated so an uncertain keystroke is never sent twice.
      state.inputEpoch++;
      const attempt = (state.terminalRetry || 0) + 1;
      state.terminalRetry = attempt;
      if (attempt > TERMINAL_RETRIES || networkOffline()) {
        state.terminalRetry = 0;
        terminalStatus("연결을 확인할 수 없습니다.", false, { manualReconnect: true });
        terminalError(
          "새 입력은 보내지 않습니다. 자동으로 다시 연결합니다. 초안은 유지됩니다.",
        );
        if (!networkOffline()) {
          const reconnect = setTimeout(() => {
            if (run !== state.terminalRun || authEpoch !== state.authEpoch || state.terminal?.id !== id ||
                state.terminalReconnectTimer !== reconnect) return;
            state.terminalReconnectTimer = null;
            if (state.authenticated) return startTerminalReader();
          }, TERMINAL_RECONNECT_MS);
          state.terminalReconnectTimer = reconnect;
        }
        return;
      }
      terminalStatus(`연결이 끊겨 다시 연결하는 중… (${attempt}/${TERMINAL_RETRIES})`);
      await new Promise((resolve) => setTimeout(resolve, Math.min(15000, 1000 * 2 ** (attempt - 1))));
      if (run !== state.terminalRun || networkOffline()) return;
    }
  }
}
// After an input a restarted board refused, keys go nowhere until typing pauses this long:
// the rest of a fast-typed line (and its Enter) must not arrive without its start.
const INPUT_REFUSED_PAUSE_MS = 1000;
function sendInput(text, { claudePasteSubmit, directKeys } = {}) {
  if (networkOffline() || !state.connected || state.inputFailed || !state.terminal)
    return Promise.reject(new Error("터미널에 연결되어 있지 않습니다."));
  if (state.inputRefused && Date.now() - state.inputRefusedAt < INPUT_REFUSED_PAUSE_MS) {
    state.inputRefusedAt = Date.now();
    return Promise.reject(new Error("보드가 다시 시작돼 입력을 보내지 않았습니다."));
  }
  const epoch = state.inputEpoch;
  const id = state.terminal.id;
  const req = requestId();
  const send = state.inputQueue.then(async () => {
    if (
      epoch !== state.inputEpoch ||
      networkOffline() || !state.connected ||
      state.terminal?.id !== id
    )
      throw new Error("연결이 바뀌어 입력을 보내지 않았습니다.");
    try {
      await api(`/api/terminal/${encodeURIComponent(id)}/input`, {
        method: "POST",
        body: { text, requestId: req, claudePasteSubmit, directKeys },
      });
      if (state.inputRefused) {
        state.inputRefused = false;
        terminalError("");
      }
    } catch (err) {
      if (err.code === "csrf_expired" && !err.unauthorized && !err.staleAuth && epoch === state.inputEpoch) {
        // A restarted board refused it before anything ran, so it was surely not sent, and
        // the reader stays. Keys queued behind it and typed until a pause are dropped too
        // (never a partial line); the next one waits for the new token.
        state.inputEpoch++;
        state.inputRefused = true;
        state.inputRefusedAt = Date.now();
        terminalError("보드가 다시 시작돼 이 입력은 보내지 않았습니다. 화면을 확인한 뒤 다시 입력해 주세요.");
        try {
          await refreshCsrf(state.authEpoch);
        } catch {
          /* the next input is refused the same way and tries again */
        }
        throw err;
      }
      if (err.code !== "claude_pane_unavailable" && !err.unauthorized && !err.staleAuth && epoch === state.inputEpoch) {
        state.inputFailed = true;
        state.inputEpoch++;
        stopTerminalReader();
        terminalStatus("입력 전달을 확인하지 못했습니다.", false, { manualReconnect: true });
        terminalError(
          "입력이 반영됐을 수도 있어 자동으로 다시 보내지 않습니다. 다시 연결한 뒤 터미널 내용을 확인해 주세요.",
        );
      }
      throw err;
    }
  });
  state.inputQueue = send.catch(() => {});
  return send;
}
function returnToBoard({ selectLaunchedSource = true, animate = true, loadChat = true } = {}) {
  if (state.inlineTerminal) {
    const s = selectedSession();
    if (s) state.detailModes.set(conversationIdentity(s), "chat");
    leaveInlineTerminal({ loadChat }); return;
  }
  saveDraft();
  stopTerminalReader();
  state.inputEpoch++;
  state.terminalOpenRun++;
  const wasDocked = state.docked;
  state.dockBeside = null;
  state.terminalVisible = false;
  renderConnectivity();
  if (animate && !wasDocked) navTransition(phoneLayout() ? "pop" : "dismiss", () => showTerminalScreen(false));
  else showTerminalScreen(false);
  updateThemeColor();
  renderTerminalReturn();
  schedule();
  syncEvents();
  const info = terminalInfo(state.terminal);
  if (selectLaunchedSource && state.authenticated && info.nativeSource &&
      ["handoff", "transfer"].includes(info.launchMode || info.mode)) {
    // Returning from the new execution follows the destination the user launched.
    // Its draft is separate; choosing any source in the list still never redirects.
    openNativeChat(state.terminal);
  }
  const selected = selectedSession();
  if (selected && loadChat) loadChatState(selected, true);
}
function renderTerminalReturn() {
  const exists = !!state.terminal && state.terminalAlive && state.terminal.alive !== false && !state.terminal.closed;
  $("terminal-return").hidden = !exists || state.terminalVisible;
  const info = terminalInfo(state.terminal);
  const host = capsHost(info.host)?.label || info.host;
  $("terminal-return-label").textContent = exists
    ? [terminalTitle(state.terminal), host].filter(Boolean).join(" · ")
    : "";
  $("return-terminal").setAttribute?.("aria-label", exists ? `열린 터미널로 돌아가기: ${$("terminal-return-label").textContent}` : "열린 터미널로 돌아가기");
}
function touchDevice() {
  return !!window.matchMedia?.("(pointer: coarse)").matches;
}
function directTerminalInput() {
  return typeof state.directTerminalInput === "boolean" ? state.directTerminalInput : !touchDevice();
}
function configureTerminalKeyboard() {
  // Mobile IMEs and dictation rewrite whole words inside xterm's hidden field,
  // which reaches the CLI as repeated text. Touch devices type in the input bar.
  const field = state.term?.textarea;
  if (!field?.setAttribute) return;
  window.SessionholicTerminalIme?.install(state.term, undefined, (events) => {
    sendDictationTrace({ trace: { env: { field: "terminalIme" }, events } }, "");
  });
  if (directTerminalInput()) field.removeAttribute("inputmode");
  else field.setAttribute("inputmode", "none");
}
function terminalLineHeight() {
  return Math.max(8, (state.fontSize || TERMINAL_DEFAULT_FONT_SIZE) * TERMINAL_LINE_HEIGHT);
}
function renderTerminalScroll() {
  const scrolled = state.terminalScrollLines > 0;
  $("terminal-bottom")?.classList?.toggle?.("is-active", scrolled);
  $("terminal-screen")?.classList?.toggle?.("is-scrolled", scrolled);
  const live = $("terminal-live");
  if (!live) return;
  live.hidden = !scrolled;
  if (scrolled) {
    measureTerminalTools();
    live.textContent = `실시간으로 ↓ · ${state.terminalScrollLines}줄 위`;
    const tools = $("terminal-tools") || document.querySelector?.(".terminal-tools");
    if (live.style && tools?.offsetHeight) live.style.bottom = `${tools.offsetHeight + 12}px`;
  }
}
function queueTerminalScroll(lines) {
  if (!state.connected || !state.terminal || !Number.isFinite(lines) || !lines) return;
  state.terminalScrollPending += lines;
  if (state.terminalScrollTimer || state.terminalScrollInFlight) return;
  state.terminalScrollTimer = setTimeout(flushTerminalScroll, 60);
}
async function flushTerminalScroll() {
  state.terminalScrollTimer = null;
  const whole = Math.trunc(state.terminalScrollPending);
  if (!whole || !state.terminal) return;
  state.terminalScrollPending -= whole;
  // Up reveals older output. Below the live screen there is nothing in tmux
  // history, but an app that owns its screen (alternate screen) scrolls itself.
  let lines = Math.max(-200, Math.min(200, whole));
  if (lines > 0 && state.terminalScrollMode === "history") lines = Math.min(lines, state.terminalScrollLines);
  if (!lines) return;
  const estimate = Math.max(0, state.terminalScrollLines - lines);
  // A reply or a later swipe belongs to the terminal the swipe was made on; a request
  // still on its way for an earlier terminal never holds up the next one's.
  const target = state.terminal.id, generation = state.terminalScrollGeneration;
  const mine = () => generation === state.terminalScrollGeneration && state.terminal?.id === target;
  state.terminalScrollInFlight = true;
  try {
    const result = await api(`/api/terminal/${encodeURIComponent(target)}/scroll`,
      { method: "POST", body: { lines } });
    if (!mine()) return;
    if (result?.mode === "app") {
      state.terminalScrollMode = "app";
      state.terminalScrollLines = 0;
    } else {
      state.terminalScrollMode = "history";
      state.terminalScrollLines = Number.isInteger(result?.position) ? result.position : estimate;
    }
  } catch {
    if (!mine()) return;
    state.terminalScrollLines = 0;
    stopTerminalMomentum();
  } finally {
    if (generation === state.terminalScrollGeneration) state.terminalScrollInFlight = false;
    if (mine()) {
      renderTerminalScroll();
      // Swipes that arrived during the request are sent next, never dropped or doubled.
      if (Math.trunc(state.terminalScrollPending) && !state.terminalScrollTimer)
        state.terminalScrollTimer = setTimeout(flushTerminalScroll, 30);
    }
  }
}
async function terminalScrollEnd() {
  stopTerminalMomentum();
  state.terminalScrollPending = 0;
  state.terminalScrollLines = 0;
  renderTerminalScroll();
  state.term?.scrollToBottom();
  if (!state.connected || !state.terminal) return;
  try {
    await api(`/api/terminal/${encodeURIComponent(state.terminal.id)}/scroll-end`, { method: "POST", body: {} });
  } catch {
    /* typing also returns to the live screen */
  }
}
// Another terminal: swipes waiting for it, its reply and its position do not carry over.
function resetTerminalScroll() {
  state.terminalScrollGeneration++;
  state.terminalScrollInFlight = false;
  clearTimeout(state.terminalScrollTimer);
  state.terminalScrollTimer = null;
  stopTerminalMomentum();
  state.terminalScrollPending = 0;
  state.terminalScrollLines = 0;
  state.terminalScrollMode = null;
  renderTerminalScroll();
}
function stopTerminalMomentum() {
  if (state.terminalMomentum) globalThis.cancelAnimationFrame?.(state.terminalMomentum);
  state.terminalMomentum = null;
}
// A flick keeps scrolling and slows down, like any native list.
function startTerminalMomentum(velocity) {
  stopTerminalMomentum();
  let speed = velocity;
  let last = Date.now();
  const started = last;
  const step = () => {
    const now = Date.now();
    const elapsed = Math.max(1, now - last);
    last = now;
    queueTerminalScroll((-speed * elapsed) / terminalLineHeight());
    speed *= Math.pow(GESTURE.momentumDecay, elapsed / 16);
    if (Math.abs(speed) < GESTURE.momentumStopSpeed || now - started > GESTURE.momentumMaxMs || !state.connected) {
      state.terminalMomentum = null;
      return;
    }
    state.terminalMomentum = requestAnimationFrame(step);
  };
  state.terminalMomentum = requestAnimationFrame(step);
}
function bindTerminalTouchScroll(node) {
  let lastY = null;
  let samples = [];
  // Two fingers change the text size instead of scrolling; saved on release.
  let pinch = null;
  const endPinch = () => {
    if (pinch?.changed) {
      prefs.set("fontSize", state.fontSize);
      redock();
      fitTerminal();
      toast(`터미널 글자 크기 ${state.fontSize}`);
    }
    pinch = null;
  };
  // Capture phase: xterm's own layers must not swallow the gesture first.
  node.addEventListener("touchstart", (event) => {
    stopTerminalMomentum();
    if (event.touches.length === 2) {
      pinch = { size: state.fontSize, distance: touchDistance(event.touches), changed: false };
      lastY = null;
      samples = [];
      return;
    }
    // A new single touch starts a new gesture (also after a cancelled pinch).
    if (event.touches.length === 1) endPinch();
    if (pinch) return;
    lastY = event.touches.length === 1 ? event.touches[0].clientY : null;
    samples = lastY === null ? [] : [[Date.now(), lastY]];
  }, { passive: true, capture: true });
  node.addEventListener("touchmove", (event) => {
    if (pinch) {
      if (event.touches.length === 2 &&
          setTerminalFontSize(pinchFontSize(pinch.size, pinch.distance, touchDistance(event.touches)), { persist: false }))
        pinch.changed = true;
      if (event.cancelable) event.preventDefault();
      return;
    }
    if (lastY === null || event.touches.length !== 1) return;
    const y = event.touches[0].clientY;
    // Dragging down reveals older lines, as in any scrolling list.
    queueTerminalScroll((lastY - y) / terminalLineHeight());
    lastY = y;
    samples.push([Date.now(), y]);
    if (samples.length > 6) samples.shift();
    if (event.cancelable) event.preventDefault();
  }, { passive: false, capture: true });
  node.addEventListener("touchend", (event) => {
    if (pinch) {
      // The finger left behind does not start a scroll.
      if ((event?.touches?.length || 0) < 2) endPinch();
      lastY = null;
      samples = [];
      return;
    }
    const recent = samples.filter(([time]) => Date.now() - time < 100);
    if (recent.length >= 2) {
      const [t0, y0] = recent[0];
      const [t1, y1] = recent[recent.length - 1];
      const velocity = (y1 - y0) / Math.max(1, t1 - t0);
      if (Math.abs(velocity) > GESTURE.momentumMinSpeed) startTerminalMomentum(velocity);
    }
    lastY = null;
    samples = [];
  }, { passive: true, capture: true });
}
function resizeDraft() {
  const input = $("terminal-draft");
  if (!input?.style || state.composing) return;
  const before = input.style.height;
  const style = window.getComputedStyle?.(input);
  const content = inputContentHeight(input, ipadWorkspace() ? style : null, () => {
    input.style.height = "auto";
    return input.scrollHeight;
  });
  const line = parseFloat(style?.lineHeight) || 22;
  input.style.height = `${Math.min(content, line * (compactSessionLayout() ? 3 : 4) + 20)}px`;
  // A taller or shorter input bar changes the terminal's rows; refit so no line is hidden.
  if (input.style.height !== before) requestAnimationFrame(fitTerminal);
}
// --- Terminal keys: modifiers on the key bar and a hardware keyboard -------------
// What a key sends to the CLI, as a terminal emulator would (xterm's sequences).
// Ctrl, ⌥ and ⌘ on the key bar hold for the next key. ⌘ has line-editing meanings only:
// macOS conventions on a Mac host, the Windows console's own keys on a Windows host.
const TERMINAL_KEY_ALIASES = {
  Esc: "Escape", Up: "ArrowUp", Down: "ArrowDown", Left: "ArrowLeft", Right: "ArrowRight",
  UIKeyInputUpArrow: "ArrowUp", UIKeyInputDownArrow: "ArrowDown", UIKeyInputLeftArrow: "ArrowLeft",
  UIKeyInputRightArrow: "ArrowRight", UIKeyInputEscape: "Escape", UIKeyInputPageUp: "PageUp",
  UIKeyInputPageDown: "PageDown", UIKeyInputHome: "Home", UIKeyInputEnd: "End",
};
const TERMINAL_CURSOR_KEYS = { ArrowUp: "A", ArrowDown: "B", ArrowRight: "C", ArrowLeft: "D", Home: "H", End: "F" };
const TERMINAL_TILDE_KEYS = { Insert: 2, Delete: 3, PageUp: 5, PageDown: 6, F5: 15, F6: 17, F7: 18, F8: 19,
  F9: 20, F10: 21, F11: 23, F12: 24 };
const TERMINAL_FUNCTION_KEYS = { F1: "P", F2: "Q", F3: "R", F4: "S" };
const TERMINAL_CTRL_DIGITS = { 2: "\x00", 3: "\x1b", 4: "\x1c", 5: "\x1d", 6: "\x1e", 7: "\x1f", 8: "\x7f" };
const TERMINAL_EDIT_KEYS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "Tab",
  "Backspace", "Delete", "Escape"]);
const TERMINAL_ALWAYS_KEYS = /^(F([1-9]|1[0-2])|PageUp|PageDown|Insert)$/;
// The bar's own keys as names, for when a held modifier combines with one.
const TERMINAL_BAR_KEYS = {
  escape: ["Escape"], tab: ["Tab"], backtab: ["Tab", { shift: true }], interrupt: ["c", { ctrl: true }],
  "ctrl-j": ["j", { ctrl: true }], "ctrl-u": ["u", { ctrl: true }], "ctrl-x": ["x", { ctrl: true }],
  "ctrl-l": ["l", { ctrl: true }], "ctrl-up": ["ArrowUp", { ctrl: true }], "shift-left": ["ArrowLeft", { shift: true }],
  up: ["ArrowUp"], left: ["ArrowLeft"], down: ["ArrowDown"],
  right: ["ArrowRight"], enter: ["Enter"],
};
const TERMINAL_BAR_BYTES = {
  escape: "\x1b",
  tab: "\t",
  backtab: "\x1b[Z",
  up: "\x1b[A",
  down: "\x1b[B",
  left: "\x1b[D",
  right: "\x1b[C",
  interrupt: "\x03",
  "ctrl-j": "\n",
  "ctrl-u": "\x15",
  "ctrl-x": "\x18",
  "ctrl-l": "\x0c",
  "ctrl-up": "\x1b[1;5A",
  "shift-left": "\x1b[1;2D",
  enter: "\r",
};
function terminalKeyBytes(key, mods = {}, { windows = false } = {}) {
  key = TERMINAL_KEY_ALIASES[key] || key;
  const ctrl = !!mods.ctrl, alt = !!mods.alt, shift = !!mods.shift, meta = !!mods.meta;
  if (meta) {
    // ⌘←/→ to the line's start or end, ⌘⌫ deletes back to its start.
    const edits = windows ? { ArrowLeft: "\x1b[H", ArrowRight: "\x1b[F", Backspace: "\x1b[1;5H" }
      : { ArrowLeft: "\x01", ArrowRight: "\x05", Backspace: "\x15" };
    return ctrl || alt ? null : edits[key] || null;
  }
  if (alt && !ctrl && !shift && ["ArrowLeft", "ArrowRight", "Backspace"].includes(key)) {
    // ⌥←/→ by word and ⌥⌫ deletes a word, as Terminal and the Windows console do it.
    return (windows ? { ArrowLeft: "\x1b[1;5D", ArrowRight: "\x1b[1;5C", Backspace: "\x08" }
      : { ArrowLeft: "\x1bb", ArrowRight: "\x1bf", Backspace: "\x1b\x7f" })[key];
  }
  const level = 1 + (shift ? 1 : 0) + (alt ? 2 : 0) + (ctrl ? 4 : 0);
  if (TERMINAL_CURSOR_KEYS[key]) return level > 1 ? `\x1b[1;${level}${TERMINAL_CURSOR_KEYS[key]}` : `\x1b[${TERMINAL_CURSOR_KEYS[key]}`;
  if (TERMINAL_TILDE_KEYS[key]) return level > 1 ? `\x1b[${TERMINAL_TILDE_KEYS[key]};${level}~` : `\x1b[${TERMINAL_TILDE_KEYS[key]}~`;
  if (TERMINAL_FUNCTION_KEYS[key]) return level > 1 ? `\x1b[1;${level}${TERMINAL_FUNCTION_KEYS[key]}` : `\x1bO${TERMINAL_FUNCTION_KEYS[key]}`;
  const prefix = alt ? "\x1b" : "";
  if (key === "Tab") return shift ? "\x1b[Z" : prefix + "\t";
  if (key === "Enter") return prefix + "\r";
  if (key === "Escape") return "\x1b";
  if (key === "Backspace") return prefix + (ctrl ? "\x08" : "\x7f");
  if (typeof key !== "string" || [...key].length !== 1) return null;
  if (!ctrl) return prefix + key;
  if (key === " ") return prefix + "\x00";
  if (TERMINAL_CTRL_DIGITS[key]) return prefix + TERMINAL_CTRL_DIGITS[key];
  if (key === "?") return prefix + "\x7f";
  const code = key.toUpperCase().charCodeAt(0);
  return code >= 64 && code <= 95 ? prefix + String.fromCharCode(code & 0x1f) : null;
}
// A key pressed with a modifier, by its place on the keyboard: a Korean layout prints ㅊ
// and ⌥ prints å, but Ctrl+C is meant.
function hardwareKeyName(event) {
  const key = TERMINAL_KEY_ALIASES[event.key] || String(event.key || "");
  if (!(event.ctrlKey || event.altKey || event.metaKey || anyTerminalMod()) || typeof event.code !== "string") return key;
  const letter = /^Key([A-Z])$/.exec(event.code);
  if (letter) return event.shiftKey ? letter[1] : letter[1].toLowerCase();
  const digit = /^Digit([0-9])$/.exec(event.code);
  if (digit) return digit[1];
  return { Space: " ", Minus: "-", Equal: "=", BracketLeft: "[", BracketRight: "]", Backslash: "\\",
    Semicolon: ";", Quote: "'", Comma: ",", Period: ".", Slash: "/", Backquote: "`" }[event.code] || key;
}
function appleBrowser() {
  return /Mac|iPhone|iPad|iPod/.test(String(globalThis.navigator?.platform || globalThis.navigator?.userAgent || ""));
}
const TERMINAL_MODIFIER_NAMES = ["Process", "Unidentified", "Dead", "Shift", "Control", "Alt", "Meta", "CapsLock",
  "HangulMode", "HanjaMode", "KanaMode", "Lang1", "Lang2"];
// The bytes a hardware key sends while a terminal shows, or null to leave it to the page
// (or to the input bar: a typed draft keeps the keyboard's own editing, see below).
function terminalKeyFromEvent(event, { draftEmpty = true, focusless = false } = {}) {
  if (!event || event.isComposing || event.keyCode === 229) return null;
  const sticky = state.terminalMods || {};
  const mods = { ctrl: !!(event.ctrlKey || sticky.ctrl), alt: !!(event.altKey || sticky.alt),
    shift: !!event.shiftKey, meta: !!(event.metaKey || sticky.meta) };
  const key = hardwareKeyName(event);
  if (TERMINAL_MODIFIER_NAMES.includes(key)) return null;
  const options = { windows: terminalOnWindows() };
  // A typed draft keeps the keyboard's own editing: ⌘ and ⌥ (Ctrl on a PC) arrows and ⌫ move
  // and delete in it, and a Mac's ⌥ prints its characters (⌥₩ is \ on a Korean Mac). A PC's
  // Alt types nothing (and Alt+← is the browser's Back), so it stays Meta for the CLI, as do
  // modifiers held on the bar.
  const typed = !focusless && !draftEmpty;
  const apple = appleBrowser();
  // ⌘C, ⌘V and the rest stay the browser's; ⌘ only edits the line.
  if (mods.meta) {
    if (!["ArrowLeft", "ArrowRight", "Backspace"].includes(key) || (typed && !sticky.meta)) return null;
    return terminalKeyBytes(key, mods, options);
  }
  if (TERMINAL_ALWAYS_KEYS.test(key)) return terminalKeyBytes(key, mods, options);
  if ([...key].length === 1) {
    const raw = String(event.key || "");
    if (!apple && event.ctrlKey && !sticky.ctrl) {
      // AltGr (Ctrl+Alt on a PC) prints a character: into the input bar, or as it is.
      if (event.altKey && [...raw].length === 1 && raw.toLowerCase() !== key.toLowerCase())
        return focusless ? raw : null;
      // A PC browser pastes with Ctrl+V and keeps Ctrl+C/X/A/Z for a typed draft;
      // on Apple keyboards ⌘ does those (and Ctrl+V reaches the CLI, which pastes images).
      if (!focusless && (key.toLowerCase() === "v" || (typed && "cxaz".includes(key.toLowerCase())))) return null;
    }
    if (!focusless && apple && event.altKey && !sticky.alt && !mods.ctrl) return null;
    if (mods.ctrl || mods.alt || focusless) return terminalKeyBytes(key, mods, options);
    return null;
  }
  if (key === "Enter") return focusless ? terminalKeyBytes(key, mods, options) : null;
  if (TERMINAL_EDIT_KEYS.has(key) && (!typed || sticky.ctrl || sticky.alt || (event.altKey && !apple)))
    return terminalKeyBytes(key, mods, options);
  return null;
}
// A real key (not a modifier, nor one an input method is still composing): a held bar
// modifier it does not combine with is released, so it never lands on a later key.
function releasesTerminalMods(event) {
  return !!event && !event.isComposing && event.keyCode !== 229
    && !TERMINAL_MODIFIER_NAMES.includes(TERMINAL_KEY_ALIASES[event.key] || String(event.key || ""));
}
function terminalOnWindows() {
  return capsHost(terminalInfo(state.terminal).host)?.platform === "windows";
}
function anyTerminalMod() {
  const mods = state.terminalMods || {};
  return !!(mods.ctrl || mods.alt || mods.meta);
}
function renderTerminalMods() {
  const windows = terminalOnWindows();
  for (const node of $("terminal-keys")?.querySelectorAll?.("button[data-mod]") || []) {
    const name = node.dataset.mod;
    node.setAttribute("aria-pressed", String(!!state.terminalMods[name]));
    if (name === "alt") node.textContent = windows ? "Alt" : "⌥";
    // A Windows host has no ⌘; Ctrl and Alt do its editing there.
    if (name === "meta") node.hidden = windows;
  }
}
function toggleTerminalMod(name) {
  if (!(name in state.terminalMods)) return;
  state.terminalMods = { ...state.terminalMods, [name]: !state.terminalMods[name] };
  renderTerminalMods();
}
function clearTerminalMods() {
  if (!anyTerminalMod()) return;
  state.terminalMods = { ctrl: false, alt: false, meta: false };
  renderTerminalMods();
}
function sendTerminalBytes(bytes) {
  if (!bytes || state.composing || state.draftPaste) return;
  state.terminalScrollLines = 0;
  renderTerminalScroll();
  sendInput(bytes, { directKeys: true }).catch(() => {});
}
// The bar's slash commands, typed into the CLI's own input and run there.
const TERMINAL_BAR_COMMANDS = { model: "/model", effort: "/effort" };
// Typed as a person would, then a separate Enter once the CLI has read it (as the input bar's
// send does), so a CLI that treats a fast burst as a paste still runs the command.
async function sendTerminalCommand(text) {
  if (state.composing || state.draftPaste) return;
  const id = state.terminal?.id, epoch = state.inputEpoch;
  state.terminalScrollLines = 0;
  renderTerminalScroll();
  try {
    if (pinnedClaudeTerminal(terminalInfo(state.terminal))) {
      await sendInput(text, { claudePasteSubmit: true });
      return;
    }
    await sendInput(text);
    await new Promise((resolve) => setTimeout(resolve, 120));
    if (state.terminal?.id !== id || state.inputEpoch !== epoch) return;
    await sendInput("\r");
  } catch {}
}
// A key on the bar: its own bytes, or combined with the held modifiers (then released).
function pressTerminalKey(name) {
  if (state.composing || state.draftPaste) return;
  // Pointer presses on the key bar retain xterm focus, so no blur commits its input.
  window.SessionholicTerminalIme?.flush(state.term);
  if (TERMINAL_BAR_COMMANDS[name]) {
    // A held modifier means nothing to a command; it does not wait for a later key either.
    clearTerminalMods();
    return sendTerminalCommand(TERMINAL_BAR_COMMANDS[name]);
  }
  if (name === "alt-left") {
    clearTerminalMods();
    sendTerminalBytes(terminalKeyBytes("ArrowLeft", { alt: true }, { windows: terminalOnWindows() }));
    return;
  }
  let bytes = TERMINAL_BAR_BYTES[name];
  if (anyTerminalMod()) {
    const [key, base = {}] = TERMINAL_BAR_KEYS[name] || [];
    const mods = state.terminalMods;
    const combined = key && terminalKeyBytes(key, { ...base, ctrl: base.ctrl || mods.ctrl, alt: mods.alt, meta: mods.meta },
      { windows: terminalOnWindows() });
    if (combined) bytes = combined;
    clearTerminalMods();
  }
  sendTerminalBytes(bytes);
}
// A held modifier and a character typed into the input bar: sent as that combination.
function draftBeforeInput(event) {
  if (!anyTerminalMod() || event.inputType !== "insertText" || typeof event.data !== "string" || [...event.data].length !== 1) return;
  const bytes = terminalKeyBytes(event.data, { ...state.terminalMods }, { windows: terminalOnWindows() });
  if (!bytes) {
    // Typed as it is; the held modifier does not wait for a later key.
    clearTerminalMods();
    return;
  }
  event.preventDefault();
  clearTerminalMods();
  sendTerminalBytes(bytes);
}
// With nothing focused (the terminal just opened), a hardware keyboard types into the CLI.
// A focused control keeps its keys, and Tab moves the focus as on any page.
function terminalDocumentKey(event) {
  if (!state.terminalVisible || (state.docked && state.dockSide !== "terminal") || event.defaultPrevented ||
      editingText() || dictationListening($("terminal-draft")) || sessionComposerTerminal() && dictationListening($("chat-input"))) return false;
  const active = document.activeElement;
  if ((active && active !== document.body && active !== document.documentElement) || event.key === "Tab") {
    // Not for the CLI: a held bar modifier must not wait for a later key either.
    if (releasesTerminalMods(event)) clearTerminalMods();
    return false;
  }
  if (event.target?.closest?.(".xterm, dialog[open], details[open]")) return false;
  if (document.querySelector?.("dialog[open]")) return false;
  if (!event.ctrlKey && !event.altKey && !event.metaKey && !anyTerminalMod() &&
      (event.isComposing || event.keyCode === 229 || ["Process", "Dead"].includes(event.key) ||
       [...String(event.key || "")].length === 1 && /[^\x00-\x7f]/.test(event.key))) {
    // A body keydown has no editor in which the IME can compose. Give the
    // browser a real textarea; never send the intermediate Hangul jamo.
    const input = sessionComposerTerminal() ? $("chat-input") : $("terminal-draft");
    if (input && !input.disabled && !input.readOnly) input.focus?.({ preventScroll: true });
    return false;
  }
  const bytes = terminalKeyFromEvent(event, { focusless: true });
  if (!bytes) {
    if (releasesTerminalMods(event)) clearTerminalMods();
    return false;
  }
  event.preventDefault();
  clearTerminalMods();
  sendTerminalBytes(bytes);
  return true;
}
// xterm has the focus: it sends most keys itself; ⌘ edits, ⌥ word moves and held bar
// modifiers are ours (the keypress that follows a handled keydown is swallowed too).
function xtermKeyEvent(event) {
  if (event.type === "keypress" && (event.isComposing || event.keyCode === 229)) return false;
  if (event.type !== "keydown") return !state.terminalKeyHandled;
  state.terminalKeyHandled = false;
  const ours = anyTerminalMod() || event.metaKey || (event.altKey && ["ArrowLeft", "ArrowRight", "Backspace"].includes(event.key));
  if (!ours) return true;
  const bytes = terminalKeyFromEvent(event, { focusless: true });
  if (!bytes) {
    if (releasesTerminalMods(event)) clearTerminalMods();
    return true;
  }
  event.preventDefault?.();
  state.terminalKeyHandled = true;
  clearTerminalMods();
  sendTerminalBytes(bytes);
  return false;
}
// A phone or a tablet: an iPad with a keyboard and trackpad attached reports a fine pointer.
function mobileDevice() {
  const nav = globalThis.navigator;
  return touchDevice() || /Android|iPhone|iPad|iPod/i.test(String(nav?.userAgent || "")) ||
    /Mac/i.test(String(nav?.platform || "")) && (nav?.maxTouchPoints || 0) > 1;
}
function mobileComposerEnter(event) {
  return mobileDevice() && event.key === "Enter" && !event.ctrlKey && !event.metaKey && !event.altKey;
}
function draftKeydown(event) {
  if (mobileComposerEnter(event)) {
    if (releasesTerminalMods(event)) clearTerminalMods();
    return; // The textarea inserts a newline; only the send button submits on touch keyboards.
  }
  // A hardware keyboard's terminal keys go to the CLI (see terminalKeyFromEvent). A key held
  // down from a typed draft (⌫, say) stops at its start instead of going on into the CLI line.
  const empty = !event.target?.value;
  if (!event.repeat) state.draftPressEmpty = empty;
  const draftEmpty = empty && (!event.repeat || state.draftPressEmpty !== false);
  const bytes = state.terminalVisible ? terminalKeyFromEvent(event, { draftEmpty }) : null;
  if (bytes) {
    event.preventDefault();
    clearTerminalMods();
    sendTerminalBytes(bytes);
    return;
  }
  if (state.terminalVisible && releasesTerminalMods(event)) clearTerminalMods();
  // Desktop Enter sends; Shift+Enter and mobile Enter keep a newline in the draft.
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  pasteDraft(true);
}
async function pasteDraft(submit = false) {
  if (state.dictation?.nano && dictationListening($("terminal-draft"))) return;
  if (state.draftPaste) return;
  const attachmentEntry = terminalAttachmentEntry();
  if (attachmentEntry?.uploads || attachmentEntry?.uploadQueue.length) {
    $("draft-note").textContent = "첨부를 올린 뒤 보낼 수 있습니다. 글은 계속 입력할 수 있습니다.";
    return;
  }
  stopDictation({ abort: true, field: $("terminal-draft") });
  if (!state.connected || !state.terminal) {
    $("draft-note").textContent = "터미널에 다시 연결한 뒤 붙여넣어 주세요.";
    return;
  }
  const pending = { id: state.terminal.id, key: draftKey(state.terminal), epoch: state.inputEpoch, cancelled: false };
  state.draftPaste = pending;
  terminalStatus($("terminal-status").textContent, true);
  try {
    if (state.composing) {
      $("draft-note").textContent = "한글 조합을 확정하고 있습니다. 초안은 보관됩니다.";
      const committed = new Promise((resolve) => { pending.resolve = resolve; });
      pending.compositionTimer = setTimeout(() => {
        if (state.draftPaste !== pending) return;
        cancelDraftPaste();
        $("draft-note").textContent = "한글 조합을 확인하지 못해 보내지 않았습니다. 조합을 마친 뒤 다시 붙여넣어 주세요.";
        terminalStatus($("terminal-status").textContent, state.connected);
      }, 1500);
      $("terminal-draft").blur();
      if (!(await committed)) return;
      clearTimeout(pending.compositionTimer);
      pending.resolve = null;
    }
    if (pending.cancelled || state.terminal?.id !== pending.id ||
        state.inputEpoch !== pending.epoch || !state.connected) return;
    const text = $("terminal-draft").value;
    const attached = attachmentEntry?.attachments.slice() || [];
    if (attached.length && (!terminalAttachmentMatches(attachmentEntry) || attached.some((file) => !validTerminalAttachment(file) ||
        file.terminalSourceKey !== chatKey(attachmentEntry.source)))) {
      $("draft-note").textContent = "첨부를 올린 세션과 현재 터미널 연결이 다릅니다. 첨부를 제거하고 다시 추가해 주세요.";
      return;
    }
    const revision = state.draftRevision;
    if (!text && !attached.length) return;
    if (/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(text)) {
      $("draft-note").textContent =
        "초안에 제어 문자가 포함되어 있습니다. 일반 텍스트만 붙여넣을 수 있습니다.";
      return;
    }
    const pinned = pinnedClaudeTerminal(terminalInfo(state.terminal));
    const bracketed = !!state.term?.modes?.bracketedPasteMode;
    if (/[\r\n]/.test(text) && !pinned && !bracketed) {
      $("draft-note").textContent =
        "터미널의 붙여넣기 모드를 확인하지 못했습니다. 다시 연결한 뒤 보내 주세요. 여러 줄 초안은 유지됩니다.";
      return;
    }
    const separator = bracketed && !pinned ? "\n" : " ";
    const payload = [text, ...attached.map((file) => `첨부 파일: ${JSON.stringify(file.path)}`)].filter(Boolean).join(separator);
    if (new TextEncoder().encode(payload).length > 32750) {
      $("draft-note").textContent =
        "한 번에 붙여넣을 수 있는 길이를 넘었습니다. 초안을 나누어 전달해 주세요.";
      return;
    }
    const normalized = payload.replace(/\r\n?/g, "\n");
    pending.dispatched = true;
    if (attachmentEntry) attachmentEntry.sending = true;
    saveDraft();
    if (pinned) await sendInput(normalized, { claudePasteSubmit: submit });
    else await sendInput(bracketed ? `\x1b[200~${normalized}\x1b[201~` : normalized);
    if (pending.cancelled || state.terminal?.id !== pending.id || state.inputEpoch !== pending.epoch) return;
    if (submit && !pinned) {
      // A separate Enter after the TUI has handled the paste, as a person would type it.
      await new Promise((resolve) => setTimeout(resolve, 120));
      if (pending.cancelled || state.terminal?.id !== pending.id || state.inputEpoch !== pending.epoch) return;
      await sendInput("\r");
    }
    if (!state.composing && state.draftRevision === revision && $("terminal-draft").value === text) {
      $("terminal-draft").value = "";
      state.drafts.delete(pending.key);
      resizeDraft();
    }
    if (attachmentEntry) {
      const sent = new Set(attached.map((file) => file.id));
      attachmentEntry.attachments = attachmentEntry.attachments.filter((file) => !sent.has(file.id));
      for (const id of sent) revokeThumb(attachmentEntry, id);
      persistTerminalDraft(attachmentEntry.terminal);
    }
    $("draft-note").textContent = submit ? "" : "입력했습니다. 확인한 뒤 Enter를 눌러 실행하세요.";
    if (submit) haptic("success");
    state.terminalScrollLines = 0;
    renderTerminalScroll();
    state.term.scrollToBottom();
  } catch (err) {
    if (state.terminal?.id === pending.id) {
      $("draft-note").textContent =
        ["claude_pane_unavailable", "claude_submit_not_started"].includes(err.code) ? err.message
          : "전달 여부를 확인하지 못해 초안을 남겼습니다. 터미널을 확인한 뒤 다시 시도하세요.";
      haptic("error");
    }
  } finally {
    if (attachmentEntry) attachmentEntry.sending = false;
    clearTimeout(pending.compositionTimer);
    if (state.draftPaste === pending) {
      state.draftPaste = null;
      if (state.terminal?.id === pending.id) saveDraft();
      terminalStatus($("terminal-status").textContent, state.connected);
    }
  }
}
async function refreshTerminals(authEpoch = state.authEpoch) {
  if (authEpoch !== state.authEpoch) return null;
  if (state.terminalsRefreshing) return null;
  state.terminalsRefreshing = true;
  $("running-refresh").disabled = true;
  try {
    const result = await api("/api/terminals", { authEpoch });
    assertAuthEpoch(authEpoch);
    state.terminals = result.terminals || [];
    state.terminalsError = "";
    // The version the server read before this list; a newer announcement reads again.
    state.terminalsVersion = Number.isInteger(result.version) ? result.version : null;
    state.terminalsReadAt = Date.now();
    updateInputCleanupNotice(result.inputCleanupPending === true);
    const current = state.terminals.find((t) => t.id === state.terminal?.id);
    if (current) {
      state.terminal = { ...state.terminal, ...current };
      // Linked to its session now (a new session's): its title, and beside it its conversation.
      renameTerminals();
      renderTerminalPermission(state.terminal);
      if (state.docked && !state.dockBeside) syncBeside();
      if (current.closed || current.alive === false) {
        saveDraft();
        stopTerminalReader();
        state.inputEpoch++;
        state.terminalAlive = false;
        showTerminalEnded();
        $("terminal-close").disabled = true;
      }
      renderTerminalReturn();
      syncLauncherWorkspace();
    }
    const closing = state.closingTerminal;
    if (closing?.uncertain && state.terminals.some((t) => t.id === closing.id && (t.closed || t.alive === false)))
      finishTerminalClose(closing);
    renderTerminals();
    window.SessionholicWorkspace?.dataChanged("terminals", result);
    return state.terminals;
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth) {
      state.terminalsError = "열린 터미널 목록을 확인하지 못했습니다. 마지막 목록을 표시합니다.";
      renderTerminals();
    }
    return null;
  } finally {
    if (authEpoch === state.authEpoch) {
      state.terminalsRefreshing = false;
      $("running-refresh").disabled = false;
      // A change announced during this read: read once more if still behind.
      if (state.terminalsPending) {
        state.terminalsPending = false;
        if (terminalsBehind()) terminalsAnnounced(state.eventsTerminalsVersion);
      }
    }
  }
}
// Live updates announce the terminal list's version ("terminals"): creates,
// closes, attaches and detaches on any device, and terminals that ended on
// their own. A burst is read together after TERMINALS_EVENT_BATCH_MS.
const TERMINALS_EVENT_BATCH_MS = 300;
function terminalsBehind() {
  return Number.isInteger(state.eventsTerminalsVersion) &&
    !(Number.isInteger(state.terminalsVersion) && state.eventsTerminalsVersion <= state.terminalsVersion);
}
// hello: a stream's first message. On the first connection nothing was read
// yet and the read after login shows the list, so only a reconnect reads.
function terminalsAnnounced(version, { hello = false } = {}) {
  if (!Number.isInteger(version)) return;
  state.eventsTerminalsVersion = Math.max(version, state.eventsTerminalsVersion ?? version);
  if (Number.isInteger(state.terminalsVersion) && version <= state.terminalsVersion) return;
  if (hello && !Number.isInteger(state.terminalsVersion) && !state.terminalsReadAt && !state.terminalsError) return;
  if (state.terminalsEventTimer) return;
  const authEpoch = state.authEpoch;
  state.terminalsEventTimer = setTimeout(() => {
    state.terminalsEventTimer = null;
    if (authEpoch === state.authEpoch) readAnnouncedTerminals();
  }, TERMINALS_EVENT_BATCH_MS);
}
function readAnnouncedTerminals() {
  if (!state.authenticated || !terminalsBehind()) return;
  if (state.terminalsRefreshing) state.terminalsPending = true;
  else refreshTerminals();
}
// An open or a close made here shows at once; the list read that follows confirms it.
function rememberTerminal(terminal, changes = {}) {
  if (!terminal?.id) return;
  const index = state.terminals.findIndex((item) => item.id === terminal.id);
  const row = { ...(index < 0 ? {} : state.terminals[index]), ...terminal, ...changes };
  state.terminals = index < 0 ? [...state.terminals, row] : state.terminals.map((item, i) => (i === index ? row : item));
  renderTerminals();
}
function renderTerminals() {
  const list = $("running-list");
  const focused = document.activeElement?.dataset;
  const restoreFocus = focused?.terminalId ? { id: focused.terminalId, action: focused.action }
    : focused?.action === "connections" ? { action: "connections" } : null;
  const alive = state.terminals.filter((t) => t.alive !== false && !t.closed);
  const direct = alive.filter((terminal) => !connectionTerminal(terminal));
  const connections = alive.filter(connectionTerminal);
  const repeats = duplicateTerminals(direct);
  let sessions = null;
  const sessionsOf = () => sessions ||= allSessions();
  // A chip in the list's top row; the rows themselves live in a sheet.
  const chip = $("running-terminals");
  setHidden(chip, !alive.length && !state.terminalsError);
  setClass(chip, "has-error", !!state.terminalsError);
  setAttr(chip, "aria-label", `열린 터미널 ${direct.length}개${connections.length ? `, 세션 연결 ${connections.length}개` : ""}${state.terminalsError ? ", 목록 확인 필요" : ""}`);
  if (chip.hidden && $("terminals-dialog")?.open) closeSheet("terminals-dialog");
  setText($("running-error"), state.terminalsError || "");
  setHidden($("running-error"), !state.terminalsError);
  setHidden($("running-refresh"), !state.terminalsError);
  setText($("running-count"), direct.length || connections.length);
  list.replaceChildren();
  if (state.terminalTidy) {
    if (alive.length || state.terminalTidy.busy) {
      if ($("running-tidy")) $("running-tidy").hidden = true;
      renderTerminalTidy(list);
      renderTerminalMarks();
      return;
    }
    state.terminalTidy = null;
  }
  const row = (terminal) => {
    const node = button("", "running-terminal", () => {
      closeSheet("terminals-dialog");
      openTerminal(terminal);
    });
    node.dataset.terminalId = terminal.id;
    node.dataset.action = "open";
    const labels = el("span", "running-terminal-copy");
    const repeated = repeats.get(terminal.id);
    labels.append(
      el("strong", "running-terminal-title", terminalTitle(terminal, undefined, sessionsOf)),
      el("span", "running-terminal-meta", targetLabel(terminalInfo(terminal))),
    );
    if (repeated) labels.append(el("span", "running-terminal-duplicate",
      `같은 화면이 이미 열려 있어요(${clock(terminalInfo(repeated).createdAt)} 시작). 이 터미널은 닫아도 세션은 계속 돌아가요.`));
    const arrow = el("span", null, "↗");
    arrow.setAttribute("aria-hidden", "true");
    node.append(
      el("span", "dot"),
      labels,
      arrow,
    );
    const item = el("div", `running-terminal-row${repeated ? " duplicate" : ""}`);
    const copy = terminalCloseCopy(terminal);
    const close = button(copy.action, `running-terminal-close${copy.danger ? " danger-quiet" : ""}`, () => closeTerminal(terminal.id));
    close.dataset.terminalId = terminal.id;
    close.dataset.action = "close";
    close.setAttribute("aria-label", `${terminalTitle(terminal, "터미널", sessionsOf)} ${copy.action}`);
    item.append(node, close);
    list.append(item);
    if (restoreFocus?.id === terminal.id)
      (restoreFocus.action === "close" ? close : node).focus();
  };
  direct.forEach(row);
  if (connections.length) {
    // Connections the board opened to send or answer: folded, since they close by themselves.
    const toggle = button(`Claude 세션 연결 ${connections.length}개 · 10분 쓰지 않으면 보드가 닫아요`, "running-connections",
      () => { state.showConnections = !state.showConnections; renderTerminals(); });
    toggle.setAttribute("aria-expanded", String(!!state.showConnections));
    toggle.dataset.action = "connections";
    list.append(toggle);
    if (restoreFocus?.action === "connections") toggle.focus();
    if (state.showConnections) connections.forEach(row);
  }
  // 터미널 정리 opens from under the list (startTerminalTidy).
  if ($("running-tidy")) $("running-tidy").hidden = !alive.length;
  // Cards and the open conversation offer "연결 닫기" for these terminals, and
  // show "터미널 열림" while one is live.
  renderTerminalMarks();
  const selected = selectedSession();
  if (selected) updateChatComposer(chatEntry(selected));
}
// 터미널 정리: every open terminal beside the listed session it belongs to; the ones left over
// (no session, a session gone from the list or ended, a second terminal of one session, a
// repeated agent list) come checked. The terminal open on this screen, and one running a
// session at work, cannot be picked: closing those pulls away or cuts what is in use.
const TERMINAL_TIDY_IDLE = 10 * 60;
function terminalTidyPlan(terminals = state.terminals) {
  const alive = terminals.filter((terminal) => terminal && terminal.alive !== false && !terminal.closed);
  const sessions = new Map(allSessions().map((s) => [chatKey(sourceOf(s)), s]));
  const repeats = duplicateTerminals(alive);
  const now = Date.now() / 1000;
  const rows = alive.map((terminal) => {
    const info = terminalInfo(terminal);
    // As terminalForSession: the run it attached to, else the session it was opened from; one
    // that runs another session (a handoff, a transfer) is only that session's.
    const refs = [];
    let refHost = info.nativeSource?.host || "";
    if (refHost) refs.push(chatKey(info.nativeSource));
    else try {
      const source = JSON.parse(info.sourceKey || "null");
      if (source && typeof source === "object") { refs.push(chatKey(source)); refHost = source.host || ""; }
    } catch {
      /* no source recorded */
    }
    const key = refs.find((ref) => sessions.has(ref)) || null;
    const session = key ? sessions.get(key) : null;
    // A host whose list did not come back may still run it: nothing there is proposed.
    const hostName = refHost || info.host;
    const unread = !!hostName && state.snapshot?.hosts?.find((host) => host.name === hostName)?.ok !== true;
    // Unused time from the board (since its last start); an older board gives the age.
    const idle = Number.isFinite(terminal.idleSeconds) ? terminal.idleSeconds
      : Number.isFinite(info.createdAt) ? Math.max(0, now - info.createdAt) : null;
    // Closing one of these ends the run it holds; closing an attach only ends this view of it.
    const runs = ["new-session", "resume", "handoff", "transfer"].includes(info.mode);
    const row = { terminal, session, key, idle, runs, checked: false, locked: false, reason: "" };
    if (state.terminal?.id === terminal.id) Object.assign(row, { locked: true, reason: "지금 이 화면에서 연 터미널" });
    else if (unread) row.reason = "기기 목록을 읽지 못해 확인 전";
    else if (!session && refs.length) {
      // A session the list leaves out (archived, not read yet) may still be at work in a run;
      // a view of it is proposed once it had time to be listed.
      if (runs) row.reason = "목록에 없는 세션을 실행 중 · 닫으면 실행이 끊길 수 있습니다";
      else Object.assign(row, { checked: idle === null || idle >= 120, reason: "보드 목록에 없는 세션" });
    } else if (!session) {
      // No session known: a shell (ssh, the launcher menu) or an agent list is proposed once
      // unused a while; an agent CLI not linked yet, or one not read, may be at work.
      const shell = info.program === "ssh" || info.program === "claude-agents" || (!info.program && info.programMenu === true);
      if (!shell) row.reason = info.program ? "세션을 아직 확인하지 못한 실행 · 닫으면 실행이 끊길 수 있습니다" : "실행 중인 프로그램을 확인하지 못함";
      else Object.assign(row, { checked: idle === null || idle >= TERMINAL_TIDY_IDLE,
        reason: info.program === "claude-agents" ? "에이전트 목록 화면 · 목록의 세션은 계속 실행" : "연결된 세션 없음" });
    } else if (["done", "closed"].includes(session.phase)) Object.assign(row, { checked: true, reason: "끝난 세션" });
    else if (["working", "needs_input"].includes(session.phase))
      Object.assign(row, runs ? { locked: true, reason: "작업 중 · 닫으면 실행이 끊깁니다" } : { reason: "작업 중인 세션의 연결" });
    else row.reason = session.phase === "unknown" ? "실행 상태 확인 전" : "쉬는 중인 세션";
    row.unread = unread;
    return row;
  });
  // A second terminal of one session: the one on this screen stays, else the one running it,
  // else the most recently used; the others are proposed.
  const bySession = new Map();
  for (const row of rows) if (row.key) bySession.set(row.key, [...(bySession.get(row.key) || []), row]);
  for (const group of bySession.values()) {
    if (group.length < 2) continue;
    const keep = group.find((row) => state.terminal?.id === row.terminal.id) || group.find((row) => row.runs) ||
      [...group].sort((a, b) => (a.idle ?? Infinity) - (b.idle ?? Infinity))[0];
    for (const row of group) if (row !== keep && !row.locked && !row.unread) Object.assign(row, { checked: true, reason: "같은 세션에 터미널이 또 있음" });
  }
  for (const row of rows)
    if (repeats.has(row.terminal.id) && !row.locked && !row.unread) Object.assign(row, { checked: true, reason: "같은 에이전트 목록이 이미 열려 있음" });
  return rows;
}
function startTerminalTidy() {
  if (state.terminalTidy?.busy) return;
  state.terminalTidy = { choices: new Map(), busy: false };
  renderTerminals();
  $("running-list").querySelector?.(".running-tidy-row input:not(:disabled)")?.focus?.();
}
function terminalIdleLabel(idle) {
  if (!Number.isFinite(idle)) return "";
  if (idle < 60) return "방금 사용";
  if (idle < 3600) return `${Math.floor(idle / 60)}분째 사용 안 함`;
  if (idle < 86400) return `${Math.floor(idle / 3600)}시간째 사용 안 함`;
  return `${Math.floor(idle / 86400)}일째 사용 안 함`;
}
function renderTerminalTidy(list) {
  const tidy = state.terminalTidy;
  const plan = terminalTidyPlan();
  // A choice made here stays across list updates; a terminal new to the list starts as proposed.
  const chosen = () => plan.filter((row) => !row.locked &&
    (tidy.choices.has(row.terminal.id) ? tidy.choices.get(row.terminal.id) : row.checked));
  list.append(el("p", "running-tidy-note", "정리할 터미널을 고르세요. 남은 터미널(세션 없음·끝난 세션·같은 세션의 중복)은 미리 골라 두었습니다."));
  const go = button("", "primary danger running-tidy-go", () => tidyTerminals(chosen().map((row) => row.terminal)));
  const updateGo = () => {
    const count = chosen().length;
    go.textContent = tidy.busy ? "정리하는 중…" : count ? `선택한 ${count}개 정리` : "고른 터미널 없음";
    go.disabled = tidy.busy || !count;
  };
  for (const row of plan) {
    const item = el("label", `running-tidy-row${row.locked ? " locked" : ""}`);
    const box = el("input");
    box.type = "checkbox";
    box.checked = !row.locked && (tidy.choices.has(row.terminal.id) ? tidy.choices.get(row.terminal.id) : row.checked);
    box.disabled = row.locked || tidy.busy;
    box.dataset.terminalId = row.terminal.id;
    box.addEventListener("change", () => { tidy.choices.set(row.terminal.id, !!box.checked); updateGo(); });
    const copy = el("span", "running-tidy-copy");
    const info = terminalInfo(row.terminal);
    const title = terminalTitle(row.terminal);
    // The title already names a known session; the kind tells a run from a second view of it.
    const kind = info.nativeSource?.host ? (row.runs ? "세션 실행" : "세션 연결") : "";
    const named = row.session && !title.includes(row.session.title || "\u0000") ? `세션 · ${row.session.title || "제목 없는 작업"}` : "";
    copy.append(el("strong", "running-terminal-title", title),
      el("span", "running-terminal-meta", [kind, named, targetLabel(info)].filter(Boolean).join(" · ")),
      el("span", "running-tidy-reason", [row.reason, terminalIdleLabel(row.idle)].filter(Boolean).join(" · ")));
    item.append(box, copy);
    list.append(item);
  }
  const cancel = button("취소", "secondary", () => { state.terminalTidy = null; renderTerminals(); });
  cancel.disabled = tidy.busy;
  const actions = el("div", "running-tidy-actions");
  actions.append(cancel, go);
  list.append(actions);
  updateGo();
}
// Closes the picked terminals one by one through the same close as each row's, then says how
// it went. A terminal opened on this screen since the plan was drawn is left alone.
async function tidyTerminals(terminals) {
  const tidy = state.terminalTidy;
  if (!tidy || tidy.busy || !terminals.length) return;
  const authEpoch = state.authEpoch;
  tidy.busy = true;
  renderTerminals();
  let closed = 0, failed = 0, remote = false, inputPending = null;
  try {
    for (const terminal of terminals) {
      if (state.terminal?.id === terminal.id) continue;
      try {
        const result = await api(`/api/terminal/${encodeURIComponent(terminal.id)}/close`, { method: "POST", body: {}, authEpoch });
        assertAuthEpoch(authEpoch);
        rememberTerminal({ id: terminal.id }, { alive: false, closed: true });
        // As one close: the last answer says whether receipt cleanup still waits.
        inputPending = result.inputCleanupPending === true;
        if (result.remoteCleanupPending === true) remote = true;
        closed++;
      } catch (err) {
        if (err.unauthorized || err.staleAuth) return;
        failed++;
      }
    }
  } finally {
    if (authEpoch === state.authEpoch && state.terminalTidy === tidy) state.terminalTidy = null;
  }
  if (inputPending !== null) updateInputCleanupNotice(inputPending);
  toast(`터미널 ${closed}개를 정리했습니다.${failed ? ` ${failed}개는 결과를 확인하지 못했습니다. 목록을 다시 확인해 주세요.` : ""}` +
    (remote ? " 실행 기기에 연결되면 그 기기의 터미널도 정리합니다. 원본 작업 상태는 별도로 확인해 주세요." : ""));
  await refreshTerminals(authEpoch);
  renderTerminals();
}

// "앱 서버 켜기": start one Codex account's daemon on its host, then read the list and
// this conversation again. Nothing is sent to the agent.
async function startAppServer(s, trigger) {
  if (state.appServerBusy) return;
  state.appServerBusy = true;
  const authEpoch = state.authEpoch;
  if (trigger) {
    trigger.disabled = true;
    trigger.textContent = "앱 서버를 켜는 중…";
  }
  try {
    await api("/api/app-server", { method: "POST", body: { host: s.host, home: s.home || ".codex" }, authEpoch });
    assertAuthEpoch(authEpoch);
    toast("앱 서버를 켰습니다. 대화를 다시 읽습니다.");
    await poll(true);
    const current = selectedSession();
    if (current?.key === s.key) await loadDetail(current, true);
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth && authEpoch === state.authEpoch)
      toast(err.message || "앱 서버를 켜지 못했습니다.");
  } finally {
    state.appServerBusy = false;
    if (trigger && trigger.isConnected !== false) {
      trigger.disabled = false;
      trigger.textContent = "앱 서버 켜기";
    }
  }
}

// "새 세션": a host's own launcher (settings `launcher`), opened in a board
// terminal. The launcher, not the board, chooses the project, agent and account.
// 새 세션 presets (launch.LAUNCH_PRESETS on the board): whatever the launcher then starts runs
// with this model and effort; 기본 keeps the device's own settings. A PC's launcher choices
// are its own commands, so a preset never reaches them. The page's choice (state) is what is
// sent; this browser remembers it (prefs).
const NEW_SESSION_PRESETS = [
  { id: "", label: "기본", note: "기기에 설정된 모델과 수준 그대로 시작합니다." },
  { id: "fast", label: "빠르게", note: "Claude는 Sonnet·보통으로 시작합니다(실행 명령이 지원할 때). Codex는 기기 설정 그대로입니다." },
  { id: "max", label: "최대", note: "Claude는 Opus·최대로 시작합니다(실행 명령이 지원할 때). Codex는 기기 설정 그대로입니다." },
];
function newSessionPreset() {
  const id = state.newSessionPreset ?? prefs.get("newSessionPreset", "");
  return NEW_SESSION_PRESETS.some((preset) => preset.id === id) ? id : "";
}
// The radios are made once and then only updated, so a keyboard choice keeps its focus.
function renderNewSessionPresets() {
  const box = $("new-session-presets");
  if (!box) return;
  // Only a device that is not a PC takes a preset: with none, there is nothing to choose.
  const usable = newSessionHosts().some((host) => host.platform !== "windows" && host.newSession.available);
  for (const id of ["new-session-preset-label", "new-session-presets", "new-session-preset-note"]) $(id).hidden = !usable;
  if (!box.presetInputs) {
    box.presetInputs = NEW_SESSION_PRESETS.map((preset) => {
      const option = el("label", "theme-option");
      const input = el("input");
      input.type = "radio"; input.name = "new-session-preset"; input.value = preset.id;
      input.addEventListener("change", () => {
        if (!input.checked) return;
        state.newSessionPreset = preset.id;
        prefs.set("newSessionPreset", preset.id);
        renderNewSessionPresets(); renderNewSessionHosts();
      });
      option.append(input, el("span", null, preset.label));
      box.append(option);
      return input;
    });
  }
  const current = newSessionPreset();
  for (const input of box.presetInputs) {
    input.checked = input.value === current;
    input.disabled = !!state.newSessionBusy;
  }
  $("new-session-preset-note").textContent = NEW_SESSION_PRESETS.find((preset) => preset.id === current).note
    + (current && newSessionHosts().some((host) => host.platform === "windows") ? " PC는 기기 설정 그대로 엽니다." : "");
}
function newSessionHosts() {
  return (state.capabilities?.hosts || []).filter((host) => host.newSession);
}
function renderNewSession() {
  const chip = $("new-session");
  if (!chip) return;
  chip.hidden = !newSessionHosts().some((host) => host.newSession.available);
  if (chip.hidden && $("new-session-dialog")?.open) closeNewSession();
  renderEmptyPane();
}
function newSessionHostMeta(host) {
  const status = host.newSession;
  if (host.online === false) return "기기에 연결할 수 없습니다.";
  if (!status.available) return status.reason || "이 기기에서는 열 수 없습니다.";
  const preset = host.platform === "windows" ? null : NEW_SESSION_PRESETS.find((item) => item.id && item.id === newSessionPreset());
  return `${status.label || "새 세션"} 실행` + (preset ? ` · ${preset.label}` : "");
}
function renderNewSessionProfiles() {
  const box = $("new-session-profiles");
  if (!box) return;
  const saved = prefs.get("launchProfiles", []);
  const profiles = Array.isArray(saved) ? saved.filter((row) => row && typeof row.name === "string" && row.name.length <= 80 &&
    typeof row.host === "string" && NEW_SESSION_PRESETS.some((preset) => preset.id === row.preset)).slice(0, 12) : [];
  const list = el("div", "launch-profile-list"), name = el("input"), host = el("select");
  name.placeholder = "설정 이름"; name.maxLength = 80; name.setAttribute("aria-label", "설정 이름");
  host.setAttribute("aria-label", "기기");
  for (const item of newSessionHosts()) { const option = el("option", null, item.label || item.name); option.value = item.name; host.append(option); }
  const notice = el("p", "plan-preserve"); notice.setAttribute("role", "status");
  for (const profile of profiles) {
    const row = el("div", "launch-profile-row");
    const preset = NEW_SESSION_PRESETS.find((item) => item.id === profile.preset);
    const apply = button(`${profile.name} · ${profile.host} · ${preset.label}`, "secondary", () => {
      if (state.newSessionBusy) return;
      const device = newSessionHosts().find((item) => item.name === profile.host);
      if (!device) { notice.textContent = "저장한 기기를 현재 목록에서 찾지 못했습니다."; return; }
      state.newSessionPreset = profile.preset; prefs.set("newSessionPreset", profile.preset);
      renderNewSessionPresets(); renderNewSessionHosts();
      notice.textContent = `${device.label || device.name} 기기의 실행 버튼을 눌러 시작하세요.${device.platform === "windows" ? " PC는 기기 설정 그대로 엽니다." : ""}`;
      [...($("new-session-hosts")?.children || [])].find((node) => node.dataset?.host === device.name)?.focus?.({ preventScroll: true });
    });
    const remove = button("삭제", "quiet", () => {
      prefs.set("launchProfiles", profiles.filter((item) => item !== profile)); renderNewSessionProfiles();
    });
    remove.setAttribute("aria-label", `${profile.name} 설정 삭제`); row.append(apply, remove); list.append(row);
  }
  const save = button("현재 실행 설정 저장", "secondary", () => {
    const label = name.value.trim(), device = newSessionHosts().find((item) => item.name === host.value);
    if (!label || !device) { notice.textContent = "이름과 기기를 선택해 주세요."; return; }
    if (profiles.some((item) => item.name === label)) { notice.textContent = "같은 이름이 있습니다. 삭제한 뒤 다시 저장해 주세요."; return; }
    if (profiles.length >= 12) { notice.textContent = "설정은 12개까지 저장할 수 있습니다."; return; }
    const next = [...profiles, { name: label, host: device.name, preset: newSessionPreset() }];
    prefs.set("launchProfiles", next);
    if (!prefs.get("launchProfiles", []).some((item) => item.name === label)) { notice.textContent = "이 브라우저에 설정을 저장하지 못했습니다."; return; }
    renderNewSessionProfiles();
  });
  box.replaceChildren(list, name, host, save, notice);
}
function renderNewSessionHosts() {
  const list = $("new-session-hosts");
  list.replaceChildren();
  for (const host of newSessionHosts()) {
    const ready = host.newSession.available && host.online !== false;
    const node = button("", "new-session-host", () => startNewSession(host.name));
    node.dataset.host = host.name;
    node.disabled = !ready || !!state.newSessionBusy;
    const copy = el("span", "new-session-host-copy");
    copy.append(
      el("strong", "new-session-host-title", host.label || host.name),
      el("span", "new-session-host-meta",
        state.newSessionBusy === host.name ? "터미널을 여는 중…" : newSessionHostMeta(host)),
    );
    const arrow = el("span", null, "↗");
    arrow.setAttribute("aria-hidden", "true");
    node.append(copy, arrow);
    list.append(node);
    // Already open here: going back to one is usually what was meant, and avoids a repeat.
    for (const terminal of state.terminals.filter((t) => t.alive !== false && !t.closed && !connectionTerminal(t)
        && terminalInfo(t).mode === "new-session" && terminalInfo(t).host === host.name)) {
      const open = button("", "new-session-open", () => {
        closeSheet("new-session-dialog");
        openTerminal(terminal);
      });
      open.dataset.terminalId = terminal.id;
      open.append(el("span", "new-session-open-label", "열린 화면으로"), el("strong", null, terminalTitle(terminal)));
      list.append(open);
    }
  }
}
function openNewSession() {
  if (window.SessionholicWorkspace?.routeNew()) return;
  // One request id per host and preset while this sheet is open: a retry after a lost
  // reply returns the same terminal instead of opening a second one.
  state.newSessionRequests = new Map();
  state.newSessionPreset = prefs.get("newSessionPreset", "");
  $("new-session-error").textContent = "";
  $("new-session-error").hidden = true;
  renderNewSessionPresets();
  renderNewSessionHosts();
  renderNewSessionProfiles();
  window.SessionholicAcpChat?.newSession?.($("new-session-dialog"));
  sheet("new-session-dialog").open();
}
function closeNewSession() {
  closeSheet("new-session-dialog", "new-session");
}
async function startNewSession(hostName) {
  if (state.newSessionBusy) return;
  const authEpoch = state.authEpoch;
  const host = newSessionHosts().find((item) => item.name === hostName);
  const preset = host?.platform === "windows" ? "" : newSessionPreset();
  const key = hostName + "\n" + preset;
  state.newSessionRequests ||= new Map();
  if (!state.newSessionRequests.has(key)) state.newSessionRequests.set(key, requestId());
  state.newSessionBusy = hostName;
  $("new-session-error").hidden = true;
  renderNewSessionPresets();
  renderNewSessionHosts();
  try {
    const result = await api("/api/new-session", {
      method: "POST",
      body: { host: hostName, requestId: state.newSessionRequests.get(key), ...(preset ? { preset } : {}) }, authEpoch,
    });
    assertAuthEpoch(authEpoch);
    if (!result.terminal?.id) throw new Error("터미널 연결 정보를 받지 못했습니다.");
    state.newSessionBusy = null;
    closeSheet("new-session-dialog");
    rememberTerminal(result.terminal);
    await openTerminal(result.terminal);
    refreshTerminals(authEpoch);
  } catch (err) {
    if (authEpoch === state.authEpoch && !err.unauthorized && !err.staleAuth) {
      $("new-session-error").textContent = err.message || "새 세션을 열지 못했습니다.";
      $("new-session-error").hidden = false;
    }
  } finally {
    state.newSessionBusy = null;
    if ($("new-session-dialog").open) { renderNewSessionPresets(); renderNewSessionHosts(); }
  }
}

// A numbered menu a launcher prints and waits on: rows such as "  1. label"
// (and "  q. 취소"), then a short prompt such as "선택:" on the cursor's line.
// A refused answer and its hint may sit between the rows and the new prompt.
const MENU_ROW = /^\s{0,8}([0-9]{1,2}|[A-Za-z])\.\s+(\S.*)$/;
function terminalMenu(lines, cursorLine = lines.length - 1) {
  const read = typeof lines === "function" ? lines : index => lines[index];
  const prompt = /^(\S[^:：]{0,30})[:：]$/.exec(String(read(cursorLine) || "").trim());
  if (!prompt) return null;
  let index = cursorLine - 1;
  const options = [];
  let title = "";
  for (; index >= 0; index--) {
    const line = read(index) || "";
    const match = MENU_ROW.exec(line);
    if (!match) {
      if (!options.length && cursorLine - index <= 6) continue;
      title = line.trim();
      break;
    }
    options.unshift({ key: match[1], label: match[2].trim() });
  }
  if (!options.some((option) => /^\d+$/.test(option.key)) ||
      new Set(options.map((option) => option.key.toLowerCase())).size !== options.length)
    return null;
  return { title: title.length <= 80 ? title : "", prompt: prompt[1], options };
}
// Only "새 세션" terminals: the agent CLIs that follow in the same terminal
// draw their own lists, which are never turned into buttons.
function updateTerminalMenu() {
  const box = $("terminal-menu");
  if (!box) return;
  let menu = null;
  const buffer = state.term?.buffer?.active;
  if (buffer && terminalInfo(state.terminal).mode === "new-session" && state.terminalAlive !== false) {
    const cursor = buffer.baseY + buffer.cursorY;
    const start = Math.max(0, cursor - 40);
    menu = terminalMenu(index => buffer.getLine(start + index)?.translateToString(true), cursor - start);
  }
  const signature = menu ? JSON.stringify(menu) : "";
  if (signature === state.terminalMenuSignature) return;
  state.terminalMenuSignature = signature;
  box.hidden = !menu;
  $("terminal-menu-options").replaceChildren();
  if (!menu) return;
  $("terminal-menu-title").textContent = menu.title || menu.prompt;
  box.setAttribute("aria-label", menu.title || "선택 메뉴");
  for (const option of menu.options) {
    const cancel = /^q$/i.test(option.key);
    $("terminal-menu-options").append(button(cancel ? option.label : `${option.key}. ${option.label}`,
      `terminal-menu-option${cancel ? " cancel" : ""}`, () => chooseTerminalMenu(option.key)));
  }
}
function clearTerminalMenu() {
  state.terminalMenuSignature = "";
  if ($("terminal-menu")) $("terminal-menu").hidden = true;
  $("terminal-menu-options")?.replaceChildren();
}
function chooseTerminalMenu(key) {
  // Hidden at once; the launcher's echo and next menu (if any) follow as output.
  clearTerminalMenu();
  sendInput(`${key}\r`).catch(() => {});
}

function closeTerminal(id, { thenRemove = null, trigger = null } = {}) {
  if (thenRemove) return confirmEndSession(thenRemove, trigger);
  if (state.terminalCloseBusy) return;
  if ($("close-terminal-dialog").open) {
    $("close-terminal-cancel").focus();
    return;
  }
  const terminal = state.terminals.find((item) => item.id === id) ||
    (state.terminal?.id === id ? state.terminal : null);
  if (!terminal) return;
  const copy = terminalCloseCopy(terminal);
  state.closingTerminal = { ...terminal, id, title: terminalTitle(terminal), copy, trigger: trigger || document.activeElement, thenRemove };
  stopDictation({ abort: true });
  if (editingText()) document.activeElement.blur?.();
  $("close-terminal-title").textContent = copy.title;
  $("close-terminal-description").textContent = copy.description;
  $("close-terminal-name").textContent = state.closingTerminal.title;
  const draft = state.terminal?.id === id ? $("terminal-draft").value : state.drafts.get(draftKey(terminal));
  const attachmentDraft = terminalAttachmentDrafts.get(id);
  const attachmentCount = (attachmentDraft?.attachments.length || 0) + (attachmentDraft?.uploadQueue.length || 0);
  $("close-terminal-draft-note").hidden = !draft && !attachmentCount;
  $("close-terminal-draft-note").textContent = attachmentCount ? `보내기 전 첨부 ${attachmentCount}개가 있습니다. 이 터미널을 닫으면 첨부 선택은 해제됩니다.` : draft
    ? "같은 작업을 같은 기기·에이전트·계정으로 열면 초안을 다시 볼 수 있습니다. 새로고침하거나 브라우저를 닫으면 사라집니다."
    : "";
  $("close-terminal-error").textContent = "";
  $("close-terminal-confirm").textContent = copy.action;
  $("close-terminal-confirm").className = `primary${copy.danger ? " danger" : ""}`;
  $("close-terminal-confirm").disabled = false;
  sheet("close-terminal-dialog").open();
  $("close-terminal-cancel").focus();
}
function cancelTerminalClose() {
  if (state.terminalCloseBusy) return;
  const trigger = state.closingTerminal?.trigger;
  state.closingTerminal = null;
  $("close-terminal-dialog").close();
  if (trigger?.isConnected !== false) trigger?.focus();
}
function finishTerminalClose(closing) {
  clearTerminalAttachmentDraft(closing.id);
  // Cards and the conversation header drop "터미널 열림" at once.
  if (state.terminals.some((item) => item.id === closing.id && item.alive !== false && !item.closed))
    rememberTerminal({ id: closing.id }, { alive: false, closed: true });
  if (state.terminal?.id === closing.id) {
    const wasVisible = state.terminalVisible;
    const wasDocked = state.docked;
    const wasInline = !!state.inlineTerminal;
    if (wasInline && state.inlineTerminal.key) state.detailModes.set(state.inlineTerminal.identity, "chat");
    if (wasInline) leaveInlineTerminal({ loadChat: false });
    saveDraft();
    stopTerminalReader();
    state.inputEpoch++;
    state.terminal = null;
    state.terminalAlive = false;
    state.terminalVisible = false;
    state.composing = false;
    $("terminal-draft").value = "";
    state.term?.dispose();
    state.term = null;
    state.fit = null;
    $("terminal-viewport").replaceChildren();
    showTerminalScreen(false);
    updateThemeColor();
    renderTerminalReturn();
    if (wasVisible && !wasInline) {
      const history = window.history;
      const closed = state.closedHistory ||= new Set();
      for (const key of [history.state?.navigationId, !wasDocked && history.state?.parentDetailId]) if (key) closed.add(key);
      const depth = history.state?.[INSTANCE.historyKey] && history.state.view === "terminal" ? history.state.listDepth : 0;
      if (!wasDocked && Number.isInteger(depth) && depth > 0 && depth <= 2 && typeof history.go === "function") {
        state.closedTerminalNavigation = true;
        history.go(-depth);
      } else navigateView("list", true);
    }
    // A covering terminal returns to the list; beside the conversation, that stays.
    if (wasVisible && !wasDocked && !wasInline) {
      stopChatPolling();
      setDetailShown(false, { focus: true });
    }
    schedule();
    syncEvents();
    if (wasInline && chatVisible() && selectedSession()) loadChatState(selectedSession(), true);
  }
  if (state.launcherWorkspace?.terminalId === closing.id) {
    state.launcherWorkspace = null;
    $("detail").replaceChildren(el("div", "welcome", closing.copy.done));
    setDetailShown(false, { focus: true });
  }
  state.closingTerminal = null;
  $("close-terminal-dialog").close();
  toast(closing.copy.done);
}
async function confirmTerminalClose() {
  if (!state.closingTerminal || state.closingTerminal.uncertain || state.terminalCloseBusy) return;
  const closing = state.closingTerminal;
  const authEpoch = state.authEpoch;
  if (state.terminal?.id === closing.id) {
    saveDraft();
    stopTerminalReader();
    state.inputEpoch++;
    terminalStatus(`${closing.copy.action} 요청을 확인하고 있습니다…`);
  }
  state.terminalCloseBusy = true;
  for (const id of ["close-terminal-confirm", "close-terminal-cancel", "close-terminal-close"])
    $(id).disabled = true;
  try {
    const result = await api(`/api/terminal/${encodeURIComponent(closing.id)}/close`, { method: "POST", body: {}, authEpoch });
    assertAuthEpoch(authEpoch);
    finishTerminalClose(closing);
    updateInputCleanupNotice(result.inputCleanupPending === true);
    // The run its host keeps ends once that host is back (the board's sweep).
    if (result.remoteCleanupPending === true) toast("실행 기기에 연결되면 그 기기의 터미널도 정리합니다. 원본 작업 상태는 별도로 확인해 주세요.");
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth) {
      closing.uncertain = true;
      $("close-terminal-error").textContent = `${closing.copy.action} 결과를 확인하지 못했습니다. 종료 여부는 목록을 새로고침해 확인하세요. 요청을 자동으로 다시 보내지 않습니다.`;
      // An uncertain close is never resent by this confirmation dialog.
      $("close-terminal-confirm").disabled = true;
    }
  } finally {
    if (authEpoch === state.authEpoch) {
      state.terminalCloseBusy = false;
      $("close-terminal-cancel").disabled = false;
      $("close-terminal-close").disabled = false;
      await refreshTerminals(authEpoch);
    }
  }
}

// Live updates: one EventSource for the board, subscribed to the open
// conversation (its source in the query) and to snapshot changes. While it
// is connected the polling below only runs as a slow safety net; a server
// without /api/events, or 3 errors within 30s, falls back to normal polling
// for a while. Events only say what changed; data is still read online.
const EVENTS_SAFETY_MS = { snapshot: 60000, chat: 30000 };
const EVENTS_RETRY_MS = 5 * 60 * 1000;
function eventsHealthy() {
  return !!state.events?.healthy;
}
function closeEvents() {
  const events = state.events;
  if (!events) return;
  state.events = null;
  try {
    events.source.close();
  } catch {
    /* already closed */
  }
  // Polling returns to its normal pace until a new stream is healthy.
  if (events.healthy) rescheduleAfterEvents();
}
function rescheduleAfterEvents() {
  if (state.pollTimer) schedule();
  const s = selectedSession();
  if (s && state.chatPollTimer) scheduleChatPoll(s, chatEntry(s));
}
function fallbackEvents() {
  state.eventsRetryAt = Date.now() + EVENTS_RETRY_MS;
  closeEvents();
}
function syncEvents() {
  // The workspace owns one global feed. Child panes read their own chats and
  // receive snapshot/terminal announcements from that workspace, avoiding a
  // second set of host collectors and long-lived HTTP connections per pane.
  if (window.SessionholicWorkspace?.embedded) { closeEvents(); return; }
  const Source = globalThis.EventSource;
  if (typeof Source !== "function" || !state.authenticated || document.hidden || networkOffline() ||
      boardCovered() || Date.now() < state.eventsRetryAt) {
    closeEvents();
    return;
  }
  const s = selectedSession();
  const chat = s && chatVisible() && !claudeWithoutId(s) && !window.SessionholicAcpChat?.skipsChat?.(s) ? sourceOf(s) : null;
  const key = chat ? chatKey(chat) : "";
  const identity = chat ? conversationIdentity(s) : null;
  if (state.events?.key === key && state.events?.identity === identity) return;
  closeEvents();
  const params = new URLSearchParams();
  for (const name of ["host", "agent", "home", "id", "sessionId", "kind", "cwd"]) if (chat?.[name]) params.set(name, chat[name]);
  const query = params.toString();
  let source;
  try {
    source = new Source(`/api/events${query ? `?${query}` : ""}`);
  } catch {
    fallbackEvents();
    return;
  }
  const events = { source, key, identity, healthy: false, everOpen: false, errors: [], digest: null, authEpoch: state.authEpoch };
  state.events = events;
  const current = () => state.events === events && events.authEpoch === state.authEpoch;
  const parse = (event) => {
    try {
      return JSON.parse(event?.data || "{}") || {};
    } catch {
      return {};
    }
  };
  const healthy = () => {
    if (events.healthy) return;
    events.healthy = events.everOpen = true;
    rescheduleAfterEvents();
  };
  source.addEventListener("open", () => { if (current()) healthy(); });
  source.addEventListener("hello", (event) => {
    if (!current()) return;
    healthy();
    const hello = parse(event);
    // A restarted server counts versions from 0 again: forget the old numbers first.
    serverBooted(hello.bootId);
    snapshotAnnounced(hello.snapshotVersion, { immediate: true });
    terminalsAnnounced(hello.terminalsVersion, { hello: true });
  });
  source.addEventListener("snapshot", (event) => {
    if (current()) snapshotAnnounced(parse(event).version);
  });
  source.addEventListener("terminals", (event) => {
    if (current()) terminalsAnnounced(parse(event).version);
  });
  source.addEventListener("chat", (event) => {
    if (!current()) return;
    const payload = parse(event), digest = payload.digest;
    const selected = selectedSession();
    if (!selected || !events.key || chatKey(sourceOf(selected)) !== events.key ||
        conversationIdentity(selected) !== events.identity || !chatVisible()) return;
    if (rememberRuntimeObservation(selected, payload, events.authEpoch)) runtimeMetadataChanged();
    if (typeof digest === "string" && digest && digest === events.digest) return;
    events.digest = typeof digest === "string" ? digest : null;
    const entry = chatEntry(selected);
    if (entry.checking) entry.recheckQueued = true;
    else loadChatState(selected, false);
  });
  source.addEventListener("error", () => {
    if (!current()) return;
    const now = Date.now();
    events.errors = events.errors.filter((time) => now - time < 30000).concat(now);
    const wasHealthy = events.healthy;
    events.healthy = false;
    // CLOSED: the browser will not retry (404, 503, a closed server).
    if (source.readyState === 2 || events.errors.length >= 3) fallbackEvents();
    // CONNECTING: the browser reconnects by itself. Either way, the polling
    // timers set for a healthy stream go back to their normal pace now.
    if (wasHealthy) rescheduleAfterEvents();
  });
}
// A resident collector can announce many versions in a burst: they are read
// together, at most once per SNAPSHOT_EVENT_BATCH_MS, and only the snapshot
// (host and account settings come from the regular reads).
const SNAPSHOT_EVENT_BATCH_MS = 300;
function snapshotBehind() {
  return Number.isInteger(state.eventsSnapshotVersion) &&
    !(Number.isInteger(state.snapshotVersion) && state.eventsSnapshotVersion <= state.snapshotVersion);
}
function readAnnouncedSnapshot() {
  if (!state.authenticated || !snapshotBehind()) return;
  if (state.pollBusy) state.snapshotPending = true;
  else poll(false, { capabilities: false });
}
// immediate: the stream's one "hello" after connecting is read at once.
function snapshotAnnounced(version, { immediate = false } = {}) {
  if (!Number.isInteger(version)) return;
  state.eventsSnapshotVersion = Math.max(version, state.eventsSnapshotVersion ?? version);
  if (Number.isInteger(state.snapshotVersion) && version <= state.snapshotVersion) return;
  if (state.snapshotEventTimer) return;
  if (immediate) {
    readAnnouncedSnapshot();
    return;
  }
  const authEpoch = state.authEpoch;
  state.snapshotEventTimer = setTimeout(() => {
    state.snapshotEventTimer = null;
    if (authEpoch === state.authEpoch) readAnnouncedSnapshot();
  }, SNAPSHOT_EVENT_BATCH_MS);
}
function schedule() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
  if (!state.authenticated || networkOffline() || boardCovered() || document.hidden) return;
  // Reading a collection already in flight does not start another host request.
  const collecting =
    state.snapshot?.hosts?.some((host) => host.refreshing) &&
    Date.now() < state.refreshDeadline;
  // After a failed read, retry sooner with backoff instead of waiting a full minute.
  const retry = state.pollFailures ? Math.min(POLL_MS, 5000 * 2 ** (state.pollFailures - 1)) : POLL_MS;
  // Live snapshot events replace the 2s collection loop while connected.
  const delay = eventsHealthy() && !state.pollFailures ? EVENTS_SAFETY_MS.snapshot : collecting ? 2000 : retry;
  state.pollTimer = setTimeout(() => poll(!collecting), delay);
}
async function loadCapabilities(authEpoch = state.authEpoch, { refreshView = true } = {}) {
  const accountFilter = state.filters.account;
  const previousRoutes = state.accountFilterRoutes || (accountFilter ? new Set(
    allSessions().filter((s) => s.account === accountFilter).map(accountRouteKey)) : null);
  const capabilities = await api("/api/capabilities", { authEpoch });
  assertAuthEpoch(authEpoch);
  state.capabilities = capabilities;
  state.csrf = state.capabilities.csrfToken || "";
  checkWebVersion();
  renderNewSession();
  $("logout").hidden = state.capabilities.authMode === "tailscale";
  if ($("settings-lock")) $("settings-lock").hidden = $("logout").hidden;
  if (accountFilter && state.filters.account === accountFilter && previousRoutes?.size) {
    const labels = new Set(allSessions().filter((s) => previousRoutes.has(accountRouteKey(s))).map((s) => s.account));
    if (labels.size === 1) state.filters.account = [...labels][0];
    state.accountFilterRoutes = previousRoutes;
  }
  if (!refreshView) return;
  render();
}
// What /api/capabilities depends on: the server process (bootId; a restarted
// server has a new CSRF token), each host's reachability (a host that recovers
// is read again) and the Codex accounts it lists. A resident collector's new
// snapshot (another fetchedAt) alone never changes it.
function capabilitiesRevision(snapshot) {
  return JSON.stringify([snapshot?.bootId ?? null, (snapshot?.hosts || []).map((host) => [host.name, !!host.ok,
    [...new Set((host.data?.codex || []).map((s) => s.home || ".codex"))].sort()])]);
}
// Snapshot versions count within one server process. Another bootId (a
// restart) forgets the numbers of the previous one, so its first versions are read.
function serverBooted(bootId) {
  if (typeof bootId !== "string" || !bootId || bootId === state.serverBoot) return;
  if (state.serverBoot !== null) {
    state.snapshotVersion = null;
    state.eventsSnapshotVersion = null;
    // The terminal list is read again on the new process's first announcement.
    state.terminalsVersion = null;
    state.eventsTerminalsVersion = null;
  }
  state.serverBoot = bootId;
  clearTimeout(state.runtimeExpiryTimer); state.runtimeExpiryTimer = null;
  state.runtimeObservations.clear(); state.livePhases.clear();
  if (state.authenticated && state.snapshot) runtimeMetadataChanged({ refreshMessages: true });
  // A new process counts its versions from 0: remove marks waiting for a version are dropped.
  state.removedLocal?.clear?.();
}
// capabilities: false (a read announced by a snapshot event) reads the
// snapshot only; the next regular read catches the capabilities up.
// Resolves true when the list was read, false when it was not (or not tried);
// a read already in flight is shared (state.pollRun), not skipped as if done.
function poll(refresh = false, options = {}) {
  if (state.pollBusy) return state.pollRun || Promise.resolve(false);
  const run = pollOnce(refresh, options);
  if (state.pollBusy) {
    state.pollRun = run;
    run.finally(() => { if (state.pollRun === run) state.pollRun = null; });
  }
  return run;
}
async function pollOnce(refresh = false, { capabilities = true } = {}) {
  if (networkOffline() || state.loginBusy || state.pollBusy || document.hidden || boardCovered()) return false;
  const authEpoch = state.authEpoch;
  state.pollBusy = true;
  if (refresh) state.refreshDeadline = Date.now() + 60000;
  clearTimeout(state.pollTimer);
  try {
    const snapshot = await api(`/api/snapshot${refresh ? "?refresh=1" : ""}`, { authEpoch });
    assertAuthEpoch(authEpoch);
    const retainedPage = state.retainedPage;
    state.snapshot = snapshot;
    if (retainedPage && retainedPage.version !== snapshot.retainedDisplayVersion && !state.retainedLoading)
      loadRetainedPage(retainedPage.after, retainedPage.back);
    if (snapshot.quickReplyPreferences) adoptQuickReplyPreferences(snapshot.quickReplyPreferences);
    serverBooted(snapshot?.bootId);
    if (Number.isInteger(snapshot?.version)) state.snapshotVersion = snapshot.version;
    const firstAuthentication = !state.authenticated;
    state.authenticated = true;
    if (firstAuthentication || (state.voicePending && !state.voiceLoading)) {
      state.voicePending = state.voiceLoading = true;
      renderDictation();
      loadQuickReplyPreferences().finally(() => {
        if (state.authEpoch === authEpoch) state.voiceLoading = false;
      });
    }
    if (firstAuthentication && !window.SessionholicWorkspace?.embedded) window.SessionholicWoni?.check?.(api, {
      toast,
      upload: async (file, progress, signal) => {
        const response = await sendUpload(file, { "Content-Type": "application/octet-stream", "X-CSRF-Token": state.csrf,
          "X-File-Name": encodeURIComponent(file.name || "첨부파일"), "X-File-Mime": file.type || "application/octet-stream" },
          progress, { signal, path: "/api/woni/attachment", timeoutMs: 300000 });
        if (response.status === 401) showLogin();
        if (!response.ok || !response.data?.attachment?.id) throw new Error(response.data?.error || "파일을 올리지 못했어요.");
        return response.data.attachment;
      },
      voice: {
        supported: voiceSupported,
        busy: field => state.dictation?.nano && dictationListening(field),
        toggle: (field, report, context) => dictationListening(field) ? stopDictation({ field }) : startDictation(field, {
          report, context, releaseKeyboard: true, active: () => state.authenticated && !!$("woni-dialog")?.open && !document.hidden,
        }),
        stop: (field) => stopDictation({ field, abort: true }),
        typed: dictationTyped,
      },
    });
    // 홀릭이·뷰링이 진입점(라이언 전용): 원이와 같은 때에 연결 여부를 확인한다.
    if (firstAuthentication && !window.SessionholicWorkspace?.embedded) {
      window.SessionholicHolicii?.check?.(api);
      window.SessionholicBeuring?.check?.(api);
    }
    savedPromptsAnnounced(snapshot.savedPrompts);
    // Keep the visible bot list current, even when it has reached the bounded
    // source window. This read is independent of chat input and never navigates.
    if (firstAuthentication || state.sessionCategory === "bot") loadBotRequests({ background: !firstAuthentication });
    $("login").hidden = true;
    $("app").hidden = false;
    notice();
    render();
    renameTerminals();
    openRequestedSession();
    const revision = capabilitiesRevision(state.snapshot);
    const boot = typeof snapshot?.bootId === "string" ? snapshot.bootId : null;
    // Another server process: its CSRF token is read at once, even on a read an
    // event announced (capabilities: false), before any request needs it.
    const restarted = boot !== null && boot !== state.capabilitiesBoot;
    if (!state.capabilities || restarted || (capabilities && state.capabilitiesRevision !== revision)) {
      await loadCapabilities(authEpoch);
      assertAuthEpoch(authEpoch);
      state.capabilitiesRevision = revision;
      state.capabilitiesBoot = boot;
    }
    state.pollFailures = 0;
    renderConnectivity();
    if (refresh) window.SessionholicGoals?.refresh?.();
    if (!window.SessionholicWorkspace?.embedded) {
      if (Date.now() - (state.usageAt || 0) > 55000) loadUsage();
      if (Date.now() - (state.hardwareAt || 0) > HARDWARE_CLOSED_MS - 5000) loadHardware();
    }
    // Safety net for missed (or unavailable) terminal announcements: a regular
    // read also reads a terminal list older than a minute. The first list is
    // read by login and startup themselves; when that read failed, this tries again.
    if (capabilities && (state.terminalsReadAt ? Date.now() - state.terminalsReadAt >= POLL_MS : !!state.terminalsError))
      refreshTerminals(authEpoch);
    schedule();
    syncEvents();
    window.SessionholicWorkspace?.dataChanged("snapshot");
    return true;
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth) {
      // A transient failure (server restart, network blip) must not stop the
      // list for good; from the second failure in a row the top shows it.
      state.pollFailures = (state.pollFailures || 0) + 1;
      renderConnectivity();
      if (authEpoch === state.authEpoch) {
        state.pollBusy = false;
        schedule();
      }
      if (!state.snapshot) {
        $("login").hidden = false;
        $("login-error").textContent =
          "서버에 연결할 수 없습니다. 연결을 확인한 뒤 다시 열어 주세요.";
      }
    }
    return false;
  } finally {
    if (authEpoch === state.authEpoch) {
      state.pollBusy = false;
      // A version announced during this read: read once more if still behind
      // (batched like any other announcement).
      if (state.snapshotPending) {
        state.snapshotPending = false;
        if (snapshotBehind()) snapshotAnnounced(state.eventsSnapshotVersion);
      }
    }
  }
}
// Resolves true when the list was read again, false when it was not, null when it
// was not tried (a launch is being prepared). A read already in flight is waited for
// (each one is time-limited) and then followed by this one, never reported as a
// refresh that did not happen; a refresh in flight is shared by a second press or pull.
function manualRefresh() {
  if (state.sessionCategory === "bot" && !$("session-layout").hidden) return loadBotRequests({ refresh: true });
  if (state.manualRun) return state.manualRun;
  if (state.launchBusy) return Promise.resolve(null);
  const run = manualRefreshOnce();
  state.manualRun = run;
  run.finally(() => { if (state.manualRun === run) state.manualRun = null; });
  return run;
}
async function manualRefreshOnce() {
  const authEpoch = state.authEpoch;
  $("refresh").disabled = true;
  try {
    if (state.pollRun) await state.pollRun;
    assertAuthEpoch(authEpoch);
    if (!state.csrf) await loadCapabilities(authEpoch);
    assertAuthEpoch(authEpoch);
    state.refreshDeadline = Date.now() + 60000;
    await api("/api/refresh", { method: "POST", body: { snapshot: false }, authEpoch });
    assertAuthEpoch(authEpoch);
    state.detailUpdatedAt = null;
    await loadCapabilities(authEpoch);
    assertAuthEpoch(authEpoch);
    if (state.pollRun) await state.pollRun;
    const read = await poll(false);
    if (authEpoch === state.authEpoch) refreshTerminals(authEpoch);
    if (!read && state.pollFailures && authEpoch === state.authEpoch) notice("목록을 새로 읽지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.");
    return read;
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth) notice(err.message);
    return false;
  } finally {
    if (authEpoch === state.authEpoch) $("refresh").disabled = false;
  }
}
// Phones (iOS large title): "작업" scrolls with the list. Once it has passed
// under the bar, the bar turns translucent (blurred) and shows the small
// centered title; scrolling back to the top restores the large title.
function setListCollapsed(collapsed) {
  const body = document.body;
  if (state.listCollapsed === collapsed && body?.classList?.contains?.("list-collapsed") === collapsed) return;
  state.listCollapsed = collapsed;
  if (!body?.classList) return;
  if (collapsed) body.classList.add("list-collapsed");
  else body.classList.remove("list-collapsed");
}
function listScroll(pane) {
  setListCollapsed(phoneLayout() && (pane?.scrollTop || 0) > GESTURE.largeTitleCollapsePx);
  if (state.swipeOpen) closeSwipe();
}
function scrollListToTop() {
  const pane = $("task-list-pane");
  if (typeof pane?.scrollTo === "function") pane.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
  else if (pane) pane.scrollTop = 0;
}
// Pull to refresh: the installed app has no browser gesture (overscroll is off),
// so a downward pull from the top of the list or conversation reloads both.
// A conversation pane's own reading areas: a session's messages, a bot request's page.
const PULL_READING_AREAS = "#messages, .bot-request-detail";
// A pull starts only when everything that could scroll under the finger is at its top. Only
// the nearest scroller was asked before: a bot request's page (no #messages in it) or an inner
// box at its own top (a tool output, a wide code block) turned every downward drag on the
// content into a pull, and the page scrolled back up only from a blank spot (Ryan 2026-11-06).
function pullBlocked(target) {
  for (let item = target; item && item !== document.body; item = item.parentElement)
    if ((item.scrollTop || 0) > 0) return true;
  if ((document.scrollingElement?.scrollTop || 0) > 0) return true;
  // In a conversation its reading area decides wherever the finger starts (the head, the composer).
  const detail = target?.closest?.("#detail");
  for (const area of detail?.querySelectorAll?.(PULL_READING_AREAS) || [])
    if ((area.scrollTop || 0) > 0) return true;
  return false;
}
function pullDistance(pulled) {
  // Elastic: the indicator follows the finger less and less, like a rubber band.
  return GESTURE.pullMaxPx * (1 - Math.exp(-Math.max(0, pulled) / GESTURE.pullResistPx));
}
function showPull(distance, label = "당겨서 새로고침", ready = false) {
  const indicator = $("pull-refresh");
  if (!indicator?.style) return;
  indicator.style.transform = `translate(-50%, ${Math.round(distance - 48)}px)`;
  indicator.style.opacity = distance > 4 ? "1" : "0";
  indicator.classList?.toggle?.("is-ready", ready);
  const icon = indicator.querySelector?.(".pull-refresh-icon");
  if (icon?.style && !indicator.classList?.contains?.("is-loading"))
    icon.style.transform = `rotate(${Math.round(Math.min(1, distance / GESTURE.pullTriggerPx) * 180)}deg)`;
  $("pull-refresh-label").textContent = label;
}
async function pullRefresh() {
  if (state.pullRefreshing) return;
  state.pullRefreshing = true;
  showPull(GESTURE.pullTriggerPx, "새로고침 중…", true);
  $("pull-refresh")?.classList?.add("is-loading");
  let label = "업데이트됨";
  try {
    const read = await manualRefresh();
    const selected = selectedSession();
    if (selected && chatVisible()) await loadChatState(selected, true);
    if (networkOffline()) label = "오프라인입니다";
    else if (read === false) label = "새로고침하지 못했습니다";
    else if (read === null) label = "실행을 준비하는 중이라 잠시 뒤 다시 당겨 주세요";
  } catch {
    label = "새로고침하지 못했습니다";
  } finally {
    $("pull-refresh")?.classList?.remove("is-loading");
    showPull(GESTURE.pullTriggerPx, label, false);
    $("pull-refresh")?.classList?.add("is-done");
    // A short confirmation, then the indicator slides away.
    await new Promise((resolve) => setTimeout(resolve, 700));
    $("pull-refresh")?.classList?.remove("is-done");
    state.pullRefreshing = false;
    showPull(0);
  }
}
function bindPullToRefresh(root) {
  let start = null, startX = 0, distance = 0;
  root.addEventListener("touchstart", (event) => {
    start = null;
    distance = 0;
    if (event.touches.length !== 1 || boardCovered() || state.pullRefreshing) return;
    if (event.target?.closest?.("textarea, input, select, dialog[open]")) return;
    if (pullBlocked(event.target)) return;
    start = event.touches[0].clientY;
    startX = event.touches[0].clientX;
  }, { passive: true });
  root.addEventListener("touchmove", (event) => {
    if (start === null || event.touches.length !== 1) return;
    // A menu opened under the finger (a long press) takes the gesture: no refresh behind it.
    if (document.querySelector?.("dialog[open]")) {
      start = null;
      distance = 0;
      showPull(0);
      return;
    }
    const pulled = event.touches[0].clientY - start;
    // The pull starts only on a clearly downward drag: a sideways one (a
    // card swipe) is never a pull, and a small wobble waits for direction.
    if (distance === 0) {
      const sideways = Math.abs((event.touches[0].clientX || 0) - startX);
      if (sideways > GESTURE.pressSlopPx && sideways >= Math.abs(pulled)) {
        start = null;
        showPull(0);
        return;
      }
      if (pulled > 0 && pulled < GESTURE.pressSlopPx && sideways > pulled) return;
    }
    if (pulled <= 0) { distance = 0; showPull(0); return; }
    const wasReady = distance >= GESTURE.pullTriggerPx;
    distance = pullDistance(pulled);
    const ready = distance >= GESTURE.pullTriggerPx;
    // A light tick when release would refresh (devices without vibration ignore it).
    if (ready && !wasReady) haptic("select");
    showPull(distance, ready ? "놓으면 새로고침" : "당겨서 새로고침", ready);
    if (event.cancelable) event.preventDefault();
  }, { passive: false });
  const finish = () => {
    if (start !== null && distance >= GESTURE.pullTriggerPx && !document.querySelector?.("dialog[open]")) pullRefresh();
    else if (!state.pullRefreshing) showPull(0);
    start = null;
    distance = 0;
  };
  root.addEventListener("touchend", finish, { passive: true });
  root.addEventListener("touchcancel", () => { start = null; distance = 0; if (!state.pullRefreshing) showPull(0); }, { passive: true });
}
function showLogin() {
  window.SessionholicWorkspace?.locked();
  if (state.inlineTerminal) leaveInlineTerminal({ loadChat: false });
  state.launcherWorkspace = null;
  state.detailModes.clear();
  if (state.historySearch.mode && $("search")) $("search").value = state.search;
  cancelHistorySearch();
  state.historySearch.mode = false; state.historySearch.query = ""; state.historySearch.hits.clear();
  state.historySearch.errors.clear(); state.historySearch.cursor = null; state.historySearch.status = "";
  clearSavedDrafts();
  if ($("board-status")) $("board-status").open = false;
  closeQuickReplies();
  // A locked board does not keep the microphone open, listening or parked.
  stopDictation({ abort: true });
  dropParkedDictation("locked");
  beginAuthEpoch();
  state.pinnedLocal.clear();
  window.SessionholicLabels?.locked?.();
  closeSessionControl(true);
  state.loginBusy = false;
  state.launchBusy = false;
  state.terminalCloseBusy = false;
  state.terminalTidy = null;
  $("refresh").disabled = false;
  $("running-refresh").disabled = false;
  $("login-submit").disabled = false;
  clearTimeout(state.pollTimer);
  clearTimeout(state.snapshotEventTimer);
  state.snapshotEventTimer = null;
  clearTimeout(state.terminalsEventTimer);
  state.terminalsEventTimer = null;
  state.terminalsVersion = null;
  state.eventsTerminalsVersion = null;
  state.terminalsPending = false;
  state.terminalsReadAt = 0;
  stopTerminalReader();
  stopChatPolling();
  // Object URLs of picked images are released with their drafts.
  for (const entry of state.chats.values()) {
    entry.uploadController?.abort();
    for (const key of [...(entry.thumbs?.keys() || [])]) revokeThumb(entry, key);
  }
  state.chats.clear();
  state.quickRepliesShared = null; state.quickRepliesEditor = null; state.quickRepliesSaving = null; state.quickRepliesError = "";
  state.quickRepliesUnsaved = null;
  state.savedPrompts = null; state.savedPromptsSeen = null; state.savedPromptsLoading = null; state.savedPromptsSaving = null;
  state.savedPromptsEditor = null; state.savedPromptsUnsaved = null; state.savedPromptsError = "";
  state.conversationViews.clear();
  window.SessionholicGoals?.locked?.();
  window.SessionholicHistory?.close?.();
  state.phaseFilter = "";
  state.sessionCategory = "general"; state.filters.initiator = "";
  state.selectedBotRequest = null; state.botRequests = emptyBotRequests(); state.botConversations = new Map();
  renderSessionCategories([], Date.now() / 1000);
  state.swipeOpen = null;
  state.pollFailures = 0;
  state.nativeSessions.clear();
  if ($("session-recovery-list")) { $("session-recovery-list").replaceChildren(); $("session-recovery-list").recoveryRows?.clear(); }
  if ($("session-recoveries")) $("session-recoveries").hidden = true;
  state.livePhases.clear();
  state.accountFilterRoutes = null;
  state.inputEpoch++;
  state.authenticated = false;
  window.SessionholicWoni?.lock?.();
  window.SessionholicHolicii?.lock?.();
  window.SessionholicBeuring?.lock?.();
  state.csrf = "";
  state.capabilities = null;
  state.capabilitiesRevision = null;
  state.capabilitiesBoot = null;
  state.refreshDeadline = 0;
  state.snapshot = null;
  state.retainedPage = state.retainedLoading = state.selectedHeld = null; state.retainedError = "";
  cardRelationIndex = null;
  state.snapshotVersion = null;
  state.eventsSnapshotVersion = null;
  state.serverBoot = null;
  state.snapshotPending = false;
  state.selected = null;
  navigateView("list", true);
  setDetailShown(false);
  state.detailFor = null;
  state.detailRun++;
  state.planRun++;
  state.plan = null;
  state.drafts.clear();
  for (const id of [...terminalAttachmentDrafts.keys()]) clearTerminalAttachmentDraft(id);
  state.terminal = null;
  state.terminalVisible = false;
  state.term?.dispose();
  state.term = null;
  state.fit = null;
  state.terminals = [];
  state.terminalsError = "";
  state.compositionOwner = null;
  state.closingTerminal = null;
  state.closedTerminalNavigation = false;
  state.closedHistory?.clear?.();
  if ($("close-terminal-dialog").open) $("close-terminal-dialog").close();
  $("terminal-draft").value = "";
  $("terminal-viewport").replaceChildren();
  $("detail").replaceChildren();
  $("groups").replaceChildren();
  $("terminal-screen").hidden = true;
  applyDock();
  $("app").hidden = true;
  $("login").hidden = false;
  if ($("plan-dialog").open) $("plan-dialog").close();
  if ($("settings-dialog").open) $("settings-dialog").close();
  for (const id of ["usage-dialog", "hardware-dialog", "filter-dialog", "terminals-dialog", "new-session-dialog", "action-sheet", "questions-dialog", "delegation-dialog", "reference-dialog", "results-dialog", "work-group-dialog", "task-plan-dialog", "conversation-fork-dialog", "conversation-profiles-dialog", "batch-work-dialog"]) {
    const dialog = $(id);
    if (dialog?.open) dialog.close();
    if (["reference-dialog", "results-dialog", "work-group-dialog", "task-plan-dialog", "conversation-fork-dialog", "conversation-profiles-dialog", "batch-work-dialog"].includes(id)) dialog?.replaceChildren();
  }
  renderConnectivity();
  updateThemeColor();
  if (!document.documentElement.hasAttribute?.("data-ipad")) $("login-token").focus();
}
async function lock() {
  if (state.launchBusy) {
    toast("터미널 준비가 끝난 뒤 잠글 수 있습니다.");
    return;
  }
  const authEpoch = state.authEpoch;
  try {
    await api("/logout", { method: "POST", body: {}, authEpoch });
    assertAuthEpoch(authEpoch);
    showLogin();
    $("login-error").textContent = "";
    toast("잠갔습니다. 실행 중인 작업은 종료하지 않습니다.");
  } catch (err) {
    if (!err.unauthorized && !err.staleAuth)
      toast("잠금 요청을 완료하지 못했습니다. 연결을 확인해 주세요.");
  }
}
// A split workspace can have several editors. Only the focused pane needs room.
function ipadWorkspace() {
  const workspace = window.SessionholicWorkspace;
  return document.documentElement.hasAttribute?.("data-ipad") && (workspace?.embedded || workspace?.managed?.());
}
function ipadInputPane() {
  if (!document.documentElement.hasAttribute?.("data-ipad") || window.SessionholicWorkspace?.embedded ||
      (window.visualViewport?.scale || 1) > 1.01) return null;
  const field = document.activeElement;
  if (field?.classList?.contains?.("workspace-frame")) {
    const editor = field.contentDocument?.activeElement;
    if (editor && !editor.isContentEditable && !editor.matches?.("input,textarea,select")) return null;
    return field.parentElement;
  }
  if (!editingText() || field.closest?.("dialog")) return null;
  return (ipadWorkspace() && field.closest?.(".workspace-pane")) || field.closest?.("#terminal-screen, #detail") || null;
}

function renderIpadInputRoom(pane) {
  if (state.ipadInputPane && state.ipadInputPane !== pane) {
    state.ipadInputPane.classList.remove("ipad-input-pane");
    state.ipadInputPane.style.removeProperty("--ipad-input-room");
    state.ipadInputPane.style.removeProperty("--ipad-pane-lift");
    state.ipadInputPane.classList.remove("ipad-pane-lifted");
    state.ipadAccessoryRoom = 0;
  }
  state.ipadInputPane = pane;
  if (!pane) return;
  const viewport = window.visualViewport;
  const split = ipadWorkspace();
  const visible = viewport?.height || window.innerHeight;
  // An iPad's board is fixed, split or not, and renderAppShift undoes WebKit's pan: the
  // visible area ends at the viewport's height. Adding the pan (offsetTop) counted the
  // shortcut bar's 68px as visible and left a single board's composer under the bar.
  const bottom = visible;
  const bounds = pane.getBoundingClientRect();
  const splitTile = split && pane.classList.contains("workspace-pane");
  // offsetTop/Height are layout coordinates. The active tile's own translation
  // must never feed back into the next keyboard or scroll measurement.
  const parent = splitTile && pane.offsetParent;
  const tileBottom = parent ? parent.getBoundingClientRect().top + pane.offsetTop + pane.offsetHeight : bounds.bottom;
  let covered = Math.max(0, Math.ceil(tileBottom - bottom));
  const keyboard = split && state.ipadLayoutHeight - visible > KEYBOARD_MIN_PX;
  if (split && !keyboard) {
    const size = `${window.innerWidth}/${state.ipadLayoutHeight}/${Math.round(bounds.height)}/${Math.round(tileBottom)}`;
    if (state.ipadRoomSize !== size) state.ipadAccessoryRoom = 0;
    state.ipadRoomSize = size;
    covered = state.ipadAccessoryRoom = Math.max(covered, state.ipadAccessoryRoom || 0);
  } else state.ipadAccessoryRoom = 0;
  // A shallow row's header and composer already occupy most of its height.
  // Slide the tile intact if it fits above the keyboard. Padding alone would
  // shrink its iframe below the minimum usable editor height.
  const shallow = bounds.height <= 340;
  const readable = Math.min(shallow ? bounds.height : 200, visible);
  const lift = splitTile && (shallow || keyboard) ? Math.max(0, covered - (bounds.height - readable)) : 0;
  const inset = Math.min(bounds.height, covered - lift);
  if (splitTile) {
    pane.classList[lift ? "add" : "remove"]("ipad-pane-lifted");
    const value = `${lift}px`;
    if (pane.style.getPropertyValue?.("--ipad-pane-lift") !== value) pane.style.setProperty("--ipad-pane-lift", value);
  }
  pane.classList.add("ipad-input-pane");
  const value = `${inset}px`;
  if (pane.style.getPropertyValue?.("--ipad-input-room") !== value) pane.style.setProperty("--ipad-input-room", value);
}
function viewportHeight(pane = ipadInputPane()) {
  if (nativeBoardViewport() && window.innerHeight) return window.innerHeight;
  const viewport = window.visualViewport;
  let height = viewport?.height || window.innerHeight || 800;
  const unzoomed = (viewport?.scale || 1) <= 1.01;
  // Chrome can resize the layout and visual viewports in different frames.
  // WebView can resize just one, even after the editor loses focus.
  if (androidDevice() && window.innerHeight) return unzoomed ? Math.min(window.innerHeight, height) : window.innerHeight;
  // WebKit can restore a stale, shorter visual viewport when it returns from the
  // background. With no editor or pinch zoom, use the full window again.
  if (!editingText() && unzoomed && window.innerHeight > height) height = window.innerHeight;
  if (unzoomed && ipadWorkspace()) {
    if (window.SessionholicWorkspace.embedded) return window.innerHeight || height;
    const accessory = window.innerWidth > 1600 || window.matchMedia?.("(any-pointer: fine)")?.matches
      ? IPAD_ACCESSORY_ROOM : 0;
    const layout = window.innerHeight || height;
    // During an iframe focus handoff activeElement can temporarily be BODY
    // while WebKit still reports the smaller window and its 68px pan.
    const offset = viewport?.offsetTop || 0;
    const sameWidth = state.ipadLayoutWidth === window.innerWidth;
    const panned = accessory && offset > 0 && offset <= accessory;
    const full = panned ? Math.max(layout, Math.round(viewport.height + offset)) : layout;
    // WebKit can clear offsetTop on blur before restoring innerHeight. The
    // same reduced height still includes the bar until the window changes.
    if (!sameWidth || !accessory || layout !== state.ipadAccessoryWindowHeight)
      state.ipadAccessoryWindowHeight = 0;
    const reduction = Math.max(full, sameWidth ? state.ipadLayoutHeight || 0 : 0) - layout;
    if (reduction > 0 && reduction <= accessory && (panned || pane || state.ipadInputPane))
      state.ipadAccessoryWindowHeight = layout;
    if (!sameWidth || !state.ipadLayoutHeight ||
        (!pane && !state.ipadInputPane && !state.ipadAccessoryWindowHeight) || full > state.ipadLayoutHeight) {
      // The pan can round to 69px one frame before settling to 68px.
      if (!sameWidth || !panned || Math.abs(full - state.ipadLayoutHeight) > 1)
        state.ipadLayoutHeight = full;
      state.ipadLayoutWidth = window.innerWidth;
    }
    return Math.max(1, state.ipadLayoutHeight - accessory);
  }
  if (pane) {
    keyboardInset();
    return Math.max(window.innerHeight || height, state.viewportTall || 0);
  }
  return height;
}
function updateViewport() {
  // Older Android hosts temporarily give the hidden WebView no layout at all.
  // Keep the last usable size and keyboard baseline until it has a window again.
  if (ryanOneCompact() && androidDevice() && (!window.innerWidth || !window.innerHeight)) return;
  const pane = ipadInputPane();
  const height = Math.round(viewportHeight(pane));
  document.documentElement.style.setProperty("--app-height", `${height}px`);
  redock();
  renderKeyboardRoom();
  renderAppShift();
  renderIpadInputRoom(pane);
  traceKeyboardRoom();
  syncChromeMode();
  syncCompactSessionLayout();
  keepPromptTextVisible();
  // 카드 입력칸은 스크롤되는 대화 안에 있다. 키보드가 대화 높이를 줄인 뒤 다시 화면에 넣는다.
  const field = document.activeElement;
  if (field?.classList?.contains?.("ab-choice-text")) field.scrollIntoView?.({ block: "nearest" });
  const selected = selectedSession();
  if (selected) resizeChatInput(chatEntry(selected), selected);
  renderJump();
  fitTerminal();
  positionBoardStatusPanel();
}
function positionBoardStatusPanel() {
  if (!$("board-status")?.open) return;
  const panel = $("board-status-panel");
  if (!panel?.getBoundingClientRect || !panel.style?.setProperty) return;
  panel.style.setProperty("--status-panel-shift", "0px");
  const box = panel.getBoundingClientRect(), viewport = window.visualViewport;
  const width = viewport?.width || window.innerWidth || document.documentElement.clientWidth;
  const height = viewport?.height || window.innerHeight || document.documentElement.clientHeight;
  if (!width || !height) return;
  const left = (viewport?.offsetLeft || 0) + 12, right = left + width - 24;
  const shift = Math.max(left - box.left, Math.min(0, right - box.right));
  panel.style.setProperty("--status-panel-shift", `${Math.round(shift)}px`);
  panel.style.maxHeight = `${Math.max(0, Math.floor((viewport?.offsetTop || 0) + height - box.top - 12))}px`;
}
// An iPad's on-screen keyboard takes half the screen: while typing with it the board's top
// bar and the terminal's note fold away (phones fold their own way, "is-typing"). Beside a
// docked terminal, typing on the board leaves the terminal its full height, so the keyboard
// opening and closing does not resize (redraw) the CLI. Returns whether that changed.
function renderKeyboardRoom() {
  // A phone held upright folds its own way (is-typing); one held sideways is as short as a tablet
  // with its keyboard up, so its top bar folds too.
  const open = touchDevice() && editingText() && keyboardOpen();
  const typing = open && (!phoneLayout() || shortLayout()) && !(ipadInputPane() && !phoneLayout());
  // Typing on the board (its sheets included) leaves a docked terminal its height.
  const beside = typing && state.docked && !!document.activeElement?.closest?.("#app, dialog");
  // What the keyboard covers of the window's bottom (iOS keeps the window's height): toasts
  // stay above it.
  const viewport = window.visualViewport;
  const covered = !nativeBoardViewport() && open && viewport
    ? Math.max(0, Math.round((window.innerHeight || 0) - (viewport.offsetTop || 0) - viewport.height)) : 0;
  document.documentElement.style?.setProperty?.("--kb-inset", `${covered}px`);
  const classes = document.body?.classList;
  const changed = !!classes?.contains?.("keyboard-beside") !== beside;
  // A trackpad can make an iPad's primary pointer fine even with its keyboard open.
  const ipadKeyboard = document.documentElement.hasAttribute?.("data-ipad") && editingText() && keyboardOpen();
  classes?.[open || ipadKeyboard ? "add" : "remove"]("keyboard-open");
  classes?.[typing ? "add" : "remove"]("keyboard-typing");
  classes?.[beside ? "add" : "remove"]("keyboard-beside");
  document.documentElement.style?.setProperty?.("--layout-height", `${Math.round(state.viewportTall || window.innerHeight || 0)}px`);
  return changed;
}
// iOS scrolls the page to show a focused field above its keyboard before the app shrinks to
// the space left (--app-height): the app then sits above what is on screen, which is blank
// unless scrolled back. Both panes follow the visible area, including the interval after
// focus leaves a field but Safari has not yet restored the viewport's scroll position. An
// iPad scrolls for its hardware keyboard's shortcut bar too (below KEYBOARD_MIN_PX): unfollowed,
// that hid a narrow window's header, its ‹ 세션 included.
function renderAppShift() {
  const viewport = window.visualViewport;
  let top = 0;
  const native = nativeBoardViewport();
  if (native || androidDevice()) {
    // Only follow a pan inside the layout viewport. pageTop includes document
    // scrolling, which can feed back into the translation on each scroll.
    if (!native && viewport?.height && (viewport.scale || 1) <= 1.01)
      top = Math.round(Math.max(0, Math.min(viewport.offsetTop || 0, window.innerHeight - viewport.height)));
  } else if (document.documentElement.hasAttribute?.("data-ipad") && (viewport?.scale || 1) <= 1.01) {
    // An iPad's board is fixed (style.css), split or not: following pageTop on a flowing
    // page fed the shift back into WebKit's scroll on every key with a Magic Keyboard.
    // WebKit may pan the fixed board when an editor gains focus. The
    // unshifted shell starts at zero; offsetTop alone can change without a pan.
    if (!window.SessionholicWorkspace?.embedded) {
      const rect = $("app")?.getBoundingClientRect?.();
      if (rect?.height) top = Math.max(0, Math.round((state.appShift || 0) - rect.top));
    }
  } else {
    const following = (editingText() && (keyboardOpen() || tabletScreen())) || (state.appShift || 0) > 0;
    const pane = ipadInputPane();
    const follows = following || !!pane;
    top = viewport && (touchDevice() || pane) && (viewport.scale || 1) <= 1.01 && follows
      ? Math.max(0, Math.round(viewport.pageTop ?? ((window.scrollY || 0) + (viewport.offsetTop || 0)))) : 0;
    // A fixed surface can already be at the visible top. Correct only the measured
    // displacement, so a shortcut bar reporting pageTop alone cannot move the board.
    if (pane && viewport) {
      const shell = pane.id === "terminal-screen" && !document.body.classList.contains("terminal-inline")
        ? pane : $("app");
      const rect = shell?.getBoundingClientRect?.();
      if (rect?.height) top = Math.max(0, Math.round((state.appShift || 0) + (viewport.offsetTop || 0) - rect.top));
    }
  }
  if (top === (state.appShift || 0)) return;
  state.appShift = top;
  document.documentElement.style?.setProperty?.("--app-shift", `${top}px`);
  document.body?.classList?.[top ? "add" : "remove"]("app-shifted");
}
// The keyboard's room as this device reports it (sizes and offsets, never content), sent to
// the board like the mic's trace when an on-screen keyboard opens: at once, once it settled
// and a second later. A few per page, each saying something new: every opening in the same
// field with the same room gave the same rows and filled half the mic's trace file.
const KEYBOARD_TRACES = 4;
// Sizes within this many px of a trace already sent are the same room.
const KEYBOARD_TRACE_SLACK = 4;
function keyboardTraceSeen(shape, values) {
  return (state.keyboardTraceShapes || []).some((seen) => seen.shape === shape && seen.values.length === values.length &&
    seen.values.every((value, index) => value === values[index] ||
      value != null && values[index] != null && Math.abs(value - values[index]) <= KEYBOARD_TRACE_SLACK));
}
function traceKeyboardRoom() {
  const split = !!ipadWorkspace() && !window.SessionholicWorkspace.embedded;
  const open = split ? !!ipadInputPane() : touchDevice() && editingText() && keyboardOpen();
  if (open === !!state.keyboardTraced) return;
  state.keyboardTraced = open;
  if (!open || (state.keyboardTraces || 0) >= KEYBOARD_TRACES) return;
  const t0 = Date.now();
  const events = [];
  const env = { kind: "viewport", field: String(document.activeElement?.id || ""), touch: true,
    standalone: !!window.matchMedia?.("(display-mode: standalone)")?.matches, phone: phoneLayout(),
    width: Math.round(window.innerWidth || 0), docked: !!state.docked, ...(split ? { split: true, version: APP_VERSION } : {}) };
  const box = (node) => node?.getBoundingClientRect?.() || null;
  const round = (value) => (Number.isFinite(value) ? Math.round(value) : null);
  const snap = (e) => {
    const viewport = window.visualViewport;
    const app = box($("app"));
    const active = document.activeElement;
    const frame = split && active?.classList?.contains?.("workspace-frame") ? active : null;
    const field = box(frame ? frame.contentDocument?.activeElement : active);
    const fieldOffset = frame ? (box(frame)?.top || 0) + (frame.clientTop || 0) : 0;
    const other = split ? box(document.querySelector?.(".workspace-pane:not(.workspace-pane-active):not([hidden])")) : null;
    events.push({ t: Date.now() - t0, e, ih: round(window.innerHeight), vh: round(viewport?.height),
      vt: round(viewport?.offsetTop), pt: round(viewport?.pageTop), at: round(app?.top), ah: round(app?.height),
      it: round(field?.top + fieldOffset), ib: round(field?.bottom + fieldOffset), ...(split ? { otherBottom: round(other?.bottom),
        otherHeight: round(other?.height) } : { sy: round(window.scrollY), shift: state.appShift || 0 }) });
  };
  snap("open");
  setTimeout(() => snap("settled"), 400);
  setTimeout(() => snap("later"), 1500);
  setTimeout(() => {
    const shape = JSON.stringify([env.field, env.standalone, env.phone, env.width, env.docked]);
    const values = events.flatMap(({ t, e, ...sizes }) => [e, ...Object.values(sizes)]);
    if ((state.keyboardTraces || 0) >= KEYBOARD_TRACES || keyboardTraceSeen(shape, values)) return;
    state.keyboardTraces = (state.keyboardTraces || 0) + 1;
    (state.keyboardTraceShapes ||= []).push({ shape, values });
    api("/api/diagnostics/dictation", { method: "POST", body: { env, outcome: "viewport", events } }).catch(() => {});
  }, 1700);
}
// Typing on an iPad (a Magic Keyboard's shortcut bar pans the page): what moves while
// keys land, sizes and offsets only, never the text. Once per page, a few seconds from the
// first key. In a split the board records its own viewport and each pane's key as a tick.
const TYPING_TRACE_MS = 5000;
const TYPING_TRACE_EVENTS = 360;
function typingTraceTick(code, frames = code.endsWith("in")) {
  if (!document.documentElement.hasAttribute?.("data-ipad") || state.typingTraceDone) return;
  let trace = state.typingTrace;
  if (!trace) {
    const viewport = window.visualViewport;
    const embedded = !!window.SessionholicWorkspace?.embedded;
    trace = state.typingTrace = { t0: Date.now(), events: [], embedded,
      env: { kind: "typing", field: String(document.activeElement?.id || ""), touch: touchDevice(),
        width: Math.round(window.innerWidth || 0), split: !!ipadWorkspace(), embedded, version: APP_VERSION,
        hw: state.hardwareKeyboard === true } };
    const on = (target, type, name) => {
      if (!target?.addEventListener) return;
      const handler = () => typingTraceSnap(name);
      target.addEventListener(type, handler, { passive: true });
      (trace.off ||= []).push(() => target.removeEventListener(type, handler));
    };
    on(viewport, "scroll", "vs");
    on(viewport, "resize", "vr");
    on(window, "scroll", "ws");
    on(window, "resize", "wr");
    on($("messages"), "scroll", "ms");
    setTimeout(finishTypingTrace, TYPING_TRACE_MS);
  }
  typingTraceSnap(code);
  if (frames && typeof requestAnimationFrame === "function") {
    requestAnimationFrame(() => {
      typingTraceSnap(code + "1");
      requestAnimationFrame(() => typingTraceSnap(code + "2"));
    });
  }
}
function typingTraceSnap(code) {
  const trace = state.typingTrace;
  if (!trace || state.typingTraceDone || trace.events.length >= TYPING_TRACE_EVENTS) return;
  const viewport = window.visualViewport;
  const round = (value) => (Number.isFinite(value) ? Math.round(value) : null);
  const active = document.activeElement;
  const frame = active?.classList?.contains?.("workspace-frame") ? active : null;
  let field = null;
  try { field = (frame ? frame.contentDocument?.activeElement : active)?.getBoundingClientRect?.() || null; } catch { field = null; }
  const offset = frame ? (frame.getBoundingClientRect?.().top || 0) + (frame.clientTop || 0) : 0;
  const pane = state.ipadInputPane;
  const room = pane?.style?.getPropertyValue?.("--ipad-input-room");
  const lift = pane?.style?.getPropertyValue?.("--ipad-pane-lift");
  const list = $("messages");
  trace.events.push({ t: Date.now() - trace.t0, e: String(code).slice(0, 8), ih: round(window.innerHeight),
    vh: round(viewport?.height), vt: round(viewport?.offsetTop), pt: round(viewport?.pageTop), sy: round(window.scrollY),
    sh: state.appShift || 0, rm: round(parseFloat(room) || 0), lf: round(parseFloat(lift) || 0),
    ft: round(field ? field.top + offset : NaN), mt: round(list?.scrollTop) });
}
function finishTypingTrace() {
  const trace = state.typingTrace;
  if (!trace || state.typingTraceDone) return;
  state.typingTraceDone = true;
  for (const off of trace.off || []) off();
  api("/api/diagnostics/dictation", { method: "POST", body: { env: trace.env, outcome: "typing", events: trace.events } }).catch(() => {});
}
function noteTypingForTrace(event) {
  const target = event?.target;
  // Message editors only (a textarea, the terminal's draft line): not the login or search fields.
  if (!state.authenticated || !target || !(target.isContentEditable || target.tagName === "TEXTAREA" || target.id === "terminal-draft")) return;
  typingTraceTick(event.type === "input" ? "in" : "kd");
  // A pane's key also ticks the board's own record, where the shortcut bar pans the page.
  if (window.SessionholicWorkspace?.embedded) {
    try { window.parent?.sessionholicTypingTick?.(event.type === "input" ? "pin" : "pkd"); } catch { /* not this board's frame */ }
  }
}
// Back on screen (from the background, a minimized window or the app switcher): the
// sizes WebKit reports settle a moment later and may come with no resize event, so the
// height is read again now and a little after.
function settleViewport() {
  updateViewport();
  if (nativeBoardViewport()) return;
  window.requestAnimationFrame?.(() => updateViewport());
  for (const delay of [250, 1000]) setTimeout(updateViewport, delay);
}
// "오프라인 · 다시 연결 중" at the top while the browser is offline or the
// board failed to answer twice in a row; it goes away by itself once a read
// succeeds. The terminal shows its own connection state instead.
// A screen file the page loaded (its sessionholic-assets list) that the board now serves
// another way. app.js alone missed a deploy of woni.js or style.css: an open page kept the
// old Woni window (2026-11-10, no stream names under answers until a manual reload).
function assetsBehind() {
  const served = state.capabilities?.webAssets;
  if (!served || typeof served !== "object" || Array.isArray(served)) return false;
  const valid = (value) => typeof value === "string" && /^[0-9a-f]{8}$/.test(value);
  return Object.entries(assetVersions()).some(([path, version]) =>
    valid(version) && valid(served[path]) && served[path] !== version);
}
function checkWebVersion() {
  const served = state.capabilities?.webVersion;
  const behind = (!!APP_VERSION && typeof served === "string" && !!served && served !== APP_VERSION) || assetsBehind();
  const found = behind && !state.updateAvailable;
  state.updateAvailable = behind;
  if (found && Date.now() - (state.shownAt || 0) < UPDATE_RETURN_MS && reloadForUpdate()) return;
  renderConnectivity();
}
// A newer screen loads now unless a reload would lose something (what warnDraftUnload
// guards), interrupt a terminal or close an open sheet; the banner offers it then.
// A plain reload is enough: the page is read from the network and assets carry ?v=.
function reloadForUpdate() {
  if (!state.updateAvailable || networkOffline() || window.SessionholicWorkspace?.managed?.() || state.terminalVisible || unsavedWork() ||
      document.querySelector?.("dialog[open]")) return false;
  window.location.reload();
  return true;
}
// The banner's tap: never at the cost of unsent words (a home-screen app shows no leave prompt).
function updateBannerPressed() {
  if (window.SessionholicWorkspace?.managed?.()) return hardReload();
  if (unsavedWork()) {
    toast("보내지 않은 글이나 첨부가 있어 새로고침하지 않았습니다. 보내거나 지운 뒤 다시 눌러 주세요.");
    return;
  }
  window.location.reload();
}
function renderConnectivity() {
  const update = $("update-banner");
  const box = $("offline-banner");
  if (!box) return;
  const offline = networkOffline();
  const failing = !offline && (state.pollFailures || 0) >= 2;
  const text = !state.authenticated && !state.snapshot ? ""
    : offline ? "오프라인 · 다시 연결 중" : failing ? "연결 끊김 · 다시 연결 중" : "";
  // A connection problem that just started shows a conversation's bars.
  if (text && !$("offline-text").textContent) revealChrome();
  if ($("offline-text").textContent !== text) $("offline-text").textContent = text;
  box.dataset.kind = offline ? "offline" : failing ? "retrying" : "";
  box.hidden = !text || boardCovered();
  // A connection problem is said first; the newer screen waits for it.
  if (update) update.hidden = !state.updateAvailable || !!text || state.terminalVisible;
}
function showOfflineStart() {
  if (state.snapshot || state.terminalVisible) return;
  $("login").hidden = false;
  $("app").hidden = true;
  $("login-error").textContent = "오프라인입니다. 연결이 돌아오면 접속 상태를 다시 확인합니다.";
  $("login-submit").disabled = true;
}
function recoverConnection() {
  state.offline = false;
  renderConnectivity();
  if (networkOffline()) return;
  if (!state.loginBusy) $("login-submit").disabled = false;
  if (document.hidden || state.loginBusy) return;
  const session = state.dictation;
  if (session?.nano && session.timer) {
    clearTimeout(session.timer);
    session.timer = null;
    session.pump();
  }
  if (!state.snapshot) $("login-error").textContent = "";
  if (state.terminalVisible) {
    if (!state.inputFailed) terminalStatus("네트워크 연결이 돌아왔습니다. 다시 연결하고 있습니다…");
    state.terminalRetry = 0;
    startTerminalReader();
    if (boardCovered()) return;
  }
  const initialAuthentication = !state.authenticated;
  const authEpoch = state.authEpoch;
  poll(false).then(() => {
    if (authEpoch === state.authEpoch && initialAuthentication && state.authenticated && !document.hidden &&
        !state.terminalVisible && !networkOffline()) refreshTerminals(authEpoch);
  });
  const selected = selectedSession();
  if (selected) { updateChatComposer(chatEntry(selected)); loadChatState(selected, true); }
}
// The page is on screen again, maybe after hours in the background: once per return,
// though a browser may fire both visibilitychange and pageshow for it.
function pageShown() {
  if (!state.pageHidden) return;
  state.pageHidden = false;
  // Live updates that failed while away (or as the network came back) start afresh.
  state.eventsRetryAt = 0;
  // A home-screen app in the background can miss the browser's online event, and an
  // offline page reads nothing; one shown again believes navigator.onLine.
  if (state.offline && globalThis.navigator?.onLine !== false) {
    state.shownAt = Date.now();
    recoverConnection();
  } else if (boardCovered()) {
    startTerminalReader();
  } else if (state.authenticated) {
    if (state.terminalVisible) startTerminalReader();
    state.shownAt = Date.now();
    if (reloadForUpdate()) return;
    poll(true);
    const selected = selectedSession();
    if (selected) loadChatState(selected, true);
  } else recoverConnection();
  // Still offline by the browser's word: ask the board itself (checkReachability).
  if (networkOffline()) scheduleReachabilityCheck(REACHABILITY_FIRST_MS);
}
// Unsent words or files on this page: what leaving or reloading it would lose.
function unsavedWork() {
  return [...state.drafts.values(), state.terminal ? $("terminal-draft").value : ""].some(Boolean) ||
    [...terminalAttachmentDrafts.values()].some((entry) => entry.attachments.length || entry.uploadQueue.length || entry.uploads) ||
    [...state.chats.values()].some((entry) => entry.text || entry.attachments.length || entry.pending || entry.uploads || entry.uploadQueue?.length) ||
    !!window.SessionholicWoni?.hasDraft?.() || !!window.SessionholicHolicii?.hasDraft?.() ||
    !!window.SessionholicBeuring?.hasDraft?.();
}
function warnDraftUnload(event) {
  if (state.discardOnReload) return;
  persistAllDrafts();
  // The Android host intercepts this navigation and keeps this exact WebView alive.
  if (ryanOneCompact() && window.RyanOneHost.navigating) return;
  if (!unsavedWork() || state.discardOnReload) return;
  event.preventDefault();
  event.returnValue = "";
}

// An app-icon launch is different from switching back from another app. Only
// explicit launch intents reset the visible screen; visibility/pageshow keep it.
async function openLaunchList() {
  if (!mobileStartOnList()) return;
  if (workspaceComposing()) {
    const field = document.activeElement;
    field?.blur?.();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    if (document.activeElement === field && workspaceComposing()) return;
  }
  stopDictation({ abort: true }); dropParkedDictation("app-launch");
  rememberConversationView(); persistAllDrafts();
  if (state.terminalVisible) returnToBoard({ selectLaunchedSource: false, animate: false, loadChat: false });
  stopChatPolling();
  setDetailShown(false);
  state.selected = null; state.selectedBotRequest = null;
  state.answerOnOpen = null; state.openRequest = null; state.reopenOnReturn = null;
  state.detailFor = null; state.detailRevision = null; state.detailRun++;
  for (const dialog of document.querySelectorAll?.("dialog[open]") || []) dialog.close();
  state.forwardEntries.length = 0;
  state.launchNavigationEntries = new Set();
  // Replace, rather than push, so relaunching does not build a stack of homes.
  const rootGuard = window.history.state?.mobileRootGuard;
  window.history.replaceState(null, "", "/");
  navigateView("list", true);
  if (rootGuard && mobileBackEnabled()) {
    window.history.replaceState({ ...window.history.state, mobileRootGuard: true }, "");
    state.historyCursor = window.history.state;
  } else armMobileRootBack();
  window.SessionholicWorkspace?.showList?.();
  render();
}
async function handleAppLaunch(params) {
  if (window.SessionholicWorkspace?.embedded || !params?.targetURL) return;
  let target;
  try { target = new URL(params.targetURL, window.location.origin); } catch { return; }
  if (target.origin !== window.location.origin || target.pathname !== "/") return;
  if (requestSessionOpen(target.href)) {
    if (!window.SessionholicWorkspace?.detached) window.history.replaceState(window.history.state, "", "/");
    return;
  }
  await openLaunchList();
}

// Shows the screen a history entry names (popstate).
function showHistoryEntry(event, swiped = false) {
  let view = event.state?.[INSTANCE.historyKey] ? event.state.view : "list";
  if (state.closedTerminalNavigation || state.closedHistory?.has(event.state?.navigationId) || view === "terminal" && !state.terminal ||
      mobileStartOnList() && state.launchNavigationEntries && !state.launchNavigationEntries.has(event.state?.navigationId)) {
    state.closedTerminalNavigation = false;
    view = "list";
    navigateView("list", true);
    event = { ...event, state: window.history.state };
  }
  if (!state.authenticated) {
    navigateView("list", true);
    return;
  }
  if (view === "terminal" && state.terminal) {
    if (!state.terminalVisible)
      openTerminal(state.terminal, { recordHistory: false });
    return;
  }
  // A browser that already animated its own back swipe, or an edge swipe that slid the
  // screens itself, gets no second slide.
  const animate = !event.hasUAVisualTransition && !swiped;
  const fromTerminal = state.terminalVisible;
  const reopen = fromTerminal ? state.reopenOnReturn : null;
  state.reopenOnReturn = null;
  // An ended terminal's 이 세션 다시 열기 (reopenEndedTerminal), once the board is shown.
  const reopenSession = () => {
    const target = reopen && selectableSession(reopen);
    if (target) openSessionTerminal(target);
  };
  // Forward again to a notification's conversation shows it, not the terminal's launch.
  if (fromTerminal) returnToBoard({ animate, selectLaunchedSource: !event.state?.notice && !(mobileStartOnList() && view === "list") });
  if (window.SessionholicGoals?.handleHistory?.(event)) {
    reopenSession();
    return;
  }
  const detail = view === "detail" && !!(state.selected || state.selectedBotRequest ||
    mobileStartOnList() && window.SessionholicWorkspace?.managed());
  stopChatPolling();
  setDetailShown(detail, { direction: animate && !fromTerminal ? (detail ? "push" : "pop") : null, focus: true });
  if (mobileStartOnList()) window.SessionholicWorkspace?.showList?.(!detail);
  const selected = selectedSession();
  if (selected && chatVisible()) loadChatState(selected, true);
  reopenSession();
}

// Pane layout never starts or resumes a native execution. Each pane owns the
// original editor, IME, terminal and recognition state in its own document.
function releaseHiddenIpadEditor() {
  if (!document.documentElement.hasAttribute?.("data-ipad")) return;
  const field = document.activeElement;
  if (field && (field.id === "chat-input" || field.id === "terminal-draft" || field === state.term?.textarea) &&
      !workspaceComposing()) field.blur();
}
function workspaceComposing() {
  // compositionOwner identifies late terminal events; it is not an active IME
  // flag. Samsung can also omit compositionend after a blur.
  if (state.composing && document.activeElement === $("terminal-draft")) return true;
  if (document.activeElement === state.term?.textarea && window.SessionholicTerminalIme?.composing(state.term)) return true;
  const s = selectedSession();
  return !!s && !!chatEntry(s).composing && document.activeElement === $("chat-input");
}
async function commitChatComposition(entry) {
  if (!entry?.composing) return true;
  const field = $("chat-input"), epoch = state.authEpoch, editor = entry.editorEpoch;
  if (!currentChat(entry)) return false;
  field?.blur?.();
  // Keep the original editor mounted until its final input has settled.
  await new Promise((resolve) => requestAnimationFrame(resolve));
  return epoch === state.authEpoch && currentChat(entry) && entry.editorEpoch === editor &&
    $("chat-input") === field && !entry.composing;
}
function workspaceHooks() {
  let lastField = null, lastRef = null;
  document.addEventListener("focusin", (event) => {
    if (event.target?.matches?.("textarea, input:not([type='password'])") && !event.target.closest?.("dialog")) lastField = event.target;
  });
  const describe = () => {
    const s = selectedSession();
    const ref = s ? { key: s.key, mode: sessionDetailMode(s),
      ...(state.terminalVisible && state.terminal ? { terminalId: state.terminal.id } : {}) }
      : state.launcherWorkspace?.terminalId ? { terminalId: state.launcherWorkspace.terminalId, mode: state.terminalVisible ? "terminal" : "chat" }
      : state.terminalVisible && state.terminal ? { terminalId: state.terminal.id, mode: "terminal" } : null;
    lastRef = ref || (state.selected && lastRef?.key === state.selected ? lastRef : null);
    const page = state.retainedPage;
    const sharedSnapshot = page && page.version === state.snapshot?.retainedDisplayVersion ?
      { ...state.snapshot, recoverySessions: [...(state.snapshot.recoverySessions || []), ...page.rows] } : state.snapshot;
    return { authenticated: state.authenticated, snapshot: sharedSnapshot, ref: lastRef,
      title: s?.title || (state.terminalVisible && state.terminal ? terminalTitle(state.terminal, "새 세션") : lastRef ? "저장한 세션 확인 중" : ""),
      route: s ? [s.hostLabel || s.host, AGENTS[s.agent] || s.agent, s.account].filter(Boolean).join(" · ") : "",
      terminalId: state.terminal?.id, terminalVisible: state.terminalVisible,
      canToggleView: canToggleConversationView(),
      composing: workspaceComposing(),
      dictation: !!state.dictation || !!state.dictationParked,
      dialog: !!document.querySelector?.("dialog[open]") };
  };
  return {
    prefs, api, toast, describe, select, newSession: openNewSession, openTerminal, openSessionTerminal,
    reloadBoard: hardReload,
    startOnList: mobileStartOnList,
    paneOpened: () => {
      if (mobileStartOnList() && !state.detailShown) { navigateView("detail"); setDetailShown(true); }
    },
    toggleView: toggleConversationView,
    browseSessions: () => $("search")?.focus?.({ preventScroll: true }),
    answerSession: (key) => {
      const target = selectedSession();
      if (target?.key === key) { answerOnOpen(target); loadChatState(target, true); }
    },
    commitComposition: async () => {
      const s = selectedSession(), entry = s && state.chats.get(chatKey(sourceOf(s)));
      if (entry?.composing) return commitChatComposition(entry);
      if (!workspaceComposing()) return true;
      const field = document.activeElement;
      field?.blur?.();
      // Pane documents remain mounted, so any late final input still belongs to
      // its original editor. No message/paste is sent by this focus change.
      await new Promise((resolve) => requestAnimationFrame(resolve));
      return document.activeElement !== field;
    },
    prepareSplit: () => {
      if (!state.terminalVisible || state.inlineTerminal) return true;
      if (workspaceComposing()) { toast("입력창 밖을 누른 뒤 다시 분할해 주세요."); return false; }
      const s = sessionForTerminalDetail(state.terminal);
      if (!s) { toast("채팅 화면으로 돌아간 뒤 분할해 주세요."); return false; }
      if (state.selected !== s.key) select(s.key);
      const host = $("detail-terminal-host");
      if (!host) return false;
      state.inlineTerminal = inlineTerminalRef(s); host.append($("terminal-screen"));
      applyDock(); return true;
    },
    sessionKeyForTerminal: (terminal) => sessionForTerminalDetail(terminal)?.key || null,
    listChanged: () => { if (state.snapshot) renderSessionList(allSessions(), state.snapshot.serverTime || Date.now() / 1000); },
    sessionExists: (key) => !!selectableSession(key),
    // A PC or a Mac takes the pane's focus in its editor. On a phone or an iPad the on-screen
    // keyboard would cover the screen: a tap (a list selection, a pane's title) gives the
    // conversation the focus, only a hardware keyboard's move (→/Enter, Option+number) the editor.
    focus: ({ keyboard = false } = {}) => {
      if (!keyboard && mobileDevice()) {
        if (editingText()) document.activeElement.blur?.();
        $("messages")?.focus?.({ preventScroll: true });
        return;
      }
      const previous = lastField?.isConnected && !lastField.disabled && lastField;
      const s = selectedSession();
      const field = s && sessionDetailMode(s) === "chat" ? !sessionRecordOnly(s) && !$("chat-input")?.disabled ? $("chat-input") : $("messages") :
        sessionComposerTerminal(s) && (!previous || previous !== state.term?.textarea) ? $("chat-input") : state.terminalVisible
        ? previous?.closest?.("#terminal-screen") ? previous : directTerminalInput() ? state.term?.textarea : $("terminal-draft")
        : previous?.closest?.("#detail") ? previous : $("chat-input");
      (field || $("messages") || $("detail"))?.focus?.({ preventScroll: true });
    },
    resize: () => updateViewport(),
    restore: (ref) => {
      if (!state.authenticated || !state.snapshot) return false;
      const s = ref.key && selectableSession(ref.key);
      if (ref.key && !s) return false;
      if (s) state.detailModes.set(conversationIdentity(s), ref.mode === "terminal" ? "terminal" : "chat");
      if (s && state.selected !== s.key) select(s.key);
      if (ref.mode !== "terminal" && !(!s && ref.terminalId)) {
        if (s) chooseDetailMode("chat");
        return true;
      }
      const terminal = ref.terminalId ? state.terminals.find((t) => t.id === ref.terminalId) : s && terminalForSession(s);
      if (!terminal) return !ref.terminalId;
      if (state.terminalVisible && state.terminal?.id === terminal.id) return true;
      if (s) {
        if (!terminalMatchesOpenDetail(terminal, s)) return true;
        openTerminal(terminal, { recordHistory: false, inline: { key: s.key, identity: conversationIdentity(s) } });
      } else if (terminalInfo(terminal).mode === "new-session") {
        openNewSessionTerminal(terminal, { recordHistory: false, restoreChat: ref.mode === "chat" });
      } else openTerminal(terminal, { recordHistory: false });
      return true;
    },
    canClose: () => {
      const busy = state.launchBusy || state.newSessionBusy || state.terminalCloseBusy || state.draftPaste || workspaceComposing() ||
        [...state.chats.values(), ...terminalAttachmentDrafts.values()].some((entry) => entry.composing || entry.sending || entry.pending || entry.commandBusy || entry.uploads || entry.uploadQueue?.length);
      if (busy) { toast("입력·전송 중인 작업이 끝난 뒤 창을 닫아 주세요. 세션은 계속 실행됩니다."); return false; }
      if (state.dictation && !window.confirm("이 창의 음성 입력을 멈추고 창만 닫을까요? 세션 실행은 유지됩니다.")) return false;
      const saved = persistAllDrafts();
      if (unsavedWork() && (!saved || prefs.get("draftRecovery", true) === false) &&
          !window.confirm("이 창을 닫으면 보관하지 못한 초안과 첨부 선택을 잃을 수 있습니다. 창만 닫을까요?")) return false;
      return true;
    },
    prepareClose: ({ discard = false } = {}) => {
      persistAllDrafts(); stopDictation({ abort: true }); dropParkedDictation("pane-closed");
      if (!window.SessionholicWorkspace?.embedded && state.terminalVisible)
        returnToBoard({ selectLaunchedSource: false, animate: false, loadChat: false });
      stopTerminalReader(); stopChatPolling(); state.inputEpoch++;
      if (window.SessionholicWorkspace?.embedded) { closeEvents(); clearTimeout(state.pollTimer); }
      clearTimeout(state.resizeTimer);
      state.discardOnReload = discard;
    },
    visibility: (shown) => {
      if (!shown) { stopTerminalReader(); stopChatPolling(); state.inputEpoch++; syncEvents(); schedule(); }
      else if (state.authenticated) {
        if (state.terminalVisible) startTerminalReader();
        const s = selectedSession(); if (s && chatVisible()) loadChatState(s, true);
        if (s) syncSessionTerminal(s);
        updateViewport();
      }
    },
    refresh: (kind) => {
      if (!state.authenticated && !state.snapshot) { poll(false); return; }
      if (kind === "terminals") refreshTerminals();
      else if (kind === "mutation") { poll(false); refreshTerminals(); }
      else poll(false);
    },
    locked: () => showLogin(),
    dismissDialog: dismissLocalMobileOverlay,
    prepareMobileBack: cancelMobileExit,
    unsaved: () => { persistAllDrafts(); return !state.discardOnReload && unsavedWork(); },
  };
}

window.addEventListener("DOMContentLoaded", () => {
  window.SessionholicWorkspace?.init(workspaceHooks());
  if (mobileStartOnList()) state.launchNavigationEntries = new Set();
  navigateView("list", true);
  window.SessionholicLabels?.init?.({ api, sourceOf, getAuthEpoch: () => state.authEpoch,
    canEdit: (session) => state.authenticated && !botRequestForNative(sourceOf(session)),
    openDialog: (dialog) => sheet(dialog.id).open(), toast,
    onChanged: () => {
      const selected = selectedSession();
      if (selected && state.detailFor === selected.key) {
        state.detailRevision = detailRevision(selected);
        patchDetailMetadata(selected);
      }
      render();
    } });
  if (!window.SessionholicWorkspace?.embedded) window.SessionholicPush?.init?.({ api, toast });
  window.SessionholicHistory?.init?.({ api, toast });
  window.SessionholicGoals?.init?.({ api, sessions: allSessions, openSession: select,
    startWork: openNewSession, manageSession,
    hideSession: () => setDetailShown(false), getSheet: sheet,
    onChanged: render,
    onSearch: (query) => { state.search = query.trim(); $("search").value = query; render(); } });
  initMobileBack();
  document.addEventListener("pointerdown", closeChatToolsOutside);
  // Where a sheet a press opens belongs (paneSheet); buttons a mouse clicks take no focus in Safari.
  document.addEventListener("pointerdown", (event) => { state.pressOrigin = { target: event.target, at: Date.now() }; }, true);
  document.addEventListener("keydown", documentKeydown);
  window.addEventListener("popstate", (event) => {
    if (handleMobileHistoryBack(event)) return;
    // A committed edge swipe already slid the screens: the change shows at once and ends it.
    // Any other swipe on screen gives way to the history change.
    const swipe = state.edge;
    const swiped = swipe?.phase === "commit";
    if (swipe && !swiped) endEdgePeek();
    noteHistoryMove(event.state);
    try {
      showHistoryEntry(event, swiped);
    } finally {
      if (swiped && state.edge === swipe) endEdgePeek();
      state.historyCursor = window.history.state;
    }
  });
  $("settings").addEventListener("click", openSettings);
  $("terminal-compose")?.addEventListener("click", useSessionComposer);
  document.addEventListener("focusin", (event) => {
    if (state.terminalVisible && (event.target?.closest?.("#terminal-screen") || event.target?.id === "chat-input" && sessionComposerTerminal()))
      activateTerminalSizing();
  });
  $("terminal-viewport").addEventListener("pointerdown", activateTerminalSizing);
  window.addEventListener("blur", () => { state.terminalSizingId = null; });
  window.addEventListener("focus", () => {
    resumeTerminalReader();
    if (document.activeElement?.id === "chat-input" && sessionComposerTerminal() ||
        document.activeElement?.closest?.("#terminal-screen")) activateTerminalSizing();
  });
  $("settings-close").addEventListener("click", closeSettings);
  $("hard-reload")?.addEventListener("click", hardReload);
  $("quick-reload")?.addEventListener("click", hardReload);
  $("board-status-panel")?.addEventListener("click", (event) => {
    if (event.target?.closest?.("button")) $("board-status").open = false;
  });
  $("board-status")?.addEventListener("toggle", positionBoardStatusPanel);
  $("update-banner")?.addEventListener("click", updateBannerPressed);
  $("quick-replies-save")?.addEventListener("click", saveSharedQuickReplies);
  $("quick-replies-reload")?.addEventListener("click", () => loadQuickReplyPreferences({ replaceEditor: true }));
  $("quick-replies-close")?.addEventListener("click", () => {
    rememberQuickReplyEdits(); rememberSavedPromptEdits(); $("settings-dialog").close(); $("settings")?.focus?.({ preventScroll: true });
  });
  $("shortcuts-close")?.addEventListener("click", closeShortcuts);
  $("shortcuts-dialog")?.addEventListener("cancel", (event) => { event.preventDefault(); closeShortcuts(); });
  $("keyboard-hint")?.addEventListener("click", (event) => openShortcuts(event.currentTarget));
  renderKeyboardHint();
  $("saved-prompts-save")?.addEventListener("click", saveSharedPrompts);
  $("saved-prompts-reload")?.addEventListener("click", () => loadSavedPrompts({ replaceEditor: true }));
  $("draft-recovery")?.addEventListener("change", (event) => {
    prefs.set("draftRecovery", event.target.checked);
    if (!event.target.checked) clearSavedDrafts(); else persistAllDrafts();
  });
  $("settings-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    closeSettings();
  });
  for (const value of THEMES)
    $(`theme-${value}`).addEventListener("change", (event) => {
      if (event?.target?.checked !== false) setTheme(value);
    });
  for (const value of TEXT_SIZES)
    $(`text-size-${value}`).addEventListener("change", (event) => {
      if (event?.target?.checked !== false) setTextSize(value);
    });
  $("settings-lock").addEventListener("click", () => {
    closeSettings();
    lock();
  });
  applyTheme();
  applyTextSize();
  // List chips and their sheets.
  $("usage").addEventListener("click", openUsage);
  // A top chip reached by the keyboard scrolls into the header's view (a phone scrolls it).
  for (const id of ["usage", "hardware"])
    $(id).addEventListener("focus", (event) => event.currentTarget.scrollIntoView?.({ block: "nearest", inline: "nearest" }));
  $("usage-close").addEventListener("click", () => closeSheet("usage-dialog", "usage"));
  $("hardware").addEventListener("click", openHardware);
  $("hardware-close").addEventListener("click", () => closeSheet("hardware-dialog", "hardware"));
  $("filter-open").addEventListener("click", () => sheet("filter-dialog").open());
  $("filter-close").addEventListener("click", () => closeSheet("filter-dialog", "filter-open"));
  $("filter-reset").addEventListener("click", resetFilters);
  $("questions-close").addEventListener("click", closeQuestions);
  $("questions-more").addEventListener("click", () => {
    const s = selectedSession();
    if (s) loadQuestions(s, { more: true });
  });
  for (const category of [...Object.keys(SESSION_CATEGORIES), OPENER_CATEGORY])
    $(`session-category-${category}`)?.addEventListener("click", () => setSessionCategory(category));
  $("session-categories").addEventListener("keydown", sessionCategoryKeydown);
  $("session-category-search-action").addEventListener("click", (event) => setSessionCategory(event.currentTarget.dataset.category));
  $("running-terminals").addEventListener("click", () => {
    // The sheet opens on its list; 터미널 정리 is a step from there.
    if (!state.terminalTidy?.busy) state.terminalTidy = null;
    renderTerminals();
    sheet("terminals-dialog").open();
  });
  $("terminals-close").addEventListener("click", () => closeSheet("terminals-dialog", "running-terminals"));
  $("running-tidy").addEventListener("click", startTerminalTidy);
  $("new-session").addEventListener("click", () => openNewSession());
  $("new-session-close").addEventListener("click", () => closeNewSession());
  $("action-close").addEventListener("click", () => closeActionSheet());
  for (const [id, close] of [["usage-dialog", () => closeSheet("usage-dialog", "usage")],
    ["hardware-dialog", () => closeSheet("hardware-dialog", "hardware")],
    ["filter-dialog", () => closeSheet("filter-dialog", "filter-open")],
    ["terminals-dialog", () => closeSheet("terminals-dialog", "running-terminals")],
    ["new-session-dialog", () => closeNewSession()],
    ["action-sheet", () => closeActionSheet()]])
    $(id).addEventListener("cancel", (event) => {
      event.preventDefault();
      close();
    });
  $("nav-title").addEventListener("click", scrollListToTop);
  $("connection-notice").addEventListener("click", () => {
    // Floating on phones; a tap acknowledges it.
    if (phoneLayout()) notice();
  });
  bindCardGestures($("groups"));
  try {
    for (const key of ["selected", "filters", "showOld"])
      localStorage.removeItem(INSTANCE.storagePrefix + key);
  } catch {
    /* remove legacy session metadata where available */
  }
  $("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (networkOffline()) { showOfflineStart(); return; }
    if (state.loginBusy) return;
    let authEpoch = beginAuthEpoch();
    state.loginBusy = true;
    $("login-submit").disabled = true;
    $("login-error").textContent = "";
    try {
      const response = await fetch("/login", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: $("login-token").value.trim() }),
        cache: "no-store",
      });
      assertAuthEpoch(authEpoch);
      if (!response.ok)
        throw new Error(
          response.status === 403
            ? "접속 토큰이 맞지 않습니다."
            : "접속할 수 없습니다. 서버 연결을 확인해 주세요.",
        );
      authEpoch = beginAuthEpoch();
      state.loginBusy = false;
      $("login-token").value = "";
      await poll(true);
      if (authEpoch === state.authEpoch && state.authenticated) refreshTerminals(authEpoch);
    } catch (err) {
      if (authEpoch === state.authEpoch && !err.staleAuth) $("login-error").textContent = err.message;
    } finally {
      if (authEpoch === state.authEpoch) {
        state.loginBusy = false;
        $("login-submit").disabled = false;
      }
    }
  });
  let searchPending = false;
  $("search").addEventListener("input", (event) => {
    if (state.historySearch.mode) {
      cancelHistorySearch(); state.historySearch.query = event.target.value.trim();
      state.historySearch.cursor = null; state.historySearch.hits.clear(); state.historySearch.errors.clear();
      state.historySearch.status = "검색어를 입력하고 본문 검색을 눌러 주세요."; renderHistorySearch(); return;
    }
    state.search = event.target.value.trim();
    if (searchPending) return;
    searchPending = true;
    window.requestAnimationFrame(() => {
      searchPending = false;
      if (!state.authenticated || !state.snapshot || state.historySearch.mode) return;
      window.SessionholicGoals?.setQuery?.(state.search);
      renderSessionList(allSessions(), state.snapshot.serverTime || Date.now() / 1000);
    });
  });
  $("search-body")?.addEventListener("click", () => {
    cancelHistorySearch(); state.historySearch.mode = !state.historySearch.mode;
    if (state.historySearch.mode) state.historySearch.query = $("search").value.trim();
    else $("search").value = state.search;
    renderHistorySearch();
  });
  $("search")?.addEventListener("keydown", (event) => {
    if (state.historySearch.mode && event.key === "Enter" && !event.isComposing && event.keyCode !== 229 && !event.repeat) {
      event.preventDefault(); startHistorySearch({ more: !!state.historySearch.cursor });
    }
  });
  $("body-search-start")?.addEventListener("click", () => startHistorySearch({ more: !!state.historySearch.cursor }));
  $("body-search-stop")?.addEventListener("click", () => { cancelHistorySearch(); renderHistorySearch(); });
  $("retained-next").addEventListener("click", nextRetainedPage);
  $("retained-previous").addEventListener("click", previousRetainedPage);
  $("show-old").addEventListener("change", (event) => {
    state.showOld = event.target.checked;
    render();
  });
  $("show-removed").addEventListener("change", (event) => {
    state.showRemoved = event.target.checked;
    render();
  });
  $("home").addEventListener("click", () => {
    rememberConversationView();
    if (window.SessionholicGoals) window.SessionholicGoals.openTab("sessions", { clearSelection: true });
    else backToList();
  });
  $("refresh").addEventListener("click", manualRefresh);
  $("running-refresh").addEventListener("click", () => refreshTerminals());
  $("logout").addEventListener("click", lock);
  $("plan-close").addEventListener("click", closePlan);
  $("plan-cancel").addEventListener("click", closePlan);
  $("plan-launch").addEventListener("click", launchPlan);
  $("plan-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    closePlan();
  });
  $("terminal-back").addEventListener("click", backFromTerminal);
  $("terminal-dock").addEventListener("click", toggleDock);
  // iPad can scroll/shrink both panes between press and click when focus leaves an input.
  // Keep the hit target in place until its click decides where the focus should go.
  for (const id of ["terminal-back", "terminal-dock", "terminal-close"])
    for (const type of ["pointerdown", "mousedown"]) $(id).addEventListener(type, (event) => {
      if (touchDevice() && editingText()) event.preventDefault();
    });
  for (const [id, side] of [["app", "board"], ["terminal-screen", "terminal"]])
    for (const type of ["pointerdown", "focusin"]) $(id).addEventListener(type, () => {
      noteDockSide(side);
      // The keyboard may stay up while the focus crosses sides: the terminal's height follows.
      if (type === "focusin" && renderKeyboardRoom()) fitTerminal();
    });
  $("terminal-close").addEventListener("click", () => {
    if (state.terminal) closeTerminal(state.terminal.id, { trigger: $("terminal-close") });
  });
  $("close-terminal-confirm").addEventListener("click", confirmTerminalClose);
  $("close-terminal-cancel").addEventListener("click", cancelTerminalClose);
  $("close-terminal-close").addEventListener("click", cancelTerminalClose);
  $("close-terminal-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    cancelTerminalClose();
  });
  $("return-terminal").addEventListener("click", () => {
    if (state.terminal) openTerminal(state.terminal);
  });
  $("terminal-reopen").addEventListener("click", reopenEndedTerminal);
  $("terminal-reconnect").addEventListener("click", () => {
    state.lastSize = "";
    startTerminalReader({ manual: true });
  });
  $("terminal-bottom").addEventListener("click", terminalScrollEnd);
  $("terminal-live").addEventListener("click", terminalScrollEnd);
  bindPullToRefresh($("app"));
  $("task-list-pane").addEventListener("scroll", (event) => listScroll(event.currentTarget || $("task-list-pane")), { passive: true });
  bindTerminalTouchScroll($("terminal-viewport"));
  bindEdgeSwipe(document);
  $("terminal-copy").addEventListener("click", async () => {
    const text = state.term?.getSelection();
    if (!text) {
      toast("터미널에서 복사할 텍스트를 먼저 선택해 주세요.");
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      toast("선택한 텍스트를 복사했습니다.");
    } catch {
      toast("클립보드에 접근할 수 없습니다.");
    }
  });
  for (const node of $("terminal-keys").querySelectorAll("button[data-key]")) {
    node.addEventListener("pointerdown", (event) => event.preventDefault());
    node.addEventListener("click", () => pressTerminalKey(node.dataset.key));
  }
  for (const node of $("terminal-keys").querySelectorAll("button[data-mod]")) {
    node.addEventListener("pointerdown", (event) => event.preventDefault());
    node.addEventListener("click", () => toggleTerminalMod(node.dataset.mod));
  }
  $("draft-paste").addEventListener("pointerdown", prepareDraftPaste);
  $("draft-paste").addEventListener("click", () => pasteDraft(true));
  $("draft-type").addEventListener("pointerdown", prepareDraftPaste);
  $("draft-type").addEventListener("click", () => pasteDraft(false));
  for (const type of ["pointerdown", "mousedown"])
    $("draft-mic").addEventListener(type, (event) => {
      if (document.activeElement === $("terminal-draft")) event.preventDefault();
    });
  $("nano-delete-all")?.addEventListener("click", deleteNanoRecordings);
  $("draft-mic").addEventListener("click", toggleDraftDictation);
  renderDictation();
  // xterm and the draft can consume navigation keys before document keydown bubbles.
  $("terminal-screen").addEventListener("keydown", noteHardwareKey, true);
  bindDraftInput($("terminal-draft"));
  // Capture before xterm can turn a mixed file/text paste into immediate PTY input.
  $("terminal-viewport").addEventListener("paste", pasteTerminalFiles, { capture: true });
  $("draft-attach").addEventListener("click", () => $("terminal-files").click());
  $("terminal-files").addEventListener("change", () => {
    uploadTerminalFiles([...( $("terminal-files").files || [])]); $("terminal-files").value = "";
  });
  $("terminal-attachment-retry").addEventListener("click", () => uploadTerminalFiles());
  $("terminal-attachment-cancel").addEventListener("click", () => {
    const entry = terminalAttachmentEntry();
    if (!entry || entry.sending) return;
    cancelUploads(entry);
  });
  for (const [id, delta] of [
    ["terminal-font-down", -1],
    ["terminal-font-up", 1],
  ])
    $(id).addEventListener("click", () => setTerminalFontSize(state.fontSize + delta));
  document.addEventListener("visibilitychange", () => {
    clearTimeout(state.pollTimer);
    stopChatPolling();
    if (!document.hidden && state.authenticated && state.runtimeObservations.size) {
      runtimeMetadataChanged({ refreshMessages: true }); scheduleRuntimeExpiry();
    }
    // The working time stops counting while the page is hidden and catches up when shown.
    if (document.hidden) stopWorkingClock();
    else tickWorking();
    // A hidden page does not keep the microphone open, listening or parked.
    if (document.hidden) {
      stopDictation({ abort: true });
      dropParkedDictation("hidden");
    }
    if (document.hidden) {
      releaseHiddenIpadEditor();
      flushChatDraft();
      state.pageHidden = true;
      // Live updates stop with the page; a visible page reconnects after its read.
      closeEvents();
      if (state.terminalVisible) {
        saveDraft();
        stopTerminalReader();
        state.inputEpoch++;
        terminalStatus("화면으로 돌아오면 다시 연결합니다.");
      }
    } else {
      settleViewport();
      pageShown();
    }
  });
  // A page restored from the back-forward cache may fire no visibilitychange.
  window.addEventListener("pagehide", () => { releaseHiddenIpadEditor(); persistAllDrafts(); state.pageHidden = true; });
  window.addEventListener("pageshow", (event) => {
    settleViewport();
    if (event.persisted && !document.hidden) pageShown();
  });
  window.addEventListener("focus", settleViewport);
  window.addEventListener("offline", () => {
    state.offline = true;
    // A new word from the browser: the board is asked afresh before it is believed.
    state.boardReachable = false;
    scheduleReachabilityCheck(REACHABILITY_FIRST_MS);
    closeEvents();
    showOfflineStart();
    stopChatPolling();
    const selected = selectedSession();
    if (selected) updateChatComposer(chatEntry(selected));
    if (state.terminalVisible) {
      stopTerminalReader();
      state.inputEpoch++;
      terminalStatus("네트워크 연결이 끊겼습니다.", false, { manualReconnect: false });
      terminalError(
        "입력은 전송되지 않습니다. 연결이 돌아오면 자동으로 다시 연결합니다. 초안은 유지됩니다.",
      );
    } else {
      clearTimeout(state.pollTimer);
    }
    renderConnectivity();
  });
  window.addEventListener("online", recoverConnection);
  $("terminal-direct-input").checked = directTerminalInput();
  $("terminal-show-keys")?.addEventListener("change", (event) => {
    document.body.classList.toggle("hide-terminal-keys", !event.target.checked);
    fitTerminal();
  });
  $("terminal-direct-input").addEventListener("change", (event) => {
    state.directTerminalInput = event.target.checked;
    prefs.set("directTerminalInput", state.directTerminalInput);
    configureTerminalKeyboard();
  });
  $("terminal-accessibility").checked = state.screenReaderMode;
  $("terminal-accessibility").addEventListener("change", (event) => {
    state.screenReaderMode = event.target.checked;
    prefs.set("screenReaderMode", state.screenReaderMode);
    if (state.term) state.term.options.screenReaderMode = state.screenReaderMode;
  });
  window.addEventListener("storage", followStoredSettings);
  const android = androidDevice();
  let viewportFramePending = false;
  // Android sends window and visual viewport events for the same change.
  // Read them together before resizing the composer and terminal.
  const batchViewport = android || document.documentElement.hasAttribute?.("data-ipad");
  const onViewportResize = batchViewport ? () => {
    if (viewportFramePending) return;
    viewportFramePending = true;
    window.requestAnimationFrame(() => {
      viewportFramePending = false;
      updateViewport();
    });
  } : updateViewport;
  window.addEventListener("resize", () => nativeBoardViewport() ? updateViewport() : onViewportResize());
  window.addEventListener("beforeunload", warnDraftUnload);
  // Dialog sheets: drag handle, detents and outside taps (BottomSheet).
  for (const id of Object.keys(SHEETS)) sheet(id);
  window.visualViewport?.addEventListener("resize", () => {
    if (!nativeBoardViewport()) onViewportResize();
  });
  // The visible area can pan without a resize, including during keyboard animation.
  window.visualViewport?.addEventListener("scroll", batchViewport && !nativeBoardViewport() ? () => {
    if (!nativeBoardViewport()) onViewportResize();
  } : () => {
    renderAppShift();
    renderIpadInputRoom(ipadInputPane());
  });
  if (document.documentElement.hasAttribute?.("data-ipad")) {
    for (const event of ["focusin", "focusout"])
      document.addEventListener(event, () => window.requestAnimationFrame(updateViewport));
    document.addEventListener("input", noteTypingForTrace, true);
    document.addEventListener("keydown", noteTypingForTrace, true);
    if (!window.SessionholicWorkspace?.embedded) window.sessionholicTypingTick = typingTraceTick;
  }
  updateViewport();
  if ("serviceWorker" in navigator && !window.SessionholicWorkspace?.embedded) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
    navigator.serviceWorker.addEventListener?.("message", (event) => {
      if (event.data?.type === "open-session") requestWoniOpen(event.data.url) || requestSessionOpen(event.data.url);
    });
  }
  // Opened from a notification: remember the session, then drop it from the address.
  if (globalThis.location?.search && (requestWoniOpen(globalThis.location.href) || requestSessionOpen(globalThis.location.href)) && !window.SessionholicWorkspace?.detached)
    window.history.replaceState(window.history.state, "", "/");
  if (!window.SessionholicWorkspace?.embedded)
    window.launchQueue?.setConsumer((params) => handleAppLaunch(params).catch(() => {}));
  if (networkOffline()) {
    showOfflineStart();
    scheduleReachabilityCheck(REACHABILITY_FIRST_MS);
  } else {
    const authEpoch = state.authEpoch;
    poll(true).then(() => {
      if (authEpoch === state.authEpoch && state.authenticated) refreshTerminals(authEpoch);
    });
  }
});
