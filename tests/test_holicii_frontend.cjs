const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { createHash } = require('node:crypto');

// 홀릭이 창(web/holicii.js)을 가짜 DOM에서 돌린다. 서버 호출은 모두 테스트의 call()이 받는다.
const REQUEST = '3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f';
const SECOND = '11111111-2222-4333-8444-555555555555';
const CHAT = `rchat_${REQUEST}`;
const OLD_CHAT = 'rchat_aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';
const PENDING = 'sessionholic:holicii:pending';

function fixture(call, { storage = new Map(), uuids = [REQUEST, SECOND], confirm = () => true } = {}) {
  const nodes = {}, timers = new Map(), delays = new Map(); let timerId = 0;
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
      getBoundingClientRect() { return { top: 0, bottom: 0 }; },  // 기본: 모두 화면 안
      requestSubmit() { return this.listeners.submit?.({ preventDefault() {} }); },
      showModal() { this.open = true; },
      close() { this.open = false; this.listeners.close?.(); } };
  }
  for (const id of ['holicii-dialog', 'holicii-open', 'holicii-badge', 'holicii-side', 'holicii-main', 'holicii-menu', 'holicii-scrim',
    'holicii-messages', 'holicii-status', 'holicii-subject', 'holicii-form', 'holicii-input', 'holicii-chips', 'holicii-close', 'holicii-hint']) nodes[id] = element();
  nodes['holicii-open'].hidden = true;
  const document = { ...element(), hidden: false, activeElement: null, getElementById: (id) => nodes[id], createElement: element };
  // subtle.digest: 브라우저 crypto.subtle 대신 바로 끝나는 SHA-256(테스트가 스레드풀 대기에 흔들리지 않게).
  const subtle = { async digest(name, data) { assert.equal(name, 'SHA-256');
    const hash = createHash('sha256').update(Buffer.from(data)).digest(); return hash.buffer.slice(hash.byteOffset, hash.byteOffset + hash.length); } };
  const context = { document, window: {}, TextEncoder, confirm, crypto: { randomUUID: () => uuids.shift(), subtle },
    sessionStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    setTimeout: (fn, ms) => { timers.set(++timerId, fn); delays.set(timerId, ms); return timerId; }, clearTimeout: (id) => { timers.delete(id); } };
  vm.runInNewContext(fs.readFileSync('web/holicii.js', 'utf8'), context);
  const waiting = () => [...timers.keys()].map((id) => delays.get(id));
  // 지정한 간격의 타이머 하나를 실행한다(1초 경과 시간 갱신 확인용).
  const fire = (ms) => { const id = [...timers.keys()].find((key) => delays.get(key) === ms); const fn = timers.get(id); timers.delete(id); fn(); };
  return { nodes, storage, app: context.window.SessionholicHolicii, waiting, fire };
}
const flush = async () => { for (let i = 0; i < 10; i++) await new Promise(setImmediate); };
function texts(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (node.textContent) out.push(node.textContent);
  for (const child of node.children || []) texts(child, out);
  return out;
}
function buttons(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (node.tag === 'button') out.push(node);
  for (const child of node.children || []) buttons(child, out);
  return out;
}
const summary = (id, extra) => ({ id, title: id, state: 'completed', updatedAt: '2026-11-30T05:00:00.000Z', lastReplyAt: null, readThrough: null, attention: null, ...extra });
function server(routes, log = []) {
  return async (path, options = {}) => {
    log.push({ path, method: options.method || 'GET', body: options.body && JSON.parse(JSON.stringify(options.body)), csrfRetry: options.csrfRetry });
    const route = routes[`${options.method || 'GET'} ${path}`];
    if (!route) throw Object.assign(new Error('없는 경로'), { status: 404 });
    return typeof route === 'function' ? route(options) : route;
  };
}

test('목록을 확인 필요·진행 중·최근 대화로 나누고 확인 필요 수를 배지와 접근성 이름에 단다', async () => {
  const chats = [summary('rchat_00000000-0000-4000-8000-000000000001', { attention: 'unread' }),
    summary('rchat_00000000-0000-4000-8000-000000000002', { state: 'blocked', attention: 'blocked' }),
    summary('rchat_00000000-0000-4000-8000-000000000003', { state: 'unknown', attention: 'unknown' }),
    summary('rchat_00000000-0000-4000-8000-000000000004', { state: 'running', progress: '자료를 확인하는 중' }),
    summary('rchat_00000000-0000-4000-8000-000000000005', { state: 'queued' }),
    summary('rchat_00000000-0000-4000-8000-000000000006')];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats } });
  const { nodes, app } = fixture(call);
  await app.check(call); await flush();
  assert.equal(nodes['holicii-open'].hidden, false);
  assert.equal(nodes['holicii-badge'].textContent, '3');
  assert.equal(nodes['holicii-open']['aria-label'], '홀릭이 열기, 확인 필요 3');
  nodes['holicii-open'].click(); await flush();
  const side = nodes['holicii-side'].children;
  assert.equal(side[0].textContent, '새 업무');
  const headings = side.filter((node) => node.className === 'woni-side-heading').map((node) => node.textContent);
  assert.deepEqual(headings, ['확인이 필요한 일 · 3', '진행 중 · 2', '최근 대화']);
  const order = side.filter((node) => node.dataset.side?.startsWith('rchat_')).map((node) => node.dataset.side.slice(-1));
  assert.deepEqual(order, ['1', '2', '3', '4', '5', '6']);
  assert.ok(texts(side.find((node) => node.dataset.side?.endsWith('4'))).some((text) => text.startsWith('자료를 확인하는 중')));
  // 업무 분류 필터 칩은 1단계에 없다.
  assert.ok(!texts(nodes['holicii-side']).includes('외부채널'));
});

