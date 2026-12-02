const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { createHash } = require('node:crypto');

// 뷰링이 창(라이언 2026-12-02): web/holicii.js 하나가 홀릭이·뷰링이 두 창을 에이전트 설정만 바꿔 띄운다.
// 가짜 DOM에 두 창을 함께 두고, 상태 키가 섞이지 않는지와 PC 연결 확인(health)을 본다.
const REQUEST = '3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f';
const SECOND = '11111111-2222-4333-8444-555555555555';
const CHAT = `rchat_${REQUEST}`;
const PARTS = ['dialog', 'open', 'badge', 'side', 'main', 'menu', 'scrim', 'messages', 'status', 'subject', 'form', 'input', 'chips',
  'close', 'hint', 'send'];

function fixture(call, { storage = new Map(), uuids = [REQUEST, SECOND] } = {}) {
  const nodes = {}, timers = new Map();
  let timerId = 0;
  function element(tag = 'div') {
    return { tag, hidden: false, value: '', textContent: '', dataset: {}, children: [], listeners: {},
      scrollHeight: 0, scrollTop: 0, clientHeight: 0, disabled: false, className: '',
      addEventListener(name, fn) { this.listeners[name] = fn; },
      setAttribute(name, value) { this[name] = value; },
      click() { return this.listeners.click?.({ currentTarget: this }); },
      append(...items) { this.children.push(...items); },
      replaceChildren(...items) { this.children = items; },
      querySelector() { return null; }, querySelectorAll() { return []; }, contains() { return false; },
      focus() { this.focused = true; }, setSelectionRange() {},
      getBoundingClientRect() { return { top: 0, bottom: 0 }; },
      requestSubmit() { return this.listeners.submit?.({ preventDefault() {} }); },
      showModal() { this.open = true; },
      close() { this.open = false; this.listeners.close?.(); } };
  }
  for (const agent of ['holicii', 'beuring']) {
    for (const part of PARTS) nodes[`${agent}-${part}`] = element(part === 'send' ? 'button' : 'div');
    nodes[`${agent}-open`].hidden = true;
  }
  nodes['beuring-banner'] = element('p'); nodes['beuring-banner'].hidden = true;
  const document = { ...element(), hidden: false, activeElement: null, getElementById: (id) => nodes[id], createElement: element };
  const subtle = { async digest(name, data) {
    const hash = createHash('sha256').update(Buffer.from(data)).digest(); return hash.buffer.slice(hash.byteOffset, hash.byteOffset + hash.length); } };
  const context = { document, window: {}, TextEncoder, confirm: () => true, crypto: { randomUUID: () => uuids.shift(), subtle },
    sessionStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    setTimeout: (fn) => { timers.set(++timerId, fn); return timerId; }, clearTimeout: (id) => { timers.delete(id); } };
  vm.runInNewContext(fs.readFileSync('web/holicii.js', 'utf8'), context);
  return { nodes, storage, holicii: context.window.SessionholicHolicii, beuring: context.window.SessionholicBeuring };
}
const flush = async () => { for (let i = 0; i < 10; i++) await new Promise(setImmediate); };
function texts(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (node.textContent) out.push(node.textContent);
  for (const child of node.children || []) texts(child, out);
  return out;
}
function server(routes, log = []) {
  return async (path, options = {}) => {
    log.push({ path, method: options.method || 'GET', body: options.body && JSON.parse(JSON.stringify(options.body)) });
    const route = routes[`${options.method || 'GET'} ${path}`];
    if (!route) throw Object.assign(new Error('없는 경로'), { status: 404 });
    return typeof route === 'function' ? route(options) : route;
  };
}
const healthy = { ok: true, version: '1.0.0', screen: 'ready' };

