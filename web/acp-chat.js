// ACP 채팅 창(2026-12-18): 새 세션을 ACP 어댑터(claude-agent-acp·codex-acp)가 주인인 채팅으로 열고,
// 글자 단위 답·생각·도구 진행·계획·질문/승인 카드(web/agent-blocks.js)·중지·권한 모드/모델/에포트·터미널 넘겨받기를
// 화면 문구가 아닌 데이터(/api/acp-chat/*)로 다룬다. 기존 채팅·터미널 세션은 건드리지 않는다.
//
// app.js와 만나는 곳(app.js는 일반 스크립트라 최상위 함수·const가 전역이다):
//   refreshDetail(s)  → SessionholicAcpChat.detail(s): ACP가 쓰는 세션이면 #detail에 이 창을 그리고 true.
//                       터미널로 넘긴 세션은 false(기존 대화·터미널 화면)를 돌려주고 그 화면에 '채팅으로 돌아오기' 줄만 붙인다.
//   loadChatState·syncEvents → SessionholicAcpChat.owns(s): 이 창이 맡은 세션은 기존 대화 읽기·/api/events 대화 추적을 하지 않는다.
//   openNewSession()  → SessionholicAcpChat.newSession(dialog): 새 세션 대화상자에 'ACP 채팅' 구역을 붙인다.
//
// 실시간: 창이 보이는 동안만 EventSource /api/acp-chat/events?session&since 한 줄. patch는 rev 순서대로 적용하고,
// rev가 건너뛰거나 reset이 오거나 끊기면 /state를 다시 읽고 그 rev부터 다시 잇는다.
(() => {
  "use strict";
  const g = globalThis;
  const $ = (id) => document.getElementById(id);
  const BASE = "/api/acp-chat";
  const POSTS = ["create", "prompt", "cancel", "action", "config", "handoff", "return", "open", "close"].map((name) => `${BASE}/${name}`);
  const MAX_TEXT_BYTES = 32 * 1024;
  const MAX_ITEMS = 500;  // 데몬은 최근 400개를 갖는다. 화면도 그보다 조금 넉넉히만 둔다.
  const KNOWN_MS = 30000;  // 넘겨받기·돌아오기 직후 목록이 따라올 때까지 이 창이 아는 상태를 믿는 시간

  // 같은 requestId로 다시 보내도 한 번만 처리되는 경로라 보안 연결 만료(csrf_expired) 뒤 api()가 한 번 더 보내게 한다.
  // 어댑터를 띄우는 경로는 기본 45초보다 오래 기다린다. 만들기·넘겨받기는 시간이 지나도 이미 시작됐을 수 있다고 말한다.
  if (typeof CSRF_RETRY !== "undefined") for (const path of POSTS) CSRF_RETRY.add(path);
  if (typeof API_PATH_TIMEOUT_MS !== "undefined") {
    for (const name of ["create", "open", "handoff", "return"]) API_PATH_TIMEOUT_MS[`${BASE}/${name}`] = 120000;
    API_PATH_TIMEOUT_MS[`${BASE}/prompt`] = 60000;
  }
  if (typeof API_STARTED_PATHS !== "undefined") for (const name of ["create", "handoff", "prompt"]) API_STARTED_PATHS.add(`${BASE}/${name}`);

  // ── 세션 상태 → 화면(설계 4절 표). 이 표 하나가 배지·보내기·중지·설정·넘겨받기·닫기를 정한다. ──
  const STATES = {
    starting:  { label: "시작 중", tone: "amber", note: "에이전트를 띄우고 있어요…", send: false, stop: false, config: false, handoff: false, close: false },
    idle:      { label: "대기", tone: "gray", note: "", send: true, stop: false, config: true, handoff: true, close: true },
    running:   { label: "작업 중", tone: "amber", note: "", send: false, stop: true, config: true, handoff: true, close: true },
    stopped:   { label: "쉬는 중", tone: "gray", note: "쉬고 있어요. 보내면 이어 붙여서 계속해요.", send: true, stop: false, config: false, handoff: true, close: true },
    releasing: { label: "터미널로 넘기는 중", tone: "amber", note: "터미널로 넘기고 있어요…", send: false, stop: false, config: false, handoff: false, close: false },
    closing:   { label: "닫는 중", tone: "amber", note: "채팅을 닫고 있어요…", send: false, stop: false, config: false, handoff: false, close: false },
    terminal:  { label: "터미널에서 이어 쓰는 중", tone: "gray", note: "", send: false, stop: false, config: false, handoff: false, close: false },
    closed:    { label: "닫힘", tone: "gray", note: "닫은 채팅이에요. 이 창에서는 더 이어 쓸 수 없어요.", send: false, stop: false, config: false, handoff: false, close: false },
  };
  function screenOf(session) {
    const row = STATES[session?.state] || { label: "확인 중", tone: "gray", note: "", send: false, stop: false, config: false, handoff: false, close: false };
    // Codex 질문은 턴 밖에서도 열려 있을 수 있다(설계 11절): 열린 요청이 있으면 상태와 관계없이 답이 먼저다.
    return Number(session?.pending) > 0 && ["running", "idle", "starting"].includes(session?.state) ? { ...row, label: "내 입력 대기", tone: "red" } : row;
  }
  const AGENTS = { claude: "Claude Code", codex: "Codex" };
  // 새 세션의 권한 모드(설계 11절 실측). 서버 options가 modes를 주면 그것을 쓴다.
  const MODES = {
    // acp_chat.MODES의 label과 같은 이름(새 세션 대화상자와 채팅 창이 같은 말을 쓰게).
    claude: [["default", "매번 확인"], ["acceptEdits", "편집은 자동 허용"], ["plan", "계획만"], ["auto", "자동 판단"], ["bypassPermissions", "모두 허용"]],
    codex: [["read-only", "읽기 전용"], ["workspace-write", "작업 폴더 쓰기"], ["agent", "에이전트"], ["agent-full-access", "전체 접근"]],
  };
  const TOOL_STATUS = { pending: "대기", in_progress: "진행 중", completed: "완료", failed: "실패" };
  const PLAN_STATUS = { pending: "대기", in_progress: "진행 중", completed: "완료" };

  // ── 대화 기록 모델(순수): /state가 준 items·rev에 patch를 차례로 적용한다 ──
  function emptyModel() { return { session: null, rev: 0, order: [], items: new Map() }; }
  function loadModel(model, data) {
    model.session = data && typeof data.session === "object" ? data.session : null;
    model.rev = Number.isInteger(data?.rev) ? data.rev : 0;
    model.order = []; model.items = new Map();
    for (const item of Array.isArray(data?.items) ? data.items : []) {
      if (!item || typeof item.id !== "string") continue;
      if (!model.items.has(item.id)) model.order.push(item.id);
      model.items.set(item.id, item);
    }
    trim(model);
    return model;
  }
  function trim(model) {
    const dropped = model.order.length > MAX_ITEMS ? model.order.splice(0, model.order.length - MAX_ITEMS) : [];
    for (const id of dropped) model.items.delete(id);
    return dropped;
  }
  // 결과: {kind:"stale"} 이미 반영함 · {kind:"reload"} 순서가 어긋나 /state를 다시 읽어야 함 ·
  // {kind:"item", id, added, dropped} · {kind:"meta", before}
  function applyPatch(model, patch) {
    const rev = patch?.rev;
    if (!Number.isInteger(rev)) return { kind: "reload" };
    if (rev <= model.rev) return { kind: "stale" };
    if (rev !== model.rev + 1) return { kind: "reload" };
    let result;
    if (patch.op === "upsert" && patch.item && typeof patch.item.id === "string") {
      const added = !model.items.has(patch.item.id);
      if (added) model.order.push(patch.item.id);
      model.items.set(patch.item.id, patch.item);
      result = { kind: "item", id: patch.item.id, added, dropped: trim(model) };
    } else if (patch.op === "append" && typeof patch.id === "string" && typeof patch.text === "string") {
      const item = model.items.get(patch.id);
      if (!item) return { kind: "reload" };
      model.items.set(patch.id, { ...item, text: String(item.text || "") + patch.text });
      result = { kind: "item", id: patch.id, added: false, dropped: [] };
    } else if (patch.op === "meta" && patch.session && typeof patch.session === "object") {
      result = { kind: "meta", before: model.session };
      model.session = patch.session;
    } else return { kind: "reload" };
    model.rev = rev;
    return result;
  }

  // ── 작은 도우미 ──
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }
  function btn(text, className, onClick) {
    const node = el("button", className, text);
    node.type = "button";
    if (onClick) node.addEventListener("click", onClick);
    return node;
  }
  const str = (value) => (typeof value === "string" ? value : "");
  const app = () => (typeof state !== "undefined" ? state : null);
  const newId = () => (typeof requestId === "function" ? requestId() : g.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`);
  const touch = () => !!g.matchMedia?.("(pointer: coarse)")?.matches;
  const bytes = (text) => (typeof TextEncoder === "function" ? new TextEncoder().encode(text).length : text.length * 3);
  function post(path, body, timeout) {
    return api(path, { method: "POST", body, authEpoch: app()?.authEpoch, ...(timeout ? { timeout } : {}) });
  }
  // 서버가 받지 않았다고 확정한 실패(4xx)인지. 그 밖(끊김·시간 초과·5xx)은 이미 처리됐을 수 있어 같은 requestId로만 다시 보낸다.
  const refused = (err) => Number(err?.status) >= 400 && Number(err?.status) < 500 && ![408, 429].includes(Number(err?.status));
  const quiet = (err) => err?.unauthorized || err?.staleAuth;

  // 넘겨받기·돌아오기 직후 이 창이 아는 상태. 목록(스냅샷)이 같은 상태를 말하면 지운다.
  const known = new Map();
  function remember(key, session) {
    if (typeof key === "string" && session?.state) known.set(key, { state: session.state, at: Date.now() });
  }
  function stateOf(s) {
    const key = s?.acp?.key, listed = s?.acp?.state, mine = known.get(key);
    if (!mine) return listed;
    if (mine.state === listed || Date.now() - mine.at > KNOWN_MS) { known.delete(key); return listed; }
    return mine.state;
  }
  const acpKey = (s) => (s && s.acp && typeof s.acp.key === "string" && s.acp.key ? s.acp.key : "");
  // 이 창이 맡는 세션: ACP가 쓰고 있고 터미널로 넘기지 않은 것.
  const owns = (s) => !!acpKey(s) && stateOf(s) !== "terminal";
  // 기존 대화 읽기(/api/chat/state·/api/events)를 하지 않을 세션: 이 창이 맡았거나, 원본 기록 행 없이
  // ACP 데몬이 만든 행(kind "acp")이라 읽을 원본이 아직 없는 것. 원본 행에 acp 표시만 붙은 경우는 기존대로 읽는다.
  const skipsChat = (s) => owns(s) || (!!acpKey(s) && s.kind === "acp");

  // ── 창 하나(지금 #detail에 그려진 ACP 세션) ──
  const drafts = new Map();  // ACP 세션별 입력 초안(같은 탭 메모리)
  let view = null;

  function mount(s, pane) {
    const key = acpKey(s);
    const v = { key, row: s, model: emptyModel(), authEpoch: app()?.authEpoch, dead: false, loaded: false,
      source: null, retry: 0, retryTimer: 0, loading: null, opening: null, sending: null, busy: "",
      actions: new Map(), nodes: new Map(), boxes: new Map(), frames: new Set(), frame: 0,
      notice: "", error: "", composing: false, compositionEndedAt: 0, handoffId: null };
    const root = el("section", "acp-chat");
    root.dataset.acpKey = key;
    const head = el("div", "detail-head acp-chat-head");
    const back = btn("←", "back", () => { if (typeof backToList === "function") backToList(); });
    back.setAttribute("aria-label", "대화에서 돌아가기");
    const titles = el("div", "detail-titles");
    v.title = el("h1", "detail-title acp-chat-title");
    v.meta = el("div", "detail-meta acp-chat-meta");
    titles.append(v.title, v.meta);
    head.append(back, titles);
    // 권한 모드·모델·에포트와 터미널로 넘겨받기. 하나의 줄에서 좁으면 접어 올린다.
    v.tools = el("div", "acp-chat-tools");
    v.selects = { mode: selectField("권한 모드"), model: selectField("모델"), effort: selectField("에포트") };
    for (const [kind, field] of Object.entries(v.selects)) {
      field.input.addEventListener("change", () => configure(v, kind, field));
      v.tools.append(field.node);
    }
    v.handoff = btn("터미널로 넘겨받기", "secondary acp-chat-handoff", () => handoff(v));
    v.close = btn("채팅 닫기", "secondary acp-chat-close", () => closeChat(v));
    v.ends = el("div", "acp-chat-ends");
    v.ends.append(v.handoff, v.close);
    v.tools.append(v.ends);
    v.banner = el("p", "acp-chat-banner"); v.banner.hidden = true;
    v.list = el("div", "messages acp-chat-messages");
    v.list.tabIndex = 0;
    v.list.setAttribute("role", "log");
    v.list.setAttribute("aria-live", "off");  // 글자마다 읽지 않게: 알릴 것은 v.live가 따로 말한다
    v.list.setAttribute("aria-label", "ACP 채팅 대화");
    v.list.addEventListener("scroll", () => { v.pinned = atEnd(v.list); }, { passive: true });
    v.pinned = true;
    v.empty = el("p", "acp-chat-empty", "대화를 불러오고 있어요…");
    v.list.append(v.empty);
    v.live = el("p", "sr-only"); v.live.setAttribute("role", "status"); v.live.setAttribute("aria-live", "polite");
    v.form = el("form", "acp-chat-form");
    const composer = el("div", "agent-composer acp-chat-composer");
    const label = el("label", "sr-only", "ACP 채팅 메시지"); label.htmlFor = "acp-chat-input";
    v.input = el("textarea", "acp-chat-input"); v.input.id = "acp-chat-input"; v.input.rows = 2;
    v.input.placeholder = "메시지를 입력하세요";
    for (const [name, value] of [["spellcheck", "false"], ["autocomplete", "off"], ["autocorrect", "off"], ["autocapitalize", "off"], ["aria-describedby", "acp-chat-hint"]])
      v.input.setAttribute(name, value);
    v.input.value = drafts.get(key) || "";
    const actions = el("div", "agent-actions");
    v.hint = el("span", "agent-hint acp-chat-hint", touch() ? "보내기 버튼으로 보내요" : "Enter 보내기 · Shift+Enter 줄바꿈");
    v.hint.id = "acp-chat-hint";
    v.stop = btn("중지", "secondary acp-chat-stop", () => cancel(v));
    v.send = el("button", "primary acp-chat-send", "보내기"); v.send.type = "submit";
    v.send.setAttribute("aria-keyshortcuts", "Enter Meta+Enter Control+Enter");
    actions.append(v.hint, v.stop, v.send);
    composer.append(label, v.input, actions);
    v.status = el("p", "acp-chat-status"); v.status.setAttribute("role", "status");
    v.form.append(v.status, composer);
    bindInput(v);
    root.append(head, v.tools, v.banner, v.list, v.live, v.form);
    v.root = root;
    pane.replaceChildren(root);
    pane.dataset.key = `acp:${key}`;
    for (const name of ["is-reading", "is-typing", "is-terminal-mode"]) pane.classList?.remove?.(name);
    updateRow(v, s);
    paintChrome(v);
    return v;
  }
  function selectField(name) {
    const node = el("label", "acp-chat-field");
    const input = el("select", "acp-chat-select");
    node.append(el("span", "acp-chat-field-label", name), input);
    node.hidden = true;
    return { node, input, name };
  }
  function atEnd(list) { return list.scrollHeight - list.scrollTop - list.clientHeight < 48; }
  function toEnd(v) { if (v.pinned) v.list.scrollTop = v.list.scrollHeight; }
  // 열린 질문·승인 카드가 화면보다 길면 끝이 아니라 카드 첫머리를 보여 준다(첫 질문을 놓치지 않게).
  function reveal(v, node) {
    if (!node || !v.pinned || typeof node.getBoundingClientRect !== "function") return;
    const box = v.list.getBoundingClientRect(), top = node.getBoundingClientRect().top;
    if (top >= box.top) return;
    v.list.scrollTop += top - box.top - 8;
    v.pinned = atEnd(v.list);
  }

  function teardown(v) {
    if (!v || v.dead) return;
    v.dead = true;
    drafts.set(v.key, v.input.value);
    closeStream(v);
    clearTimeout(v.retryTimer); v.retryTimer = 0;
    if (v.frame && typeof cancelAnimationFrame === "function") cancelAnimationFrame(v.frame);
    if (view === v) view = null;
  }
  const alive = (v) => !v.dead && view === v && v.authEpoch === app()?.authEpoch;

  // 창이 실제로 보이는 동안만 스트림을 연다(기존 대화와 같은 기준: chatVisible).
  function wanted(v) {
    const st = app();
    return alive(v) && v.root.isConnected && !!st?.authenticated && !document.hidden &&
      (typeof chatVisible !== "function" || chatVisible());
  }
  function sync(v) {
    if (!v) return;
    if (!v.dead && v.authEpoch !== app()?.authEpoch) { teardown(v); return; }
    if (!wanted(v)) { closeStream(v); return; }
    if (v.source || v.retryTimer || v.loading) return;
    if (!v.loaded) { reload(v).then(() => sync(v), () => {}); return; }
    connect(v);
  }
  function closeStream(v) {
    if (!v.source) return;
    try { v.source.close(); } catch { /* already closed */ }
    v.source = null;
  }
  function connect(v) {
    const Source = g.EventSource;
    if (typeof Source !== "function") return;
    const query = new URLSearchParams({ session: v.key, since: String(v.model.rev) });
    let source;
    try { source = new Source(`${BASE}/events?${query}`); } catch { retryLater(v); return; }
    v.source = source;
    const current = () => v.source === source && alive(v);
    source.addEventListener("open", () => { if (current()) v.retry = 0; });
    source.addEventListener("patch", (event) => {
      if (!current()) return;
      let data;
      try { data = JSON.parse(event.data || "null"); } catch { data = null; }
      for (const patch of Array.isArray(data) ? data : [data]) {
        const result = applyPatch(v.model, patch);
        if (result.kind === "reload") { reload(v); return; }
        if (result.kind !== "stale") v.retry = 0;
        painted(v, result);
      }
    });
    source.addEventListener("reset", () => { if (current()) reload(v); });
    // 브라우저의 자동 재연결은 옛 since로 다시 붙는다: 닫고, /state를 다시 읽고, 그 rev부터 새로 연다.
    source.addEventListener("error", () => {
      if (!current()) return;
      closeStream(v);
      retryLater(v);
    });
  }
  function retryLater(v) {
    clearTimeout(v.retryTimer);
    const delay = Math.min(30000, 1000 * 2 ** Math.min(v.retry, 5));
    v.retry += 1;
    v.retryTimer = setTimeout(() => {
      v.retryTimer = 0;
      if (!alive(v)) return;
      reload(v).then(() => sync(v), () => sync(v));
    }, delay);
  }

  async function reload(v) {
    if (v.loading) return v.loading;
    const run = (async () => {
      try {
        const data = await api(`${BASE}/state?${new URLSearchParams({ session: v.key })}`, { authEpoch: v.authEpoch });
        if (!alive(v)) return;
        loadModel(v.model, data);
        v.loaded = true; v.error = "";
        if (v.model.session?.state === "terminal") { remember(v.key, v.model.session); leaveForTerminal(v); return; }
        paintAll(v);
        resume(v);
      } catch (err) {
        if (!alive(v) || quiet(err)) return;
        v.error = err?.message || "대화를 불러오지 못했어요.";
        paintChrome(v);
        throw err;
      }
    })();
    v.loading = run;
    try { await run; } finally { if (v.loading === run) v.loading = null; }
  }
  // 쉬는(stopped) 세션은 열 때 어댑터를 다시 붙인다(/state는 띄우지 않는다, 설계 12절 4).
  function resume(v) {
    if (v.model.session?.state !== "stopped" || v.opening) return;
    v.opening = (async () => {
      try {
        const result = await post(`${BASE}/open`, { session: v.key });
        if (!alive(v)) return;
        if (result?.session) { v.model.session = result.session; paintChrome(v); }
        await reload(v);
      } catch (err) {
        if (alive(v) && !quiet(err)) { v.error = err?.message || "세션을 다시 열지 못했어요."; paintChrome(v); }
      } finally { v.opening = null; }
    })();
  }

  // ── 그리기 ──
  function updateRow(v, s) {
    v.row = s;
    const session = v.model.session;
    const title = str(session?.title) || str(s?.title) || "제목 없는 ACP 채팅";
    if (v.title.textContent !== title) v.title.textContent = title;
  }
  function paintChrome(v) {
    const session = v.model.session || { state: v.row?.acp?.state, pending: v.row?.acp?.pending };
    const screen = screenOf(session);
    const agent = session.agent || v.row?.agent;
    const badge = el("span", `badge ${screen.tone}`, screen.label);
    const parts = [badge, el("span", null, `${AGENTS[agent] || agent || "에이전트"} · ACP 채팅`)];
    const cwd = str(session.cwd) || str(v.row?.cwd);
    if (cwd) { const node = el("span", "acp-chat-cwd", cwd); node.title = cwd; parts.push(node); }
    v.meta.replaceChildren(...parts);
    updateRow(v, v.row);
    // 안내 줄: 오류(빨강) > 상태 안내 > 없음
    const error = v.error || str(session.error);
    const note = error || v.notice || screen.note;
    v.banner.textContent = note;
    v.banner.hidden = !note;
    v.banner.dataset.tone = error ? "error" : "info";
    v.banner.setAttribute("role", error ? "alert" : "status");
    paintConfig(v, session, screen);
    v.handoff.hidden = !screen.handoff;
    v.handoff.disabled = !!v.busy;
    v.handoff.textContent = v.busy === "handoff" ? "넘기는 중…" : "터미널로 넘겨받기";
    v.close.hidden = !screen.close;
    v.close.disabled = !!v.busy;
    v.close.textContent = v.busy === "close" ? "닫는 중…" : "채팅 닫기";
    v.ends.hidden = v.handoff.hidden && v.close.hidden;
    v.stop.hidden = !screen.stop;
    v.stop.disabled = v.busy === "cancel";
    const text = v.input.value.trim();
    v.send.disabled = !screen.send || !!v.sending?.inFlight || !text;
    v.send.textContent = v.sending?.inFlight ? "보내는 중…" : v.sending ? "다시 보내기" : "보내기";
    v.status.textContent = v.sending && !v.sending.inFlight ? "보냈는지 확인하지 못했어요. 다시 보내면 같은 요청으로 한 번만 처리돼요."
      : text && !screen.send && v.model.session?.state === "running" ? "답을 쓰는 동안에는 보낼 수 없어요. 끝나면 보내거나 중지하세요." : "";
  }
  function paintConfig(v, session, screen) {
    const modes = session.modes && Array.isArray(session.modes.availableModes) ? session.modes : null;
    const named = new Map(MODES[session.agent || v.row?.agent] || []);
    fill(v.selects.mode, modes ? modes.availableModes.map((mode) => [str(mode?.id), named.get(str(mode?.id)) || str(mode?.name) || str(mode?.id)]) : [], str(modes?.currentModeId), screen.config);
    const options = Array.isArray(session.configOptions) ? session.configOptions : [];
    const find = (test) => options.find((option) => option && typeof option.id === "string" && test(option));
    const model = find((option) => option.category === "model" || option.id === "model");
    const effort = find((option) => option.category === "thought_level" || ["effort", "reasoning_effort"].includes(option.id));
    for (const [kind, option] of [["model", model], ["effort", effort]]) {
      v.selects[kind].configId = option?.id || null;
      fill(v.selects[kind], option ? choices(option) : [], str(option?.currentValue ?? option?.value), screen.config);
    }
  }
  // configOptions의 선택지: [{value,name}] 또는 묶음 [{name, options:[...]}]. 모양이 다르면 그 칸은 숨긴다.
  function choices(option) {
    const out = [];
    const walk = (items) => {
      for (const item of Array.isArray(items) ? items : []) {
        if (item && Array.isArray(item.options)) walk(item.options);
        else if (item && (typeof item.value === "string" || typeof item.id === "string"))
          out.push([str(item.value) || str(item.id), str(item.name) || str(item.label) || str(item.value) || str(item.id)]);
      }
    };
    walk(option.options);
    return out;
  }
  function fill(field, items, current, enabled) {
    field.node.hidden = items.length < 1;
    const signature = JSON.stringify(items);
    if (field.signature !== signature) {
      field.signature = signature;
      field.input.replaceChildren(...items.map(([value, name]) => { const option = el("option", null, name); option.value = value; return option; }));
    }
    if (document.activeElement !== field.input && !field.busy) field.input.value = current;
    field.current = current;
    field.input.disabled = !enabled || !!field.busy;
    field.input.setAttribute("aria-label", field.name);
  }

  function paintAll(v) {
    const nodes = [];
    for (const id of v.model.order) {
      const node = itemNode(v, v.model.items.get(id));
      if (node) nodes.push(node);
    }
    for (const [id, node] of v.nodes) if (!v.model.items.has(id)) { node.remove(); v.nodes.delete(id); v.boxes.delete(id); }
    const shown = [...v.list.children].filter((node) => node !== v.empty);
    if (shown.length !== nodes.length || shown.some((node, index) => node !== nodes[index])) v.list.append(...nodes);
    v.empty.textContent = nodes.length ? "" : "아직 대화가 없어요. 아래에 첫 메시지를 적어 보세요.";
    v.empty.hidden = !!nodes.length;
    if (!nodes.length) v.list.prepend(v.empty);
    paintChrome(v);
    toEnd(v);
    reveal(v, nodes.find((node) => node.acpType === "request" && node.dataset.status === "open"));
  }
  // patch 하나를 반영한 뒤 그 줄·머리만 다시 그린다.
  function painted(v, result) {
    if (result.kind === "meta") {
      const before = result.before, now = v.model.session;
      if (now?.state === "terminal") { remember(v.key, now); leaveForTerminal(v); return; }
      if (before?.state === "running" && now?.state === "idle") say(v, "답을 마쳤어요.");
      if (before?.state !== "stopped" && now?.state === "stopped" && now?.error) say(v, `에이전트가 멈췄어요. ${now.error}`);
      paintChrome(v);
      return;
    }
    if (result.kind !== "item") return;
    for (const id of result.dropped || []) { v.nodes.get(id)?.remove(); v.nodes.delete(id); v.boxes.delete(id); }
    const item = v.model.items.get(result.id);
    const node = itemNode(v, item);
    if (node && result.added) { v.empty.hidden = true; v.list.append(node); announceNew(v, item); }
    else if (node && !node.isConnected) v.list.append(node);
    if (item?.type === "request") announceRequest(v, item);
    paintChrome(v);
    toEnd(v);
    if (result.added && item?.type === "request" && item.status === "open") reveal(v, node);
  }
  function say(v, text) {
    v.live.textContent = "";
    setTimeout(() => { if (!v.dead) v.live.textContent = text; }, 30);
  }
  function announceNew(v, item) {
    if (item.type === "agent") say(v, "답을 쓰는 중이에요.");
    else if (item.type === "notice" && item.tone === "error") say(v, `오류: ${str(item.text)}`);
  }
  function announceRequest(v, item) {
    const was = v.announced?.get(item.id);
    (v.announced ||= new Map()).set(item.id, item.status);
    if (item.status !== "open" || was === "open") return;
    const first = Array.isArray(item.blocks) ? item.blocks[0] : null;
    const text = item.kind === "permission" ? `승인 요청: ${str(first?.title)}` : `질문이 왔어요: ${str(first?.question) || str(first?.title)}`;
    say(v, text);
  }

  function itemNode(v, item) {
    if (!item || typeof item.id !== "string") return null;
    let node = v.nodes.get(item.id);
    if (node && node.acpType !== item.type) { node.remove(); v.nodes.delete(item.id); v.boxes.delete(item.id); node = null; }
    if (!node) {
      node = createItem(v, item);
      if (!node) return null;
      node.acpType = item.type;
      node.dataset.item = item.id;
      v.nodes.set(item.id, node);
    }
    fillItem(v, node, item);
    return node;
  }
  function createItem(v, item) {
    switch (item.type) {
      case "user": { const node = el("div", "msg user acp-chat-msg"); node.bubble = el("div", "bubble"); node.append(node.bubble); return node; }
      case "agent": { const node = el("div", "msg assistant acp-chat-msg"); node.bubble = el("div", "bubble message-markdown"); node.append(node.bubble); return node; }
      case "thought": {
        const node = el("details", "acp-chat-thought");
        const summary = el("summary", "acp-chat-thought-summary", "생각");
        node.body = el("div", "acp-chat-thought-text");
        node.append(summary, node.body);
        return node;
      }
      case "tool": {
        const node = el("div", "acp-chat-tool");
        node.mark = el("span", "acp-chat-tool-mark"); node.mark.setAttribute("aria-hidden", "true");
        node.name = el("span", "acp-chat-tool-title");
        node.state = el("span", "acp-chat-tool-state");
        node.line = el("div", "acp-chat-tool-line");
        node.line.append(node.mark, node.name, node.state);
        node.append(node.line);
        return node;
      }
      case "request": { const node = el("div", "acp-chat-request"); node.note = el("p", "acp-chat-request-note"); node.append(node.note); return node; }
      case "plan": {
        const node = el("div", "acp-chat-plan");
        node.append(el("p", "acp-chat-plan-title", "계획"));
        node.steps = el("ol", "acp-chat-plan-steps");
        node.append(node.steps);
        return node;
      }
      case "notice": return el("p", "acp-chat-notice");
      default: return null;
    }
  }
  function fillItem(v, node, item) {
    switch (item.type) {
      case "user":
        if (node.bubble.textContent !== str(item.text)) node.bubble.textContent = str(item.text);
        return;
      case "agent": node.pendingText = str(item.text); queueFrame(v, node); return;
      case "thought": {
        const text = str(item.text);
        if (node.body.textContent !== text) node.body.textContent = text;
        return;
      }
      case "tool": {
        const status = TOOL_STATUS[item.status] ? item.status : "pending";
        node.dataset.status = status;
        const title = str(item.title) || "도구 실행";
        if (node.name.textContent !== title) node.name.textContent = title;
        node.state.textContent = TOOL_STATUS[status];
        const detail = str(item.detail);
        if (detail && !node.detail) {
          node.detail = el("details", "acp-chat-tool-detail");
          node.detail.append(el("summary", null, "자세히"), el("pre", "acp-chat-tool-text"));
          node.append(node.detail);
        }
        if (node.detail) { node.detail.hidden = !detail; node.detail.lastChild.textContent = detail; }
        return;
      }
      case "request": fillRequest(v, node, item); return;
      case "plan": {
        const steps = (Array.isArray(item.entries) ? item.entries : []).map((entry) => {
          const status = PLAN_STATUS[entry?.status] ? entry.status : "pending";
          const line = el("li", "acp-chat-plan-step");
          line.dataset.status = status;
          line.append(el("span", null, str(entry?.content)), el("span", "sr-only", ` (${PLAN_STATUS[status]})`));
          if (status === "in_progress") line.setAttribute("aria-current", "step");
          return line;
        });
        node.steps.replaceChildren(...steps);
        return;
      }
      case "notice":
        node.dataset.tone = item.tone === "error" ? "error" : "info";
        node.textContent = str(item.text);
        return;
    }
  }
  // 스트리밍: 글자 patch마다 마크다운을 다시 만들지 않고 한 화면 그리기에 한 번만 그린다.
  function queueFrame(v, node) {
    v.frames.add(node);
    if (v.frame) return;
    const run = () => {
      v.frame = 0;
      const pinned = v.pinned;
      for (const item of v.frames) {
        const text = item.pendingText || "";
        if (item.renderedText === text) continue;
        item.renderedText = text;
        if (typeof MessageFormat !== "undefined") MessageFormat.render(item.bubble, text);
        else item.bubble.textContent = text;
      }
      v.frames.clear();
      v.pinned = pinned;
      toEnd(v);
    };
    v.frame = typeof requestAnimationFrame === "function" ? requestAnimationFrame(run) : (run(), 0);
  }

  // 질문·승인: 요청마다 공통 블록 묶음 하나. 다시 받은 요청은 바뀐 블록만 다시 그려 직접 입력 중인 글을 지킨다.
  function fillRequest(v, node, item) {
    const requestKey = item.id.startsWith("r:") ? item.id.slice(2) : item.id;
    const blocks = Array.isArray(item.blocks) ? item.blocks : [];
    const open = item.status === "open";
    node.dataset.kind = str(item.kind);
    node.dataset.status = str(item.status);
    const questions = item.kind === "question" ? blocks.filter((block) => block?.type === "choice").length : 0;
    node.note.textContent = open && questions > 1 ? `질문 ${questions}개에 모두 답하면 에이전트에게 한 번에 보내요.` :
      item.status === "cancelled" ? "취소된 요청이에요." : item.status === "expired" ? "답할 수 있는 시간이 지났어요." : "";
    node.note.hidden = !node.note.textContent;
    if (typeof AgentBlocks === "undefined") {
      const text = blocks.map((block) => str(block?.fallback) || str(block?.title)).filter(Boolean).join("\n");
      if (!node.fallback) { node.fallback = el("p", "acp-chat-notice"); node.append(node.fallback); }
      node.fallback.textContent = text || "이 화면에서는 이 요청을 그릴 수 없어요. 터미널로 넘겨받아 답해 주세요.";
      return;
    }
    const box = v.boxes.get(item.id);
    const changed = box && box.acpOpen === open ? AgentBlocks.changed(box.acpBlocks, blocks) : null;
    if (box && changed) {
      for (const block of changed) AgentBlocks.update(box, block);
    } else {
      const next = AgentBlocks.render(blocks, { onAction: (event) => blockAction(v, item.id, requestKey, event), disabled: !open });
      next.acpOpen = open;
      if (box) box.replaceWith(next); else node.append(next);
      v.boxes.set(item.id, next);
    }
    v.boxes.get(item.id).acpBlocks = blocks;
    // 보내는 중인 조작은 다시 그려도 잠근 채로 둔다.
    for (const [slot, entry] of v.actions) if (entry.inFlight && slot.startsWith(`${requestKey}\n`)) AgentBlocks.lock(v.boxes.get(item.id), slot.split("\n")[1]);
  }
  async function blockAction(v, itemId, requestKey, { blockId, action, values }) {
    const slot = `${requestKey}\n${blockId}`, signature = JSON.stringify([action, values || {}]);
    let entry = v.actions.get(slot);
    if (!entry || entry.signature !== signature) { entry = { signature, requestId: newId() }; v.actions.set(slot, entry); }
    entry.inFlight = true;
    try {
      const result = await post(`${BASE}/action`, { session: v.key, requestKey, blockId, action, values: values || {}, requestId: entry.requestId });
      if (!alive(v)) return;
      v.actions.delete(slot);
      const item = v.model.items.get(itemId);
      if (result?.request && result.request.id === itemId) v.model.items.set(itemId, result.request);
      else if (result?.block && item) v.model.items.set(itemId, { ...item, blocks: (item.blocks || []).map((block) => (block?.id === result.block.id ? result.block : block)) });
      const node = itemNode(v, v.model.items.get(itemId));
      if (node && !node.isConnected) v.list.append(node);
      say(v, "답을 보냈어요.");
    } catch (err) {
      if (!alive(v) || quiet(err)) return;
      entry.inFlight = false;
      const box = v.boxes.get(itemId);
      if (refused(err)) { v.actions.delete(slot); v.error = err.message || "답을 받지 않았어요."; reload(v).catch(() => {}); }
      else v.error = `${err?.message || "답을 보내지 못했어요."} 같은 답을 다시 누르면 한 번만 처리돼요.`;
      if (box) AgentBlocks.unlock(box, blockId);
      paintChrome(v);
    }
  }

  // ── 입력·보내기·중지·설정·넘겨받기 ──
  function bindInput(v) {
    const { input, form } = v;
    input.addEventListener("compositionstart", () => { v.composing = true; });
    input.addEventListener("compositionend", () => { v.composing = false; v.compositionEndedAt = Date.now(); });
    input.addEventListener("input", () => {
      drafts.set(v.key, input.value);
      // 보내지 못한 글을 고치면 새 요청이다.
      if (v.sending && !v.sending.inFlight && input.value !== v.sending.text) v.sending = null;
      paintChrome(v);
    });
    // 원이·홀릭이 입력창과 같은 규칙: 컴퓨터는 Enter 보내기·Shift+Enter 줄바꿈, 터치 기기는 보내기 버튼.
    // 한글 조합을 끝내는 Enter로는 보내지 않는다.
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      const shortcut = event.metaKey || event.ctrlKey;
      if (!shortcut && (event.shiftKey || event.altKey || touch())) return;
      if (event.isComposing || v.composing || event.keyCode === 229) { if (shortcut) event.preventDefault(); return; }
      event.preventDefault();
      if (shortcut && Date.now() - v.compositionEndedAt < 80) return;
      form.requestSubmit?.();
    });
    form.addEventListener("submit", (event) => { event.preventDefault(); send(v); });
  }
  async function send(v) {
    const text = v.input.value.trim();
    const screen = screenOf(v.model.session);
    if (!text || !screen.send || v.sending?.inFlight) return;
    if (bytes(text) > MAX_TEXT_BYTES) { v.error = "메시지가 너무 길어요. 나눠서 보내 주세요."; paintChrome(v); return; }
    if (!v.sending || v.sending.text !== text) v.sending = { text, requestId: newId() };
    const sending = v.sending;
    sending.inFlight = true; v.error = "";
    paintChrome(v);
    try {
      const result = await post(`${BASE}/prompt`, { session: v.key, text, requestId: sending.requestId });
      if (!alive(v) || v.sending !== sending) return;
      v.sending = null;
      if (v.input.value.trim() === text) { v.input.value = ""; drafts.delete(v.key); }
      if (result?.session) { v.model.session = { ...v.model.session, ...result.session }; }
      v.pinned = true;
      say(v, "보냈어요.");
    } catch (err) {
      if (!alive(v) || v.sending !== sending || quiet(err)) return;
      sending.inFlight = false;
      if (refused(err)) { v.sending = null; v.error = err.message || "보내지 못했어요."; }
      else v.error = "";
    } finally { if (alive(v)) paintChrome(v); }
  }
  async function cancel(v) {
    if (v.busy) return;
    v.busy = "cancel"; paintChrome(v);
    try { await post(`${BASE}/cancel`, { session: v.key }); if (alive(v)) say(v, "중지를 요청했어요."); }
    catch (err) { if (alive(v) && !quiet(err)) v.error = err?.message || "중지하지 못했어요."; }
    finally { if (alive(v)) { v.busy = ""; paintChrome(v); } }
  }
  async function configure(v, kind, field) {
    const value = field.input.value;
    if (value === field.current || field.busy) return;
    const body = kind === "mode" ? { session: v.key, modeId: value } : { session: v.key, configId: field.configId, value };
    if (kind !== "mode" && !field.configId) return;
    field.busy = true; paintChrome(v);
    try {
      const result = await post(`${BASE}/config`, body);
      if (!alive(v)) return;
      if (result?.session) v.model.session = result.session;
      say(v, `${field.name}을 바꿨어요.`);
    } catch (err) {
      if (alive(v) && !quiet(err)) v.error = err?.message || `${field.name}을 바꾸지 못했어요.`;
    } finally {
      if (alive(v)) { field.busy = false; field.input.value = field.current; paintChrome(v); }
    }
  }
  async function handoff(v) {
    if (v.busy) return;
    if (v.model.session?.state === "running" &&
        !g.confirm?.("진행 중인 답을 멈추고 터미널로 넘길까요? 터미널에서 같은 대화를 이어 씁니다.")) return;
    v.handoffId ||= newId();
    v.busy = "handoff"; v.error = ""; paintChrome(v);
    try {
      const result = await post(`${BASE}/handoff`, { session: v.key, requestId: v.handoffId });
      // 실시간 연결의 meta(state terminal)가 이 응답보다 먼저 와서 창이 이미 닫혔을 수 있다: 그래도 터미널은 연다.
      if (v.authEpoch !== app()?.authEpoch) return;
      v.handoffId = null;
      remember(v.key, result?.session || { state: "terminal" });
      const terminal = result?.terminal;
      if (!v.dead) leaveForTerminal(v);
      if (terminal?.id) {
        if (typeof rememberTerminal === "function") rememberTerminal(terminal);
        // 기다리는 동안 다른 세션·목록으로 옮겼으면 그 화면을 가로채지 않는다: 터미널 목록과 알림만.
        const here = typeof selectedSession === "function" ? acpKey(selectedSession()) === v.key : true;
        if (here && typeof openTerminal === "function") await openTerminal(terminal);
        else if (typeof toast === "function") toast("터미널로 넘겼어요. 터미널 목록에서 열 수 있어요.");
        if (typeof refreshTerminals === "function") refreshTerminals();
      } else if (typeof toast === "function") toast("터미널을 만들지 못했어요. '채팅으로 돌아오기'로 다시 채팅에서 이어 갈 수 있어요.");
    } catch (err) {
      if (quiet(err)) return;
      if (!alive(v)) { if (typeof toast === "function") toast(err?.message || "터미널로 넘기지 못했어요."); return; }
      if (refused(err)) v.handoffId = null;
      v.error = err?.message || "터미널로 넘기지 못했어요.";
    } finally { if (alive(v)) { v.busy = ""; paintChrome(v); } }
  }
  // 채팅을 끝낸다(closed). 진행 중인 답은 확인한 뒤 멈추고 닫는다. 닫은 뒤에는 목록으로 돌아간다: ACP만 있던
  // 카드는 목록에서 빠지고, 원본 기록이 있는 대화는 기존 카드로 남는다.
  async function closeChat(v) {
    if (v.busy) return;
    const running = v.model.session?.state === "running";
    if (!g.confirm?.(running ? "진행 중인 답을 멈추고 이 채팅을 닫을까요? 닫은 채팅은 이 창에서 더 이어 쓸 수 없어요."
      : "이 채팅을 닫을까요? 닫은 채팅은 이 창에서 더 이어 쓸 수 없어요.")) return;
    v.busy = "close"; v.error = ""; paintChrome(v);
    try {
      const result = await post(`${BASE}/close`, { session: v.key });
      if (v.authEpoch !== app()?.authEpoch) return;
      remember(v.key, result?.session || { state: "closed" });
      leaveClosed(v);
      if (typeof toast === "function") toast("채팅을 닫았어요.");
    } catch (err) {
      if (alive(v) && !quiet(err)) v.error = err?.message || "채팅을 닫지 못했어요.";
    } finally { if (alive(v)) { v.busy = ""; paintChrome(v); } }
  }
  function leaveClosed(v) {
    const key = v.key;
    teardown(v);
    const st = app();
    if (!st || acpKey(typeof selectedSession === "function" ? selectedSession() : null) !== key) return;
    st.selected = null; st.selectedHeld = null; st.detailFor = null; st.detailRevision = null; st.detailRun = (st.detailRun || 0) + 1;
    const pane = $("detail");
    if (pane) { pane.replaceChildren(); pane.dataset.key = ""; }
    if (typeof setDetailShown === "function") setDetailShown(false);
    if (typeof navigateView === "function") navigateView("list", true);
    if (typeof g.render === "function") g.render();
  }
  // 터미널이 세션 주인이 됐다: 이 창을 닫고 기존 대화·터미널 화면이 그 자리를 그리게 한다.
  function leaveForTerminal(v) {
    teardown(v);
    const st = app();
    if (st) st.detailFor = null;
    if (typeof g.render === "function") g.render();
  }

  // ── 터미널에서 쓰는 중인 세션: 기존 대화 화면 머리 아래에 한 줄 ──
  function strip(s) {
    const pane = $("detail");
    if (!pane || pane.dataset.key !== s.key) return;
    const head = pane.querySelector(".detail-head");
    if (!head) return;
    let node = pane.querySelector(".acp-chat-strip");
    if (!node) {
      node = el("div", "acp-chat-strip");
      node.id = "acp-chat-strip";  // 터미널 보기(is-terminal-mode)에서도 보이게(acp-chat.css)
      node.setAttribute("role", "group");
      node.setAttribute("aria-label", "ACP 채팅");
      node.text = el("p", "acp-chat-strip-text");
      node.open = btn("터미널 열기", "secondary", () => openBound(node.session));
      node.back = btn("채팅으로 돌아오기", "primary", () => backToChat(node));
      node.status = el("p", "acp-chat-strip-status"); node.status.setAttribute("role", "status");
      node.append(node.text, node.open, node.back, node.status);
      head.after(node);
    }
    node.session = s;
    const terminalId = s.acp.terminalId;
    node.text.textContent = terminalId ? "ACP 채팅에서 터미널로 넘긴 세션이에요. 터미널을 닫고 채팅으로 돌아올 수 있어요."
      : "ACP 채팅에서 터미널로 넘기다 터미널을 만들지 못했어요. 채팅으로 돌아와 이어 가세요.";
    node.open.hidden = !terminalId;
  }
  async function openBound(s) {
    const id = s?.acp?.terminalId;
    if (!id || typeof openTerminal !== "function") return;
    let terminal = app()?.terminals?.find((item) => item.id === id);
    if (!terminal && typeof refreshTerminals === "function") { await refreshTerminals(); terminal = app()?.terminals?.find((item) => item.id === id); }
    if (terminal && terminal.alive !== false && !terminal.closed) openTerminal(terminal);
    else if (typeof toast === "function") toast("터미널이 이미 닫혔어요. 채팅으로 돌아와 이어 가세요.");
  }
  async function backToChat(node) {
    const s = node.session, key = acpKey(s);
    if (!key || node.busy) return;
    if (s.acp.terminalId && !g.confirm?.("터미널을 닫고 ACP 채팅으로 돌아갈까요? 터미널에서 실행 중인 작업은 멈춥니다.")) return;
    node.busy = true; node.back.disabled = true; node.status.textContent = "채팅으로 돌아오는 중…";
    try {
      const result = await post(`${BASE}/return`, { session: key });
      remember(key, result?.session || { state: "idle" });
      const st = app();
      if (st?.inlineTerminal && typeof leaveInlineTerminal === "function") leaveInlineTerminal({ loadChat: false });
      if (st) st.detailFor = null;
      if (typeof g.render === "function") g.render();
      if (typeof refreshTerminals === "function") refreshTerminals();
    } catch (err) {
      if (!quiet(err)) node.status.textContent = err?.message || "채팅으로 돌아오지 못했어요.";
    } finally { node.busy = false; node.back.disabled = false; if (node.status.textContent === "채팅으로 돌아오는 중…") node.status.textContent = ""; }
  }

  // ── 새 세션 대화상자의 'ACP 채팅' 구역 ──
  let form = null;
  function newSession(dialog) {
    const body = dialog?.querySelector?.(".dialog-body");
    if (!body) return;
    if (!form || !form.root.isConnected) form = buildForm(body);
    form.requests = new Map();
    form.error.hidden = true; form.error.textContent = "";
    const last = typeof prefs !== "undefined" ? prefs.get("acpChatLast", null) : null;
    if (last && typeof last === "object") {
      if (last.agent === "claude" || last.agent === "codex") form.agent = last.agent;
      if (typeof last.cwd === "string" && !form.cwd.value) form.cwd.value = last.cwd;
      if (typeof last.codexHome === "string") form.lastAccount = last.codexHome;
    }
    fillCwdList();
    paintForm();
    loadOptions();
  }
  function buildForm(body) {
    const f = { agent: "claude", options: null, busy: false, timer: 0, run: 0, lastAccount: "" };
    f.root = el("section", "acp-chat-new");
    f.root.setAttribute("aria-labelledby", "acp-chat-new-title");
    const title = el("p", "theme-label acp-chat-new-title", "ACP 채팅으로 시작"); title.id = "acp-chat-new-title";
    const note = el("p", "plan-preserve", "이 보드가 있는 기기에서 에이전트를 채팅으로 엽니다. 질문·승인은 카드로 답하고, 필요하면 터미널로 넘겨받을 수 있어요.");
    const agentLabel = el("p", "acp-chat-new-label", "에이전트"); agentLabel.id = "acp-chat-agent-label";
    f.agents = el("div", "theme-picker acp-chat-agents");
    f.agents.setAttribute("role", "radiogroup"); f.agents.setAttribute("aria-labelledby", agentLabel.id);
    f.radios = ["claude", "codex"].map((agent) => {
      const option = el("label", "theme-option");
      const input = el("input"); input.type = "radio"; input.name = "acp-chat-agent"; input.value = agent;
      input.addEventListener("change", () => { if (input.checked) { f.agent = agent; paintForm(); } });
      option.append(input, el("span", null, AGENTS[agent]));
      f.agents.append(option);
      return input;
    });
    const field = (id, label, control) => {
      const wrap = el("div", "acp-chat-new-field");
      const name = el("label", "acp-chat-new-label", label); name.htmlFor = id; control.id = id;
      wrap.append(name, control);
      return wrap;
    };
    f.account = el("select", "acp-chat-new-input");
    f.accountField = field("acp-chat-account", "Codex 계정", f.account);
    f.cwd = el("input", "acp-chat-new-input"); f.cwd.type = "text"; f.cwd.placeholder = "/Users/…/프로젝트 폴더";
    for (const [name, value] of [["list", "acp-chat-cwd-list"], ["autocomplete", "off"], ["spellcheck", "false"], ["autocapitalize", "off"], ["autocorrect", "off"]]) f.cwd.setAttribute(name, value);
    f.cwdList = el("datalist"); f.cwdList.id = "acp-chat-cwd-list";
    const cwdField = field("acp-chat-cwd", "작업 폴더", f.cwd);
    cwdField.append(f.cwdList);
    f.cwd.addEventListener("input", () => { clearTimeout(f.timer); f.timer = setTimeout(loadOptions, 350); paintForm(); });
    f.mode = el("select", "acp-chat-new-input");
    const modeField = field("acp-chat-mode", "권한 모드", f.mode);
    f.note = el("p", "plan-preserve acp-chat-new-note"); f.note.id = "acp-chat-new-note"; f.note.setAttribute("role", "status");
    f.error = el("p", "error"); f.error.setAttribute("role", "alert"); f.error.hidden = true;
    f.start = btn("ACP 채팅 시작", "primary acp-chat-start", () => create());
    f.start.setAttribute("aria-describedby", f.note.id);
    f.root.append(title, note, agentLabel, f.agents, f.accountField, cwdField, modeField, f.note, f.error, f.start);
    const anchor = $("new-session-error");
    if (anchor && anchor.parentNode === body) body.insertBefore(f.root, anchor); else body.append(f.root);
    return f;
  }
  // 목록 카드들의 최근 작업 폴더(이 보드 기기의 것만, 최근 순).
  function fillCwdList() {
    const st = app();
    const local = new Set((st?.capabilities?.hosts || []).filter((host) => host.local).map((host) => host.name));
    const seen = new Map();
    for (const host of st?.snapshot?.hosts || []) {
      if (local.size && !local.has(host.name)) continue;
      for (const agent of ["claude", "codex"]) for (const row of Array.isArray(host.data?.[agent]) ? host.data[agent] : []) {
        if (typeof row?.cwd !== "string" || !row.cwd.startsWith("/")) continue;
        seen.set(row.cwd, Math.max(seen.get(row.cwd) || 0, Number(row.updatedAt) || 0));
      }
    }
    const folders = [...seen].sort((a, b) => b[1] - a[1]).slice(0, 30).map(([cwd]) => cwd);
    form.cwdList.replaceChildren(...folders.map((cwd) => { const option = el("option"); option.value = cwd; return option; }));
  }
  async function loadOptions() {
    if (!form) return;
    const run = ++form.run, cwd = form.cwd.value.trim();
    try {
      const data = await api(`${BASE}/options?${new URLSearchParams(cwd ? { cwd } : {})}`);
      if (run !== form.run) return;
      form.options = data && typeof data === "object" ? data : null;
      form.root.hidden = false;
    } catch (err) {
      if (run !== form.run || quiet(err)) return;
      // 이 기능이 없는 보드(404)에서는 구역을 숨긴다.
      if (Number(err?.status) === 404) { form.root.hidden = true; return; }
      form.options = { available: false, reason: err?.message || "ACP 채팅 정보를 확인하지 못했어요." };
    }
    paintForm();
  }
  function paintForm() {
    const f = form;
    if (!f) return;
    const options = f.options;
    const agents = options?.agents || {};
    for (const input of f.radios) {
      input.checked = input.value === f.agent;
      input.disabled = f.busy || agents[input.value]?.available === false;
    }
    if (agents[f.agent]?.available === false) {
      const other = f.agent === "claude" ? "codex" : "claude";
      if (agents[other]?.available !== false && agents[other]) { f.agent = other; return paintForm(); }
    }
    // Codex 계정: 이 폴더와 경계가 맞는 계정만(서버가 고른 목록).
    const accounts = Array.isArray(agents.codex?.accounts) ? agents.codex.accounts.filter((row) => typeof row?.key === "string") : [];
    f.accountField.hidden = f.agent !== "codex";
    const previous = f.account.value || f.lastAccount;
    const signature = JSON.stringify(accounts.map((row) => [row.key, row.label]));
    if (f.account.signature !== signature) {
      f.account.signature = signature;
      f.account.replaceChildren(...accounts.map((row) => { const option = el("option", null, str(row.label) || row.key); option.value = row.key; return option; }));
    }
    if (accounts.some((row) => row.key === previous)) f.account.value = previous;
    f.account.disabled = f.busy || !accounts.length;
    // 권한 모드: 기본은 기기 설정 그대로(보내지 않음).
    const served = Array.isArray(options?.modes?.[f.agent]) ? options.modes[f.agent].filter((mode) => typeof mode?.id === "string").map((mode) => [mode.id, str(mode.label) || str(mode.name) || mode.id]) : null;
    const modes = [["", "기기 설정 그대로"], ...(served || MODES[f.agent].map(([id, name]) => [id, `${name} (${id})`]))];
    const modeSignature = JSON.stringify(modes);
    if (f.mode.signature !== modeSignature) {
      const keep = f.mode.value;
      f.mode.signature = modeSignature;
      f.mode.replaceChildren(...modes.map(([id, name]) => { const option = el("option", null, name); option.value = id; return option; }));
      f.mode.value = modes.some(([id]) => id === keep) ? keep : "";
    }
    f.mode.disabled = f.busy;
    f.cwd.disabled = f.busy;
    const cwd = f.cwd.value.trim();
    const reason = !options ? "ACP 채팅 정보를 확인하고 있어요…"
      : options.available === false ? str(options.reason) || "지금은 ACP 채팅을 열 수 없어요."
      : agents[f.agent]?.available === false ? str(agents[f.agent].reason) || `${AGENTS[f.agent]}는 지금 열 수 없어요.`
      : !cwd ? "작업 폴더를 적거나 목록에서 고르세요."
      : f.agent === "codex" && !accounts.length ? str(agents.codex?.reason) || "이 폴더와 맞는 Codex 계정이 없어요."
      : f.busy ? "에이전트를 띄우고 있어요…" : "";
    f.note.textContent = reason;
    f.note.hidden = !reason;
    f.start.disabled = !!reason || f.busy;
    f.start.textContent = f.busy ? "여는 중…" : "ACP 채팅 시작";
  }
  async function create() {
    const f = form;
    if (!f || f.busy || f.start.disabled) return;
    const body = { agent: f.agent, cwd: f.cwd.value.trim() };
    if (f.agent === "codex") body.codexHome = f.account.value;
    if (f.mode.value) body.mode = f.mode.value;
    // 같은 내용으로 다시 누르면 같은 requestId: 답을 잃은 재시도가 세션을 둘 만들지 않는다.
    const signature = JSON.stringify(body);
    if (!f.requests.has(signature)) f.requests.set(signature, newId());
    f.busy = true; f.error.hidden = true; paintForm();
    try {
      const result = await post(`${BASE}/create`, { ...body, requestId: f.requests.get(signature) });
      const session = result?.session;
      if (!session || typeof session.key !== "string") throw new Error("만든 세션 정보를 받지 못했어요.");
      if (typeof prefs !== "undefined") prefs.set("acpChatLast", { agent: body.agent, cwd: body.cwd, codexHome: body.codexHome || "" });
      f.busy = false;
      if (typeof closeSheet === "function") closeSheet("new-session-dialog");
      openCreated(session);
    } catch (err) {
      if (!quiet(err)) { f.error.textContent = err?.message || "ACP 채팅을 열지 못했어요."; f.error.hidden = false; }
    } finally { f.busy = false; paintForm(); }
  }
  // 만든 세션을 바로 연다: 목록에 카드가 아직 없으면 설계 8절 모양의 행을 이 화면의 목록에 먼저 넣고 고른다.
  // 고른 세션은 app.js가 기억해 두므로(selectedHeld) 서버 목록이 늦게 따라와도 창이 남는다.
  function rowFromMeta(session) {
    return { id: session.sessionId, sessionId: session.sessionId, agent: session.agent,
      home: session.agent === "codex" ? session.codexHome : ".claude", kind: "acp", cwd: session.cwd, initiator: "human",
      title: str(session.title) || "새 ACP 채팅", phase: session.phase || "working",
      updatedAt: session.updatedAt || Math.floor(Date.now() / 1000), lastSeenAt: Math.floor(Date.now() / 1000),
      acp: { key: session.key, state: session.state, terminalId: session.terminalId || null, pending: session.pending || 0 } };
  }
  function openCreated(session) {
    remember(session.key, session);
    const st = app();
    if (!st || typeof select !== "function") return;
    let target = typeof allSessions === "function" ? allSessions().find((s) => acpKey(s) === session.key) : null;
    if (!target && typeof listedSessionKey === "function" && typeof session.sessionId === "string") {
      const local = (st.capabilities?.hosts || []).find((host) => host.local)?.name;
      const host = (st.snapshot?.hosts || []).find((item) => item.name === local) || (local ? null : st.snapshot?.hosts?.[0]);
      if (host) {
        const row = rowFromMeta(session);
        const rows = Array.isArray(host.data?.[row.agent]) ? host.data[row.agent] : [];
        host.data = { ...(host.data || {}), [row.agent]: [row, ...rows] };
        target = { key: listedSessionKey(host, row) };
      }
    }
    if (target?.key) select(target.key);
    else if (typeof toast === "function") toast("ACP 채팅을 만들었어요. 목록에 나타나면 열어 주세요.");
  }

  // ── app.js 연결점 ──
  // 넘겨받기·돌아오기로 세션을 쓰는 프로세스가 바뀌면 Claude 행의 카드 키(pid가 들어감)도 바뀐다. 고른 카드가
  // 목록에서 빠지고 같은 ACP 세션의 새 행이 있으면 그 행을 고른다(옛 행의 낡은 상태로 창을 다시 열지 않게).
  let following = "";
  function follow(s) {
    if (typeof allSessions !== "function" || typeof select !== "function") return false;
    const sessions = allSessions();
    if (sessions.some((x) => x.key === s.key)) return false;
    const fresh = sessions.find((x) => acpKey(x) === acpKey(s));
    if (!fresh || following === fresh.key) return !!fresh;
    following = fresh.key;
    Promise.resolve().then(() => { following = ""; select(fresh.key); });
    return true;
  }
  function detail(s) {
    if (!acpKey(s)) return false;
    if (follow(s)) return true;
    if (!owns(s)) {
      if (view?.key === acpKey(s)) teardown(view);
      Promise.resolve().then(() => strip(s));
      return false;
    }
    const pane = $("detail");
    if (!pane) return false;
    if (!(view && !view.dead && view.key === acpKey(s) && view.authEpoch === app()?.authEpoch && view.root.parentNode === pane)) {
      if (view) teardown(view);
      // 채팅으로 돌아올 때 실시간 알림이 먼저 오면 인라인 터미널이 아직 이 자리에 있다. 터미널 화면(#terminal-screen)을
      // 제자리로 돌려놓은 뒤 그린다: 함께 지우면 이 탭의 터미널 보기가 모두 깨진다.
      if (app()?.inlineTerminal && typeof leaveInlineTerminal === "function") leaveInlineTerminal({ loadChat: false });
      if (pane.contains($("terminal-screen")) && typeof restoreTerminalHome === "function") restoreTerminalHome();
      view = mount(s, pane);
    } else { updateRow(view, s); if (!view.loaded) paintChrome(view); }
    sync(view);
    return true;
  }
  // #detail을 app.js가 다른 화면으로 바꾸면(다른 세션·빈 창·목록에 없음) 이 창을 정리한다.
  function watch() {
    const pane = $("detail");
    if (pane && typeof MutationObserver === "function") new MutationObserver(() => { if (view && !view.root.isConnected) teardown(view); }).observe(pane, { childList: true });
    if (typeof MutationObserver === "function" && document.body) new MutationObserver(() => sync(view)).observe(document.body, { attributes: true, attributeFilter: ["class"] });
    document.addEventListener?.("visibilitychange", () => sync(view));
    setInterval(() => sync(view), 4000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", watch, { once: true }); else watch();

  g.SessionholicAcpChat = { detail, owns, skipsChat, newSession, openCreated,
    // 시험용(순수 함수)
    _model: { emptyModel, loadModel, applyPatch, screenOf, choices, rowFromMeta } };
})();