test('새 업무는 pending을 먼저 저장하고 한 번만 보내며, 실패하면 같은 request_id·같은 본문으로만 다시 보낸다', async () => {
  const log = []; let attempts = 0, listed = [];
  const call = server({
    'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': () => ({ chats: listed }),
    'POST /api/holicii': () => {
      attempts++;
      assert.ok(storage.get(PENDING), '보내기 전에 sessionStorage에 남긴다');
      if (attempts === 1) throw new Error('응답이 늦어 기다리기를 멈췄습니다.');  // 상태 코드 없음: 전달됐을 수 있다
      return { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: true };
    },
    // 첫 전송은 홀릭이에 닿지 않았다: 다시 보내 접수되기 전까지 그 대화는 없다.
    [`GET /api/holicii/chat?id=${CHAT}`]: () => { if (attempts < 2) throw Object.assign(new Error('RYAN_APP_CHAT_NOT_FOUND'), { status: 404 });
      return { id: CHAT, title: '새 업무', state: 'queued', readThrough: null, attention: null,
        messages: [{ requestId: REQUEST, text: '이번 행사 들어갈 만해?', at: '2026-11-30T05:00:00.000Z', state: 'queued' }] }; },
  }, log);
  const storage = new Map();
  const { nodes, app } = fixture(call, { storage });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '이번 행사 들어갈 만해?';
  nodes['holicii-form'].requestSubmit(); await flush();
  const posts = () => log.filter((item) => item.method === 'POST');
  assert.equal(posts().length, 1);
  assert.deepEqual(posts()[0].body, { request_id: REQUEST, text: '이번 행사 들어갈 만해?' });
  assert.equal(posts()[0].csrfRetry, undefined, '보안 연결 만료는 api()가 새 토큰으로 같은 ID를 한 번 더 보낸다');
  assert.equal(nodes['holicii-input'].value, '');
  assert.ok(texts(nodes['holicii-messages']).includes('보낸 내용이 이미 전달됐을 수 있어요. 결과를 확인한 뒤 필요할 때만 다시 보내요.'));
  assert.equal(app.hasDraft(), true);
  // 대기 중에는 새로 보내지 않는다.
  nodes['holicii-input'].value = '다른 업무';
  nodes['holicii-form'].requestSubmit(); await flush();
  assert.equal(posts().length, 1);
  assert.equal(nodes['holicii-status'].textContent, '이전 업무의 전송 여부를 먼저 확인해 주세요.');
  nodes['holicii-input'].value = '';
  const resend = buttons(nodes['holicii-messages']).find((node) => node.textContent === '다시 보내기');
  resend.click(); await flush();
  assert.equal(posts().length, 2);
  assert.deepEqual(posts()[1].body, posts()[0].body);
  // 새 대화 id(rchat_<request_id>)가 목록과 상세에 나타나면 대기분을 지운다.
  listed = [summary(CHAT, { state: 'queued' })];
  await flush();
  assert.equal(storage.has(PENDING), false);
  assert.equal(app.hasDraft(), false);
  assert.ok(log.some((item) => item.path === `/api/holicii/chat?id=${CHAT}`));
  assert.ok(texts(nodes['holicii-messages']).includes('순서를 기다리고 있어요'));
});

test('보드·홀릭이가 확정 거절(4xx)하면 대기분을 지우고 문장을 입력창에 돌려놓는다', async () => {
  const call = server({
    'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] },
    'POST /api/holicii': () => { throw Object.assign(new Error('RYAN_APP_TEXT_TOO_LARGE'), { status: 413 }); },
  });
  const storage = new Map();
  const { nodes, app } = fixture(call, { storage });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '긴 업무';
  nodes['holicii-form'].requestSubmit(); await flush();
  assert.equal(storage.has(PENDING), false);
  assert.equal(nodes['holicii-input'].value, '긴 업무');
  assert.equal(nodes['holicii-status'].textContent, '보내지 못했어요. 업무 내용이 너무 길어요. 나눠서 보내 주세요.');
  assert.ok(!texts(nodes['holicii-messages']).some((text) => text.includes('전달됐을 수 있어요')));
});

test('8000바이트를 넘는 업무는 보내지 않고 알린다', async () => {
  const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] } }, log);
  const storage = new Map();
  const { nodes, app } = fixture(call, { storage });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '가'.repeat(2700);
  nodes['holicii-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, 0);
  assert.equal(storage.has(PENDING), false);
  assert.match(nodes['holicii-status'].textContent, /너무 길어요/);
});

test('대화의 상태 줄은 진행 문구·대기·결과 불명·시작 실패를 그대로 보여 주고, 이어 지시는 chat_id와 함께 보낸다', async () => {
  const log = []; let messages = [
    { requestId: SECOND, text: '첫 지시', at: '2026-11-30T05:00:00.000Z', state: 'unknown', error: 'NATIVE_HERMES_OUTCOME_UNKNOWN' },
    { requestId: 'aaaaaaaa-bbbb-4ccc-8ddd-000000000001', text: '둘째', at: '2026-11-30T05:01:00.000Z', state: 'blocked', error: 'NATIVE_HERMES_NOT_STARTED' },
    { requestId: 'aaaaaaaa-bbbb-4ccc-8ddd-000000000002', text: '셋째', at: '2026-11-30T05:02:00.000Z', state: 'running' },
    { requestId: 'aaaaaaaa-bbbb-4ccc-8ddd-000000000003', text: '넷째', at: '2026-11-30T05:03:00.000Z', state: 'running', progress: '쿠팡 가격을 보는 중' },
    { requestId: 'aaaaaaaa-bbbb-4ccc-8ddd-000000000004', text: '다섯째', at: '2026-11-30T05:04:00.000Z', state: 'queued' }];
  const call = server({
    'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': { chats: [summary(OLD_CHAT, { state: 'queued' })] },
    [`GET /api/holicii/chat?id=${OLD_CHAT}`]: () => ({ id: OLD_CHAT, title: '가격 확인', state: 'queued', readThrough: null, attention: 'unknown', messages }),
    'POST /api/holicii': ({ body }) => ({ chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: false }),
  }, log);
  const storage = new Map();
  const { nodes, app } = fixture(call, { storage, uuids: [REQUEST] });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-side'].children.find((node) => node.dataset.side === OLD_CHAT).click(); await flush();
  const shown = texts(nodes['holicii-messages']);
  for (const line of ['결과를 확인하지 못했어요. 자동으로 다시 실행하지 않았으니, 반영 여부를 확인한 뒤 필요하면 다시 보내 주세요.', '시작하지 못했어요(NATIVE_HERMES_NOT_STARTED)', '작업하고 있어요', '쿠팡 가격을 보는 중', '순서를 기다리고 있어요'])
    assert.ok(shown.includes(line), line);
  assert.equal(nodes['holicii-chips'].hidden, true);
  assert.equal(nodes['holicii-input'].placeholder, '홀릭이에게 이 업무 추가 지시');
  nodes['holicii-input'].value = '이어서 해 줘';
  nodes['holicii-form'].requestSubmit(); await flush();
  assert.deepEqual(log.find((item) => item.method === 'POST').body, { request_id: REQUEST, text: '이어서 해 줘', chat_id: OLD_CHAT });
  assert.equal(storage.has(PENDING), true, '상세에 나타나기 전까지는 남긴다');
  messages = [...messages, { requestId: REQUEST, text: '이어서 해 줘', at: '2026-11-30T05:05:00.000Z', state: 'queued' }];
  await app.check(call); await flush();
  assert.equal(storage.has(PENDING), false);
});