test('두 창은 각자의 경로·전송 대기 키·초안을 쓰고 서로 섞이지 않는다', async () => {
  const log = [];
  const call = server({
    'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] },
    'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring': { chats: [] }, 'GET /api/beuring/health': healthy,
    'POST /api/beuring': () => { throw new Error('연결 끊김'); },  // 결과 불명: 대기분이 남는다
  }, log);
  const { nodes, storage, holicii, beuring } = fixture(call);
  await holicii.check(call); await beuring.check(call); await flush();
  assert.equal(nodes['holicii-open'].hidden, false);
  assert.equal(nodes['beuring-open'].hidden, false);
  assert.equal(nodes['beuring-open']['aria-label'], '뷰링이 열기');
  nodes['beuring-open'].click(); await flush();
  nodes['beuring-input'].value = '이번 주 아마존 광고 점검';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.deepEqual(log.filter((item) => item.method === 'POST').map((item) => item.path), ['/api/beuring']);
  assert.ok(storage.has('sessionholic:beuring:pending'));
  assert.ok(!storage.has('sessionholic:holicii:pending'));
  assert.equal(beuring.hasDraft(), true);
  assert.equal(holicii.hasDraft(), false);
  // 뷰링이 대기분은 홀릭이 창에 보이지 않는다.
  nodes['holicii-open'].click(); await flush();
  assert.ok(!texts(nodes['holicii-messages']).some((text) => text.includes('아마존')));
  assert.ok(texts(nodes['holicii-messages']).includes('이 창에서 시작한 홀릭이 대화만 여기에 보여요.'));
  // 홀릭이는 health를 부르지 않는다.
  assert.ok(!log.some((item) => item.path.startsWith('/api/holicii/health')));
  // 잠그면 뷰링이 대기분도 지운다.
  beuring.lock();
  assert.ok(!storage.has('sessionholic:beuring:pending'));
});

test('PC 연결이 끊기면 배너를 띄우고 보내기를 막으며 쓰던 글은 그대로 둔다', async () => {
  const log = []; let up = false;
  const call = server({
    'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring': () => { if (!up) throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); return { chats: [] }; },
    'GET /api/beuring/health': () => { if (!up) throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); return healthy; },
    'POST /api/beuring': { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: false },
  }, log);
  const { nodes, storage, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  assert.equal(nodes['beuring-banner'].hidden, false);
  assert.match(nodes['beuring-banner'].textContent, /^PC 연결 안 됨/);
  assert.equal(nodes['beuring-banner'].dataset.tone, 'offline');
  assert.equal(nodes['beuring-send'].disabled, true);
  nodes['beuring-input'].value = '매출 정리해 줘';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, 0, '대기열 없음: 보내지 않는다');
  assert.equal(storage.has('sessionholic:beuring:pending'), false);
  assert.equal(nodes['beuring-input'].value, '매출 정리해 줘');
  assert.match(nodes['beuring-status'].textContent, /PC 연결 안 됨/);
  // 다시 연결되면 배너가 사라지고 보낼 수 있다.
  up = true;
  await beuring.check(call); await flush();
  assert.equal(nodes['beuring-banner'].hidden, true);
  assert.equal(nodes['beuring-send'].disabled, false);
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.deepEqual(log.filter((item) => item.method === 'POST').map((item) => item.body), [{ request_id: REQUEST, text: '매출 정리해 줘' }]);
});

test('화면이 잠겨 있으면 안내만 하고 대화는 보낼 수 있다', async () => {
  const log = [];
  const call = server({
    'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring': { chats: [] },
    'GET /api/beuring/health': { ok: true, version: '1.0.0', screen: 'locked' },
    'POST /api/beuring': { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: false },
  }, log);
  const { nodes, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  assert.equal(nodes['beuring-banner'].hidden, false);
  assert.equal(nodes['beuring-banner'].textContent, '화면 잠김 — 화면 작업 불가 · 일반 대화는 할 수 있어요.');
  assert.equal(nodes['beuring-banner'].dataset.tone, 'screen');
  assert.equal(nodes['beuring-send'].disabled, false);
  nodes['beuring-input'].value = '이카운트 재고 조회';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, 1);
});

test('정상 연결이면 배너가 없고 빠른 시작 칩과 연결 실패 문구가 뷰링이 것이다', async () => {
  const call = server({ 'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring': { chats: [] }, 'GET /api/beuring/health': healthy });
  const { nodes, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  assert.equal(nodes['beuring-banner'].hidden, true);
  assert.deepEqual(nodes['beuring-chips'].children.map((node) => node.textContent), ['아마존 광고 점검', '브랜드 매출', '이카운트 조회']);
  assert.deepEqual(nodes['holicii-chips'].children.map((node) => node.textContent), ['외부채널 MD', '이번 주 행사', '가격·재고 확인']);
});

test('health가 정상이어도 목록 조회가 PC 연결 실패(503)면 바로 끊김으로 보고 보내지 않는다', async () => {
  const log = []; let listUp = true;
  const call = server({
    'GET /api/beuring?availability=1': { enabled: true, reachable: true, screen: 'ready' }, 'GET /api/beuring/health': healthy,
    'GET /api/beuring': () => { if (!listUp) throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); return { chats: [] }; },
    'POST /api/beuring': { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: false },
  }, log);
  const { nodes, storage, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  assert.equal(nodes['beuring-send'].disabled, false);
  listUp = false;
  await beuring.check(call); await flush();
  nodes['beuring-input'].value = '보고서 만들어 줘';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, 0);
  assert.equal(storage.has('sessionholic:beuring:pending'), false);
  assert.equal(nodes['beuring-input'].value, '보고서 만들어 줘');
  assert.equal(nodes['beuring-banner'].dataset.tone, 'offline');
});

