// ACP 채팅 창(web/acp-chat.js)의 순수 모델과 app.js·index.html·sw.js 연결점 시험.
// 화면 동작 전체는 tests/acp_chat_browser.cjs(선택 실행, headless Chromium)가 본다.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const web = (name) => fs.readFileSync(path.join(__dirname, "../web", name), "utf8");
const source = web("acp-chat.js");

function load() {
  const listeners = [];
  const context = {
    CSRF_RETRY: new Set(),
    API_PATH_TIMEOUT_MS: {},
    API_STARTED_PATHS: new Set(),
    document: { readyState: "loading", addEventListener: (...args) => listeners.push(args), getElementById: () => null },
    setInterval: () => 0,
  };
  context.globalThis = context;
  vm.runInNewContext(source, context);
  return { context, chat: context.SessionholicAcpChat, model: context.SessionholicAcpChat._model, listeners };
}

test("불러오면 ACP 쓰기 경로를 CSRF 재시도·긴 시간 제한·시작됨 안내에 등록한다", () => {
  const { context, listeners } = load();
  for (const name of ["create", "prompt", "cancel", "action", "config", "handoff", "return", "open", "close"])
    assert.ok(context.CSRF_RETRY.has(`/api/acp-chat/${name}`), name);
  assert.equal(context.API_PATH_TIMEOUT_MS["/api/acp-chat/create"], 120000);
  assert.equal(context.API_PATH_TIMEOUT_MS["/api/acp-chat/handoff"], 120000);
  assert.equal(context.API_PATH_TIMEOUT_MS["/api/acp-chat/prompt"], 60000);
  assert.ok(context.API_STARTED_PATHS.has("/api/acp-chat/create"));
  assert.ok(!context.API_STARTED_PATHS.has("/api/acp-chat/cancel"));
  assert.equal(listeners[0][0], "DOMContentLoaded");
});