test('답을 보면 마지막 replyAt까지 한 번만 읽음으로 보내고 배지를 줄인다', async () => {
  const log = [];
  const replyAt = '2026-11-30T05:01:00.000Z';
  const call = server({
    'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': { chats: [summary(CHAT, { attention: 'unread', lastReplyAt: replyAt })] },
    [`GET /api/holicii/chat?id=${CHAT}`]: { id: CHAT, title: 't', state: 'completed', readThrough: null, attention: 'unread',
      messages: [{ requestId: REQUEST, text: 'q', at: '2026-11-30T05:00:00.000Z', state: 'completed', reply: '두 상품은 진행할 수 있어요.', replyAt }] },
    'POST /api/holicii/read': ({ body }) => ({ readThrough: body.through }),
  }, log);
  const { nodes, app, waiting } = fixture(call);
  await app.check(call); await flush();
  assert.equal(nodes['holicii-badge'].textContent, '1');
  nodes['holicii-open'].click(); await flush();
  nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  assert.ok(texts(nodes['holicii-messages']).includes('두 상품은 진행할 수 있어요.'));
  const reads = () => log.filter((item) => item.path === '/api/holicii/read');
  assert.deepEqual(reads().map((item) => item.body), [{ chat_id: CHAT, through: replyAt }]);
  assert.equal(nodes['holicii-badge'].hidden, true);
  // 다음 확인(서버 목록이 아직 unread여도)에서 같은 읽음을 다시 보내지 않는다.
  await app.check(call); await flush();
  assert.equal(reads().length, 1);
  assert.deepEqual(waiting(), [4000]);
});

test('폴링은 창이 열리면 4초, 진행 중이면 6초, 닫혀 있으면 30초다', async () => {
  let chats = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': () => ({ chats }) });
  const { nodes, app, waiting } = fixture(call);
  await app.check(call); await flush();
  assert.deepEqual(waiting(), [30000]);
  chats = [summary(CHAT, { state: 'running' })];
  await app.check(call); await flush();
  assert.deepEqual(waiting(), [6000]);
  nodes['holicii-open'].click(); await flush();
  assert.deepEqual(waiting(), [4000]);
});

test('빠른 시작 칩은 입력창에 문장을 채울 뿐 보내지 않는다', async () => {
  const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] } }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  const chip = nodes['holicii-chips'].children.find((node) => node.textContent === '외부채널 MD');
  assert.deepEqual(nodes['holicii-chips'].children.map((node) => node.textContent), ['외부채널 MD', '이번 주 행사', '가격·재고 확인']);
  nodes['holicii-input'].value = '브랜드위크 회신';
  chip.click(); chip.click();
  assert.equal(nodes['holicii-input'].value, '외부채널 MD 업무: 브랜드위크 회신');
  assert.equal(log.filter((item) => item.method === 'POST').length, 0);
  assert.equal(nodes['holicii-chips'].hidden, false);
});

test('잠그면 대화·대기분(sessionStorage 포함)·입력·배지를 모두 지우고 창을 닫는다', async () => {
  const storage = new Map([[PENDING, JSON.stringify({ request_id: REQUEST, text: '대기 중인 업무' })]]);
  // 목록에는 다른 대화만 있다(rchat_<대기 request_id>가 보이면 대기분은 접수된 것으로 지운다).
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [summary(OLD_CHAT, { attention: 'unread' })] } });
  const { nodes, app, waiting } = fixture(call, { storage });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  assert.equal(app.hasDraft(), true);
  assert.ok(texts(nodes['holicii-messages']).includes('대기 중인 업무'));
  nodes['holicii-input'].value = '초안';
  app.lock();
  assert.equal(storage.has(PENDING), false);
  assert.equal(app.hasDraft(), false);
  assert.equal(nodes['holicii-input'].value, '');
  assert.equal(nodes['holicii-dialog'].open, false);
  assert.equal(nodes['holicii-open'].hidden, true);
  assert.equal(nodes['holicii-badge'].hidden, true);
  assert.deepEqual(nodes['holicii-messages'].children, []);
  assert.deepEqual(nodes['holicii-side'].children, []);
  assert.deepEqual(waiting(), []);
});

test('한글 조합 중 Enter는 보내지 않고, 조합이 끝난 Enter는 보낸다', async () => {
  const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] },
    'POST /api/holicii': { chatId: CHAT, requestId: REQUEST, state: 'queued', duplicate: false } }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  const input = nodes['holicii-input'];
  input.value = '행사';
  let prevented = false;
  input.listeners.keydown({ key: 'Enter', isComposing: true, keyCode: 229, preventDefault() { prevented = true; } }); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, 0);
  assert.equal(prevented, false);
  input.listeners.keydown({ key: 'Enter', isComposing: false, keyCode: 13, preventDefault() { prevented = true; } }); await flush();
  assert.equal(log.filter((item) => item.method === 'POST').length, 1);
});

test('홀릭이 연결이 없거나 확인에 실패하면 버튼을 숨긴다', async () => {
  for (const call of [server({ 'GET /api/holicii?availability=1': { enabled: false } }), server({})]) {
    const { nodes, app } = fixture(call);
    await app.check(call); await flush();
    assert.equal(nodes['holicii-open'].hidden, true);
  }
});

test('변화 없는 폴링에서는 대화 말풍선을 다시 만들지 않는다', async () => {
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [summary(CHAT)] },
    [`GET /api/holicii/chat?id=${CHAT}`]: { id: CHAT, title: 't', state: 'completed', readThrough: '2026-11-30T05:01:00.000Z', attention: null,
      messages: [{ requestId: REQUEST, text: 'q', at: '2026-11-30T05:00:00.000Z', state: 'completed', reply: '답', replyAt: '2026-11-30T05:01:00.000Z' }] } });
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-side'].children.find((node) => node.dataset.side === CHAT).click(); await flush();
  const first = nodes['holicii-messages'].children;
  assert.equal(first.length, 2);
  await app.check(call); await flush();
  assert.equal(nodes['holicii-messages'].children, first);
});

// 기디언 사후 검토(93844771) 재현 시나리오.
const A = 'rchat_00000000-0000-4000-8000-00000000000a', B = 'rchat_00000000-0000-4000-8000-00000000000b';
const thread = (id) => ({ id, title: id, state: 'completed', readThrough: null, attention: null,
  messages: [{ requestId: '00000000-0000-4000-8000-0000000000a1', text: '앞 요청', at: '2026-11-30T05:00:00.000Z', state: 'completed',
    reply: '앞 답', replyAt: '2026-11-30T05:01:00.000Z' }] });
const sideButton = (nodes, id) => nodes['holicii-side'].children.find((node) => node.dataset.side === id);

test('대화를 옮기면 입력 중인 초안은 그 대화에 남고 다른 대화로 보내지지 않는다', async () => {
  const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [summary(A), summary(B)] },
    [`GET /api/holicii/chat?id=${A}`]: thread(A), [`GET /api/holicii/chat?id=${B}`]: thread(B),
    'POST /api/holicii/read': (options) => ({ readThrough: options.body.through }),
    'POST /api/holicii': (options) => ({ chatId: options.body.chat_id, requestId: options.body.request_id, state: 'queued', duplicate: false }) }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  sideButton(nodes, A).click(); await flush();
  nodes['holicii-input'].value = 'A에만 보낼 지시';
  sideButton(nodes, B).click(); await flush();
  assert.equal(nodes['holicii-input'].value, '');
  nodes['holicii-form'].requestSubmit(); await flush();
  assert.equal(log.filter((item) => item.path === '/api/holicii' && item.method === 'POST').length, 0);
  sideButton(nodes, A).click(); await flush();
  assert.equal(nodes['holicii-input'].value, 'A에만 보낼 지시');
  nodes['holicii-form'].requestSubmit(); await flush();
  const sent = log.filter((item) => item.path === '/api/holicii' && item.method === 'POST');
  assert.deepEqual(sent.map((item) => [item.body.chat_id, item.body.text]), [[A, 'A에만 보낼 지시']]);
});