test('중지 요청이 PC 연결 실패(503)를 받아도 바로 끊김으로 보고 이어 쓰기를 보내지 않는다(모든 호출 공통)', async () => {
  const log = []; let pcUp = true;
  const call = server({
    'GET /api/beuring?availability=1': { enabled: true, reachable: true, screen: 'ready' },
    // PC가 꺼진 뒤의 health는 아직 응답하지 않았다(다음 확인 전).
    'GET /api/beuring/health': () => (pcUp ? healthy : new Promise(() => {})),
    'GET /api/beuring': { chats: [{ id: CHAT, title: 'x', state: 'running', updatedAt: '2026-12-02T01:00:00.000Z', lastReplyAt: null, readThrough: null, attention: null }] },
    [`GET /api/beuring/chat?id=${CHAT}`]: { id: CHAT, title: 'x', state: 'running', readThrough: null, attention: null, messages: [
      { requestId: REQUEST, text: '긴 작업', at: '2026-12-02T01:00:00.000Z', state: 'running', startedAt: '2026-12-02T01:00:00.000Z' }] },
    'POST /api/beuring/stop': () => { throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); },
    'POST /api/beuring': { chatId: CHAT, requestId: SECOND, state: 'queued', duplicate: false },
  }, log);
  const { nodes, storage, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  nodes['beuring-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const stop = (function find(node) { if (node?.tag === 'button' && node.className === 'holicii-stop') return node;
    for (const child of node?.children || []) { const hit = find(child); if (hit) return hit; } return null; })(nodes['beuring-messages']);
  assert.ok(stop, '중지 버튼');
  pcUp = false;
  stop.click(); await flush();
  assert.equal(nodes['beuring-banner'].dataset.tone, 'offline');
  nodes['beuring-input'].value = '이어서 할 일';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.method === 'POST' && item.path === '/api/beuring').length, 0);
  assert.equal(storage.has('sessionholic:beuring:pending'), false);
  assert.equal(nodes['beuring-input'].value, '이어서 할 일');
});

test('연결 실패(503) 전에 보낸 health의 늦은 성공 응답은 그 실패를 덮지 않는다', async () => {
  const log = []; const late = deferred(); let first = true;
  const call = server({
    'GET /api/beuring?availability=1': { enabled: true, reachable: true, screen: 'ready' },
    'GET /api/beuring/health': () => { if (first) { first = false; return healthy; } return late.promise; },
    'GET /api/beuring': { chats: [] },
    'POST /api/beuring': () => { throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); },
  }, log);
  const { nodes, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  // 연결 확인(health)이 가는 중에 보낸 글이 503으로 끝나고, 그 뒤 health가 200으로 늦게 도착한다.
  const checking = beuring.check(call); await flush();
  nodes['beuring-input'].value = '첫 글';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(nodes['beuring-banner'].dataset.tone, 'offline');
  late.resolve(healthy); await checking; await flush();
  assert.equal(nodes['beuring-banner'].dataset.tone, 'offline', '늦은 성공이 실패를 덮지 않는다');
  const before = log.filter((item) => item.method === 'POST').length;
  nodes['beuring-input'].value = '둘째 글';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, before, '새 확인 성공 전에는 보내지 않는다');
});

test('뷰링이 보류 글의 다시 보내기 ID는 홀릭이와 같은 규칙(원본에서 파생)이다', async () => {
  const BLOCKED = '00000000-0000-4000-8000-0000000000c2', DERIVED = 'a1d82883-e9dd-4d8c-8222-ce03008d751d';
  const log = [];
  const call = server({
    'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring/health': healthy,
    'GET /api/beuring': { chats: [{ id: CHAT, title: 'x', state: 'blocked', updatedAt: '2026-12-02T01:00:00.000Z', lastReplyAt: null, readThrough: null, attention: 'blocked' }] },
    [`GET /api/beuring/chat?id=${CHAT}`]: { id: CHAT, title: 'x', state: 'blocked', readThrough: null, attention: 'blocked', messages: [
      { requestId: REQUEST, text: '앞 작업', at: '2026-12-02T01:00:00.000Z', state: 'unknown', error: 'RYAN_APP_STOPPED' },
      { requestId: BLOCKED, text: '뒤 작업', at: '2026-12-02T01:00:01.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' }] },
    'POST /api/beuring': (options) => ({ chatId: CHAT, requestId: options.body.request_id, state: 'queued', duplicate: false }),
  }, log);
  const { nodes, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  nodes['beuring-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const button = (function find(node) { if (node?.tag === 'button' && node.textContent === '다시 보내기') return node;
    for (const child of node?.children || []) { const hit = find(child); if (hit) return hit; } return null; })(nodes['beuring-messages']);
  assert.ok(button);
  button.click(); await flush();
  assert.deepEqual(log.filter((item) => item.method === 'POST').map((item) => item.body), [{ request_id: DERIVED, text: '뒤 작업', chat_id: CHAT }]);
});