test("기존 이름(acpDialog·#acp-controls·/api/acp)과 겹치지 않는다", () => {
  assert.doesNotMatch(source, /acpDialog|acp-controls|["'`]\/api\/acp["'`/?]/);
});

test("rev 순서대로 upsert·append·meta를 적용하고 지난 patch는 무시한다", () => {
  const { model: m } = load();
  const model = m.loadModel(m.emptyModel(), {
    rev: 4,
    session: { key: "k", state: "idle" },
    items: [{ id: "u1", type: "user", text: "안녕" }, { id: "a2", type: "agent", text: "네" }],
  });
  assert.equal(JSON.stringify(model.order), JSON.stringify(["u1", "a2"]));
  assert.equal(m.applyPatch(model, { rev: 4, op: "append", id: "a2", text: "!" }).kind, "stale");
  const appended = m.applyPatch(model, { rev: 5, op: "append", id: "a2", text: " 알겠어요" });
  assert.equal(appended.kind, "item");
  assert.equal(appended.added, false);
  assert.equal(model.items.get("a2").text, "네 알겠어요");
  const added = m.applyPatch(model, { rev: 6, op: "upsert", item: { id: "t:1", type: "tool", title: "npm test", status: "in_progress" } });
  assert.equal(added.added, true);
  assert.equal(m.applyPatch(model, { rev: 7, op: "upsert", item: { id: "t:1", type: "tool", title: "npm test", status: "completed" } }).added, false);
  assert.equal(model.items.get("t:1").status, "completed");
  const meta = m.applyPatch(model, { rev: 8, op: "meta", session: { key: "k", state: "running" } });
  assert.equal(meta.kind, "meta");
  assert.equal(meta.before.state, "idle");
  assert.equal(model.session.state, "running");
  assert.equal(model.rev, 8);
});

test("rev가 건너뛰거나 모르는 항목에 이어 붙이거나 모양이 틀리면 /state를 다시 읽는다", () => {
  const { model: m } = load();
  const model = m.loadModel(m.emptyModel(), { rev: 1, session: {}, items: [] });
  assert.equal(m.applyPatch(model, { rev: 3, op: "upsert", item: { id: "x", type: "notice" } }).kind, "reload");
  assert.equal(m.applyPatch(model, { rev: 2, op: "append", id: "없음", text: "a" }).kind, "reload");
  assert.equal(m.applyPatch(model, { rev: 2, op: "weird" }).kind, "reload");
  assert.equal(m.applyPatch(model, { op: "upsert", item: { id: "x" } }).kind, "reload");
  assert.equal(model.rev, 1, "다시 읽기 전에는 rev를 올리지 않는다");
});

test("기록은 최근 500개만 두고 오래된 것부터 버린다", () => {
  const { model: m } = load();
  const items = Array.from({ length: 502 }, (_, i) => ({ id: `n${i}`, type: "notice", text: String(i) }));
  const model = m.loadModel(m.emptyModel(), { rev: 0, items });
  assert.equal(model.order.length, 500);
  assert.equal(model.order[0], "n2");
  assert.ok(!model.items.has("n0"));
  const result = m.applyPatch(model, { rev: 1, op: "upsert", item: { id: "new", type: "notice", text: "" } });
  assert.equal(JSON.stringify(result.dropped), JSON.stringify(["n2"]));
});

test("상태 표: 보내기·중지·설정·넘겨받기와 열린 요청의 '내 입력 대기'", () => {
  const { model: m } = load();
  assert.equal(m.screenOf({ state: "idle" }).send, true);
  assert.equal(m.screenOf({ state: "running" }).stop, true);
  assert.equal(m.screenOf({ state: "running" }).send, false);
  assert.equal(m.screenOf({ state: "stopped" }).send, true, "쉬는 세션도 보내면 이어 붙는다");
  assert.equal(m.screenOf({ state: "terminal" }).handoff, false);
  assert.equal(m.screenOf({ state: "idle", pending: 1 }).label, "내 입력 대기");
  assert.equal(m.screenOf({ state: "idle", pending: 1 }).tone, "red");
  assert.notEqual(m.screenOf({ state: "terminal", pending: 1 }).label, "내 입력 대기");
  assert.equal(m.screenOf({ state: "모름" }).send, false);
});

test("상태 표: 대기·작업 중·쉬는 중에만 '채팅 닫기', 닫는 중·닫힘에는 아무 조작도 없다", () => {
  const { model: m } = load();
  const closable = ["starting", "idle", "running", "stopped", "releasing", "closing", "terminal", "closed"]
    .filter((state) => m.screenOf({ state }).close);
  assert.equal(JSON.stringify(closable), JSON.stringify(["idle", "running", "stopped"]));
  for (const state of ["closing", "closed"]) {
    const screen = m.screenOf({ state });
    assert.equal([screen.send, screen.stop, screen.config, screen.handoff, screen.close].some(Boolean), false, state);
  }
  assert.equal(m.screenOf({ state: "closing" }).label, "닫는 중");
});

test("configOptions 선택지는 평평한 목록과 묶음 모두 읽고 모양이 다르면 비운다", () => {
  const { model: m } = load();
  const flat = m.choices({ options: [{ value: "opus", name: "Opus" }, { value: "sonnet" }] });
  assert.equal(JSON.stringify(flat), JSON.stringify([["opus", "Opus"], ["sonnet", "sonnet"]]));
  const grouped = m.choices({ options: [{ name: "추천", options: [{ value: "high", name: "High" }] }, { id: "low", label: "Low" }] });
  assert.equal(JSON.stringify(grouped), JSON.stringify([["high", "High"], ["low", "Low"]]));
  assert.equal(m.choices({ options: "x" }).length, 0);
  assert.equal(m.choices({}).length, 0);
});

test("만든 직후 목록 행은 설계 8절 모양이고 사람이 시작한 세션으로 분류된다", () => {
  const { model: m } = load();
  const row = m.rowFromMeta({ key: "codex-1", agent: "codex", sessionId: "s-1", codexHome: ".codex-b", cwd: "/w", title: "", state: "starting" });
  assert.equal(row.id, "s-1");
  assert.equal(row.kind, "acp");
  assert.equal(row.home, ".codex-b");
  assert.equal(row.initiator, "human");
  assert.equal(row.title, "새 ACP 채팅");
  assert.equal(JSON.stringify(row.acp), JSON.stringify({ key: "codex-1", state: "starting", terminalId: null, pending: 0 }));
  assert.equal(m.rowFromMeta({ key: "claude-1", agent: "claude", sessionId: "s-2", codexHome: ".codex" }).home, ".claude");
});

test("ACP 세션이 아니면 창을 맡지 않는다", () => {
  const { chat } = load();
  assert.equal(chat.owns({ agent: "claude", sessionId: "x" }), false);
  assert.equal(chat.detail({ agent: "claude", sessionId: "x" }), false);
  assert.equal(chat.skipsChat({ agent: "claude", sessionId: "x", kind: "cli" }), false);
});

test("터미널로 넘긴 세션: 원본 행이면 기존 대화를 읽고, ACP가 만든 행이면 읽지 않는다", () => {
  const { chat } = load();
  const acp = { key: "claude-1", state: "terminal" };
  assert.equal(chat.owns({ agent: "claude", kind: "acp", acp }), false);
  assert.equal(chat.skipsChat({ agent: "claude", kind: "acp", acp }), true);
  assert.equal(chat.skipsChat({ agent: "claude", kind: "cli", acp }), false);
  assert.equal(chat.skipsChat({ agent: "claude", kind: "cli", acp: { key: "claude-1", state: "idle" } }), true);
});

test("app.js·index.html·sw.js 연결점", () => {
  const app = web("app.js");
  assert.match(app, /SessionholicAcpChat\?\.detail\?\.\(s\)/);
  assert.match(app, /SessionholicAcpChat\?\.skipsChat\?\.\(s\)\) return \{ status: "skipped" \}/);
  assert.match(app, /!window\.SessionholicAcpChat\?\.skipsChat\?\.\(s\) \? sourceOf\(s\)/);
  assert.match(app, /SessionholicAcpChat\?\.newSession\?\.\(\$\("new-session-dialog"\)\)/);
  const html = web("index.html");
  assert.ok(html.indexOf("/acp-chat.css") > html.indexOf("/agent-blocks.css"));
  assert.ok(html.indexOf("/acp-chat.js") > html.indexOf("/holicii.js"));
  const sw = web("sw.js");
  assert.match(sw, /"\/acp-chat\.js"/);
  assert.match(sw, /"\/acp-chat\.css"/);
});

test("넘겨받기·돌아오기로 카드 키가 바뀌면 같은 ACP 세션의 새 카드를 고른다(옛 카드의 낡은 상태로 창을 열지 않음)", async () => {
  const { context, chat } = load();
  const picked = [];
  const listed = [{ key: "local|claude||~222:sid", acp: { key: "claude-sid", state: "terminal" } }];
  context.allSessions = () => listed;
  context.select = (key) => picked.push(key);
  const held = { key: "local|claude||~111:sid", retained: true, acp: { key: "claude-sid", state: "idle" } };
  assert.equal(chat.detail(held), true, "the held card is not drawn");
  assert.equal(chat.detail(held), true, "a second draw before the switch selects once");
  await Promise.resolve();
  assert.deepEqual(picked, ["local|claude||~222:sid"]);
  listed.push(held);
  assert.equal(chat.detail({ ...held, acp: { ...held.acp, state: "terminal" } }), false, "a listed card is drawn as it is");
});