test('새 업무 접수를 기다리는 동안 입력한 다른 업무는 첫 대화로 옮겨 가지 않는다', async () => {
  const log = []; let listed = [], resolvePost;
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': () => ({ chats: listed }),
    [`GET /api/holicii/chat?id=${CHAT}`]: thread(CHAT),
    'POST /api/holicii': (options) => new Promise((resolve) => { resolvePost = () => resolve({ chatId: `rchat_${options.body.request_id}`,
      requestId: options.body.request_id, state: 'queued', duplicate: false }); }) }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '첫 업무';
  nodes['holicii-form'].requestSubmit(); await flush();
  nodes['holicii-input'].value = '별개 업무';
  listed = [summary(CHAT)]; resolvePost(); await flush();
  assert.equal(nodes['holicii-subject'].textContent, '새 업무');
  nodes['holicii-form'].requestSubmit(); await flush();
  const sent = log.filter((item) => item.path === '/api/holicii' && item.method === 'POST');
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.chat_id, undefined);
  assert.equal(sent[1].body.text, '별개 업무');
});

const replyNode = (nodes) => nodes['holicii-messages'].children.find((node) => texts(node).includes('앞 답'));
async function readScene(scroll, reply) {
  const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [summary(A, { attention: 'unread', lastReplyAt: '2026-11-30T05:01:00.000Z' })] },
    [`GET /api/holicii/chat?id=${A}`]: thread(A), 'POST /api/holicii/read': (options) => ({ readThrough: options.body.through }) }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  const box = nodes['holicii-messages'];
  box.scrollHeight = 1000; box.clientHeight = 100; box.dataset.loaded = '1';
  // 화면 좌표: 메시지 영역은 머리글(60px) 아래 100px 높이, 답은 스크롤 영역 안 offsetTop 위치.
  // 위치를 정하기 전 첫 그리기에서는 답 좌표가 없어 읽음을 보내지 않는다.
  let top = scroll;
  Object.defineProperty(box, 'scrollTop', { get: () => top, set: () => {}, configurable: true });
  box.getBoundingClientRect = () => ({ top: 60, bottom: 160 });
  sideButton(nodes, A).click(); await flush();
  const node = replyNode(nodes);
  node.getBoundingClientRect = () => ({ top: 60 + reply.offsetTop - top, bottom: 60 + reply.offsetTop + reply.offsetHeight - top });
  const reads = () => log.filter((item) => item.path === '/api/holicii/read').map((item) => item.body);
  return { nodes, reads, scrollTo: async (value) => { top = value; box.listeners.scroll(); await flush(); } };
}

test('마지막 답 말풍선의 끝이 화면에 들어올 때만 읽음을 보낸다', async () => {
  const { nodes, reads, scrollTo } = await readScene(0, { offsetTop: 880, offsetHeight: 100 });
  await scrollTo(0);
  assert.deepEqual(reads(), []);
  await scrollTo(900);
  assert.deepEqual(reads(), [{ chat_id: A, through: '2026-11-30T05:01:00.000Z' }]);
  assert.equal(nodes['holicii-badge'].hidden, true);
});

test('목록 끝 근처라도 마지막 답이 화면 밖이면 읽음을 보내지 않는다', async () => {
  const { reads, scrollTo } = await readScene(0, { offsetTop: 500, offsetHeight: 100 });
  await scrollTo(0);
  assert.deepEqual(reads(), []);
  await scrollTo(930);
  assert.deepEqual(reads(), []);
});

test('아래에 긴 대기 지시가 있어도 마지막 답이 다 보이면 읽음을 보낸다', async () => {
  const { reads, scrollTo } = await readScene(0, { offsetTop: 200, offsetHeight: 100 });
  await scrollTo(250);
  assert.deepEqual(reads(), [{ chat_id: A, through: '2026-11-30T05:01:00.000Z' }]);
});

test('목록 조회가 실패해도 새 업무 접수를 그 대화 상세로 확인해 다음 업무를 보낼 수 있다', async () => {
  const log = []; let accepted = false;
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': () => { throw Object.assign(new Error('HOLICII_UNAVAILABLE'), { status: 503 }); },
    [`GET /api/holicii/chat?id=${CHAT}`]: () => { if (!accepted) throw Object.assign(new Error('RYAN_APP_CHAT_NOT_FOUND'), { status: 404 });
      return { id: CHAT, title: '첫 업무', state: 'queued', readThrough: null, attention: null,
        messages: [{ requestId: REQUEST, text: '첫 업무', at: '2026-11-30T05:00:00.000Z', state: 'queued' }] }; },
    'POST /api/holicii': (options) => { accepted = true; return { chatId: `rchat_${options.body.request_id}`, requestId: options.body.request_id, state: 'queued', duplicate: false }; } }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '첫 업무';
  nodes['holicii-form'].requestSubmit();
  nodes['holicii-input'].value = '별개 업무';
  await flush();
  nodes['holicii-form'].requestSubmit(); await flush();
  const sent = log.filter((item) => item.path === '/api/holicii' && item.method === 'POST');
  assert.deepEqual(sent.map((item) => [item.body.chat_id, item.body.text]), [[undefined, '첫 업무'], [undefined, '별개 업무']]);
});

test('응답이 유실되고 목록이 실패해도 상세로 접수를 확인하면 그 대화를 연다', async () => {
  let accepted = false;
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true },
    'GET /api/holicii': () => { throw Object.assign(new Error('HOLICII_UNAVAILABLE'), { status: 503 }); },
    [`GET /api/holicii/chat?id=${CHAT}`]: () => { if (!accepted) throw Object.assign(new Error('RYAN_APP_CHAT_NOT_FOUND'), { status: 404 });
      return { id: CHAT, title: '첫 업무', state: 'running', readThrough: null, attention: null,
        messages: [{ requestId: REQUEST, text: '첫 업무', at: '2026-11-30T05:00:00.000Z', state: 'running', progress: '자료 확인 중' }] }; },
    'POST /api/holicii': () => { accepted = true; throw new Error('응답 유실'); } });
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '첫 업무';
  nodes['holicii-form'].requestSubmit(); await flush(); await flush();
  assert.equal(nodes['holicii-subject'].textContent, '첫 업무');
  assert.ok(texts(nodes['holicii-messages']).includes('자료 확인 중'));
  assert.equal(app.hasDraft(), false);
});