function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; }
const posts = (log) => log.filter((item) => item.method === 'POST');

test('연결 확인 전에는 보내지 않는다(초기 상태도 막는다)', async () => {
  const log = [], health = deferred();
  const call = server({ 'GET /api/beuring?availability=1': { enabled: true }, 'GET /api/beuring': { chats: [] },
    'GET /api/beuring/health': () => health.promise,
    'POST /api/beuring': { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: false } }, log);
  const { nodes, storage, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  assert.equal(nodes['beuring-send'].disabled, true);
  nodes['beuring-input'].value = '매출 정리해 줘';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(posts(log).length, 0);
  assert.equal(storage.has('sessionholic:beuring:pending'), false);
  assert.equal(nodes['beuring-input'].value, '매출 정리해 줘');
  health.resolve(healthy); await flush();
  assert.equal(nodes['beuring-send'].disabled, false);
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(posts(log).length, 1);
});

test('연결 상태 조회의 reachable=false를 바로 반영하고, health 실패는 목록 응답을 기다리지 않고 배너에 나온다', async () => {
  const log = [], list = deferred();
  const call = server({ 'GET /api/beuring?availability=1': { enabled: true, reachable: false },
    'GET /api/beuring': () => list.promise,
    'GET /api/beuring/health': () => { throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); },
    'POST /api/beuring': { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: false } }, log);
  const { nodes, beuring } = fixture(call);
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  assert.equal(nodes['beuring-banner'].hidden, false);
  assert.match(nodes['beuring-banner'].textContent, /^PC 연결 안 됨/);
  assert.equal(nodes['beuring-send'].disabled, true);
  nodes['beuring-input'].value = 'x';
  nodes['beuring-form'].requestSubmit(); await flush();
  assert.equal(posts(log).length, 0);
  list.resolve({ chats: [] }); await flush();
});

test('PC 연결이 끊긴 동안에는 결과 불명 글의 다시 보내기와 보류 글 다시 보내기도 보내지 않는다', async () => {
  const BLOCKED = '00000000-0000-4000-8000-0000000000c2';
  const log = [];
  const storage = new Map([['sessionholic:beuring:pending', JSON.stringify({ request_id: SECOND, text: '결과 모르는 글', chat_id: CHAT })]]);
  const detail = { id: CHAT, title: 'x', state: 'blocked', readThrough: null, attention: 'blocked', messages: [
    { requestId: REQUEST, text: '앞 작업', at: '2026-12-02T01:00:00.000Z', state: 'unknown', error: 'RYAN_APP_STOPPED' },
    { requestId: BLOCKED, text: '뒤 작업', at: '2026-12-02T01:00:01.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' }] };
  const call = server({ 'GET /api/beuring?availability=1': { enabled: true, reachable: false },
    'GET /api/beuring/health': () => { throw Object.assign(new Error('BEURING_UNAVAILABLE'), { status: 503 }); },
    'GET /api/beuring': { chats: [{ id: CHAT, title: 'x', state: 'blocked', updatedAt: '2026-12-02T01:00:00.000Z', lastReplyAt: null, readThrough: null, attention: 'blocked' }] },
    [`GET /api/beuring/chat?id=${CHAT}`]: detail,
    'POST /api/beuring': (options) => ({ chatId: CHAT, requestId: options.body.request_id, state: 'queued', duplicate: false }) }, log);
  const { nodes, beuring } = fixture(call, { storage });
  await beuring.check(call); nodes['beuring-open'].click(); await flush();
  nodes['beuring-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const all = (function find(node, out = []) { if (node?.tag === 'button' && node.textContent === '다시 보내기') out.push(node);
    for (const child of node?.children || []) find(child, out); return out; })(nodes['beuring-messages']);
  assert.ok(all.length >= 1);
  for (const button of all) { button.click(); await flush(); }
  assert.equal(posts(log).length, 0);
  assert.equal(storage.has('sessionholic:beuring:pending'), true, '결과 불명 글은 같은 ID로 남는다');
});