test('응답 유실 뒤 다시 보내기에서 429가 와도 같은 request_id를 지키고 거절로 처리하지 않는다', async () => {
  const log = []; let attempts = 0;
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': () => { throw Object.assign(new Error('HOLICII_UNAVAILABLE'), { status: 503 }); },
    'POST /api/holicii': (options) => {
      attempts++;
      if (attempts === 1) throw new Error('응답 유실');
      if (attempts === 2) throw Object.assign(new Error('RATE_LIMIT'), { status: 429 });
      return { chatId: `rchat_${options.body.request_id}`, requestId: options.body.request_id, state: 'queued', duplicate: true };
    } }, log);
  const { nodes, app } = fixture(call);
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '가격 바꿔줘';
  nodes['holicii-form'].requestSubmit(); await flush();
  const resend = () => buttons(nodes['holicii-messages']).find((node) => node.textContent === '다시 보내기').click();
  resend(); await flush();
  assert.equal(nodes['holicii-input'].value, '');
  assert.equal(app.hasDraft(), true);
  resend(); await flush();
  const ids = log.filter((item) => item.path === '/api/holicii' && item.method === 'POST').map((item) => item.body.request_id);
  assert.deepEqual(ids, [REQUEST, REQUEST, REQUEST]);
});

// 작업 중지·경과 시간(홀릭이 계약 2026-12-01).
const STOP_A = '00000000-0000-4000-8000-0000000000c1', STOP_B = '00000000-0000-4000-8000-0000000000c2';
const ago = (seconds) => new Date(Date.now() - seconds * 1000).toISOString();
function stopScene(messages, routes = {}, options = {}) {
  const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [summary(OLD_CHAT, { state: 'running' })] },
    [`GET /api/holicii/chat?id=${OLD_CHAT}`]: () => ({ id: OLD_CHAT, title: '가격 확인', state: 'running', readThrough: null, attention: null,
      messages: typeof messages === 'function' ? messages() : messages }), ...routes }, log);
  const scene = fixture(call, options);
  return { ...scene, log, call, async open() {
    await scene.app.check(call); scene.nodes['holicii-open'].click(); await flush();
    sideButton(scene.nodes, OLD_CHAT).click(); await flush();
  } };
}
const stopButtons = (nodes) => buttons(nodes['holicii-messages']).filter((node) => node.className === 'holicii-stop');
const stopPosts = (log) => log.filter((item) => item.path === '/api/holicii/stop');

test('중지 버튼은 첫 비종착 메시지(running·queued) 아래에 하나만 나오고 확인 뒤 그 request_id로 보낸다', async () => {
  // 실행 중 A 뒤에 대기 B가 있으면 대상은 A(계약 12-01 정정: 첫 번째 비종착 메시지). A를 중지하면 B는 서버가 함께 보류한다.
  let messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running', startedAt: ago(5) },
    { requestId: STOP_B, text: '둘째 지시', at: '2026-12-01T05:01:00.000Z', state: 'queued' }];
  const asked = [];
  const { nodes, log, open, app, call } = stopScene(() => messages, {
    'POST /api/holicii/stop': ({ body }) => ({ requestId: body.request_id, state: 'stopping' }) },
    { confirm: (text) => { asked.push(text); return asked.length > 1; } });
  await open();
  assert.equal(stopButtons(nodes).length, 1);
  const rows = nodes['holicii-messages'].children;
  assert.ok(texts(rows[1]).includes('중지'), '실행 중인 첫 메시지의 상태 줄 아래');
  assert.ok(!texts(rows[3]).includes('중지'));
  stopButtons(nodes)[0].click(); await flush();
  assert.deepEqual(asked, ['중지할까요? 진행 중인 작업이 일부 반영됐을 수 있어요.']);
  assert.equal(stopPosts(log).length, 0, '취소하면 보내지 않는다');
  stopButtons(nodes)[0].click(); await flush();
  assert.deepEqual(stopPosts(log).map((item) => item.body), [{ request_id: STOP_A }]);
  assert.ok(texts(nodes['holicii-messages']).includes('중지하는 중…'));
  assert.equal(stopButtons(nodes).length, 0, '중지 신호를 보낸 뒤에는 버튼을 다시 띄우지 않는다');
  messages = [{ ...messages[0], state: 'unknown', error: 'RYAN_APP_STOPPED' }, { ...messages[1], state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' }];
  await app.check(call); await flush();
  assert.ok(texts(nodes['holicii-messages']).includes('중지됨 — 일부 반영됐을 수 있어요. 결과를 확인해 주세요.'));
  assert.ok(texts(nodes['holicii-messages']).includes('앞 작업을 중지해서 보내지 않았어요.'));
  assert.equal(stopButtons(nodes).length, 0, '끝난 대화에는 버튼이 없다');
  // 대기 글만 남아 있으면 그 글이 대상이다(blocked + RYAN_APP_STOPPED 문구).
  messages = [{ ...messages[0], state: 'completed', reply: '끝', replyAt: '2026-12-01T05:02:00.000Z' }, { ...messages[1], state: 'queued', error: undefined }];
  await app.check(call); await flush();
  assert.ok(texts(nodes['holicii-messages'].children[3]).includes('중지'));
  messages = [messages[0], { ...messages[1], state: 'blocked', error: 'RYAN_APP_STOPPED' }];
  await app.check(call); await flush();
  assert.ok(texts(nodes['holicii-messages']).includes('시작 전에 중지했어요.'));
  assert.equal(stopButtons(nodes).length, 0);
});

test('중지 응답이 429·연결 오류면 결과 불명으로 같은 request_id만 다시 보내고, 확정 거절은 알린다', async () => {
  let attempts = 0;
  const messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running' }];
  const { nodes, log, open } = stopScene(messages, { 'POST /api/holicii/stop': ({ body }) => {
    attempts++;
    if (attempts === 1) throw Object.assign(new Error('RATE_LIMIT'), { status: 429 });
    if (attempts === 2) throw new Error('응답 유실');
    if (attempts === 3) throw Object.assign(new Error('RYAN_APP_MESSAGE_NOT_FOUND'), { status: 404 });
    return { requestId: body.request_id, state: 'stopping' };
  } });
  await open();
  stopButtons(nodes)[0].click(); await flush();
  assert.ok(texts(nodes['holicii-messages']).includes('중지 요청이 전달됐는지 확인하지 못했어요.'));
  const retry = () => buttons(nodes['holicii-messages']).find((node) => node.textContent === '다시 중지');
  retry().click(); await flush();
  retry().click(); await flush();
  assert.equal(nodes['holicii-status'].textContent, '중지하지 못했어요. 메시지를 찾지 못했어요.');
  stopButtons(nodes)[0].click(); await flush();
  assert.deepEqual(stopPosts(log).map((item) => item.body.request_id), [STOP_A, STOP_A, STOP_A, STOP_A]);
  assert.ok(texts(nodes['holicii-messages']).includes('중지하는 중…'));
  assert.equal(stopButtons(nodes).length, 0);
});

test('중지 결과가 not_running·final이면 그 사실을 알린다', async () => {
  for (const [state, line] of [['not_running', '지금은 끊을 수 있는 실행이 없어요. 결과를 확인하고 있어요.'], ['final', '이미 끝난 작업이에요.']]) {
    const messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running' }];
    const { nodes, open } = stopScene(messages, { 'POST /api/holicii/stop': ({ body }) => ({ requestId: body.request_id, state }) });
    await open();
    stopButtons(nodes)[0].click(); await flush();
    assert.equal(nodes['holicii-status'].textContent, line);
  }
});

// 다시 보내기 ID는 원본 request_id에서 정해진다(SHA-256("holicii-resend:"+원본) → UUID v4 모양, 라이언원 앱과 같은 식).
// 기대값은 python3 hashlib으로 따로 뽑은 값이다.
const RESEND_B = 'a1d82883-e9dd-4d8c-8222-ce03008d751d';
const stoppedPair = (extra = []) => [
  { requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'unknown', error: 'RYAN_APP_STOPPED' },
  { requestId: STOP_B, text: '보류된 지시', at: '2026-12-01T05:01:00.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' }, ...extra];
const resendButton = (nodes) => buttons(nodes['holicii-messages'].children[3] || {}).find((node) => node.textContent === '다시 보내기');
const resendPosts = (log) => log.filter((item) => item.path === '/api/holicii' && item.method === 'POST');

test('중지된 차례는 계약 문구로 보이고, 앞 작업 중지로 보류된 글은 원본에서 정해진 request_id로 다시 보낸다', async () => {
  let messages = stoppedPair();
  const { nodes, log, open, app, call } = stopScene(() => messages, {
    'POST /api/holicii': ({ body }) => ({ chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: false }) }, { uuids: [REQUEST] });
  await open();
  const shown = texts(nodes['holicii-messages']);
  assert.ok(shown.includes('중지됨 — 일부 반영됐을 수 있어요. 결과를 확인해 주세요.'));
  assert.ok(shown.includes('앞 작업을 중지해서 보내지 않았어요.'));
  assert.equal(stopButtons(nodes).length, 0);
  nodes['holicii-input'].value = '쓰던 초안';
  resendButton(nodes).click(); await flush();
  assert.deepEqual(resendPosts(log).map((item) => item.body), [{ request_id: RESEND_B, text: '보류된 지시', chat_id: OLD_CHAT }]);
  assert.equal(nodes['holicii-input'].value, '쓰던 초안', '입력 중인 초안은 건드리지 않는다');
  assert.equal(resendButton(nodes), undefined, '보내는 동안 원본 버튼은 숨긴다');
  messages = stoppedPair([{ requestId: RESEND_B, text: '보류된 지시', at: '2026-12-01T05:03:00.000Z', state: 'queued' }]);
  await app.check(call); await flush();
  assert.equal(resendButton(nodes), undefined, '다시 보낸 글이 서버에 있으면 버튼을 띄우지 않는다');
});

test('다시 보낸 글이 서버에 있으면 새로고침 뒤에도 원본의 다시 보내기를 되살리지 않는다', async () => {
  // 접수 확인으로 전송 대기분은 지워졌고(새 탭·새로고침), 서버 대화에는 파생 ID 글이 있다.
  const messages = stoppedPair([{ requestId: RESEND_B, text: '보류된 지시', at: '2026-12-01T05:03:00.000Z', state: 'running' }]);
  const { nodes, log, open } = stopScene(messages, {
    'POST /api/holicii': ({ body }) => ({ chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: true }) });
  await open();
  assert.ok(texts(nodes['holicii-messages']).includes('앞 작업을 중지해서 보내지 않았어요.'));
  assert.equal(resendButton(nodes), undefined);
  assert.equal(resendPosts(log).length, 0);
});

test('서로 다른 화면(새로고침·다른 기기)에서 다시 보내도 같은 request_id가 나간다', async () => {
  const sent = [];
  for (let round = 0; round < 2; round++) {
    const { nodes, log, open } = stopScene(stoppedPair(), {
      'POST /api/holicii': ({ body }) => ({ chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: round > 0 }) },
      { uuids: [round ? SECOND : REQUEST] });
    await open();
    resendButton(nodes).click(); await flush();
    sent.push(...resendPosts(log).map((item) => item.body.request_id));
  }
  assert.deepEqual(sent, [RESEND_B, RESEND_B]);
});

test('다시 보내기가 확정 거절되면 초안을 건드리지 않고 안내만 띄우며, 같은 파생 request_id로 다시 시도할 수 있다', async () => {
  let attempts = 0;
  const storage = new Map();
  const { nodes, log, open } = stopScene(stoppedPair(), { 'POST /api/holicii': ({ body }) => {
    attempts++;
    if (attempts <= 2) throw Object.assign(new Error('csrf_expired'), { status: 403 });
    return { chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: false };
  } }, { storage, uuids: [REQUEST, SECOND] });
  await open();
  nodes['holicii-input'].value = '쓰던 초안';
  resendButton(nodes).click(); await flush();
  assert.equal(nodes['holicii-input'].value, '쓰던 초안', '거절돼도 초안에 원문을 붙이지 않는다');
  assert.ok(nodes['holicii-status'].textContent.startsWith('다시 보내지 못했어요.'), nodes['holicii-status'].textContent);
  assert.equal(storage.has(PENDING), false);
  assert.ok(resendButton(nodes), '원본 버튼이 다시 보인다');
  resendButton(nodes).click(); await flush();
  assert.equal(nodes['holicii-input'].value, '쓰던 초안', '반복해도 쌓이지 않는다');
  resendButton(nodes).click(); await flush();
  assert.deepEqual(resendPosts(log).map((item) => item.body), Array(3).fill({ request_id: RESEND_B, text: '보류된 지시', chat_id: OLD_CHAT }),
    '같은 파생 ID·같은 본문, 내부 표시 칸은 보내지 않는다');
  assert.equal(nodes['holicii-input'].value, '쓰던 초안');
});

test('이전 방식(무작위 ID)으로 이미 다시 보낸 원본은 뒤에 같은 본문 글이 있으면 버튼을 숨긴다', async () => {
  const LEGACY = '99999999-8888-4777-8666-555555555555';
  const later = (text) => ({ requestId: LEGACY, text, at: '2026-12-01T05:03:00.000Z', state: 'completed', reply: '끝', replyAt: '2026-12-01T05:04:00.000Z' });
  const { nodes, log, open } = stopScene(stoppedPair([later('보류된 지시')]));
  await open();
  assert.ok(texts(nodes['holicii-messages']).includes('앞 작업을 중지해서 보내지 않았어요.'));
  assert.equal(resendButton(nodes), undefined);
  assert.equal(resendPosts(log).length, 0);
  // 본문이 다르거나 원본보다 앞에 있는 같은 본문은 다시 보낸 것으로 보지 않는다.
  for (const messages of [stoppedPair([later('보류된 지시 ')]), [{ ...later('보류된 지시'), at: '2026-12-01T04:00:00.000Z' }, ...stoppedPair()]]) {
    const scene = stopScene(messages);
    await scene.open();
    const row = scene.nodes['holicii-messages'].children.find((node) => texts(node).includes('앞 작업을 중지해서 보내지 않았어요.'));
    assert.ok(buttons(row).some((node) => node.textContent === '다시 보내기'));
  }
});

test('다시 보내기 결과가 불명이면 원본 버튼은 숨기고 같은 파생 request_id로만 다시 보낸다', async () => {
  let attempts = 0;
  const storage = new Map();
  const { nodes, log, open } = stopScene(stoppedPair(), { 'POST /api/holicii': ({ body }) => {
    attempts++;
    if (attempts === 1) throw Object.assign(new Error('RATE_LIMIT'), { status: 429 });
    return { chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: true };
  } }, { storage, uuids: [REQUEST] });
  await open();
  resendButton(nodes).click(); await flush();
  assert.equal(resendButton(nodes), undefined, '원본 버튼은 숨긴다');
  assert.ok(texts(nodes['holicii-messages']).includes('보낸 내용이 이미 전달됐을 수 있어요. 결과를 확인한 뒤 필요할 때만 다시 보내요.'));
  // 같은 탭 새로고침: 전송 대기분은 sessionStorage에 남아 있다.
  const reloaded = stopScene(stoppedPair(), { 'POST /api/holicii': ({ body }) => ({ chatId: OLD_CHAT, requestId: body.request_id, state: 'queued', duplicate: true }) },
    { storage, uuids: [SECOND] });
  await reloaded.open();
  assert.equal(resendButton(reloaded.nodes), undefined);
  buttons(reloaded.nodes['holicii-messages']).find((node) => node.textContent === '다시 보내기').click(); await flush();
  assert.deepEqual([...resendPosts(log), ...resendPosts(reloaded.log)].map((item) => item.body.request_id), [RESEND_B, RESEND_B]);
});

test('중지 응답이 늦게 와도 그사이 옮겨 간 다른 대화의 안내 줄에는 쓰지 않는다', async () => {
  const OTHER_CHAT = 'rchat_bbbbbbbb-cccc-4ddd-8eee-ffffffffffff';
  let answer;
  const messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running' }];
  const { nodes, log, open } = stopScene(messages, {
    'GET /api/holicii': { chats: [summary(OLD_CHAT, { state: 'running' }), summary(OTHER_CHAT, { state: 'running' })] },
    [`GET /api/holicii/chat?id=${OTHER_CHAT}`]: { id: OTHER_CHAT, title: '다른 일', state: 'running', readThrough: null, attention: null,
      messages: [{ requestId: STOP_B, text: '다른 지시', at: '2026-12-01T05:00:00.000Z', state: 'running' }] },
    'POST /api/holicii/stop': () => new Promise((resolve) => { answer = resolve; }) });
  await open();
  stopButtons(nodes)[0].click(); await flush();
  sideButton(nodes, OTHER_CHAT).click(); await flush();
  answer({ requestId: STOP_A, state: 'final' }); await flush();
  assert.equal(nodes['holicii-status'].textContent, '', 'A의 결과가 B 머리글에 나오지 않는다');
  assert.equal(stopButtons(nodes).length, 1, 'B의 중지 버튼은 그대로다');
  assert.deepEqual(stopPosts(log).map((item) => item.body.request_id), [STOP_A]);
});

test('stopped·stopping 응답 뒤에는 상세에서 그 글이 끝날 때까지 중지 버튼을 다시 띄우지 않는다', async () => {
  for (const state of ['stopped', 'stopping']) {
    let messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'queued' }];
    const { nodes, open, app, call } = stopScene(() => messages, { 'POST /api/holicii/stop': ({ body }) => ({ requestId: body.request_id, state }) });
    await open();
    stopButtons(nodes)[0].click(); await flush();
    assert.equal(stopButtons(nodes).length, 0, state);
    assert.ok(texts(nodes['holicii-messages']).includes('중지하는 중…'), state);
    await app.check(call); await flush();  // 아직 서버 상세는 queued
    assert.equal(stopButtons(nodes).length, 0, state);
    messages = [{ ...messages[0], state: 'blocked', error: 'RYAN_APP_STOPPED' }];
    await app.check(call); await flush();
    assert.ok(texts(nodes['holicii-messages']).includes('시작 전에 중지했어요.'), state);
    assert.ok(!texts(nodes['holicii-messages']).includes('중지하는 중…'), state);
  }
});

test('200인데 본문이 비었거나 state가 없는 중지 응답은 결과 불명으로 보고 같은 request_id로만 다시 중지한다', async () => {
  for (const empty of [{}, { requestId: STOP_A }, { requestId: STOP_B, state: 'stopping' }]) {
    let attempts = 0;
    const messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running' }];
    const { nodes, log, open } = stopScene(messages, { 'POST /api/holicii/stop': ({ body }) => (++attempts === 1 ? empty : { requestId: body.request_id, state: 'stopping' }) });
    await open();
    stopButtons(nodes)[0].click(); await flush();
    assert.ok(texts(nodes['holicii-messages']).includes('중지 요청이 전달됐는지 확인하지 못했어요.'), JSON.stringify(empty));
    buttons(nodes['holicii-messages']).find((node) => node.textContent === '다시 중지').click(); await flush();
    assert.deepEqual(stopPosts(log).map((item) => item.body.request_id), [STOP_A, STOP_A]);
    assert.ok(texts(nodes['holicii-messages']).includes('중지하는 중…'));
  }
});

test('실행 중 표시는 startedAt 기준 경과 시간을 1초마다 글자만 바꾸고, startedAt이 없으면 생략한다', async () => {
  const messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running', progress: '쿠팡 가격을 보는 중', startedAt: ago(192) }];
  const { nodes, open, waiting, fire } = stopScene(messages);
  await open();
  const row = nodes['holicii-messages'].children[1];
  assert.equal(texts(row.children[1]).join(''), '작업 중 · 3분 12초 · 쿠팡 가격을 보는 중');
  assert.deepEqual(waiting().sort(), [1000, 4000], '서버 조회 4초는 그대로, 화면 갱신만 1초');
  const before = nodes['holicii-messages'].children;
  const find = (item) => item?.className === 'holicii-elapsed' ? item : (item?.children || []).map(find).find(Boolean);
  const node = find(row.children[1]);
  node.started = Date.now() - 253000;  // 시간이 흐른 것으로 두고 같은 노드의 글자가 바뀌는지 본다
  fire(1000);
  assert.equal(node.textContent, '4분 13초');
  assert.equal(nodes['holicii-messages'].children, before, '말풍선을 다시 만들지 않는다');
  nodes['holicii-dialog'].close();
  assert.ok(!waiting().includes(1000), '창을 닫으면 1초 갱신을 멈춘다');
  // 구버전 서버: startedAt 없음 → 기존 진행 문구만.
  const old = stopScene([{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'running', progress: '쿠팡 가격을 보는 중' }]);
  await old.open();
  assert.ok(texts(old.nodes['holicii-messages']).includes('쿠팡 가격을 보는 중'));
  assert.ok(!texts(old.nodes['holicii-messages']).some((text) => text.startsWith('작업 중 ·')));
  assert.ok(!old.waiting().includes(1000));
});

test('응답 유실 뒤 같은 ID 재시도가 CSRF 만료(403 csrf_expired)로 거절돼도 대기분을 지우지 않고 같은 ID로만 다시 보낸다', async () => {
  let attempts = 0; const log = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] },
    'POST /api/holicii': ({ body }) => {
      attempts++;
      if (attempts === 1) throw new Error('응답 유실');  // 접수됐을 수 있다
      if (attempts === 2) throw Object.assign(new Error('보안 연결을 갱신한 뒤 다시 시도해 주세요.'), { status: 403, code: 'csrf_expired' });
      return { chatId: CHAT, requestId: body.request_id, state: 'queued', duplicate: true };
    } }, log);
  const storage = new Map();
  const { nodes, app } = fixture(call, { storage });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  nodes['holicii-input'].value = '이번 행사 들어갈 만해?';
  nodes['holicii-form'].requestSubmit(); await flush();
  const again = () => buttons(nodes['holicii-messages']).find((node) => node.textContent === '다시 보내기');
  again().click(); await flush();
  assert.ok(storage.has(PENDING), 'CSRF 만료는 이번 시도만 거절한 것이다: 앞 시도의 접수 여부는 아직 모른다');
  assert.equal(nodes['holicii-input'].value, '', '초안으로 돌려놓지 않는다(새 ID로 다시 보내지 않게)');
  again().click(); await flush();
  const ids = log.filter((item) => item.path === '/api/holicii' && item.method === 'POST').map((item) => item.body.request_id);
  assert.deepEqual(ids, [REQUEST, REQUEST, REQUEST]);
});

test('한 번의 중지로 함께 보류된 같은 본문 글 둘은 각각 다시 보내기 버튼이 나온다', async () => {
  const STOP_C = '00000000-0000-4000-8000-0000000000c3';
  const messages = [
    { requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'unknown', error: 'RYAN_APP_STOPPED' },
    { requestId: STOP_B, text: '같은 지시', at: '2026-12-01T05:01:00.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' },
    { requestId: STOP_C, text: '같은 지시', at: '2026-12-01T05:02:00.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' }];
  const { nodes, open } = stopScene(messages);
  await open(); await flush();
  assert.equal(buttons(nodes['holicii-messages']).filter((node) => node.textContent === '다시 보내기').length, 2);
});

test('같은 본문 보류 글 중 하나를 다시 보내도 다른 보류 글의 버튼은 남는다(파생 ID 글은 그 원본의 재전송일 뿐)', async () => {
  const STOP_C = '00000000-0000-4000-8000-0000000000c3', RESEND_C = '2046cfa5-6b43-4e23-b36d-525ab430b210';
  const messages = [
    { requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'unknown', error: 'RYAN_APP_STOPPED' },
    { requestId: STOP_B, text: '같은 지시', at: '2026-12-01T05:01:00.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' },
    { requestId: STOP_C, text: '같은 지시', at: '2026-12-01T05:02:00.000Z', state: 'blocked', error: 'RYAN_APP_STOPPED_PRIOR' },
    { requestId: RESEND_C, text: '같은 지시', at: '2026-12-01T05:03:00.000Z', state: 'queued' }];
  const { nodes, open } = stopScene(messages);
  await open(); await flush(); await flush();
  assert.equal(buttons(nodes['holicii-messages']).filter((node) => node.textContent === '다시 보내기').length, 1,
    'B의 버튼은 남고, 이미 파생 ID로 다시 보낸 C의 버튼만 숨는다');
});

test('대기 중 메시지에 서버가 보낸 사유(진행 문구)가 있으면 그 문구를 보여 준다', async () => {
  const messages = [{ requestId: STOP_A, text: '첫 지시', at: '2026-12-01T05:00:00.000Z', state: 'queued', progress: '공용 ChatGPT 한도를 넘어 기다리는 중이에요' }];
  const { nodes, open } = stopScene(messages);
  await open();
  assert.ok(texts(nodes['holicii-messages']).includes('공용 ChatGPT 한도를 넘어 기다리는 중이에요'));
});

test('전송 여부가 불명인 대기 글은 확인을 받고 지울 수 있고, 지우면 다음 업무를 보낼 수 있다', async () => {
  const log = []; let agree = false; const asked = [];
  const call = server({ 'GET /api/holicii?availability=1': { enabled: true }, 'GET /api/holicii': { chats: [] },
    'POST /api/holicii': { chatId: `rchat_${SECOND}`, requestId: SECOND, state: 'queued', duplicate: false } }, log);
  // 새로고침 뒤: 대기 글이 sessionStorage에서 되살아난다.
  const storage = new Map([[PENDING, JSON.stringify({ request_id: REQUEST, text: '이번 행사 들어갈 만해?' })]]);
  const { nodes, app } = fixture(call, { storage, uuids: [SECOND], confirm: (text) => { asked.push(text); return agree; } });
  await app.check(call); nodes['holicii-open'].click(); await flush();
  const drop = () => buttons(nodes['holicii-messages']).find((node) => node.textContent === '지우기');
  assert.ok(drop(), '다시 보내기 옆에 지우기가 있다');
  drop().click(); await flush();
  assert.match(asked[0], /이미 전달됐을 수 있/);
  assert.equal(storage.has(PENDING), true, '확인을 받지 않으면 지우지 않는다');
  agree = true;
  drop().click(); await flush();
  assert.equal(storage.has(PENDING), false);
  assert.equal(app.hasDraft(), false);
  assert.ok(!texts(nodes['holicii-messages']).includes('이번 행사 들어갈 만해?'));
  assert.equal(nodes['holicii-status'].textContent, '보내던 글을 지웠어요. 이미 전달됐다면 대화 목록에 나타나요.');
  assert.equal(log.filter((item) => item.method === 'POST').length, 0, '지우기는 아무것도 보내지 않는다');
  nodes['holicii-input'].value = '다른 업무';
  nodes['holicii-form'].requestSubmit(); await flush();
  assert.deepEqual(log.filter((item) => item.method === 'POST').map((item) => item.body), [{ request_id: SECOND, text: '다른 업무' }]);
});
